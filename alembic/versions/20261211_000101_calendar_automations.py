"""School calendar items, automations and automation runs.

docs/school-calendar-automation-design.md. Three tenant tables with
row-level security, plus ``announcements.automation_run_id`` (unique) so an
automation publishes an announcement at most once. Also releases the
billing periods of deleted draft invoices (they blocked re-invoicing).
Downgrade drops the new tables (announcements keep their rows; the period
release is not undone — those invoices are deleted).

Revision ID: 20261211_000101
Revises: 20261210_000201
Create Date: 2026-12-11
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "20261211_000101"
down_revision = "20261210_000201"
branch_labels = None
depends_on = None


def _rls():
    path = Path(__file__).with_name("20261202_000101_tenant_rls.py")
    spec = importlib.util.spec_from_file_location("m000101_rls", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _ts(name: str, nullable: bool = True, default: bool = False) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable,
                     server_default=sa.text("now()") if default else None)


def _json(name: str, empty: str = "'{}'::jsonb") -> sa.Column:
    return sa.Column(name, JSONB, nullable=False, server_default=sa.text(empty))


def _tenant() -> sa.Column:
    return sa.Column("tenant_id", UUID(as_uuid=True),
                     sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)


def _user(name: str) -> sa.Column:
    return sa.Column(name, UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)


def upgrade() -> None:
    op.create_table(
        "calendar_items",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        _tenant(),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("title", sa.String(160), nullable=False),
        sa.Column("description", sa.Text, nullable=True),
        sa.Column("start_date", sa.Date, nullable=False),
        sa.Column("end_date", sa.Date, nullable=False),
        sa.Column("closes_school", sa.Boolean, nullable=False, server_default="false"),
        sa.Column("visible_to_parents", sa.Boolean, nullable=False, server_default="true"),
        _json("scope"),
        _user("created_by"),
        _ts("created_at", nullable=False, default=True),
        _ts("updated_at", nullable=False, default=True),
        _ts("deleted_at"),
        sa.CheckConstraint("end_date >= start_date", name="ck_calendar_items_dates"),
    )
    op.create_index("ix_calendar_items_tenant_start", "calendar_items", ["tenant_id", "start_date"],
                    postgresql_where=sa.text("deleted_at IS NULL"))

    op.create_table(
        "automations",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        _tenant(),
        sa.Column("name", sa.String(160), nullable=False),
        sa.Column("trigger_event", sa.String(40), nullable=False),
        sa.Column("offset_days", sa.Integer, nullable=False, server_default="0"),
        sa.Column("run_at_local", sa.String(5), nullable=False, server_default="07:00"),
        _json("milestone_filter"),
        _json("conditions", "'[]'::jsonb"),
        _json("scope"),
        _json("audience"),
        sa.Column("action", sa.String(60), nullable=False),
        _json("params"),
        sa.Column("status", sa.String(12), nullable=False, server_default="DRAFT"),
        sa.Column("template_key", sa.String(60), nullable=True),
        _ts("activated_at"),
        _user("created_by"),
        _user("updated_by"),
        _ts("created_at", nullable=False, default=True),
        _ts("updated_at", nullable=False, default=True),
        _ts("deleted_at"),
        sa.CheckConstraint("status IN ('DRAFT','ACTIVE','PAUSED','ARCHIVED')", name="ck_automations_status"),
        sa.CheckConstraint("offset_days BETWEEN -180 AND 180", name="ck_automations_offset"),
    )
    op.create_index("ix_automations_tenant_status", "automations", ["tenant_id", "status"],
                    postgresql_where=sa.text("deleted_at IS NULL"))

    op.create_table(
        "automation_runs",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        _tenant(),
        sa.Column("automation_id", UUID(as_uuid=True),
                  sa.ForeignKey("automations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("occurrence_key", sa.String(160), nullable=False),
        sa.Column("milestone_key", sa.String(120), nullable=False),
        _json("milestone_snapshot"),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        _ts("late_limit_at"),
        sa.Column("status", sa.String(12), nullable=False, server_default="PLANNED"),
        sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
        _ts("lease_until"),
        _ts("started_at"),
        _ts("finished_at"),
        _json("result"),
        sa.Column("error", sa.Text, nullable=True),
        _user("triggered_by"),
        sa.Column("note", sa.String(300), nullable=True),
        _ts("created_at", nullable=False, default=True),
        _ts("updated_at", nullable=False, default=True),
        sa.UniqueConstraint("automation_id", "occurrence_key", name="uq_automation_runs_occurrence"),
        sa.CheckConstraint(
            "status IN ('PLANNED','RUNNING','RETRY_WAIT','SUCCEEDED','PARTIAL',"
            "'SKIPPED','FAILED','CANCELLED','MISSED')",
            name="ck_automation_runs_status",
        ),
    )
    op.create_index("ix_automation_runs_due", "automation_runs", ["due_at"],
                    postgresql_where=sa.text("status IN ('PLANNED','RETRY_WAIT')"))
    op.create_index("ix_automation_runs_running", "automation_runs", ["lease_until"],
                    postgresql_where=sa.text("status = 'RUNNING'"))
    op.create_index("ix_automation_runs_tenant", "automation_runs", ["tenant_id", "status", "due_at"])

    op.add_column("announcements", sa.Column(
        "automation_run_id", UUID(as_uuid=True),
        sa.ForeignKey("automation_runs.id", ondelete="SET NULL"), nullable=True))
    op.create_unique_constraint("uq_announcements_automation_run", "announcements", ["automation_run_id"])

    rls = _rls()
    for table in ("calendar_items", "automations", "automation_runs"):
        rls.enable_tenant_rls(table)

    # Data repair: drafts deleted before this release still held their
    # billing periods, so those learners could never be invoiced for them
    # again. Release them, as cancelling an invoice always did.
    op.execute("""
        UPDATE billing_invoice_items AS i SET period_key = NULL
        FROM billing_invoices AS inv
        WHERE i.invoice_id = inv.id AND inv.deleted_at IS NOT NULL AND i.period_key IS NOT NULL
    """)


def downgrade() -> None:
    rls = _rls()
    for table in ("automation_runs", "automations", "calendar_items"):
        rls.disable_tenant_rls(table)
    op.drop_constraint("uq_announcements_automation_run", "announcements", type_="unique")
    op.drop_column("announcements", "automation_run_id")
    op.drop_table("automation_runs")
    op.drop_table("automations")
    op.drop_table("calendar_items")
