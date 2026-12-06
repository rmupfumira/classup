"""Billing models for fee management, invoicing, and payments."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from enum import Enum

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, BaseModel, TenantScopedModel, TimestampMixin


class FeeFrequency(str, Enum):
    """How often a fee is charged."""

    WEEKLY = "WEEKLY"
    MONTHLY = "MONTHLY"
    TERMLY = "TERMLY"
    ANNUALLY = "ANNUALLY"
    ONCE_OFF = "ONCE_OFF"


class FeeAppliesTo(str, Enum):
    """Scope of a fee item.

    DAY_SCHOLARS / BOARDERS added 2026-10-12 for schools that run a
    mix of residences — e.g. a "Boarding levy" charged only to full /
    weekly boarders, or "Transport fee" charged only to day scholars.
    The invoice generator filters students by their effective
    residence (student.residence, falling back to the tenant's
    school_type default).
    """

    ALL = "ALL"
    GRADE = "GRADE"
    CLASS = "CLASS"
    DAY_SCHOLARS = "DAY_SCHOLARS"
    BOARDERS = "BOARDERS"


class InvoiceStatus(str, Enum):
    """Status of an invoice."""

    DRAFT = "DRAFT"
    SENT = "SENT"
    PARTIALLY_PAID = "PARTIALLY_PAID"
    PAID = "PAID"
    OVERDUE = "OVERDUE"
    CANCELLED = "CANCELLED"


class PaymentMethod(str, Enum):
    """Method of payment."""

    CASH = "CASH"
    BANK_TRANSFER = "BANK_TRANSFER"
    EFT = "EFT"
    CARD = "CARD"
    CHEQUE = "CHEQUE"
    OTHER = "OTHER"


class FeeAssignmentKind(str, Enum):
    """What a per-learner fee assignment does (precedence in
    app/services/fee_engine.py)."""

    OVERRIDE = "OVERRIDE"   # charge this learner a different amount
    EXEMPT = "EXEMPT"       # don't charge this learner the fee
    OPT_IN = "OPT_IN"       # learner takes an optional fee (aftercare, transport)


class AdjustmentKind(str, Enum):
    SIBLING = "SIBLING"
    STAFF = "STAFF"
    BURSARY = "BURSARY"
    SCHOLARSHIP = "SCHOLARSHIP"
    EXEMPTION = "EXEMPTION"
    EARLY_PAYMENT = "EARLY_PAYMENT"
    OTHER = "OTHER"


class AdjustmentMethod(str, Enum):
    PERCENT = "PERCENT"
    FIXED = "FIXED"


class AdjustmentScope(str, Enum):
    ALL = "ALL"
    GRADE = "GRADE"
    CLASS = "CLASS"
    STUDENT = "STUDENT"


class InvoiceLineType(str, Enum):
    FEE = "FEE"
    ADJUSTMENT = "ADJUSTMENT"   # discount / bursary line (negative)


class BillingFeeCategory(TenantScopedModel):
    """A school's own grouping of fees (Tuition, Aftercare, Transport...).
    ``income_account_id`` (optional) picks the accounting income category
    that payments for these fees post to."""

    __tablename__ = "billing_fee_categories"
    __table_args__ = (
        Index(
            "uq_billing_fee_categories_name",
            "tenant_id",
            text("lower(name)"),
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    income_account_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("chart_accounts.id", ondelete="SET NULL"),
        nullable=True,
    )
    display_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class BillingFeeItem(TenantScopedModel):
    """A fee item that can be charged to students (e.g. Tuition, Book Fee)."""

    __tablename__ = "billing_fee_items"
    __table_args__ = (
        Index(
            "idx_billing_fee_items_tenant_active",
            "tenant_id",
            postgresql_where=text("deleted_at IS NULL AND is_active = true"),
        ),
    )

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    frequency: Mapped[str] = mapped_column(
        String(20), nullable=False, default=FeeFrequency.MONTHLY.value
    )
    applies_to: Mapped[str] = mapped_column(
        String(20), nullable=False, default=FeeAppliesTo.ALL.value
    )
    class_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("school_classes.id", ondelete="SET NULL"),
        nullable=True,
    )
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    display_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Pin a TERMLY fee to a specific term number (1..4). NULL = applies
    # every term the admin generates invoices for. The invoice generator
    # skips the item when the billing period lands in a different term.
    applies_to_term: Mapped[int | None] = mapped_column(Integer, nullable=True)
    category_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("billing_fee_categories.id", ondelete="SET NULL"),
        nullable=True,
    )
    # applies_to = GRADE: every class in this grade.
    grade_level_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("grade_levels.id", ondelete="SET NULL"),
        nullable=True,
    )
    # A fee change takes effect from a date: the old fee row gets an
    # effective_to, the new one an effective_from. NULL = open-ended.
    effective_from: Mapped[date | None] = mapped_column(Date, nullable=True)
    effective_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    # Optional fees (aftercare, transport) are only charged to learners
    # with an OPT_IN assignment.
    is_optional: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false"),
    )
    # A grade / class / residence version of a wider fee: learners it
    # matches pay this instead of the fee it overrides (never both).
    overrides_fee_item_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("billing_fee_items.id", ondelete="SET NULL"),
        nullable=True,
    )
    # The accounting income category payments for this fee post to.
    # NULL = the fee category's account, else 4000 Tuition Fees (phase 5).
    income_account_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("chart_accounts.id", ondelete="SET NULL"),
        nullable=True,
    )

    # Relationships
    school_class = relationship("SchoolClass", lazy="selectin")
    category = relationship("BillingFeeCategory", lazy="selectin")


class BillingInvoice(TenantScopedModel):
    """An invoice issued to a student's parents."""

    __tablename__ = "billing_invoices"
    __table_args__ = (
        Index(
            "idx_billing_invoices_tenant_status",
            "tenant_id",
            "status",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index(
            "idx_billing_invoices_student",
            "tenant_id",
            "student_id",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index(
            "idx_billing_invoices_number",
            "tenant_id",
            "invoice_number",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        # Newest-first invoice list (migration 20261205_000201).
        Index(
            "ix_billing_invoices_tenant_created",
            "tenant_id",
            text("created_at DESC"),
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    student_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("students.id", ondelete="NO ACTION"),  # F-20: never cascade
        nullable=False,
    )
    invoice_number: Mapped[str] = mapped_column(String(30), nullable=False)
    billing_period_start: Mapped[date | None] = mapped_column(Date, nullable=True)
    billing_period_end: Mapped[date | None] = mapped_column(Date, nullable=True)
    due_date: Mapped[date] = mapped_column(Date, nullable=False)
    subtotal: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, default=Decimal("0.00")
    )
    total_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, default=Decimal("0.00")
    )
    amount_paid: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, default=Decimal("0.00")
    )
    # Sum of the live credit notes on this invoice (phase 5):
    # balance = total_amount - amount_credited - amount_paid.
    amount_credited: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, default=Decimal("0.00"),
        server_default=text("0"),
    )
    balance: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, default=Decimal("0.00")
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=InvoiceStatus.DRAFT.value
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="NO ACTION"),  # F-20: keep financial rows
        nullable=False,
    )
    sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_reminder_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Relationships
    student = relationship("Student", lazy="selectin")
    created_by_user = relationship("User", lazy="selectin")
    items = relationship(
        "BillingInvoiceItem",
        back_populates="invoice",
        lazy="selectin",
        cascade="all, delete-orphan",
    )
    payments = relationship(
        "BillingPayment",
        back_populates="invoice",
        lazy="selectin",
        # F-20: payments never go with an invoice (the ORM must not delete
        # them either; the FK refuses a hard invoice delete).
        cascade="save-update, merge",
        passive_deletes="all",
    )


class BillingFeeAssignment(TenantScopedModel):
    """One learner's arrangement for one fee: a different amount, an
    exemption, or taking an optional fee."""

    __tablename__ = "billing_fee_assignments"
    __table_args__ = (
        Index(
            "uq_billing_fee_assignments_student_fee",
            "tenant_id", "student_id", "fee_item_id",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    student_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("students.id", ondelete="NO ACTION"),
        nullable=False, index=True,
    )
    fee_item_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("billing_fee_items.id", ondelete="NO ACTION"),
        nullable=False,
    )
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    amount: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    effective_from: Mapped[date | None] = mapped_column(Date, nullable=True)
    effective_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )


class BillingFeeAdjustment(TenantScopedModel):
    """A discount, bursary, scholarship or exemption rule. Applied when an
    invoice is generated, as a visible negative line under the fee."""

    __tablename__ = "billing_fee_adjustments"
    __table_args__ = (
        Index(
            "ix_billing_fee_adjustments_tenant_active",
            "tenant_id",
            postgresql_where=text("deleted_at IS NULL AND is_active"),
        ),
    )

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    method: Mapped[str] = mapped_column(String(10), nullable=False)
    value: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    scope: Mapped[str] = mapped_column(String(10), nullable=False, default="ALL")
    grade_level_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("grade_levels.id", ondelete="SET NULL"), nullable=True,
    )
    class_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("school_classes.id", ondelete="SET NULL"), nullable=True,
    )
    student_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("students.id", ondelete="NO ACTION"), nullable=True,
    )
    # Limit to one fee or one category; both NULL = every fee.
    fee_item_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("billing_fee_items.id", ondelete="SET NULL"), nullable=True,
    )
    category_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("billing_fee_categories.id", ondelete="SET NULL"),
        nullable=True,
    )
    # SIBLING: applies to the Nth child in the family (oldest = 1) and later.
    sibling_position: Mapped[int | None] = mapped_column(Integer, nullable=True)
    effective_from: Mapped[date | None] = mapped_column(Date, nullable=True)
    effective_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)


class BillingInvoiceItem(BaseModel):
    """A line item on an invoice: a fee, or an adjustment (discount /
    bursary, negative) that follows its fee."""

    __tablename__ = "billing_invoice_items"
    __table_args__ = (
        # One charge per learner per fee per billing period (the
        # duplicate-invoice guard). Released (NULL) when the invoice is
        # cancelled so the period can be billed again.
        Index(
            "uq_billing_invoice_items_period",
            "tenant_id", "student_id", "fee_item_id", "period_key",
            unique=True,
            postgresql_where=text("period_key IS NOT NULL AND line_type = 'FEE'"),
        ),
    )

    tenant_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=True, index=True,
    )
    student_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True,
    )
    line_type: Mapped[str] = mapped_column(
        String(20), nullable=False, default=InvoiceLineType.FEE.value,
        server_default=text("'FEE'"),
    )
    period_key: Mapped[str | None] = mapped_column(String(40), nullable=True)
    adjustment_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("billing_fee_adjustments.id", ondelete="SET NULL"),
        nullable=True,
    )

    invoice_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("billing_invoices.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    fee_item_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("billing_fee_items.id", ondelete="SET NULL"),
        nullable=True,
    )
    description: Mapped[str] = mapped_column(String(500), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    unit_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    total_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)

    # Relationships
    invoice = relationship("BillingInvoice", back_populates="items")
    fee_item = relationship("BillingFeeItem", lazy="selectin")


class BillingPayment(TenantScopedModel):
    """Money a family paid the school.

    Phase 5: a payment is split over invoices by
    ``billing_payment_allocations``; whatever is not matched to an invoice
    is the learner's account credit ("payments not yet matched").
    ``invoice_id`` is kept for compatibility as the first invoice it paid
    (NULL for a payment recorded without an invoice). A bounced cheque is
    *reversed* (``reversed_at``), never deleted.
    """

    __tablename__ = "billing_payments"
    __table_args__ = (
        Index(
            "idx_billing_payments_invoice",
            "invoice_id",
        ),
        Index(
            "idx_billing_payments_student",
            "tenant_id",
            "student_id",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        # Newest-first payment list (migration 20261205_000201).
        Index(
            "ix_billing_payments_tenant_created",
            "tenant_id",
            text("created_at DESC"),
            postgresql_where=text("deleted_at IS NULL"),
        ),
        # A retried / double-clicked submit carries the same client key and
        # gets the original payment back instead of a second one.
        Index(
            "uq_billing_payments_idempotency_key",
            "tenant_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
        # A bank / receipt reference can only be booked once per school.
        Index(
            "uq_billing_payments_reference",
            "tenant_id",
            "reference_number",
            unique=True,
            postgresql_where=text("reference_number IS NOT NULL AND deleted_at IS NULL"),
        ),
    )

    invoice_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("billing_invoices.id", ondelete="NO ACTION"),  # F-20: never cascade
        nullable=True,
    )
    student_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("students.id", ondelete="NO ACTION"),  # F-20: never cascade
        nullable=False,
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    # Reversal (bounced cheque, payment recalled by the bank): the payment
    # stays on record, its invoice matches are released and the books get
    # a counter-entry dated the reversal.
    reversed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    reversal_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    reversed_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="NO ACTION"), nullable=True,
    )
    payment_method: Mapped[str] = mapped_column(
        String(30), nullable=False, default=PaymentMethod.CASH.value
    )
    reference_number: Mapped[str | None] = mapped_column(
        String(100), nullable=True
    )
    payment_date: Mapped[date] = mapped_column(Date, nullable=False)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Client-generated UUID (hidden field on the payment form / API field).
    idempotency_key: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    recorded_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="NO ACTION"),  # F-20: keep financial rows
        nullable=False,
    )

    # Relationships
    # lazy="selectin" on invoice is required — the /billing/payments
    # template walks payment.invoice.invoice_number + payment.invoice.student
    # and async sessions can't lazy-load on attribute access (MissingGreenlet
    # → 500). The other two relationships were already set correctly; this
    # one was the outlier.
    invoice = relationship(
        "BillingInvoice", back_populates="payments", lazy="selectin"
    )
    student = relationship("Student", lazy="selectin")
    recorded_by_user = relationship("User", lazy="selectin", foreign_keys=[recorded_by])

    @property
    def is_reversed(self) -> bool:
        return self.reversed_at is not None


class AllocationSource(str, Enum):
    """How an allocation came about."""

    PAYMENT = "PAYMENT"      # split when the payment was recorded
    MATCH = "MATCH"          # the bursar matched account credit by hand
    AUTO = "AUTO"            # account credit applied to a newly issued invoice
    MIGRATION = "MIGRATION"  # existing payment: one row for its invoice


class BillingPaymentAllocation(TenantScopedModel):
    """Part (or all) of a payment applied to one invoice.

    A released allocation (payment reversed or removed, invoice cancelled,
    a credit note that left the invoice over-paid) keeps its row with
    ``deleted_at`` + ``release_reason``: the money goes back to the
    learner's account credit and the history stays.
    """

    __tablename__ = "billing_payment_allocations"
    __table_args__ = (
        Index("ix_billing_payment_allocations_payment", "tenant_id", "payment_id",
              postgresql_where=text("deleted_at IS NULL")),
        Index("ix_billing_payment_allocations_invoice", "tenant_id", "invoice_id",
              postgresql_where=text("deleted_at IS NULL")),
        Index("ix_billing_payment_allocations_student", "tenant_id", "student_id",
              postgresql_where=text("deleted_at IS NULL")),
    )

    payment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("billing_payments.id", ondelete="NO ACTION"),
        nullable=False,
    )
    invoice_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("billing_invoices.id", ondelete="NO ACTION"),
        nullable=False,
    )
    student_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("students.id", ondelete="NO ACTION"), nullable=False,
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    source: Mapped[str] = mapped_column(
        String(20), nullable=False, default=AllocationSource.PAYMENT.value,
    )
    allocated_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    release_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)


class BillingCreditNote(TenantScopedModel):
    """A credit note: reduces what is owed on one invoice (fee reduced,
    learner left mid-term, charged in error). Numbered CN-YYYY-NNNN per
    school. No money moves, so nothing posts to the books (cash basis)."""

    __tablename__ = "billing_credit_notes"
    __table_args__ = (
        Index("uq_billing_credit_notes_number", "tenant_id", "credit_note_number",
              unique=True),
        Index("ix_billing_credit_notes_invoice", "tenant_id", "invoice_id",
              postgresql_where=text("deleted_at IS NULL")),
        Index("ix_billing_credit_notes_student", "tenant_id", "student_id",
              postgresql_where=text("deleted_at IS NULL")),
    )

    credit_note_number: Mapped[str] = mapped_column(String(30), nullable=False)
    invoice_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("billing_invoices.id", ondelete="NO ACTION"),
        nullable=False,
    )
    student_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("students.id", ondelete="NO ACTION"), nullable=False,
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    issued_on: Mapped[date] = mapped_column(Date, nullable=False)
    issued_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="NO ACTION"), nullable=False,
    )


class BillingRefund(TenantScopedModel):
    """Money paid back to a family out of the learner's account credit
    (never more than the credit). Posts money out of the default bank to
    the system account 4950 Fee refunds."""

    __tablename__ = "billing_refunds"
    __table_args__ = (
        Index("ix_billing_refunds_student", "tenant_id", "student_id",
              postgresql_where=text("deleted_at IS NULL")),
        Index("uq_billing_refunds_idempotency_key", "tenant_id", "idempotency_key",
              unique=True, postgresql_where=text("idempotency_key IS NOT NULL")),
    )

    student_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("students.id", ondelete="NO ACTION"), nullable=False,
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    payment_method: Mapped[str] = mapped_column(
        String(30), nullable=False, default=PaymentMethod.EFT.value,
    )
    reference_number: Mapped[str | None] = mapped_column(String(100), nullable=True)
    refund_date: Mapped[date] = mapped_column(Date, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    refunded_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="NO ACTION"), nullable=False,
    )
    idempotency_key: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)


class BillingNumberCounter(Base):
    """Last number issued per school, document prefix and year
    (CN-YYYY-NNNN for credit notes): the same atomic upsert as the invoice
    counter."""

    __tablename__ = "billing_number_counters"

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True,
    )
    prefix: Mapped[str] = mapped_column(String(10), primary_key=True)
    year: Mapped[int] = mapped_column(Integer, primary_key=True)
    last_number: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class BillingInvoiceCounter(Base):
    """Last invoice number issued per tenant per year (INV-YYYY-NNNN).

    Bumped with an atomic upsert (``billing_service._allocate_invoice_numbers``)
    whose row lock serialises concurrent invoice creation, so two requests
    never get the same number.
    """

    __tablename__ = "billing_invoice_counters"

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        primary_key=True,
    )
    year: Mapped[int] = mapped_column(Integer, primary_key=True)
    last_number: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


from sqlalchemy import event  # noqa: E402


@event.listens_for(BillingInvoiceItem, "before_insert")
def _item_inherits_invoice(mapper, connection, target):  # pragma: no cover - trivial
    """Lines carry their invoice's school and learner (tenant isolation +
    the duplicate guard), whoever builds them."""
    inv = target.invoice
    if inv is not None:
        if target.tenant_id is None:
            target.tenant_id = inv.tenant_id
        if target.student_id is None:
            target.student_id = inv.student_id
