"""School-finance phase 6: payment arrangements.

- billing_payment_plans: an arrangement for one learner (total, start
  date, frequency, notes, status ACTIVE / COMPLETED / CANCELLED / BROKEN);
  at most one ACTIVE per learner;
- billing_plan_instalments: the agreed dates and amounts;
- billing_plan_invoices: the invoices an arrangement covers, with what was
  owed on each when it was agreed;
- billing_reminder_log: + instalment_id (reminders by instalment). A row
  is for an invoice or an instalment, never both; each has its own unique
  key (invoice / instalment x step x channel).

No data changes: invoices are never touched by an arrangement.

Downgrade: the instalment reminder rows go (older code only knows invoice
reminders), invoice_id is NOT NULL again, and the three tables go.

Revision ID: 20261206_000301
Revises: 20261206_000201
Create Date: 2026-12-06
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "20261206_000301"
down_revision = "20261206_000201"
branch_labels = None
depends_on = None

NEW_TENANT_TABLES = ("billing_payment_plans", "billing_plan_instalments", "billing_plan_invoices")


def _rls():
    path = Path(__file__).with_name("20261202_000101_tenant_rls.py")
    spec = importlib.util.spec_from_file_location("m000101_rls", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _stamps():
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    ]


def upgrade() -> None:
    op.create_table(
        "billing_payment_plans",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", UUID(as_uuid=True),
                  sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("student_id", UUID(as_uuid=True),
                  sa.ForeignKey("students.id", ondelete="CASCADE"), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="ACTIVE"),
        sa.Column("total_amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("start_date", sa.Date, nullable=False),
        sa.Column("frequency", sa.String(20), nullable=False, server_default="MONTHLY"),
        sa.Column("notes", sa.Text, nullable=True),
        sa.Column("created_by", UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("broken_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancelled_by", UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("cancel_reason", sa.Text, nullable=True),
        *_stamps(),
        sa.CheckConstraint("total_amount > 0", name="ck_billing_payment_plans_total_positive"),
    )
    op.create_index("ix_billing_payment_plans_student", "billing_payment_plans",
                    ["tenant_id", "student_id"], postgresql_where=sa.text("deleted_at IS NULL"))
    op.create_index("ix_billing_payment_plans_status", "billing_payment_plans",
                    ["tenant_id", "status"], postgresql_where=sa.text("deleted_at IS NULL"))
    op.create_index("uq_billing_payment_plans_one_active", "billing_payment_plans",
                    ["tenant_id", "student_id"], unique=True,
                    postgresql_where=sa.text("status = 'ACTIVE' AND deleted_at IS NULL"))

    op.create_table(
        "billing_plan_instalments",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", UUID(as_uuid=True),
                  sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("plan_id", UUID(as_uuid=True),
                  sa.ForeignKey("billing_payment_plans.id", ondelete="CASCADE"), nullable=False),
        sa.Column("sequence", sa.Integer, nullable=False),
        sa.Column("due_date", sa.Date, nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        *_stamps(),
        sa.UniqueConstraint("plan_id", "sequence", name="uq_billing_plan_instalments_plan_sequence"),
        sa.CheckConstraint("amount > 0", name="ck_billing_plan_instalments_amount_positive"),
    )
    op.create_index("ix_billing_plan_instalments_plan", "billing_plan_instalments",
                    ["tenant_id", "plan_id"])

    op.create_table(
        "billing_plan_invoices",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", UUID(as_uuid=True),
                  sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("plan_id", UUID(as_uuid=True),
                  sa.ForeignKey("billing_payment_plans.id", ondelete="CASCADE"), nullable=False),
        sa.Column("invoice_id", UUID(as_uuid=True),
                  sa.ForeignKey("billing_invoices.id", ondelete="CASCADE"), nullable=False),
        sa.Column("owed_at_start", sa.Numeric(12, 2), nullable=False),
        *_stamps(),
        sa.UniqueConstraint("plan_id", "invoice_id", name="uq_billing_plan_invoices_plan_invoice"),
    )
    op.create_index("ix_billing_plan_invoices_invoice", "billing_plan_invoices",
                    ["tenant_id", "invoice_id"])

    rls = _rls()
    for table in NEW_TENANT_TABLES:
        rls.enable_tenant_rls(table)

    # Reminder log: a row is for an invoice or for an instalment.
    op.add_column("billing_reminder_log", sa.Column(
        "instalment_id", UUID(as_uuid=True),
        sa.ForeignKey("billing_plan_instalments.id", ondelete="CASCADE"), nullable=True))
    op.alter_column("billing_reminder_log", "invoice_id", nullable=True)
    op.create_unique_constraint("uq_billing_reminder_log_instalment_step_channel",
                                "billing_reminder_log", ["instalment_id", "step_key", "channel"])
    op.create_check_constraint("ck_billing_reminder_log_invoice_or_instalment",
                               "billing_reminder_log",
                               "(invoice_id IS NULL) <> (instalment_id IS NULL)")


def downgrade() -> None:
    # Older code only knows invoice reminders.
    op.execute("DELETE FROM billing_reminder_log WHERE instalment_id IS NOT NULL")
    op.drop_constraint("ck_billing_reminder_log_invoice_or_instalment", "billing_reminder_log",
                       type_="check")
    op.drop_constraint("uq_billing_reminder_log_instalment_step_channel", "billing_reminder_log",
                       type_="unique")
    op.alter_column("billing_reminder_log", "invoice_id", nullable=False)
    op.drop_column("billing_reminder_log", "instalment_id")

    rls = _rls()
    for table in NEW_TENANT_TABLES:
        rls.disable_tenant_rls(table)
    op.drop_index("ix_billing_plan_invoices_invoice", table_name="billing_plan_invoices")
    op.drop_table("billing_plan_invoices")
    op.drop_index("ix_billing_plan_instalments_plan", table_name="billing_plan_instalments")
    op.drop_table("billing_plan_instalments")
    op.drop_index("uq_billing_payment_plans_one_active", table_name="billing_payment_plans")
    op.drop_index("ix_billing_payment_plans_status", table_name="billing_payment_plans")
    op.drop_index("ix_billing_payment_plans_student", table_name="billing_payment_plans")
    op.drop_table("billing_payment_plans")
