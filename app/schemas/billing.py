"""Pydantic schemas for billing module."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from enum import Enum

from pydantic import BaseModel, ConfigDict, Field


# --- Enums ---

class FeeFrequency(str, Enum):
    WEEKLY = "WEEKLY"
    MONTHLY = "MONTHLY"
    TERMLY = "TERMLY"
    ANNUALLY = "ANNUALLY"
    ONCE_OFF = "ONCE_OFF"


class FeeAppliesTo(str, Enum):
    """Scope of a fee item.

    DAY_SCHOLARS / BOARDERS added 2026-10-12 — target a fee item at
    students by their effective residence. Boarding levy, meal plan,
    laundry → BOARDERS; transport fee → DAY_SCHOLARS.
    """

    ALL = "ALL"
    GRADE = "GRADE"
    CLASS = "CLASS"
    DAY_SCHOLARS = "DAY_SCHOLARS"
    BOARDERS = "BOARDERS"


class InvoiceStatus(str, Enum):
    DRAFT = "DRAFT"
    SENT = "SENT"
    PARTIALLY_PAID = "PARTIALLY_PAID"
    PAID = "PAID"
    OVERDUE = "OVERDUE"
    CANCELLED = "CANCELLED"


class PaymentMethod(str, Enum):
    CASH = "CASH"
    BANK_TRANSFER = "BANK_TRANSFER"
    EFT = "EFT"
    CARD = "CARD"
    CHEQUE = "CHEQUE"
    OTHER = "OTHER"


# --- Fee Items ---

class FeeItemCreate(BaseModel):
    name: str = Field(..., max_length=255)
    description: str | None = None
    amount: Decimal = Field(..., ge=0)
    frequency: FeeFrequency = FeeFrequency.MONTHLY
    applies_to: FeeAppliesTo = FeeAppliesTo.ALL
    class_id: uuid.UUID | None = None
    is_active: bool = True
    display_order: int = 0
    applies_to_term: int | None = Field(None, ge=1, le=4)
    category_id: uuid.UUID | None = None
    grade_level_id: uuid.UUID | None = None
    effective_from: date | None = None
    effective_to: date | None = None
    is_optional: bool | None = None
    overrides_fee_item_id: uuid.UUID | None = None
    income_account_id: uuid.UUID | None = None

    model_config = ConfigDict(str_strip_whitespace=True)


class FeeItemUpdate(BaseModel):
    name: str | None = Field(None, max_length=255)
    description: str | None = None
    amount: Decimal | None = Field(None, ge=0)
    frequency: FeeFrequency | None = None
    applies_to: FeeAppliesTo | None = None
    class_id: uuid.UUID | None = None
    is_active: bool | None = None
    display_order: int | None = None
    applies_to_term: int | None = Field(None, ge=1, le=4)
    category_id: uuid.UUID | None = None
    grade_level_id: uuid.UUID | None = None
    effective_from: date | None = None
    effective_to: date | None = None
    is_optional: bool | None = None
    overrides_fee_item_id: uuid.UUID | None = None
    income_account_id: uuid.UUID | None = None

    model_config = ConfigDict(str_strip_whitespace=True)


class FeeItemResponse(BaseModel):
    id: uuid.UUID
    tenant_id: uuid.UUID
    name: str
    description: str | None
    amount: Decimal
    frequency: str
    applies_to: str
    class_id: uuid.UUID | None
    class_name: str | None = None
    is_active: bool
    display_order: int
    applies_to_term: int | None = None
    category_id: uuid.UUID | None = None
    category_name: str | None = None
    grade_level_id: uuid.UUID | None = None
    effective_from: date | None = None
    effective_to: date | None = None
    is_optional: bool = False
    overrides_fee_item_id: uuid.UUID | None = None
    income_account_id: uuid.UUID | None = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


# --- Invoice Items ---

class InvoiceItemCreate(BaseModel):
    fee_item_id: uuid.UUID | None = None
    description: str = Field(..., max_length=500)
    quantity: int = Field(1, ge=1)
    unit_amount: Decimal = Field(..., ge=0)


class InvoiceItemResponse(BaseModel):
    id: uuid.UUID
    invoice_id: uuid.UUID
    fee_item_id: uuid.UUID | None
    description: str
    quantity: int
    unit_amount: Decimal
    total_amount: Decimal
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


# --- Invoices ---

class InvoiceCreate(BaseModel):
    student_id: uuid.UUID
    billing_period_start: date | None = None
    billing_period_end: date | None = None
    due_date: date
    notes: str | None = None
    items: list[InvoiceItemCreate] = []

    model_config = ConfigDict(str_strip_whitespace=True)


class InvoiceUpdate(BaseModel):
    billing_period_start: date | None = None
    billing_period_end: date | None = None
    due_date: date | None = None
    notes: str | None = None

    model_config = ConfigDict(str_strip_whitespace=True)


class InvoiceResponse(BaseModel):
    id: uuid.UUID
    tenant_id: uuid.UUID
    student_id: uuid.UUID
    student_name: str | None = None
    class_name: str | None = None
    invoice_number: str
    billing_period_start: date | None
    billing_period_end: date | None
    due_date: date
    subtotal: Decimal
    total_amount: Decimal
    amount_paid: Decimal
    amount_credited: Decimal = Decimal("0.00")
    balance: Decimal
    status: str
    notes: str | None
    created_by: uuid.UUID
    created_by_name: str | None = None
    sent_at: datetime | None
    created_at: datetime
    updated_at: datetime
    items: list[InvoiceItemResponse] = []
    payments: list["PaymentResponse"] = []

    model_config = ConfigDict(from_attributes=True)


class GenerateInvoicesRequest(BaseModel):
    class_id: uuid.UUID
    student_ids: list[uuid.UUID]
    fee_item_ids: list[uuid.UUID]
    billing_period_start: date | None = None
    billing_period_end: date | None = None
    due_date: date
    # False = create drafts to check before sending (no parent messages).
    send: bool = True

    model_config = ConfigDict(str_strip_whitespace=True)


class GenerateInvoicesResponse(BaseModel):
    invoices_created: int
    invoice_ids: list[uuid.UUID]
    already_billed: int = 0


# --- Payments ---

class PaymentCreate(BaseModel):
    """A payment against an invoice, or (``invoice_id`` empty, learner in
    ``student_id``) a payment not matched to an invoice yet, such as a
    bank deposit with an unclear reference. Whatever isn't owed on the
    invoice(s) becomes the learner's account credit."""

    invoice_id: uuid.UUID | None = None
    student_id: uuid.UUID | None = None
    amount: Decimal = Field(..., gt=0, max_digits=12, decimal_places=2)
    payment_method: PaymentMethod = PaymentMethod.CASH
    reference_number: str | None = Field(None, max_length=100)
    payment_date: date
    notes: str | None = None
    # Client-generated UUID; resubmitting the same key returns the original
    # payment instead of recording a second one.
    idempotency_key: uuid.UUID | None = None

    model_config = ConfigDict(str_strip_whitespace=True)


class PaymentAllocationResponse(BaseModel):
    """Part of a payment matched to one invoice."""

    id: uuid.UUID
    payment_id: uuid.UUID
    invoice_id: uuid.UUID
    invoice_number: str | None = None
    amount: Decimal
    source: str
    created_at: datetime


class PaymentResponse(BaseModel):
    id: uuid.UUID
    tenant_id: uuid.UUID
    invoice_id: uuid.UUID | None      # the first invoice it paid (None: not matched yet)
    student_id: uuid.UUID
    student_name: str | None = None
    invoice_number: str | None = None
    amount: Decimal
    payment_method: str
    reference_number: str | None
    payment_date: date
    notes: str | None
    recorded_by: uuid.UUID
    recorded_by_name: str | None = None
    reversed_at: datetime | None = None
    reversal_reason: str | None = None
    # Filled where the caller loaded them: what was matched to invoices and
    # what is left as account credit.
    allocations: list[PaymentAllocationResponse] = []
    unmatched_amount: Decimal | None = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class PaymentReverse(BaseModel):
    reason: str = Field(..., min_length=3, max_length=500)

    model_config = ConfigDict(str_strip_whitespace=True)


class CreditMatch(BaseModel):
    """Match account credit to an invoice: everything still owed on it
    (no ``amount``) or part; optionally from one payment."""

    invoice_id: uuid.UUID
    amount: Decimal | None = Field(None, gt=0, max_digits=12, decimal_places=2)
    payment_id: uuid.UUID | None = None


class AllocationPolicyIn(BaseModel):
    allocation_policy: str = Field(..., pattern="^(oldest_first|manual)$")


class AllocationPolicyResponse(BaseModel):
    allocation_policy: str


class UnmatchedPaymentResponse(BaseModel):
    payment: PaymentResponse
    student_id: uuid.UUID
    student_name: str
    unmatched_amount: Decimal


class AccountCreditResponse(BaseModel):
    student_id: uuid.UUID
    account_credit: Decimal
    unmatched_payments: list[UnmatchedPaymentResponse] = []


class CreditNoteCreate(BaseModel):
    amount: Decimal = Field(..., gt=0, max_digits=12, decimal_places=2)
    reason: str = Field(..., min_length=3, max_length=500)
    issued_on: date | None = None

    model_config = ConfigDict(str_strip_whitespace=True)


class CreditNoteResponse(BaseModel):
    id: uuid.UUID
    credit_note_number: str
    invoice_id: uuid.UUID
    invoice_number: str | None = None
    student_id: uuid.UUID
    amount: Decimal
    reason: str
    issued_on: date
    issued_by: uuid.UUID
    moved_to_credit: Decimal = Decimal("0.00")
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class RefundCreate(BaseModel):
    amount: Decimal = Field(..., gt=0, max_digits=12, decimal_places=2)
    reason: str = Field(..., min_length=3, max_length=500)
    refund_date: date
    payment_method: PaymentMethod = PaymentMethod.EFT
    reference_number: str | None = Field(None, max_length=100)
    idempotency_key: uuid.UUID | None = None

    model_config = ConfigDict(str_strip_whitespace=True)


class RefundResponse(BaseModel):
    id: uuid.UUID
    student_id: uuid.UUID
    amount: Decimal
    payment_method: str
    reference_number: str | None
    refund_date: date
    reason: str
    refunded_by: uuid.UUID
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


# --- Statement ---

class StatementEntry(BaseModel):
    date: date
    # INVOICE / PAYMENT / CREDIT_NOTE / REVERSAL / REFUND
    type: str
    description: str
    reference: str  # invoice_number, payment reference or credit note number
    debit: Decimal = Decimal("0.00")
    credit: Decimal = Decimal("0.00")
    running_balance: Decimal = Decimal("0.00")
    entity_id: uuid.UUID


class StudentStatement(BaseModel):
    student_id: uuid.UUID
    student_name: str
    entries: list[StatementEntry]
    total_invoiced: Decimal
    # Payments less reversals and refunds: what the school kept.
    total_paid: Decimal
    total_credited: Decimal = Decimal("0.00")   # credit notes
    balance: Decimal


# --- Summary ---

class BillingSummary(BaseModel):
    total_invoiced: Decimal
    total_collected: Decimal
    total_outstanding: Decimal
    total_overdue: Decimal
    invoice_count: int
    overdue_count: int
    payment_count: int
    # Money received but not matched to an invoice (account credit).
    total_unmatched: Decimal = Decimal("0.00")
    total_credited: Decimal = Decimal("0.00")


class ChildBalance(BaseModel):
    student_id: uuid.UUID
    student_name: str
    total_invoiced: Decimal
    total_paid: Decimal
    balance: Decimal
    total_credited: Decimal = Decimal("0.00")
    overdue_count: int
    invoice_count: int = 0      # charges on the ledger (0 and 0: no account activity)
    payment_count: int = 0


class FamilyBalance(BaseModel):
    """A parent's children at one school together (``get_family_balance``)."""

    parent_id: uuid.UUID
    children: list[ChildBalance]
    net_balance: Decimal        # sum of the children's balances (< 0: in credit overall)
    total_to_pay: Decimal       # sum of the balances of children who owe
    total_in_credit: Decimal    # sum of the credits of children in credit (positive)
    owing_children: int
    overdue_count: int
    has_activity: bool


# --- Fee setup: categories, learner arrangements, discounts ---

class FeeCategoryCreate(BaseModel):
    name: str = Field(..., max_length=100)
    description: str | None = Field(None, max_length=2000)
    income_account_id: uuid.UUID | None = None
    display_order: int | None = 0
    is_active: bool | None = True

    model_config = ConfigDict(str_strip_whitespace=True)


class FeeCategoryUpdate(BaseModel):
    name: str | None = Field(None, max_length=100)
    description: str | None = Field(None, max_length=2000)
    income_account_id: uuid.UUID | None = None
    display_order: int | None = None
    is_active: bool | None = None

    model_config = ConfigDict(str_strip_whitespace=True)


class FeeCategoryResponse(BaseModel):
    id: uuid.UUID
    name: str
    description: str | None = None
    income_account_id: uuid.UUID | None = None
    display_order: int = 0
    is_active: bool = True

    model_config = ConfigDict(from_attributes=True)


class FeeArrangementKind(str, Enum):
    OVERRIDE = "OVERRIDE"
    EXEMPT = "EXEMPT"
    OPT_IN = "OPT_IN"


class FeeArrangementSet(BaseModel):
    fee_item_id: uuid.UUID
    kind: FeeArrangementKind
    amount: Decimal | None = Field(None, ge=0)
    effective_from: date | None = None
    effective_to: date | None = None
    reason: str | None = Field(None, max_length=1000)


class FeeArrangementResponse(BaseModel):
    id: uuid.UUID
    student_id: uuid.UUID
    fee_item_id: uuid.UUID
    kind: str
    amount: Decimal | None = None
    effective_from: date | None = None
    effective_to: date | None = None
    reason: str | None = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AdjustmentKindIn(str, Enum):
    SIBLING = "SIBLING"
    STAFF = "STAFF"
    BURSARY = "BURSARY"
    SCHOLARSHIP = "SCHOLARSHIP"
    EXEMPTION = "EXEMPTION"
    EARLY_PAYMENT = "EARLY_PAYMENT"
    OTHER = "OTHER"


class AdjustmentMethodIn(str, Enum):
    PERCENT = "PERCENT"
    FIXED = "FIXED"


class AdjustmentScopeIn(str, Enum):
    ALL = "ALL"
    GRADE = "GRADE"
    CLASS = "CLASS"
    STUDENT = "STUDENT"


class FeeAdjustmentCreate(BaseModel):
    name: str = Field(..., max_length=255)
    kind: AdjustmentKindIn
    method: AdjustmentMethodIn
    value: Decimal = Field(..., gt=0)
    scope: AdjustmentScopeIn = AdjustmentScopeIn.ALL
    grade_level_id: uuid.UUID | None = None
    class_id: uuid.UUID | None = None
    student_id: uuid.UUID | None = None
    fee_item_id: uuid.UUID | None = None
    category_id: uuid.UUID | None = None
    sibling_position: int | None = Field(None, ge=2, le=10)
    effective_from: date | None = None
    effective_to: date | None = None
    is_active: bool = True
    notes: str | None = Field(None, max_length=2000)

    model_config = ConfigDict(str_strip_whitespace=True)


class FeeAdjustmentUpdate(BaseModel):
    name: str | None = Field(None, max_length=255)
    kind: AdjustmentKindIn | None = None
    method: AdjustmentMethodIn | None = None
    value: Decimal | None = Field(None, gt=0)
    scope: AdjustmentScopeIn | None = None
    grade_level_id: uuid.UUID | None = None
    class_id: uuid.UUID | None = None
    student_id: uuid.UUID | None = None
    fee_item_id: uuid.UUID | None = None
    category_id: uuid.UUID | None = None
    sibling_position: int | None = Field(None, ge=2, le=10)
    effective_from: date | None = None
    effective_to: date | None = None
    is_active: bool | None = None
    notes: str | None = Field(None, max_length=2000)

    model_config = ConfigDict(str_strip_whitespace=True)


class FeeAdjustmentResponse(BaseModel):
    id: uuid.UUID
    name: str
    kind: str
    method: str
    value: Decimal
    scope: str
    grade_level_id: uuid.UUID | None = None
    class_id: uuid.UUID | None = None
    student_id: uuid.UUID | None = None
    fee_item_id: uuid.UUID | None = None
    category_id: uuid.UUID | None = None
    sibling_position: int | None = None
    effective_from: date | None = None
    effective_to: date | None = None
    is_active: bool
    notes: str | None = None
    summary: str | None = None

    model_config = ConfigDict(from_attributes=True)
