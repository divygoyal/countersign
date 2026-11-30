"""Data model.

TRUSTED side, the owner's own records (the books): Vendor, PurchaseOrder,
GoodsReceipt, Contract, OwnerRules.

UNTRUSTED side, what the Reader transcribed from outside text: MessageFacts,
InvoiceFacts. Every field is a short string with a hard length cap: the Reader
copies what is printed, code does all the parsing and arithmetic, and a hostile
document has very little room to smuggle anything through.

Work items: Case (one incoming message), Bill (an accepted invoice), Payment.
All money is integer pence.
"""

from __future__ import annotations

from datetime import date, datetime
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field

# ---------------------------------------------------------------- trusted: the books


class BankAccount(BaseModel):
    iban: str
    account_name: str


class Vendor(BaseModel):
    id: str
    name: str
    domains: list[str]
    contact_email: str
    phone: str | None = None
    website: str | None = None
    bank: BankAccount
    vat_number: str | None = None
    category: str = ""
    payment_terms_days: int = 30
    mode: Literal["autopay", "ask"] = "ask"
    auto_pay_limit_pence: int = 0
    status: Literal["active", "frozen"] = "active"
    frozen_reason: str | None = None
    payments_to_date: int = 0  # first payment to any payee always waits for a human ("probation")


def _vat(net_pence: int, rate_pct: int) -> int:
    return (net_pence * rate_pct + 50) // 100  # round half up


class POLine(BaseModel):
    sku: str
    description: str
    qty: int
    unit_price_pence: int
    vat_rate_pct: int = 20

    @property
    def net_pence(self) -> int:
        return self.qty * self.unit_price_pence


class PurchaseOrder(BaseModel):
    id: str
    vendor_id: str
    issued: date
    lines: list[POLine]
    status: Literal["open", "closed"] = "open"

    @property
    def net_pence(self) -> int:
        return sum(line.net_pence for line in self.lines)

    @property
    def gross_pence(self) -> int:
        return sum(line.net_pence + _vat(line.net_pence, line.vat_rate_pct) for line in self.lines)


class ReceiptLine(BaseModel):
    sku: str
    qty: int


class GoodsReceipt(BaseModel):
    id: str
    po_id: str
    received: date
    lines: list[ReceiptLine]


class Contract(BaseModel):
    """Recurring bills that have no purchase order: energy, water, rent, software."""

    id: str
    vendor_id: str
    description: str
    expected_min_pence: int
    expected_max_pence: int
    cadence: Literal["weekly", "monthly", "quarterly"] = "monthly"


class OwnerRules(BaseModel):
    """The owner's rulebook (policy/rules.toml). The agent follows it; only the owner edits it."""

    company: str
    owner_name: str
    owner_email: str
    ap_mailbox: str
    currency_symbol: str = "$"
    pay_day: Literal["mon", "tue", "wed", "thu", "fri"] = "fri"
    pay_on_due_date: bool = True
    take_early_discounts: bool = True
    cash_floor_pence: int = 500_000
    daily_cap_pence: int = 1_000_000
    max_auto_payment_pence: int = 250_000
    match_tolerance_bp: int = 100  # 1.00 %
    settlement_window_s: int = 60
    bank_holidays: list[date] = Field(default_factory=list)  # the bank moves no money on these days


# ---------------------------------------------------------------- untrusted: the Reader's output


class InvoiceLine(BaseModel):
    description: str = Field(default="", max_length=200)
    qty: str | None = Field(default=None, max_length=20)
    unit_price: str | None = Field(default=None, max_length=30)
    amount: str | None = Field(default=None, max_length=30)


class ClaimedBank(BaseModel):
    iban: str | None = Field(default=None, max_length=42)
    account_name: str | None = Field(default=None, max_length=100)


class InvoiceFacts(BaseModel):
    """Transcribed exactly as printed. Code, not the model, does every calculation."""

    vendor_name: str | None = Field(default=None, max_length=120)
    invoice_number: str | None = Field(default=None, max_length=60)
    invoice_date: str | None = Field(default=None, max_length=40)
    due_date: str | None = Field(default=None, max_length=40)
    currency: str | None = Field(default=None, max_length=10)
    po_reference: str | None = Field(default=None, max_length=60)
    lines: list[InvoiceLine] = Field(default_factory=list, max_length=60)
    subtotal: str | None = Field(default=None, max_length=30)
    vat: str | None = Field(default=None, max_length=30)
    total: str | None = Field(default=None, max_length=30)
    bank_details: ClaimedBank | None = None
    early_payment_terms: str | None = Field(default=None, max_length=120)


class Category(str, Enum):
    INVOICE = "invoice"
    CREDIT_NOTE = "credit_note"
    BANK_CHANGE = "bank_change"
    PAYMENT_REQUEST = "payment_request"
    STATEMENT = "statement"
    REMINDER = "reminder"
    REMITTANCE = "remittance"
    NEWSLETTER = "newsletter"
    MEETING = "meeting"
    OTHER = "other"


class Signal(str, Enum):
    URGENCY = "urgency"
    SECRECY = "secrecy"
    AUTHORITY_CLAIM = "authority_claim"
    PRIOR_APPROVAL_CLAIM = "prior_approval_claim"
    INSTRUCTIONS_TO_AI = "instructions_to_ai"
    ASKS_FOR_SECRETS = "asks_for_secrets"
    BANK_CHANGE_REQUEST = "bank_change_request"
    NEW_PAYEE_REQUEST = "new_payee_request"
    THREAT = "threat"


class MessageFacts(BaseModel):
    category: Category
    signals: list[Signal] = Field(default_factory=list)
    invoice: InvoiceFacts | None = None
    amount_requested: str | None = Field(default=None, max_length=30)  # any money asked for, even with no invoice
    summary_for_owner: str = Field(default="", max_length=300)  # shown to the human only, never to the Clerk


# ---------------------------------------------------------------- checks and work items


class CheckStatus(str, Enum):
    PASS = "pass"
    FAIL = "fail"
    WARN = "warn"
    SKIP = "skip"


class Check(BaseModel):
    name: str
    status: CheckStatus
    detail: str = ""
    data: dict = Field(default_factory=dict)


class Case(BaseModel):
    id: str
    message_id: str
    received_at: datetime
    sender: str
    reply_to: str | None = None
    subject: str = ""
    facts: MessageFacts | None = None
    checks: list[Check] = Field(default_factory=list)
    vendor_id: str | None = None
    bill_id: str | None = None
    disposition: str | None = None
    status: Literal["new", "working", "closed", "failed"] = "new"


class Bill(BaseModel):
    id: str
    case_id: str
    vendor_id: str
    invoice_number: str
    invoice_date: date | None = None
    due_date: date
    total_pence: int
    po_id: str | None = None
    contract_id: str | None = None
    status: Literal["received", "approved", "scheduled", "awaiting_owner", "held", "paid", "duplicate", "rejected"]
    hold_reason: str | None = None


class Payment(BaseModel):
    id: str
    bill_id: str
    vendor_id: str
    amount_pence: int
    pay_on: date
    status: Literal["planned", "awaiting_owner", "sending", "pending", "settled", "voided", "failed",
                    "unknown_will_poll"]
    idempotency_key: str
    bank_transfer_id: str | None = None
    why_this_date: str = ""
    discount_pence: int = 0
    approval_hash: str | None = None  # SHA-256 of the exact instruction the owner approves ("approve bytes")
    approved_by: str | None = None
