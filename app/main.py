"""FastAPI application."""
from __future__ import annotations

import datetime as dt
import logging
import shutil
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, FastAPI, File, HTTPException, Query, UploadFile
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_session, init_db
from app.deps import require_token
from app.models import Device, Direction, Expense, Installment, Loan, Source
from app.parsers.common import insert_expense, to_expense
from app.parsers.emi import import_emi_pdf
from app.parsers.expenses import import_expense_pdf
from app.parsers.sms import parse_sms
from app.schemas import ChatIn, ChatOut, DeviceIn, ExpenseOut, ImportResult, SmsIn
from app.services import chat as chat_service
from app.services.scheduler import run_emi_reminders, shutdown_scheduler, start_scheduler

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    start_scheduler()
    yield
    shutdown_scheduler()


app = FastAPI(
    title="Personal Finance Agent",
    description="EMI tracking, expense recording, and natural-language queries over your own data.",
    version="0.1.0",
    lifespan=lifespan,
)

api = APIRouter(dependencies=[Depends(require_token)])


# --------------------------------------------------------------------------
# Health (unauthenticated)
# --------------------------------------------------------------------------


@app.get("/healthz", tags=["ops"])
def healthz() -> dict[str, str]:
    return {"status": "ok"}


# --------------------------------------------------------------------------
# Document ingest
# --------------------------------------------------------------------------


def _store_upload(upload: UploadFile) -> Path:
    if not (upload.filename or "").lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF uploads are supported.")
    settings = get_settings()
    target = settings.finance_upload_dir / f"{uuid.uuid4().hex}.pdf"
    with target.open("wb") as fh:
        shutil.copyfileobj(upload.file, fh)
    return target


@api.post("/documents/emi", response_model=ImportResult, tags=["documents"])
def upload_emi_pdf(
    file: UploadFile = File(..., description="Loan sanction letter, EMI schedule, or loan statement."),
    session: Session = Depends(get_session),
) -> ImportResult:
    path = _store_upload(file)
    return import_emi_pdf(session, path=path, original_filename=file.filename or path.name)


@api.post("/documents/expenses", response_model=ImportResult, tags=["documents"])
def upload_expense_pdf(
    file: UploadFile = File(..., description="Bank or credit-card statement."),
    session: Session = Depends(get_session),
) -> ImportResult:
    path = _store_upload(file)
    return import_expense_pdf(session, path=path, original_filename=file.filename or path.name)


# --------------------------------------------------------------------------
# SMS ingest
# --------------------------------------------------------------------------


@api.post("/sms", tags=["ingest"])
def ingest_sms(payload: SmsIn, session: Session = Depends(get_session)) -> dict:
    """Record a transaction from a raw bank SMS.

    Idempotent: re-posting the same message is reported as a duplicate rather
    than creating a second expense.
    """
    result, tier = parse_sms(payload.body, received_at=payload.received_at)

    if not result.is_transaction or result.expense is None:
        return {
            "recorded": False,
            "reason": result.reason or "not a transaction",
            "parsed_by": tier,
        }

    expense = to_expense(result.expense, source=Source.sms, raw_text=payload.body)
    created = insert_expense(session, expense)
    session.commit()

    if not created:
        return {"recorded": False, "reason": "duplicate — already recorded", "parsed_by": tier}

    return {
        "recorded": True,
        "parsed_by": tier,
        "expense": ExpenseOut.model_validate(expense).model_dump(mode="json"),
    }


# --------------------------------------------------------------------------
# Devices
# --------------------------------------------------------------------------


@api.post("/devices", tags=["devices"])
def register_device(payload: DeviceIn, session: Session = Depends(get_session)) -> dict:
    device = session.scalar(select(Device).where(Device.fcm_token == payload.fcm_token))
    if device is None:
        device = Device(fcm_token=payload.fcm_token)
        session.add(device)
    device.platform = payload.platform
    device.label = payload.label
    device.active = True
    session.commit()
    return {"id": device.id, "registered": True}


# --------------------------------------------------------------------------
# Expenses
# --------------------------------------------------------------------------


@api.get("/expenses", response_model=list[ExpenseOut], tags=["expenses"])
def list_expenses(
    session: Session = Depends(get_session),
    date_from: dt.date | None = Query(None, alias="from"),
    date_to: dt.date | None = Query(None, alias="to"),
    category: str | None = None,
    merchant: str | None = None,
    direction: Literal["debit", "credit"] | None = None,
    limit: int = Query(100, le=1000),
    offset: int = 0,
) -> list[Expense]:
    stmt = select(Expense).order_by(Expense.occurred_on.desc(), Expense.id.desc())
    if date_from:
        stmt = stmt.where(Expense.occurred_on >= date_from)
    if date_to:
        stmt = stmt.where(Expense.occurred_on <= date_to)
    if category:
        stmt = stmt.where(Expense.category == category)
    if merchant:
        stmt = stmt.where(Expense.merchant.ilike(f"%{merchant}%"))
    if direction:
        stmt = stmt.where(Expense.direction == Direction(direction))
    return list(session.scalars(stmt.limit(limit).offset(offset)))


@api.get("/expenses/summary", tags=["expenses"])
def expense_summary(
    session: Session = Depends(get_session),
    date_from: dt.date | None = Query(None, alias="from"),
    date_to: dt.date | None = Query(None, alias="to"),
    group_by: Literal["category", "month", "merchant"] = "category",
    direction: Literal["debit", "credit"] = "debit",
) -> dict:
    grouping = {
        "category": Expense.category,
        "merchant": Expense.merchant,
        "month": func.strftime("%Y-%m", Expense.occurred_on),
    }[group_by]

    stmt = (
        select(grouping.label("key"), func.sum(Expense.amount).label("total"), func.count().label("count"))
        .where(Expense.direction == Direction(direction))
        .group_by(grouping)
        .order_by(func.sum(Expense.amount).desc())
    )
    if date_from:
        stmt = stmt.where(Expense.occurred_on >= date_from)
    if date_to:
        stmt = stmt.where(Expense.occurred_on <= date_to)

    rows = session.execute(stmt).all()
    return {
        "group_by": group_by,
        "direction": direction,
        "currency": get_settings().finance_currency,
        "total": round(sum(r.total or 0 for r in rows), 2),
        "buckets": [
            {"key": r.key or "unknown", "total": round(r.total or 0, 2), "count": r.count}
            for r in rows
        ],
    }


# --------------------------------------------------------------------------
# Loans and EMIs
# --------------------------------------------------------------------------


@api.get("/loans", tags=["emi"])
def list_loans(session: Session = Depends(get_session)) -> list[dict]:
    loans = session.scalars(select(Loan).order_by(Loan.name)).all()
    out = []
    for loan in loans:
        remaining = session.scalar(
            select(func.count())
            .select_from(Installment)
            .where(Installment.loan_id == loan.id, Installment.paid.is_(False))
        )
        out.append(
            {
                "id": loan.id,
                "name": loan.name,
                "lender": loan.lender,
                "account_last4": loan.account_last4,
                "emi_amount": loan.emi_amount,
                "interest_rate": loan.interest_rate,
                "tenure_months": loan.tenure_months,
                "start_date": loan.start_date,
                "currency": loan.currency,
                "active": loan.active,
                "installments_remaining": remaining,
            }
        )
    return out


@api.get("/loans/{loan_id}/schedule", tags=["emi"])
def loan_schedule(loan_id: int, session: Session = Depends(get_session)) -> list[dict]:
    if session.get(Loan, loan_id) is None:
        raise HTTPException(status_code=404, detail="Loan not found.")
    rows = session.scalars(
        select(Installment).where(Installment.loan_id == loan_id).order_by(Installment.due_date)
    ).all()
    return [
        {
            "id": r.id,
            "seq": r.seq,
            "due_date": r.due_date,
            "amount": r.amount,
            "principal_component": r.principal_component,
            "interest_component": r.interest_component,
            "balance_after": r.balance_after,
            "paid": r.paid,
            "paid_on": r.paid_on,
        }
        for r in rows
    ]


@api.get("/emis/upcoming", tags=["emi"])
def upcoming_emis(
    session: Session = Depends(get_session),
    days: int = Query(60, ge=1, le=365),
    limit: int = Query(20, le=100),
) -> list[dict]:
    today = dt.date.today()
    rows = session.scalars(
        select(Installment)
        .join(Loan)
        .where(
            Installment.paid.is_(False),
            Installment.due_date >= today,
            Installment.due_date <= today + dt.timedelta(days=days),
            Loan.active.is_(True),
        )
        .order_by(Installment.due_date)
        .limit(limit)
    ).all()
    return [
        {
            "installment_id": r.id,
            "loan": r.loan.name,
            "lender": r.loan.lender,
            "due_date": r.due_date,
            "days_away": (r.due_date - today).days,
            "amount": r.amount,
            "currency": r.loan.currency,
        }
        for r in rows
    ]


@api.post("/emis/{installment_id}/paid", tags=["emi"])
def mark_installment_paid(
    installment_id: int,
    paid_on: dt.date | None = None,
    session: Session = Depends(get_session),
) -> dict:
    installment = session.get(Installment, installment_id)
    if installment is None:
        raise HTTPException(status_code=404, detail="Installment not found.")
    installment.paid = True
    installment.paid_on = paid_on or dt.date.today()
    session.commit()
    return {"installment_id": installment.id, "paid": True, "paid_on": installment.paid_on}


@api.post("/emis/run-reminders", tags=["ops"])
def trigger_reminders() -> dict:
    """Run the reminder sweep now instead of waiting for the daily cron."""
    return {"sent": run_emi_reminders()}


# --------------------------------------------------------------------------
# Chat
# --------------------------------------------------------------------------


@api.post("/chat", response_model=ChatOut, tags=["chat"])
def chat(payload: ChatIn) -> ChatOut:
    return chat_service.ask(payload.message, payload.history)


app.include_router(api)
