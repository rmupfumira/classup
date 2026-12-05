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

    # Relationships
    school_class = relationship("SchoolClass", lazy="selectin")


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


class BillingInvoiceItem(BaseModel):
    """A line item on an invoice."""

    __tablename__ = "billing_invoice_items"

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
    """A payment recorded against an invoice."""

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

    invoice_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("billing_invoices.id", ondelete="NO ACTION"),  # F-20: never cascade
        nullable=False,
    )
    student_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("students.id", ondelete="NO ACTION"),  # F-20: never cascade
        nullable=False,
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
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
    recorded_by_user = relationship("User", lazy="selectin")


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
