"""Payment arrangements (school-finance phase 6).

A school agrees with a family to pay what is owed on some invoices in
instalments. The arrangement never changes the invoices: they keep their
amounts, due dates and status. How far the family is with the
instalments is worked out from the money matched to the covered
invoices after the arrangement was agreed (see
``app/services/billing_plan_service.py``).

* ``billing_payment_plans``: one arrangement for one learner, with its
  total, status (ACTIVE / COMPLETED / CANCELLED / BROKEN) and notes.
* ``billing_plan_instalments``: the agreed dates and amounts. They add up
  exactly to the arrangement's total.
* ``billing_plan_invoices``: the invoices it covers, with what was still
  owed on each when it was agreed.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from enum import Enum

from sqlalchemy import (
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import TenantScopedModel


class PlanStatus(str, Enum):
    ACTIVE = "ACTIVE"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"
    BROKEN = "BROKEN"


class PlanFrequency(str, Enum):
    MONTHLY = "MONTHLY"
    FORTNIGHTLY = "FORTNIGHTLY"
    WEEKLY = "WEEKLY"
    CUSTOM = "CUSTOM"        # dates and amounts typed in by the bursar


class BillingPaymentPlan(TenantScopedModel):
    """A payment arrangement for one learner."""

    __tablename__ = "billing_payment_plans"
    __table_args__ = (
        Index("ix_billing_payment_plans_student", "tenant_id", "student_id",
              postgresql_where=text("deleted_at IS NULL")),
        Index("ix_billing_payment_plans_status", "tenant_id", "status",
              postgresql_where=text("deleted_at IS NULL")),
        # One active arrangement per learner at a time.
        Index("uq_billing_payment_plans_one_active", "tenant_id", "student_id", unique=True,
              postgresql_where=text("status = 'ACTIVE' AND deleted_at IS NULL")),
    )

    student_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("students.id", ondelete="CASCADE"), nullable=False,
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=PlanStatus.ACTIVE.value)
    total_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    frequency: Mapped[str] = mapped_column(String(20), nullable=False,
                                           default=PlanFrequency.MONTHLY.value)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    broken_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    cancel_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    instalments: Mapped[list["BillingPlanInstalment"]] = relationship(
        back_populates="plan", order_by="BillingPlanInstalment.sequence", lazy="raise_on_sql",
    )
    covered: Mapped[list["BillingPlanInvoice"]] = relationship(
        back_populates="plan", lazy="raise_on_sql",
    )


class BillingPlanInstalment(TenantScopedModel):
    """One agreed instalment: pay ``amount`` by ``due_date``."""

    __tablename__ = "billing_plan_instalments"
    __table_args__ = (
        UniqueConstraint("plan_id", "sequence", name="uq_billing_plan_instalments_plan_sequence"),
        Index("ix_billing_plan_instalments_plan", "tenant_id", "plan_id"),
    )

    plan_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("billing_payment_plans.id", ondelete="CASCADE"),
        nullable=False,
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)  # 1, 2, 3 ...
    due_date: Mapped[date] = mapped_column(Date, nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)

    plan: Mapped[BillingPaymentPlan] = relationship(back_populates="instalments",
                                                    lazy="raise_on_sql")


class BillingPlanInvoice(TenantScopedModel):
    """An invoice covered by an arrangement, and what was still owed on it
    when the arrangement was agreed."""

    __tablename__ = "billing_plan_invoices"
    __table_args__ = (
        UniqueConstraint("plan_id", "invoice_id", name="uq_billing_plan_invoices_plan_invoice"),
        Index("ix_billing_plan_invoices_invoice", "tenant_id", "invoice_id"),
    )

    plan_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("billing_payment_plans.id", ondelete="CASCADE"),
        nullable=False,
    )
    invoice_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("billing_invoices.id", ondelete="CASCADE"), nullable=False,
    )
    owed_at_start: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)

    plan: Mapped[BillingPaymentPlan] = relationship(back_populates="covered", lazy="raise_on_sql")
