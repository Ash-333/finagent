"""PDF → text.

Deliberately text-based rather than uploading the PDF natively: text works
identically on every LLM provider, which is the whole point of the LLM layer.
"""
from __future__ import annotations

import logging
from pathlib import Path

import pdfplumber

log = logging.getLogger(__name__)

MAX_CHUNK_CHARS = 12_000


def extract_pages(path: str | Path) -> list[str]:
    """Return the text of each page, dropping pages that are entirely blank."""
    pages: list[str] = []
    with pdfplumber.open(str(path)) as pdf:
        for i, page in enumerate(pdf.pages, start=1):
            text = page.extract_text() or ""
            if text.strip():
                pages.append(f"--- page {i} ---\n{text}")
            else:
                log.debug("page %s of %s has no extractable text", i, path)
    return pages


def full_text(pages: list[str]) -> str:
    return "\n\n".join(pages)


def chunk_pages(pages: list[str], max_chars: int = MAX_CHUNK_CHARS) -> list[str]:
    """Group whole pages into chunks.

    Splitting on page boundaries rather than character count means a
    transaction row is never cut in half, which would silently corrupt the
    extracted amount.
    """
    chunks: list[str] = []
    current: list[str] = []
    size = 0

    for page in pages:
        # A single oversized page still has to go out on its own.
        if current and size + len(page) > max_chars:
            chunks.append("\n\n".join(current))
            current, size = [], 0
        current.append(page)
        size += len(page)

    if current:
        chunks.append("\n\n".join(current))
    return chunks


def is_probably_scanned(pages: list[str]) -> bool:
    """No extractable text at all usually means a scan that needs OCR."""
    return not pages
