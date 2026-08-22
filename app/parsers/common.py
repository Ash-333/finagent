"""Shared helpers for turning extracted rows into Expense records.

The dedupe key lives here because two independent ingest paths must agree on
it: a bank SMS arriving in real time and the same transaction appearing in
next month's statement PDF have to collapse into one row.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import re

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Direction, Expense, Source
from app.schemas import ExtractedExpense

# Noise commonly bolted onto merchant strings by payment rails.
_MERCHANT_NOISE = re.compile(
    r"(upi|pos|neft|imps|ach|mandate|autopay|ref|txn|trf|payment|purchase)[\s\-/*#:]*",
    re.IGNORECASE,
)
_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def normalize_merchant(name: str | None) -> str:
    """Collapse 'SWIGGY*ORDER 8821' and 'Swiggy India Pvt' toward a common key.

    This is intentionally conservative — it strips rail noise and punctuation
    but does not attempt fuzzy matching. A merchant_aliases table is the right
    place for that later.
    """
    if not name:
        return ""
    cleaned = _MERCHANT_NOISE.sub(" ", name)
    cleaned = _NON_ALNUM.sub(" ", cleaned.lower()).strip()
    # Trailing order/reference digits vary per transaction; drop them.
    parts = [p for p in cleaned.split() if not p.isdigit()]
    return " ".join(parts)


def dedupe_key(
    occurred_on: dt.date,
    amount: float,
    direction: str,
    merchant: str | None,
    account_last4: str | None,
    reference: str | None,
) -> str:
    """Stable hash of the economic facts of a transaction.

    `reference` (UPI ref / txn id) is included when present because it is the
    strongest signal; when absent the date+amount+merchant+account tuple is
    specific enough in practice.
    """
    payload = "|".join(
        [
            occurred_on.isoformat(),
            f"{round(float(amount), 2):.2f}",
            direction,
            normalize_merchant(merchant),
            (account_last4 or "").strip(),
            (reference or "").strip().lower(),
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def to_expense(
    row: ExtractedExpense,
    *,
    source: Source,
    raw_text: str | None = None,
    document_id: int | None = None,
) -> Expense:
    return Expense(
        occurred_on=row.occurred_on,
        amount=abs(float(row.amount)),
        currency=row.currency,
        direction=Direction(row.direction),
        merchant=row.merchant,
        category=row.category or "uncategorized",
        description=row.description,
        account_last4=row.account_last4,
        payment_method=row.payment_method,
        reference=row.reference,
        source=source,
        raw_text=raw_text,
        document_id=document_id,
        dedupe_key=dedupe_key(
            row.occurred_on,
            row.amount,
            row.direction,
            row.merchant,
            row.account_last4,
            row.reference,
        ),
    )


def insert_expense(session: Session, expense: Expense) -> bool:
    """Insert one expense inside a savepoint.

    Returns False when the row already exists. The uniqueness check is left to
    the database rather than a prior SELECT so that concurrent SMS and PDF
    imports cannot race past each other.
    """
    try:
        with session.begin_nested():
            session.add(expense)
        return True
    except IntegrityError:
        return False
