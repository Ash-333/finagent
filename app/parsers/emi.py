"""Loan / EMI PDF → Loan + Installment rows."""
from __future__ import annotations

import calendar
import datetime as dt
import logging
from pathlib import Path

from dateutil.relativedelta import relativedelta
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.llm import extract
from app.models import Document, DocumentKind, Installment, Loan
from app.parsers.pdf import extract_pages, full_text, is_probably_scanned
from app.schemas import ExtractedLoan, ImportResult, LoanDocument

log = logging.getLogger(__name__)

# Cap projection so a malformed tenure can never generate an unbounded schedule.
MAX_PROJECTED_INSTALLMENTS = 600

SYSTEM = """You extract loan and EMI details from sanction letters, loan statements,
and amortisation schedules.

Rules:
- Return one entry per distinct loan in the document.
- `emi_amount` is the recurring monthly instalment, not the total outstanding.
- `interest_rate` is the annual percentage as a number: 9.5, not 0.095 and not "9.5%".
- If the document contains an amortisation table, return every row in `installments`.
- If there is no table, leave `installments` empty but do fill `start_date`,
  `tenure_months`, and `due_day` so the schedule can be projected.
- `due_day` is the day of the month the EMI is debited. Infer it from the first
  instalment date when it is not stated outright.
- Give the loan a readable `name` combining lender and purpose, e.g. 'HDFC Car Loan'.
"""


def _clamp_day(year: int, month: int, day: int) -> dt.date:
    """A 31st due day has to land on the 28th/29th/30th in shorter months."""
    return dt.date(year, month, min(day, calendar.monthrange(year, month)[1]))


def project_schedule(loan: ExtractedLoan) -> list[tuple[int, dt.date, float]]:
    """Build (seq, due_date, amount) when the PDF gave no explicit table."""
    if not loan.tenure_months or not loan.emi_amount:
        return []

    start = loan.start_date
    if start is None:
        if not loan.due_day:
            return []
        today = dt.date.today()
        start = _clamp_day(today.year, today.month, loan.due_day)

    day = loan.due_day or start.day
    count = min(loan.tenure_months, MAX_PROJECTED_INSTALLMENTS)

    schedule = []
    for i in range(count):
        month_anchor = start + relativedelta(months=i)
        schedule.append((i + 1, _clamp_day(month_anchor.year, month_anchor.month, day), loan.emi_amount))
    return schedule


def _upsert_installments(session: Session, loan: Loan, rows: list[Installment]) -> int:
    """Insert installments, skipping dates already recorded for this loan."""
    existing = {
        d
        for (d,) in session.execute(
            select(Installment.due_date).where(Installment.loan_id == loan.id)
        )
    }
    added = 0
    for row in rows:
        if row.due_date in existing:
            continue
        session.add(row)
        existing.add(row.due_date)
        added += 1
    return added


def import_emi_pdf(
    session: Session,
    *,
    path: str | Path,
    original_filename: str,
) -> ImportResult:
    pages = extract_pages(path)

    document = Document(
        filename=original_filename,
        stored_path=str(path),
        kind=DocumentKind.emi,
        page_count=len(pages),
    )
    session.add(document)
    session.flush()

    if is_probably_scanned(pages):
        document.notes = "No extractable text — likely a scanned PDF requiring OCR."
        session.commit()
        return ImportResult(
            document_id=document.id,
            kind="emi",
            imported=0,
            skipped_duplicates=0,
            detail=document.notes,
        )

    parsed = extract(LoanDocument, SYSTEM, full_text(pages))

    total_installments = 0
    skipped = 0
    projected_notes: list[str] = []

    for extracted in parsed.loans:
        # Re-uploading the same statement should update the existing loan, not
        # fork a second copy of it.
        loan = session.scalar(
            select(Loan).where(
                Loan.name == extracted.name,
                Loan.account_last4 == extracted.account_last4,
            )
        )
        if loan is None:
            loan = Loan(name=extracted.name)
            session.add(loan)

        loan.lender = extracted.lender
        loan.account_last4 = extracted.account_last4
        loan.principal = extracted.principal
        loan.emi_amount = extracted.emi_amount
        loan.interest_rate = extracted.interest_rate
        loan.tenure_months = extracted.tenure_months
        loan.start_date = extracted.start_date
        loan.due_day = extracted.due_day or (extracted.start_date.day if extracted.start_date else None)
        loan.currency = extracted.currency
        loan.document_id = document.id
        session.flush()

        if extracted.installments:
            rows = [
                Installment(
                    loan_id=loan.id,
                    seq=inst.seq,
                    due_date=inst.due_date,
                    amount=inst.amount,
                    principal_component=inst.principal_component,
                    interest_component=inst.interest_component,
                    balance_after=inst.balance_after,
                )
                for inst in extracted.installments
            ]
        else:
            projected = project_schedule(extracted)
            if projected:
                projected_notes.append(loan.name)
            rows = [
                Installment(loan_id=loan.id, seq=seq, due_date=due, amount=amount)
                for seq, due, amount in projected
            ]

        added = _upsert_installments(session, loan, rows)
        total_installments += added
        skipped += len(rows) - added

    document.rows_imported = total_installments
    session.commit()

    detail = f"Imported {len(parsed.loans)} loan(s) and {total_installments} new installment(s)."
    if skipped:
        detail += f" {skipped} installment(s) were already on record."
    if projected_notes:
        detail += (
            " Schedule projected from EMI amount and tenure (no amortisation table in the PDF) for: "
            + ", ".join(projected_notes) + "."
        )

    return ImportResult(
        document_id=document.id,
        kind="emi",
        imported=total_installments,
        skipped_duplicates=skipped,
        detail=detail,
    )
