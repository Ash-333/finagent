# Environment Setup Guide

Every environment variable this backend reads, what it does, and how to pick a value.

Start by copying the template:

```bash
cp .env.example .env
```

The app loads `.env` from the working directory at startup. Variable names are
**case-insensitive** — `FINANCE_CURRENCY` and `finance_currency` both work. Unknown keys are
ignored, so you can keep unrelated variables in the same file.

**Only two variables have no usable default:** `FINANCE_API_TOKEN` and your provider's API key.
Everything else runs as-is.

---

## Quick start — the minimum that works

```bash
FINANCE_API_TOKEN=<generate one, see below>
ANTHROPIC_API_KEY=sk-ant-...
```

That's it. SQLite, Asia/Kolkata, INR, and console-logged notifications are all defaults.

---

## 1. Authentication

### `FINANCE_API_TOKEN` — **required**

The bearer token every route except `/healthz` demands. Generate one:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

```bash
FINANCE_API_TOKEN=xK3mP9qR7vN2wL5tY8bF4hJ6sD1gA0zC
```

Send it on every request:

```bash
curl $BASE/expenses -H "Authorization: Bearer $FINANCE_API_TOKEN"
```

**If you leave it blank the API returns HTTP 500 with**
`"FINANCE_API_TOKEN is not set — refusing to serve unauthenticated requests."`
That's deliberate: forgetting to set a token must not silently produce an open server that
exposes your bank data. `/healthz` stays open so a load balancer can still probe it.

Comparison uses `secrets.compare_digest`, so the check is not timing-attackable.

> Anyone holding this token can read every transaction and EMI you've recorded. Treat it like a
> password: don't commit `.env` (it's already gitignored), and generate a fresh token rather
> than reusing one from elsewhere.

---

## 2. LLM provider

This is the only group that decides which company sees your financial text. All three variables
feed `app/llm.py`, the single provider-aware module in the codebase.

### `FINANCE_LLM_PROVIDER`
Default: `anthropic`

Which provider adapter to load. Anything LangChain's `init_chat_model` supports: `anthropic`,
`openai`, `google_genai`, `ollama`, `groq`, `mistralai`, `bedrock_converse`, `azure_openai`.

You must install the matching package — only `langchain-anthropic` is installed by default:

| Provider | Package | Key variable |
|---|---|---|
| `anthropic` | `langchain-anthropic` *(installed)* | `ANTHROPIC_API_KEY` |
| `openai` | `langchain-openai` | `OPENAI_API_KEY` |
| `google_genai` | `langchain-google-genai` | `GOOGLE_API_KEY` |
| `ollama` | `langchain-ollama` | none — runs locally |

### `FINANCE_LLM_MODEL`
Default: `claude-opus-5`

The model id, which must belong to the provider above. Examples: `claude-opus-5`,
`claude-sonnet-5`, `gpt-4o-mini`, `gemini-2.0-flash`, `llama3.1`.

### `FINANCE_LLM_TEMPERATURE`
Default: `0.0`

**Leave this at 0.** Every model call here is an extraction or a SQL-writing task where you want
the same input to produce the same output. Raising it makes the model paraphrase amounts and
invent merchant names.

### Provider API keys

Set the one matching your provider. These are read by the adapter library directly, not by
`app/config.py`:

```bash
ANTHROPIC_API_KEY=sk-ant-...       # console.anthropic.com → API Keys
# OPENAI_API_KEY=sk-...            # platform.openai.com → API Keys
# GOOGLE_API_KEY=...               # aistudio.google.com → Get API key
```

### Switching providers

```bash
FINANCE_LLM_PROVIDER=openai
FINANCE_LLM_MODEL=gpt-4o-mini
OPENAI_API_KEY=sk-...
```

```bash
.venv/bin/pip install langchain-openai
```

No code changes. Restart the server.

### Running fully offline

If you'd rather no financial text leave your machine at all:

```bash
FINANCE_LLM_PROVIDER=ollama
FINANCE_LLM_MODEL=llama3.1
```

```bash
.venv/bin/pip install langchain-ollama && ollama pull llama3.1
```

Honest tradeoff: a small local model is noticeably weaker at PDF table extraction and at writing
correct SQL joins. The SMS regex tier and all EMI reminders are unaffected — they never call a
model. Expect to check `queries_run` in chat responses more often.

---

## 3. Storage

### `FINANCE_DB_URL`
Default: `sqlite:///./data/finance.db`

Any SQLAlchemy URL. SQLite is the right default here — single user, single file, trivially
backed up by copying `data/finance.db`.

```bash
# Postgres, if you ever outgrow SQLite
FINANCE_DB_URL=postgresql+psycopg://user:pass@localhost:5432/finance
```

⚠️ **The chat feature is SQLite-only right now.** Its read-only safety layer opens the database
with SQLite's `file:...?mode=ro` URI flag. Point this at Postgres and `/chat` returns an error
telling you to add a read-only role; every other route works fine. See
[README.md § Chat safety](README.md#chat-safety).

### `FINANCE_UPLOAD_DIR`
Default: `./data/uploads`

Where uploaded PDFs are kept after import, so a bad extraction can be traced back and re-run.
Created automatically at startup. Files are stored under generated UUID names; the original
filename lives in the `documents` table.

This directory accumulates your bank statements. Include it in backups, or delete old files once
you trust the imported data.

---

## 4. Push notifications (FCM)

### `FIREBASE_CREDENTIALS_FILE`
Default: unset → **console fallback**

Path to a Firebase service-account JSON. Leave it blank and reminders log to the console instead
of pushing. The entire reminder pipeline — scheduling, deduplication, `notification_log` rows —
works identically, so you can build and test everything before the Android app exists.

A blank value is correctly treated as unset (not as the path `.`).

**Getting the file:**

1. [Firebase console](https://console.firebase.google.com/) → your project (create one if needed)
2. ⚙️ **Project settings** → **Service accounts** tab
3. **Generate new private key** → confirm → a `.json` downloads
4. Move it into the project and point the variable at it:

```bash
mv ~/Downloads/finance-app-firebase-adminsdk-*.json data/firebase-service-account.json
```

```bash
FIREBASE_CREDENTIALS_FILE=./data/firebase-service-account.json
```

> This file is a **credential granting full admin access to your Firebase project** — it is not
> the same as the `google-services.json` that ships inside an Android app. Never commit it or
> bundle it into the app. `data/` is gitignored.

Your Android app then registers its token:

```bash
curl -X POST $BASE/devices -H "Authorization: Bearer $FINANCE_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"fcm_token":"<token from FirebaseMessaging.getInstance().getToken()>","label":"pixel"}'
```

If the credentials file is missing or malformed, startup does **not** crash — it logs a warning
and falls back to console notifications. Check the log line at boot to confirm which mode you're
in:

```
WARNING app.services.notify: No Firebase credentials at None — using console notifications
```

---

## 5. EMI reminders

### `FINANCE_REMINDER_DAYS`
Default: `5,1,0`

Comma-separated days *before* the due date to send a reminder. `0` means on the due date itself.
Whitespace is tolerated, duplicates are collapsed, and the list is sorted automatically:

| Value | Reminders sent |
|---|---|
| `5,1,0` | 5 days before, 1 day before, on the day |
| `0` | on the due date only |
| `10, 3 ,1` | 10, 3, and 1 day before |
| `3,3,1` | 3 and 1 day before — the duplicate collapses |
| *(empty)* | **no reminders at all** |

Each installment/offset pair fires at most once — recorded in `installments.notified_offsets` —
so restarting the server or running a manual sweep never double-alerts you.

### `FINANCE_REMINDER_HOUR` / `FINANCE_REMINDER_MINUTE`
Defaults: `9` / `0`

Local time of the daily sweep, 24-hour clock, interpreted in `FINANCE_TIMEZONE`. `9`/`0` = 09:00.

### `FINANCE_TIMEZONE`
Default: `Asia/Kolkata`

An IANA timezone name — it must be a real zone from the tz database, not a city you'd expect.
`Asia/Bangalore` raises `ZoneInfoNotFoundError` at startup; use `Asia/Kolkata`. Common valid
values: `Asia/Kolkata`, `America/New_York`, `Europe/London`, `Asia/Dubai`, `UTC`.

```bash
python3 -c "import zoneinfo; print('Asia/Kolkata' in zoneinfo.available_timezones())"
```

This controls both the sweep time and the "today" the chat agent reasons about, so a wrong zone
shifts "last month" by a day at month boundaries.

### Testing reminders without waiting

```bash
curl -X POST $BASE/emis/run-reminders -H "Authorization: Bearer $FINANCE_API_TOKEN"
# {"sent": 3}
```

Run it twice — the second call returns `{"sent": 0}`, confirming deduplication works.

---

## 6. Display

### `FINANCE_CURRENCY`
Default: `INR`

Cosmetic only — used in summary responses and in the chat agent's prompt. It does **not** convert
anything. Amounts are stored exactly as parsed from your statements and SMS, and each expense
carries its own `currency` column.

---

## Verifying your configuration

```bash
.venv/bin/python -c "
from app.config import get_settings
s = get_settings()
print('provider :', s.finance_llm_provider, '/', s.finance_llm_model)
print('database :', s.finance_db_url)
print('timezone :', s.finance_timezone)
print('reminders:', s.reminder_offsets, f'at {s.finance_reminder_hour:02d}:{s.finance_reminder_minute:02d}')
print('fcm file :', s.firebase_credentials_file or 'unset (console fallback)')
print('token set:', bool(s.finance_api_token))
"
```

Then start the server and confirm the boot log:

```bash
.venv/bin/uvicorn app.main:app --reload
```

```
INFO app.services.scheduler: EMI reminder sweep scheduled daily at 09:00 Asia/Kolkata (offsets: [5, 1, 0])
```

Smoke-test the whole stack — this path needs no PDF and no LLM call:

```bash
BASE=http://127.0.0.1:8000
TOKEN=$FINANCE_API_TOKEN

curl $BASE/healthz
curl -X POST $BASE/sms -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"body":"Rs.499.00 debited from A/c XX1234 on 21-08-26 to SWIGGY UPI Ref 123456789012"}'
```

Expect `{"recorded": true, "parsed_by": "regex", ...}`. If you get `"parsed_by": "llm"` your
provider credentials are working too.

---

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| 500 `FINANCE_API_TOKEN is not set` | Token blank or `.env` not loaded | Set it; confirm you started uvicorn from the project root |
| 401 on every request | Token mismatch | `Authorization: Bearer <token>` — the word `Bearer` is required |
| `ZoneInfoNotFoundError` at startup | Invalid `FINANCE_TIMEZONE` | Use an IANA name (`Asia/Kolkata`, not `Asia/Bangalore`) |
| Reminders log instead of pushing | No Firebase credentials | Expected fallback — set `FIREBASE_CREDENTIALS_FILE` |
| `{"sent": 0}` from run-reminders | Already notified, or nothing due | Check `installments.notified_offsets` and due dates |
| `/chat` errors, other routes fine | Non-SQLite `FINANCE_DB_URL` | Chat's read-only layer is SQLite-only today |
| `ValueError: Unable to infer model provider` | Adapter package not installed | `pip install langchain-<provider>` |
| PDF import returns 0 rows with an OCR note | Scanned/image PDF | No text layer to extract — needs OCR, not yet built |
| SMS returns `recorded: false` unexpectedly | Matched a non-transaction pattern | See `_NOT_TRANSACTION` in `app/parsers/sms.py` |

---

## Reference: every variable

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `FINANCE_API_TOKEN` | **yes** | — | Bearer token for all routes but `/healthz` |
| `ANTHROPIC_API_KEY` *(or peer)* | **yes** | — | Credential for the selected provider |
| `FINANCE_LLM_PROVIDER` | no | `anthropic` | Which adapter to load |
| `FINANCE_LLM_MODEL` | no | `claude-opus-5` | Model id |
| `FINANCE_LLM_TEMPERATURE` | no | `0.0` | Sampling — keep at 0 |
| `FINANCE_DB_URL` | no | `sqlite:///./data/finance.db` | Database location |
| `FINANCE_UPLOAD_DIR` | no | `./data/uploads` | Where uploaded PDFs are kept |
| `FIREBASE_CREDENTIALS_FILE` | no | unset | FCM service account; blank = console fallback |
| `FINANCE_REMINDER_DAYS` | no | `5,1,0` | Days before due date to alert |
| `FINANCE_REMINDER_HOUR` | no | `9` | Sweep hour, 24h |
| `FINANCE_REMINDER_MINUTE` | no | `0` | Sweep minute |
| `FINANCE_TIMEZONE` | no | `Asia/Kolkata` | IANA zone for scheduling and "today" |
| `FINANCE_CURRENCY` | no | `INR` | Display label only |
