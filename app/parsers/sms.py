"""Bank SMS → Expense.

Two tiers on purpose. Bank alerts are highly formulaic, so a regex handles the
bulk of them at zero token cost and zero latency; anything the regex cannot
confidently read falls through to the model.
"""
from __future__ import annotations

import datetime as dt
import logging
import re

from dateutil import parser as date_parser

from app.llm import extract
from app.schemas import ExtractedExpense, SmsParseResult

log = logging.getLogger(__name__)

SYSTEM = """You read a single SMS from a bank or card issuer and decide whether it
records a money movement.

Set is_transaction = false for: OTPs and verification codes, marketing and offers,
balance-only alerts ("your available balance is X"), credit-limit notices, EMI
*reminders* (a reminder is not a payment), failed or declined transactions, and
requests to pay that have not been paid yet.

Set is_transaction = true only when money actually moved, then fill `expense`:
- `amount` is positive; use `direction` for the sign.
- 'debit' = money left the account. 'credit' = money arrived.
- Clean the merchant: 'SWIGGY*ORDER 8821' becomes 'Swiggy'.
- Resolve two-digit years to the 2000s. If the SMS has no date, use today's date.
- Put the full original SMS text in `description`.
"""

# --------------------------------------------------------------------------
# Regex fast path
# --------------------------------------------------------------------------

_AMOUNT = re.compile(
    r"(?:rs\.?|inr|₹)\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)", re.IGNORECASE
)
_DEBIT_VERB = re.compile(
    r"\b(debited|spent|withdrawn|paid|purchase(?:d)?|deducted|transferred to)\b", re.IGNORECASE
)
_CREDIT_VERB = re.compile(
    r"\b(credited|received|refund(?:ed)?|deposited)\b", re.IGNORECASE
)
_ACCOUNT = re.compile(
    r"\b(?:a/c|ac|acct|account|card)\s*(?:no\.?|number)?\s*[:\-]?\s*[xX*•]+\s*(\d{3,4})",
    re.IGNORECASE,
)
_DATE = re.compile(
    r"\b(\d{1,2}[-/][A-Za-z]{3}[-/]\d{2,4}|\d{1,2}[-/]\d{1,2}[-/]\d{2,4})\b"
)
_REFERENCE = re.compile(
    r"\b(?:upi\s*ref(?:\s*no)?|ref(?:erence)?\s*(?:no|id)?|txn\s*(?:id|no)|transaction\s*id)"
    r"\s*[:.\-]?\s*([A-Za-z0-9]{4,})",
    re.IGNORECASE,
)
_MERCHANT = re.compile(
    r"\b(?:to|at|towards|in favou?r of|vpa)\s+([A-Za-z0-9&@._\- ]{3,60}?)"
    r"(?=\s+(?:on|ref|upi|txn|avl|available|bal|balance|dated|info|$)|[.,;]|$)",
    re.IGNORECASE,
)

# Anything matching these is never a transaction, regardless of other signals.
_NOT_TRANSACTION = re.compile(
    r"\b(otp|one[- ]time password|do not share|verification code|"
    r"will be debited|will be deducted|due on|reminder|"
    r"declined|failed|unsuccessful|insufficient|"
    r"offer|cashback offer|sale|discount|apply now|pre[- ]approved)\b",
    re.IGNORECASE,
)
_BALANCE_ONLY = re.compile(r"\b(available balance|avl bal|closing balance)\b", re.IGNORECASE)

_PAYMENT_METHOD = [
    (re.compile(r"\bupi\b|\bvpa\b", re.IGNORECASE), "upi"),
    (re.compile(r"\bcard\b|\bpos\b", re.IGNORECASE), "card"),
    (re.compile(r"\bimps\b|\bneft\b|\brtgs\b|net ?banking", re.IGNORECASE), "netbanking"),
    (re.compile(r"\batm\b", re.IGNORECASE), "atm"),
    (re.compile(r"\bach\b|\bmandate\b|\be-?nach\b", re.IGNORECASE), "ach"),
    (re.compile(r"\bcheque\b|\bchq\b", re.IGNORECASE), "cheque"),
]

# Coarse first-pass categorisation. Anything unmatched stays 'uncategorized'
# and can be corrected later without re-parsing the SMS.
_CATEGORY_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    ("food", ("swiggy", "zomato", "dominos", "mcdonald", "starbucks", "restaurant", "cafe", "eatery", "kfc", "pizza")),
    ("groceries", ("bigbasket", "blinkit", "zepto", "dmart", "grofers", "instamart", "supermarket", "kirana")),
    ("transport", ("uber", "ola", "rapido", "metro", "irctc", "redbus", "namma yatri")),
    ("fuel", ("petrol", "diesel", "fuel", "hpcl", "bpcl", "indian oil", "iocl", "shell")),
    ("shopping", ("amazon", "amzn", "flipkart", "myntra", "ajio", "meesho", "nykaa", "tatacliq", "decathlon")),
    ("utilities", ("electricity", "recharge", "airtel", "jio", "vodafone", "vi ", "bescom", "broadband", "gas bill", "water bill")),
    ("rent", ("rent", "nobroker", "housing")),
    ("health", ("pharmacy", "apollo", "medplus", "hospital", "clinic", "diagnostic", "pharmeasy", "1mg")),
    ("entertainment", ("netflix", "spotify", "hotstar", "prime video", "bookmyshow", "pvr", "inox", "youtube premium")),
    ("education", ("udemy", "coursera", "school", "college", "tuition", "byju")),
    ("travel", ("makemytrip", "goibibo", "cleartrip", "airbnb", "oyo", "indigo", "vistara", "air india", "hotel")),
    ("investment", ("zerodha", "groww", "upstox", "mutual fund", "sip", "nps", "ppf", "coin")),
    ("emi", ("emi", "loan", "instal")),
    ("salary", ("salary", "payroll")),
    ("cash", ("atm", "cash withdrawal")),
]


def _guess_category(text: str, merchant: str | None, direction: str) -> str:
    haystack = f"{merchant or ''} {text}".lower()
    for category, keywords in _CATEGORY_KEYWORDS:
        if any(k in haystack for k in keywords):
            # 'salary'/'emi' only make sense in the matching direction.
            if category == "salary" and direction != "credit":
                continue
            return category
    if direction == "credit":
        return "transfer"
    return "uncategorized"


def _guess_payment_method(text: str) -> str | None:
    for pattern, method in _PAYMENT_METHOD:
        if pattern.search(text):
            return method
    return None


def _parse_date(text: str, received_at: dt.datetime | None) -> dt.date:
    match = _DATE.search(text)
    if match:
        try:
            # Indian bank SMS is day-first without exception.
            return date_parser.parse(match.group(1), dayfirst=True).date()
        except (ValueError, OverflowError):
            log.debug("unparseable date in SMS: %r", match.group(1))
    return (received_at or dt.datetime.now()).date()


def parse_with_regex(body: str, received_at: dt.datetime | None = None) -> SmsParseResult | None:
    """Return a result only when confident; None means 'ask the model'."""
    if _NOT_TRANSACTION.search(body):
        return SmsParseResult(
            is_transaction=False, reason="matched a non-transaction pattern (OTP, reminder, promo, or failure)"
        )

    amount_match = _AMOUNT.search(body)
    if not amount_match:
        return None

    is_debit = bool(_DEBIT_VERB.search(body))
    is_credit = bool(_CREDIT_VERB.search(body))
    if is_debit == is_credit:
        # Neither verb, or contradictory ones ("credited" + "spent") — the
        # model is better placed to judge than a regex.
        if not is_debit and _BALANCE_ONLY.search(body):
            return SmsParseResult(is_transaction=False, reason="balance notification only")
        return None

    direction = "debit" if is_debit else "credit"

    try:
        amount = float(amount_match.group(1).replace(",", ""))
    except ValueError:
        return None
    if amount <= 0:
        return None

    merchant_match = _MERCHANT.search(body)
    merchant = merchant_match.group(1).strip(" .,-") if merchant_match else None
    # A bare account-number fragment is not a merchant name.
    if merchant and merchant.lower().startswith(("a/c", "ac ", "account")):
        merchant = None

    account_match = _ACCOUNT.search(body)
    reference_match = _REFERENCE.search(body)

    return SmsParseResult(
        is_transaction=True,
        expense=ExtractedExpense(
            occurred_on=_parse_date(body, received_at),
            amount=amount,
            direction=direction,
            merchant=merchant,
            category=_guess_category(body, merchant, direction),
            description=body.strip(),
            account_last4=account_match.group(1) if account_match else None,
            payment_method=_guess_payment_method(body),
            reference=reference_match.group(1) if reference_match else None,
        ),
    )


def parse_sms(
    body: str,
    *,
    received_at: dt.datetime | None = None,
    force_llm: bool = False,
) -> tuple[SmsParseResult, str]:
    """Parse one SMS. Returns (result, which_tier_handled_it)."""
    if not force_llm:
        fast = parse_with_regex(body, received_at)
        if fast is not None:
            return fast, "regex"

    today = (received_at or dt.datetime.now()).date().isoformat()
    result = extract(
        SmsParseResult,
        SYSTEM,
        f"Today's date is {today}.\n\nSMS:\n{body}",
    )
    return result, "llm"
