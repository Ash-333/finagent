# Personal Finance Agent — Backend

A backend that owns your money data and answers questions about it in plain language.

- **EMI tracking** — upload a loan PDF, it extracts the schedule and pushes reminders before each due date.
- **Expense recording** — upload a statement PDF, every transaction gets recorded.
- **Bank SMS auto-capture** — POST a raw bank SMS, it becomes an expense automatically.
- **Chat** — ask "how much did I spend on food last month?" and get an exact number.

## Design notes

**No vector database.** The data is structured (amounts, dates, merchants) and the questions
are aggregations and filters. Embeddings can't sum a column or compare dates. Chat is
**text-to-SQL** against SQLite, so answers are exact rather than approximate. Fuzzy merchant
matching, if you ever need it, belongs in a `merchant_aliases` table — not an index.

**Provider-neutral LLM.** Everything model-related goes through `app/llm.py` using LangChain's
`init_chat_model` + `with_structured_output`. Switching providers is an env change plus an
adapter install; no call site changes.

**Deduplication is a database constraint, not a convention.** `expenses.dedupe_key` is UNIQUE
over the economic facts of a transaction, so the SMS that arrives today and the same row in next
month's statement PDF collapse into one record.

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
```

Edit `.env` — at minimum:

```bash
# required: every route except /healthz needs this
FINANCE_API_TOKEN=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")
ANTHROPIC_API_KEY=sk-ant-...
```

Those two are the only variables without a working default. Everything else — SQLite,
Asia/Kolkata, INR, console-logged notifications — runs as-is.

📖 **[GUIDE.md](GUIDE.md) documents every environment variable**: what each one does, how to
pick a value, how to get a Firebase service-account key, and a troubleshooting table.

Run it:

```bash
.venv/bin/uvicorn app.main:app --reload
```

Interactive docs at http://127.0.0.1:8000/docs.

## Push notifications (FCM)

1. Firebase console → Project settings → **Service accounts** → *Generate new private key*.
2. Save the JSON and point `FIREBASE_CREDENTIALS_FILE` at it.
3. The Android app registers its token via `POST /devices`.

Leave `FIREBASE_CREDENTIALS_FILE` blank and notifications log to the console instead — the
entire reminder path stays testable before the app exists.

Reminders fire daily at `FINANCE_REMINDER_HOUR:FINANCE_REMINDER_MINUTE` in `FINANCE_TIMEZONE`,
for each offset in `FINANCE_REMINDER_DAYS` (default: 5 days before, 1 day before, day of).
Each installment/offset pair is notified at most once, so restarts never double-alert.

## API

All routes except `/healthz` require `Authorization: Bearer $FINANCE_API_TOKEN`.

```bash
TOKEN=your-token
BASE=http://127.0.0.1:8000
```

### Upload an EMI / loan PDF

```bash
curl -X POST $BASE/documents/emi \
  -H "Authorization: Bearer $TOKEN" \
  -F "file=@loan-statement.pdf"
```

Works with an amortisation table or without one — given EMI amount, tenure, and a start date
or due day, the schedule is projected (with correct month-end clamping: a 31st due day lands
on 28/29/30 in shorter months without drifting).

### Upload an expense statement PDF

```bash
curl -X POST $BASE/documents/expenses \
  -H "Authorization: Bearer $TOKEN" \
  -F "file=@statement-july.pdf"
```

Re-uploading an overlapping statement is safe — already-recorded rows are reported as
`skipped_duplicates`.

### Record a bank SMS

```bash
curl -X POST $BASE/sms \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"body":"Rs.499.00 debited from A/c XX1234 on 21-08-26 to SWIGGY UPI Ref 123456789012"}'
```

```json
{"recorded": true, "parsed_by": "regex",
 "expense": {"amount": 499.0, "merchant": "SWIGGY", "category": "food", "direction": "debit"}}
```

`parsed_by` tells you which tier handled it. A regex covers the standard Indian bank formats at
zero token cost; anything unusual falls through to the model. OTPs, promos, balance-only alerts,
EMI *reminders*, and failed transactions are rejected with `recorded: false` and a reason.

### Register a device for push

```bash
curl -X POST $BASE/devices -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"fcm_token":"<token from the Android app>","label":"pixel"}'
```

### Query expenses

```bash
curl "$BASE/expenses?from=2026-07-01&to=2026-07-31&category=food" -H "Authorization: Bearer $TOKEN"
curl "$BASE/expenses/summary?group_by=category&from=2026-07-01" -H "Authorization: Bearer $TOKEN"
curl "$BASE/expenses/summary?group_by=month" -H "Authorization: Bearer $TOKEN"
```

### Loans and EMIs

```bash
curl $BASE/loans                    -H "Authorization: Bearer $TOKEN"
curl $BASE/loans/1/schedule         -H "Authorization: Bearer $TOKEN"
curl "$BASE/emis/upcoming?days=30"  -H "Authorization: Bearer $TOKEN"
curl -X POST $BASE/emis/3/paid      -H "Authorization: Bearer $TOKEN"
curl -X POST $BASE/emis/run-reminders -H "Authorization: Bearer $TOKEN"   # force a sweep now
```

### Chat

```bash
curl -X POST $BASE/chat -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"message":"how much did I spend on food last month?"}'
```

```json
{"reply": "You spent INR 4,820 on food last month across 23 transactions...",
 "queries_run": ["SELECT sum(amount) FROM expenses WHERE ... LIMIT 200"]}
```

`queries_run` returns the SQL that produced the answer, so a wrong number is debuggable rather
than mysterious.

## Chat safety

The model writes SQL, so `run_sql` in `app/services/chat.py` is the security boundary. Layered:

1. The connection is opened `file:...?mode=ro` — **SQLite itself** refuses writes, so even a
   guard bypass cannot modify data.
2. Statements must begin with `SELECT` or `WITH`.
3. Multiple statements are rejected.
4. A keyword denylist blocks `PRAGMA`, `ATTACH`, `LOAD_EXTENSION`, DML, and DDL.
5. `LIMIT` is injected when absent; results are capped at 200 rows.
6. A progress-handler watchdog aborts any query running past 5 seconds.
7. `devices` and `notification_log` are not exposed in the schema the model sees.

Rejections are returned to the agent as text so it can correct its own SQL rather than failing
the request.

## Switching LLM provider

```bash
# .env
FINANCE_LLM_PROVIDER=openai
FINANCE_LLM_MODEL=gpt-4o-mini
OPENAI_API_KEY=sk-...
```

```bash
.venv/bin/pip install langchain-openai
```

No code changes. Same for `google_genai`, `ollama`, `groq`, etc. — install the adapter, set the
two env vars. `app/llm.py` is the only provider-aware file in the codebase.

## Project layout

```
app/
  config.py              settings
  db.py                  engine, session helpers
  models.py              ORM: Document, Loan, Installment, Expense, Device, NotificationLog
  schemas.py             extraction contracts + API DTOs
  llm.py                 the only provider-aware module
  deps.py                bearer auth
  main.py                FastAPI routes
  parsers/
    pdf.py               PDF → text, page-boundary chunking
    common.py            dedupe key, merchant normalisation, safe insert
    emi.py               loan PDF → Loan + Installments (+ schedule projection)
    expenses.py          statement PDF → Expenses
    sms.py               bank SMS → Expense (regex tier + LLM fallback)
  services/
    notify.py            FCM push, console fallback
    scheduler.py         daily EMI reminder sweep
    chat.py              LangGraph text-to-SQL agent
```

## Not built yet

Android app (SMS reader + FCM receiver), fuzzy merchant aliasing, budgets and spend limits,
multi-user support, recurring-subscription detection. Scanned/image PDFs need OCR — they're
detected and reported rather than silently importing nothing.
