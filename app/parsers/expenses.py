"""Bank/card statement PDF → Expense rows."""
from __future__ import annotations

import logging
from pathlib import Path

from sqlalchemy.orm import Session

from app.llm import extract_batched
from app.models import Document, DocumentKind, Source
from app.parsers.common import insert_expense, to_expense
from app.parsers.pdf import chunk_pages, extract_pages, is_probably_scanned
from app.schemas import ExpenseDocument, ImportResult

log = logging.getLogger(__name__)

SYSTEM = """You extract transactions from bank and credit-card statements.

Rules:
- Return every transaction row you can see. Do not summarise, skip, or invent rows.
- `amount` is always positive; express the sign through `direction`.
- 'debit' means money left the account (spending, EMI, transfer out, card purchase).
  'credit' means money came in (salary, refund, cashback, transfer in).
- On a credit-card statement, a purchase is a 'debit' and a payment to the card is a 'credit'.
- Clean the merchant name: 'SWIGGY*ORDER 8821' becomes 'Swiggy'; 'AMZN Mktp IN' becomes 'Amazon'.
  Keep `description` as the original narration.
- Resolve two-digit years against the statement period shown on the page.
- Skip non-transaction lines: opening/closing balance, subtotals, interest summaries, page headers.
- If a row's date or amount is genuinely unreadable, omit that row rather than guessing.
"""


def import_expense_pdf(
    session: Session,
    *,
    path: str | Path,
    original_filename: str,
) -> ImportResult:
    pages = extract_pages(path)

    document = Document(
        filename=original_filename,
        stored_path=str(path),
        kind=DocumentKind.expense,
        page_count=len(pages),
    )
    session.add(document)
    session.flush()  # need document.id for the expense rows

    if is_probably_scanned(pages):
        document.notes = "No extractable text — likely a scanned PDF requiring OCR."
        session.commit()
        return ImportResult(
            document_id=document.id,
            kind="expense",
            imported=0,
            skipped_duplicates=0,
            detail=document.notes,
        )

    chunks = chunk_pages(pages)
    log.info("extracting expenses from %s (%d pages, %d chunks)", original_filename, len(pages), len(chunks))
    results = extract_batched(ExpenseDocument, SYSTEM, chunks)

    imported = 0
    duplicates = 0
    for result in results:
        for row in result.expenses:
            expense = to_expense(
                row,
                source=Source.pdf,
                raw_text=row.description,
                document_id=document.id,
            )
            if insert_expense(session, expense):
                imported += 1
            else:
                duplicates += 1

    document.rows_imported = imported
    session.commit()

    return ImportResult(
        document_id=document.id,
        kind="expense",
        imported=imported,
        skipped_duplicates=duplicates,
        detail=f"Parsed {len(pages)} page(s); {imported} new transaction(s), {duplicates} already recorded.",
    )
