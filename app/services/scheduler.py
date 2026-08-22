"""Daily EMI reminder sweep."""
from __future__ import annotations

import datetime as dt
import logging
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select
from sqlalchemy.orm import joinedload

from app.config import get_settings
from app.db import session_scope
from app.models import Installment, Loan
from app.services.notify import notify_devices

log = logging.getLogger(__name__)

_scheduler: BackgroundScheduler | None = None


def _format(loan: Loan, installment: Installment, offset: int) -> tuple[str, str]:
    amount = f"{loan.currency} {installment.amount:,.2f}"
    if offset == 0:
        title = f"{loan.name} EMI due today"
        body = f"{amount} is due today."
    elif offset == 1:
        title = f"{loan.name} EMI due tomorrow"
        body = f"{amount} is due tomorrow ({installment.due_date:%d %b})."
    else:
        title = f"{loan.name} EMI in {offset} days"
        body = f"{amount} is due on {installment.due_date:%d %b}."
    if loan.account_last4:
        body += f" A/c ending {loan.account_last4}."
    return title, body


def run_emi_reminders(today: dt.date | None = None) -> int:
    """Send every reminder owed as of `today`. Returns how many were sent.

    Safe to run repeatedly: an installment/offset pair that has already been
    notified is skipped, so a restart or a manual run never double-alerts.
    """
    settings = get_settings()
    today = today or dt.datetime.now(ZoneInfo(settings.finance_timezone)).date()
    sent = 0

    with session_scope() as session:
        for offset in settings.reminder_offsets:
            target = today + dt.timedelta(days=offset)
            installments = session.scalars(
                select(Installment)
                .options(joinedload(Installment.loan))
                .where(
                    Installment.due_date == target,
                    Installment.paid.is_(False),
                )
            ).all()

            for installment in installments:
                if installment.already_notified(offset):
                    continue
                loan = installment.loan
                if not loan.active:
                    continue

                title, body = _format(loan, installment, offset)
                result = notify_devices(
                    session,
                    title=title,
                    body=body,
                    data={
                        "type": "emi_reminder",
                        "installment_id": str(installment.id),
                        "loan_id": str(loan.id),
                        "due_date": installment.due_date.isoformat(),
                        "amount": str(installment.amount),
                    },
                    installment_id=installment.id,
                )
                # Marked regardless of delivery success: the console fallback
                # and a dead token both count as "we tried on this day", and
                # retrying every sweep would spam once devices reconnect.
                installment.mark_notified(offset)
                sent += 1
                log.info("EMI reminder (T-%d) for %s: %s", offset, loan.name, result.detail)

    return sent


def start_scheduler() -> BackgroundScheduler:
    global _scheduler
    if _scheduler is not None:
        return _scheduler

    settings = get_settings()
    tz = ZoneInfo(settings.finance_timezone)
    _scheduler = BackgroundScheduler(timezone=tz)
    _scheduler.add_job(
        run_emi_reminders,
        CronTrigger(
            hour=settings.finance_reminder_hour,
            minute=settings.finance_reminder_minute,
            timezone=tz,
        ),
        id="emi_reminders",
        replace_existing=True,
        misfire_grace_time=3600,
    )
    _scheduler.start()
    log.info(
        "EMI reminder sweep scheduled daily at %02d:%02d %s (offsets: %s)",
        settings.finance_reminder_hour,
        settings.finance_reminder_minute,
        settings.finance_timezone,
        settings.reminder_offsets,
    )
    return _scheduler


def shutdown_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
