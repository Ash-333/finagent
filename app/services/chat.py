"""Natural-language questions over the finance data, via text-to-SQL.

Why SQL and not a vector store: the questions are aggregations and filters over
structured columns ("how much on food last month", "next EMI"). Embeddings
cannot sum a column or compare dates; SQL returns exact numbers.

The model writes SQL, so `run_sql` is the security boundary. It is deliberately
paranoid: a read-only driver connection, a statement allowlist, a keyword
denylist, single-statement enforcement, a row cap, and a wall-clock abort.
"""
from __future__ import annotations

import datetime as dt
import logging
import re
import sqlite3
import time
from contextvars import ContextVar
from typing import Any
from zoneinfo import ZoneInfo

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.tools import tool
from sqlalchemy.schema import CreateTable

try:  # LangChain v1+
    from langchain.agents import create_agent
except ImportError:  # pragma: no cover — LangGraph < 1.0
    from langgraph.prebuilt import create_react_agent as create_agent

from app.config import get_settings
from app.db import engine
from app.llm import get_llm
from app.models import Base
from app.schemas import ChatOut

log = logging.getLogger(__name__)

MAX_ROWS = 200
QUERY_TIMEOUT_SECONDS = 5.0

# Tables the agent is allowed to know about. Devices and notification_log are
# withheld — they hold push tokens and nothing a user would ask about.
EXPOSED_TABLES = ("loans", "installments", "expenses", "documents")

_COMMENTS = re.compile(r"(--[^\n]*|/\*.*?\*/)", re.DOTALL)
_FORBIDDEN = re.compile(
    r"\b(pragma|attach|detach|insert|update|delete|drop|alter|create|replace|"
    r"vacuum|reindex|truncate|grant|revoke|load_extension|writefile|readfile)\b",
    re.IGNORECASE,
)
_HAS_LIMIT = re.compile(r"\blimit\s+\d+", re.IGNORECASE)


class UnsafeQuery(ValueError):
    """The model produced SQL that is not allowed to run."""


def _sqlite_path() -> str | None:
    url = get_settings().finance_db_url
    if not url.startswith("sqlite"):
        return None
    return url.split("///", 1)[-1]


def _readonly_connection() -> sqlite3.Connection:
    """Open the database read-only at the driver level.

    `mode=ro` is enforced by SQLite itself, so even a guard bypass cannot
    write. The string checks below are the second layer, not the only one.
    """
    path = _sqlite_path()
    if path is None:
        raise UnsafeQuery(
            "The read-only query path is only implemented for SQLite. "
            "Point FINANCE_DB_URL at SQLite or add a read-only role for your database."
        )
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=QUERY_TIMEOUT_SECONDS)
    conn.row_factory = sqlite3.Row

    # Abort a runaway query rather than hanging the request.
    deadline = time.monotonic() + QUERY_TIMEOUT_SECONDS

    def _watchdog() -> int:
        return 1 if time.monotonic() > deadline else 0

    conn.set_progress_handler(_watchdog, 10_000)
    return conn


def guard(query: str) -> str:
    """Validate and normalise a model-written query, or raise UnsafeQuery."""
    stripped = _COMMENTS.sub(" ", query).strip().rstrip(";").strip()
    if not stripped:
        raise UnsafeQuery("Empty query.")

    if ";" in stripped:
        raise UnsafeQuery("Only one statement per call is allowed.")

    first = stripped.split(None, 1)[0].lower()
    if first not in {"select", "with"}:
        raise UnsafeQuery(f"Only SELECT queries are allowed; this one starts with '{first}'.")

    if match := _FORBIDDEN.search(stripped):
        raise UnsafeQuery(f"'{match.group(1)}' is not permitted — this connection is read-only.")

    if not _HAS_LIMIT.search(stripped):
        stripped = f"{stripped} LIMIT {MAX_ROWS}"
    return stripped


def _format_rows(rows: list[sqlite3.Row]) -> str:
    if not rows:
        return "(no rows)"
    headers = list(rows[0].keys())
    lines = [" | ".join(headers), "-+-".join("-" * len(h) for h in headers)]
    for row in rows:
        lines.append(" | ".join("" if row[h] is None else str(row[h]) for h in headers))
    if len(rows) >= MAX_ROWS:
        lines.append(f"(truncated at {MAX_ROWS} rows — aggregate in SQL instead of listing)")
    return "\n".join(lines)


def _schema_ddl() -> str:
    return "\n\n".join(
        str(CreateTable(Base.metadata.tables[name]).compile(engine)).strip()
        for name in EXPOSED_TABLES
        if name in Base.metadata.tables
    )


# Records the SQL each turn ran, so the API can return it for debugging.
# A ContextVar rather than a module global: concurrent requests must not
# interleave each other's query logs.
_executed: ContextVar[list[str]] = ContextVar("executed_sql", default=[])


@tool
def run_sql(query: str) -> str:
    """Run a read-only SQL SELECT against the personal finance database.

    Use this for every factual question about spending, loans, or EMIs.
    Aggregate inside SQL (SUM, COUNT, GROUP BY) rather than fetching rows and
    adding them up yourself. Only SELECT statements are permitted.

    Args:
        query: A single SQLite SELECT statement.
    """
    try:
        safe = guard(query)
    except UnsafeQuery as exc:
        return f"REJECTED: {exc}"

    _executed.get().append(safe)
    try:
        with _readonly_connection() as conn:
            rows = conn.execute(safe).fetchmany(MAX_ROWS)
        return _format_rows(rows)
    except sqlite3.Error as exc:
        # Handing the error back lets the agent correct its own SQL.
        return f"SQL ERROR: {exc}. Check the schema and try again."


SYSTEM_TEMPLATE = """You are a personal finance assistant with direct read access to the
user's own financial database. Answer questions by querying it with the run_sql tool.

Today's date is {today} ({weekday}). The user's default currency is {currency}.

Database schema:
{schema}

Notes on the data:
- `expenses.direction` is 'debit' (money out) or 'credit' (money in). Spending questions
  almost always mean direction = 'debit'. Never sum across both directions.
- `expenses.amount` is always positive; the sign lives in `direction`.
- `expenses.category` is one of: food, groceries, transport, fuel, shopping, utilities,
  rent, health, entertainment, education, travel, investment, transfer, emi, salary,
  fees, cash, uncategorized.
- `expenses.source` is 'pdf' (imported statement), 'sms' (bank alert), or 'manual'.
- `installments` are scheduled EMI payments; `paid` marks whether one has gone through.
  "Next EMI" means the earliest unpaid installment with due_date >= today.
- Dates are stored as ISO strings, so SQLite date functions work:
  strftime('%Y-%m', occurred_on), date('now','start of month'), etc.

How to answer:
- Query first, then answer from what came back. Never state a number you did not query.
- Aggregate in SQL. If a query returns a truncation notice, rewrite it as an aggregate.
- Give the answer in plain language with the actual figures, and prefix amounts with
  the currency. Keep it short — two or three sentences unless a breakdown was asked for.
- If the query returns no rows, say so plainly and mention the likely reason (no data
  imported for that period, or a category with no transactions). Do not guess a number.
- If a question is ambiguous about the time period, assume the most recent sensible one
  and say which you used.
"""


def build_system_prompt() -> str:
    settings = get_settings()
    today = dt.datetime.now(ZoneInfo(settings.finance_timezone)).date()
    return SYSTEM_TEMPLATE.format(
        today=today.isoformat(),
        weekday=today.strftime("%A"),
        currency=settings.finance_currency,
        schema=_schema_ddl(),
    )


def _to_messages(history: list[dict[str, Any]]) -> list[Any]:
    converted: list[Any] = []
    for item in history:
        role, content = item.get("role"), item.get("content", "")
        if role == "user":
            converted.append(HumanMessage(content=content))
        elif role in {"assistant", "ai"}:
            converted.append(AIMessage(content=content))
    return converted


def ask(message: str, history: list[dict[str, Any]] | None = None) -> ChatOut:
    """Answer one question. `history` is prior turns as {role, content} dicts."""
    executed: list[str] = []
    _executed.set(executed)

    agent = create_agent(get_llm(), [run_sql])
    messages = [SystemMessage(content=build_system_prompt())]
    messages.extend(_to_messages(history or []))
    messages.append(HumanMessage(content=message))

    result = agent.invoke({"messages": messages})

    reply = ""
    for msg in reversed(result["messages"]):
        if isinstance(msg, AIMessage) and isinstance(msg.content, str) and msg.content.strip():
            reply = msg.content.strip()
            break
        # Some providers return content as a list of blocks.
        if isinstance(msg, AIMessage) and isinstance(msg.content, list):
            text = "".join(
                b.get("text", "") for b in msg.content if isinstance(b, dict) and b.get("type") == "text"
            ).strip()
            if text:
                reply = text
                break

    return ChatOut(reply=reply or "I couldn't produce an answer for that.", queries_run=list(executed))
