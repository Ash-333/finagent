"""Push notifications via Firebase Cloud Messaging.

A console fallback keeps the entire reminder path exercisable before the
Android app (and its FCM token) exists.
"""
from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from functools import lru_cache

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Device, NotificationLog

log = logging.getLogger(__name__)


@dataclass
class PushResult:
    success_count: int = 0
    failure_count: int = 0
    invalid_tokens: list[str] = field(default_factory=list)
    detail: str = ""


class Notifier(ABC):
    channel: str

    @abstractmethod
    def push(self, tokens: list[str], title: str, body: str, data: dict[str, str] | None = None) -> PushResult:
        ...


class ConsoleNotifier(Notifier):
    """Logs instead of sending. Used when no FCM credentials are configured."""

    channel = "console"

    def push(self, tokens: list[str], title: str, body: str, data: dict[str, str] | None = None) -> PushResult:
        log.info("[push:console] %s — %s (would reach %d device(s))", title, body, len(tokens))
        return PushResult(success_count=len(tokens), detail="console fallback; no FCM credentials configured")


class FcmNotifier(Notifier):
    channel = "fcm"

    def __init__(self, credentials_file: str) -> None:
        import firebase_admin
        from firebase_admin import credentials, messaging

        # firebase_admin refuses a second initialize_app on the default app.
        if not firebase_admin._apps:
            firebase_admin.initialize_app(credentials.Certificate(credentials_file))
        self._messaging = messaging

    def push(self, tokens: list[str], title: str, body: str, data: dict[str, str] | None = None) -> PushResult:
        messaging = self._messaging
        if not tokens:
            return PushResult(detail="no registered devices")

        message = messaging.MulticastMessage(
            tokens=tokens,
            notification=messaging.Notification(title=title, body=body),
            data={k: str(v) for k, v in (data or {}).items()},
            android=messaging.AndroidConfig(priority="high"),
        )
        response = messaging.send_each_for_multicast(message)

        invalid: list[str] = []
        for token, resp in zip(tokens, response.responses):
            if resp.success:
                continue
            # These two mean the token is dead — anything else is transient
            # and the device should stay registered.
            name = type(resp.exception).__name__ if resp.exception else ""
            if name in {"UnregisteredError", "SenderIdMismatchError"} or "not a valid FCM" in str(resp.exception):
                invalid.append(token)
            log.warning("FCM send failed for a token: %s", resp.exception)

        return PushResult(
            success_count=response.success_count,
            failure_count=response.failure_count,
            invalid_tokens=invalid,
            detail=f"{response.success_count} delivered, {response.failure_count} failed",
        )


@lru_cache
def get_notifier() -> Notifier:
    settings = get_settings()
    path = settings.firebase_credentials_file
    if path and path.exists():
        try:
            return FcmNotifier(str(path))
        except Exception:  # noqa: BLE001 — never let push setup break startup
            log.exception("FCM init failed; falling back to console notifications")
    else:
        log.warning("No Firebase credentials at %s — using console notifications", path)
    return ConsoleNotifier()


def notify_devices(
    session: Session,
    *,
    title: str,
    body: str,
    data: dict[str, str] | None = None,
    installment_id: int | None = None,
) -> PushResult:
    """Push to every active device and record the attempt."""
    tokens = list(session.scalars(select(Device.fcm_token).where(Device.active.is_(True))))
    notifier = get_notifier()
    result = notifier.push(tokens, title, body, data)

    if result.invalid_tokens:
        for device in session.scalars(
            select(Device).where(Device.fcm_token.in_(result.invalid_tokens))
        ):
            device.active = False
        log.info("deactivated %d stale device token(s)", len(result.invalid_tokens))

    session.add(
        NotificationLog(
            installment_id=installment_id,
            title=title,
            body=body,
            channel=notifier.channel,
            success=result.success_count > 0,
            detail=result.detail,
        )
    )
    return result
