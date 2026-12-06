"""Payment arrangements (school-finance phase 6)."""

import uuid
from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, Field


class InstalmentIn(BaseModel):
    due_date: date
    amount: Decimal = Field(..., gt=0, max_digits=12, decimal_places=2)


class PaymentPlanCreate(BaseModel):
    """Either ``instalments`` (dates and amounts typed in), or
    ``start_date`` + ``instalment_count`` (+ ``frequency``) to split the
    total evenly. ``invoice_ids`` picks the invoices it covers (default:
    every invoice still owed); ``amount`` sets a total below what they owe."""

    invoice_ids: list[uuid.UUID] | None = None
    amount: Decimal | None = Field(None, gt=0, max_digits=12, decimal_places=2)
    start_date: date | None = None
    instalment_count: int | None = Field(None, ge=1, le=36)
    frequency: str = Field("MONTHLY", pattern="^(MONTHLY|FORTNIGHTLY|WEEKLY)$")
    instalments: list[InstalmentIn] | None = Field(None, max_length=36)
    notes: str | None = Field(None, max_length=2000)


class PaymentPlanCancel(BaseModel):
    reason: str = Field(..., min_length=3, max_length=500)


class PaymentPlanSettings(BaseModel):
    broken_after_days: int = Field(7, ge=1, le=60,
                                   description="Days an instalment may be overdue before the "
                                               "arrangement counts as broken")


class InstalmentResponse(BaseModel):
    id: uuid.UUID | None = None
    sequence: int
    due_date: date
    amount: Decimal
    paid: Decimal = Decimal("0.00")
    remaining: Decimal
    state: str
    words: str


class CoveredInvoiceResponse(BaseModel):
    invoice_id: uuid.UUID
    invoice_number: str
    status: str
    balance: Decimal
    owed_at_start: Decimal


class PaymentPlanResponse(BaseModel):
    id: uuid.UUID
    student_id: uuid.UUID
    status: str
    status_words: str
    total_amount: Decimal
    paid: Decimal
    remaining: Decimal
    start_date: date
    frequency: str
    notes: str | None = None
    created_at: datetime
    completed_at: datetime | None = None
    broken_at: datetime | None = None
    cancelled_at: datetime | None = None
    cancel_reason: str | None = None
    next_instalment: InstalmentResponse | None = None
    instalments: list[InstalmentResponse]
    invoices: list[CoveredInvoiceResponse] = Field(default_factory=list)


class PaymentPlanPreview(BaseModel):
    total_amount: Decimal
    owed_on_invoices: Decimal
    frequency: str
    invoices: list[CoveredInvoiceResponse]
    instalments: list[InstalmentResponse]
