"""School-finance phase 4: payment reminders.

- billing_reminder_log: invoice x reminder step x channel, unique, so a
  reminder goes out once however often the job runs;
- billing_reminder_holds: pause a learner's reminders until a date;
- schools that had the old fixed-interval overdue reminders switched on
  get an equivalent policy in settings.billing.reminders (first reminder
  the day after the due date, then every N days, as before).

Revision ID: 20261205_000401
Revises: 20261205_000301
Create Date: 2026-12-05
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "20261205_000401"
down_revision = "20261205_000301"
branch_labels = None
depends_on = None

NEW_TENANT_TABLES = ("billing_reminder_log", "billing_reminder_holds")


def _rls():
    path = Path(__file__).with_name("20261202_000101_tenant_rls.py")
    spec = importlib.util.spec_from_file_location("m000101_rls", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _legacy_policy(interval_days) -> dict:
    """Same rule as billing_reminder_service.policy_from_legacy (copied so
    the migration never imports app code)."""
    try:
        n = int(interval_days)
    except (TypeError, ValueError):
        n = 7
    n = max(1, min(90, n))
    offsets, d = [], 1
    while d <= 91 and len(offsets) < 12:
        offsets.append(d)
        d += n
    return {
        "enabled": True,
        "send_hour": 8,
        "steps": [{"offset_days": o, "channels": ["IN_APP", "EMAIL", "WHATSAPP"]} for o in offsets],
        "migrated_from_overdue_reminders": True,
    }


def upgrade() -> None:
    op.create_table(
        "billing_reminder_log",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", UUID(as_uuid=True),
                  sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("invoice_id", UUID(as_uuid=True),
                  sa.ForeignKey("billing_invoices.id", ondelete="CASCADE"), nullable=False),
        sa.Column("student_id", UUID(as_uuid=True), nullable=True),
        sa.Column("step_key", sa.String(20), nullable=False),
        sa.Column("offset_days", sa.Integer, nullable=False),
        sa.Column("channel", sa.String(20), nullable=False),
        sa.Column("outbox_id", UUID(as_uuid=True), nullable=True),
        sa.Column("recipients", sa.Integer, nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.UniqueConstraint("invoice_id", "step_key", "channel",
                            name="uq_billing_reminder_log_invoice_step_channel"),
    )
    op.create_index("ix_billing_reminder_log_tenant_invoice", "billing_reminder_log",
                    ["tenant_id", "invoice_id"])

    op.create_table(
        "billing_reminder_holds",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", UUID(as_uuid=True),
                  sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("student_id", UUID(as_uuid=True),
                  sa.ForeignKey("students.id", ondelete="CASCADE"), nullable=False),
        sa.Column("until_date", sa.Date, nullable=False),
        sa.Column("reason", sa.Text, nullable=False),
        sa.Column("created_by", UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_billing_reminder_holds_tenant_student", "billing_reminder_holds",
                    ["tenant_id", "student_id"], postgresql_where=sa.text("deleted_at IS NULL"))

    rls = _rls()
    for table in NEW_TENANT_TABLES:
        rls.enable_tenant_rls(table)

    # Old overdue reminders on -> an equivalent policy (only where the school
    # has no reminder policy yet, so re-running changes nothing).
    bind = op.get_bind()
    rows = bind.execute(sa.text(
        "SELECT id, settings->>'billing_overdue_reminder_interval_days' FROM tenants "
        "WHERE settings->>'billing_overdue_reminders_enabled' = 'true' "
        "AND NOT (COALESCE(settings->'billing', '{}'::jsonb) ? 'reminders')"
    )).all()
    for tenant_id, interval in rows:
        bind.execute(sa.text(
            "UPDATE tenants SET settings = jsonb_set("
            "  jsonb_set(COALESCE(settings, '{}'::jsonb), '{billing}', "
            "            COALESCE(settings->'billing', '{}'::jsonb)), "
            "  '{billing,reminders}', CAST(:policy AS jsonb)) WHERE id = :id"
        ), {"policy": json.dumps(_legacy_policy(interval)), "id": tenant_id})


def downgrade() -> None:
    # settings.billing.reminders is left in place: older code ignores it and
    # still reads the original billing_overdue_reminders_* keys.
    rls = _rls()
    for table in NEW_TENANT_TABLES:
        rls.disable_tenant_rls(table)
    op.drop_index("ix_billing_reminder_holds_tenant_student", table_name="billing_reminder_holds")
    op.drop_table("billing_reminder_holds")
    op.drop_index("ix_billing_reminder_log_tenant_invoice", table_name="billing_reminder_log")
    op.drop_table("billing_reminder_log")
