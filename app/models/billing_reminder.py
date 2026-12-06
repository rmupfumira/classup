"""Payment reminders (school-finance phase 4).

* ``billing_reminder_log``: one row per invoice x reminder step x channel,
  or (payment arrangements, phase 6) per instalment x step x channel.
  The unique keys are what make a reminder go out once, however many
  times the ``billing_reminders`` job runs or retries.
* ``billing_reminder_holds``: "pause reminders for this learner until a
  date", with the reason, set by the bursar.

The reminder policy itself lives in ``tenant.settings.billing.reminders``
(see ``app/services/billing_reminder_service.py``).
"""

import uuid
from datetime import date, datetime

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TenantScopedModel


class ReminderChannel:
    IN_APP = "IN_APP"
    EMAIL = "EMAIL"
    WHATSAPP = "WHATSAPP"

    ALL = (IN_APP, EMAIL, WHATSAPP)


class BillingReminderLog(Base):
    """A reminder step that was acted on for one invoice (or one
    payment-arrangement instalment) and channel. Exactly one of
    ``invoice_id`` / ``instalment_id`` is set; each has its own unique key
    (a NULL never clashes, so the two keys don't overlap)."""

    __tablename__ = "billing_reminder_log"
    __table_args__ = (
        UniqueConstraint("invoice_id", "step_key", "channel",
                         name="uq_billing_reminder_log_invoice_step_channel"),
        UniqueConstraint("instalment_id", "step_key", "channel",
                         name="uq_billing_reminder_log_instalment_step_channel"),
        CheckConstraint("(invoice_id IS NULL) <> (instalment_id IS NULL)",
                        name="ck_billing_reminder_log_invoice_or_instalment"),
        Index("ix_billing_reminder_log_tenant_invoice", "tenant_id", "invoice_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False,
    )
    invoice_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("billing_invoices.id", ondelete="CASCADE"), nullable=True,
    )
    # Payment arrangement instalment (phase 6): reminders by instalment
    # replace the invoice reminders while the arrangement is active.
    instalment_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("billing_plan_instalments.id", ondelete="CASCADE"),
        nullable=True,
    )
    student_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # "d-3", "d0", "d+7": days relative to the due date (of the invoice,
    # or of the instalment).
    step_key: Mapped[str] = mapped_column(String(20), nullable=False)
    offset_days: Mapped[int] = mapped_column(Integer, nullable=False)
    channel: Mapped[str] = mapped_column(String(20), nullable=False)
    # First outbox row queued for this step/channel (one per parent); NULL
    # for in-app, which is written straight to the notifications table.
    outbox_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    recipients: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"),
    )


class BillingReminderHold(TenantScopedModel):
    """Reminders for a learner paused until (and including) ``until_date``."""

    __tablename__ = "billing_reminder_holds"
    __table_args__ = (
        Index("ix_billing_reminder_holds_tenant_student", "tenant_id", "student_id",
              postgresql_where=text("deleted_at IS NULL")),
    )

    student_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("students.id", ondelete="CASCADE"), nullable=False,
    )
    until_date: Mapped[date] = mapped_column(Date, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
