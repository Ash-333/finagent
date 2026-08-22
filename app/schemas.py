from __future__ import annotations

import datetime as dt
from typing import Literal

from pydantic import BaseModel, Field

# --------------------------------------------------------------------------
# Extraction schemas — these are handed to Claude as the structured-output
# contract, so every field carries a description the model actually reads.
# --------------------------------------------------------------------------


class ExtractedInstallment(BaseModel):
    seq: int | None = Field(None, description="Installment number, 1-based, if the schedule shows one.")
    due_date: dt.date = Field(..., description="Due date of this installment.")
    amount: float = Field(..., description="Total EMI amount due.")
    principal_component: float | None = Field(None, description="Principal portion, if broken out.")
    interest_component: float | None = Field(None, description="Interest portion, if broken out.")
    balance_after: float | None = Field(None, description="Outstanding balance after this payment.")


class ExtractedLoan(BaseModel):
    name: str = Field(..., description="Human label, e.g. 'HDFC Car Loan'. Invent a sensible one if absent.")
    lender: str | None = Field(None, description="Bank or NBFC name.")
    account_last4: str | None = Field(None, description="Last 4 digits of the loan or debit account.")
    principal: float | None = Field(None, description="Sanctioned loan amount.")
    emi_amount: float = Field(..., description="Recurring monthly EMI amount.")
    interest_rate: float | None = Field(None, description="Annual interest rate as a percentage, e.g. 9.5.")
    tenure_months: int | None = Field(None, description="Total number of installments.")
    start_date: dt.date | None = Field(None, description="Date of the first installment.")
    due_day: int | None = Field(None, description="Day of month the EMI is debited, 1-31.")
    currency: str = Field("INR", description="ISO currency code.")
    installments: list[ExtractedInstallment] = Field(
        default_factory=list,
        description="Every row of the amortisation schedule you can see. Empty if the document has no schedule table.",
    )


class LoanDocument(BaseModel):
    loans: list[ExtractedLoan] = Field(..., description="Every distinct loan described in the document.")


class ExtractedExpense(BaseModel):
    occurred_on: dt.date = Field(..., description="Transaction date.")
    amount: float = Field(..., description="Absolute amount, always positive. Use `direction` for the sign.")
    direction: Literal["debit", "credit"] = Field(
        ..., description="'debit' if money left the account, 'credit' if it came in."
    )
    merchant: str | None = Field(None, description="Cleaned merchant name, e.g. 'Swiggy' not 'SWIGGY*ORDER 8821'.")
    category: str = Field(
        "uncategorized",
        description=(
            "One of: food, groceries, transport, fuel, shopping, utilities, rent, health, "
            "entertainment, education, travel, investment, transfer, emi, salary, fees, cash, uncategorized."
        ),
    )
    description: str | None = Field(None, description="Original narration text, trimmed.")
    account_last4: str | None = Field(None, description="Last 4 digits of the account or card used.")
    payment_method: str | None = Field(None, description="upi, card, netbanking, ach, atm, cheque, or wallet.")
    reference: str | None = Field(None, description="UPI ref / transaction id, if present.")
    currency: str = Field("INR", description="ISO currency code.")


class ExpenseDocument(BaseModel):
    expenses: list[ExtractedExpense] = Field(..., description="Every transaction row in the statement.")


class SmsParseResult(BaseModel):
    is_transaction: bool = Field(
        ..., description="False for OTPs, promos, balance-only alerts, and anything that is not a money movement."
    )
    reason: str | None = Field(None, description="If not a transaction, one short phrase saying why.")
    expense: ExtractedExpense | None = Field(None, description="The parsed transaction, when is_transaction is true.")


# --------------------------------------------------------------------------
# API request/response schemas
# --------------------------------------------------------------------------


class SmsIn(BaseModel):
    body: str = Field(..., description="Raw SMS text.")
    sender: str | None = Field(None, description="Sender id, e.g. 'AD-HDFCBK'.")
    received_at: dt.datetime | None = None


class DeviceIn(BaseModel):
    fcm_token: str
    platform: str = "android"
    label: str | None = None


class ChatIn(BaseModel):
    message: str
    history: list[dict] = Field(default_factory=list)


class ChatOut(BaseModel):
    reply: str
    queries_run: list[str] = Field(default_factory=list)


class ExpenseOut(BaseModel):
    id: int
    occurred_on: dt.date
    amount: float
    currency: str
    direction: str
    merchant: str | None
    category: str
    description: str | None
    account_last4: str | None
    payment_method: str | None
    source: str

    model_config = {"from_attributes": True}


class ImportResult(BaseModel):
    document_id: int
    kind: str
    imported: int
    skipped_duplicates: int
    detail: str
