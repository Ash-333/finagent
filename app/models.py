from __future__ import annotations

import datetime as dt
import enum

from sqlalchemy import (
    Boolean, Date, DateTime, Enum, Float, ForeignKey, Integer, String, Text, UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


class Direction(str, enum.Enum):
    debit = "debit"
    credit = "credit"


class Source(str, enum.Enum):
    pdf = "pdf"
    sms = "sms"
    manual = "manual"


class DocumentKind(str, enum.Enum):
    emi = "emi"
    expense = "expense"


class Document(Base):
    """One uploaded PDF, kept so an import can be traced back or re-run."""
    __tablename__ = "documents"

    id: Mapped[int] = mapped_column(primary_key=True)
    filename: Mapped[str] = mapped_column(String(512))
    stored_path: Mapped[str] = mapped_column(String(1024))
    kind: Mapped[DocumentKind] = mapped_column(Enum(DocumentKind))
    uploaded_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_utcnow)
    page_count: Mapped[int] = mapped_column(Integer, default=0)
    rows_imported: Mapped[int] = mapped_column(Integer, default=0)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)


class Loan(Base):
    """A loan whose EMIs we track and remind about."""
    __tablename__ = "loans"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(256))
    lender: Mapped[str | None] = mapped_column(String(256), nullable=True)
    account_last4: Mapped[str | None] = mapped_column(String(8), nullable=True)

    principal: Mapped[float | None] = mapped_column(Float, nullable=True)
    emi_amount: Mapped[float] = mapped_column(Float)
    interest_rate: Mapped[float | None] = mapped_column(Float, nullable=True)
    tenure_months: Mapped[int | None] = mapped_column(Integer, nullable=True)

    start_date: Mapped[dt.date | None] = mapped_column(Date, nullable=True)
    # Day of month the EMI is debited; used to project a schedule when the PDF
    # only gives a start date and tenure.
    due_day: Mapped[int | None] = mapped_column(Integer, nullable=True)

    currency: Mapped[str] = mapped_column(String(8), default="INR")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    document_id: Mapped[int | None] = mapped_column(ForeignKey("documents.id"), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_utcnow)

    installments: Mapped[list[Installment]] = relationship(
        back_populates="loan", cascade="all, delete-orphan"
    )


class Installment(Base):
    """One scheduled EMI payment."""
    __tablename__ = "installments"
    __table_args__ = (UniqueConstraint("loan_id", "due_date", name="uq_installment_loan_date"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    loan_id: Mapped[int] = mapped_column(ForeignKey("loans.id"))
    seq: Mapped[int | None] = mapped_column(Integer, nullable=True)
    due_date: Mapped[dt.date] = mapped_column(Date, index=True)
    amount: Mapped[float] = mapped_column(Float)
    principal_component: Mapped[float | None] = mapped_column(Float, nullable=True)
    interest_component: Mapped[float | None] = mapped_column(Float, nullable=True)
    balance_after: Mapped[float | None] = mapped_column(Float, nullable=True)

    paid: Mapped[bool] = mapped_column(Boolean, default=False)
    paid_on: Mapped[dt.date | None] = mapped_column(Date, nullable=True)
    # Comma-separated offsets already alerted, so a restart never double-notifies.
    notified_offsets: Mapped[str] = mapped_column(String(64), default="")

    loan: Mapped[Loan] = relationship(back_populates="installments")

    def already_notified(self, offset: int) -> bool:
        return str(offset) in {p for p in self.notified_offsets.split(",") if p}

    def mark_notified(self, offset: int) -> None:
        parts = {p for p in self.notified_offsets.split(",") if p}
        parts.add(str(offset))
        self.notified_offsets = ",".join(sorted(parts, key=int))


class Expense(Base):
    """A single money movement, from a statement PDF, a bank SMS, or manual entry."""
    __tablename__ = "expenses"

    id: Mapped[int] = mapped_column(primary_key=True)
    occurred_on: Mapped[dt.date] = mapped_column(Date, index=True)
    amount: Mapped[float] = mapped_column(Float)
    currency: Mapped[str] = mapped_column(String(8), default="INR")
    direction: Mapped[Direction] = mapped_column(Enum(Direction), default=Direction.debit)

    merchant: Mapped[str | None] = mapped_column(String(256), index=True)
    category: Mapped[str] = mapped_column(String(64), default="uncategorized", index=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    account_last4: Mapped[str | None] = mapped_column(String(8), nullable=True)
    payment_method: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reference: Mapped[str | None] = mapped_column(String(64), nullable=True)

    source: Mapped[Source] = mapped_column(Enum(Source), default=Source.manual)
    raw_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    document_id: Mapped[int | None] = mapped_column(ForeignKey("documents.id"), nullable=True)

    # Stable hash of the economic facts; blocks the same txn arriving twice
    # (SMS at the time, then again in next month's statement PDF).
    dedupe_key: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_utcnow)


class Device(Base):
    """An FCM registration token to push EMI reminders to."""
    __tablename__ = "devices"

    id: Mapped[int] = mapped_column(primary_key=True)
    fcm_token: Mapped[str] = mapped_column(String(512), unique=True)
    platform: Mapped[str] = mapped_column(String(32), default="android")
    label: Mapped[str | None] = mapped_column(String(128), nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    registered_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_utcnow)


class NotificationLog(Base):
    __tablename__ = "notification_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    installment_id: Mapped[int | None] = mapped_column(ForeignKey("installments.id"), nullable=True)
    title: Mapped[str] = mapped_column(String(256))
    body: Mapped[str] = mapped_column(Text)
    channel: Mapped[str] = mapped_column(String(32), default="fcm")
    success: Mapped[bool] = mapped_column(Boolean, default=False)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    sent_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_utcnow)
