"""Attendance events + notification outbox (offline-first attendance sync).

* ``attendance_events``: append-only log of every attendance action, unique
  per (tenant, device event id) for idempotent sync.
* ``attendance_records`` gains links to its check-in / check-out events and
  ``last_event_at`` (device time of the newest applied change).
* ``notification_outbox``: email / WhatsApp sends written in the attendance
  transaction and delivered by a worker after commit.

Both new tables get the tenant_isolation RLS policy (F-08).

Revision ID: 20261202_000401
Revises: 20261202_000302
Create Date: 2026-12-02
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

revision = "20261202_000401"
down_revision = "20261202_000302"
branch_labels = None
depends_on = None


def _rls():
    path = Path(__file__).with_name("20261202_000101_tenant_rls.py")
    spec = importlib.util.spec_from_file_location("m000101_rls", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def upgrade() -> None:
    op.add_column("attendance_records", sa.Column("check_in_event_id", UUID(as_uuid=True), nullable=True))
    op.add_column("attendance_records", sa.Column("check_out_event_id", UUID(as_uuid=True), nullable=True))
    op.add_column("attendance_records", sa.Column("last_event_at", sa.DateTime(timezone=True), nullable=True))

    op.create_table(
        "attendance_events",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("event_id", UUID(as_uuid=True), nullable=False),
        sa.Column("payload_hash", sa.String(64), nullable=False),
        sa.Column("student_id", UUID(as_uuid=True), sa.ForeignKey("students.id", ondelete="CASCADE"), nullable=False),
        sa.Column("class_id", UUID(as_uuid=True), sa.ForeignKey("school_classes.id", ondelete="SET NULL"), nullable=True),
        sa.Column("attendance_date", sa.Date, nullable=False),
        sa.Column("action", sa.String(20), nullable=False),
        sa.Column("status", sa.String(20), nullable=True),
        sa.Column("note", sa.Text, nullable=True),
        sa.Column("source", sa.String(20), nullable=False, server_default="MANUAL"),
        sa.Column("actor_user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("device_id", sa.String(64), nullable=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("offline", sa.Boolean, nullable=False, server_default=sa.text("false")),
        sa.Column("outcome", sa.String(20), nullable=False),
        sa.Column("outcome_reason", sa.String(300), nullable=True),
        sa.Column("attendance_record_id", UUID(as_uuid=True),
                  sa.ForeignKey("attendance_records.id", ondelete="SET NULL"), nullable=True),
        sa.Column("previous_status", sa.String(20), nullable=True),
        sa.Column("is_correction", sa.Boolean, nullable=False, server_default=sa.text("false")),
        sa.UniqueConstraint("tenant_id", "event_id", name="uq_attendance_events_tenant_event"),
    )
    op.create_index("idx_attendance_events_student_date", "attendance_events", ["student_id", "attendance_date"])
    op.create_index("idx_attendance_events_record", "attendance_events", ["attendance_record_id"])
    op.create_index("idx_attendance_events_tenant_received", "attendance_events", ["tenant_id", "received_at"])

    op.create_table(
        "notification_outbox",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("channel", sa.String(20), nullable=False),
        sa.Column("kind", sa.String(40), nullable=False),
        sa.Column("recipient_user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=True),
        sa.Column("source_type", sa.String(40), nullable=False),
        sa.Column("source_id", UUID(as_uuid=True), nullable=False),
        sa.Column("dedupe_key", sa.String(200), nullable=False),
        sa.Column("payload", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("status", sa.String(20), nullable=False, server_default="PENDING"),
        sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text, nullable=True),
        sa.Column("provider_message_id", sa.String(200), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.UniqueConstraint("tenant_id", "dedupe_key", name="uq_notification_outbox_dedupe"),
    )
    op.create_index("ix_notification_outbox_tenant_id", "notification_outbox", ["tenant_id"])
    op.create_index("idx_notification_outbox_source", "notification_outbox", ["source_type", "source_id"])
    op.create_index(
        "idx_notification_outbox_due", "notification_outbox", ["channel", "next_attempt_at"],
        postgresql_where=sa.text("status IN ('PENDING', 'SENDING')"),
    )

    rls = _rls()
    rls.enable_tenant_rls("attendance_events")
    rls.enable_tenant_rls("notification_outbox")


def downgrade() -> None:
    rls = _rls()
    rls.disable_tenant_rls("notification_outbox")
    rls.disable_tenant_rls("attendance_events")
    op.drop_table("notification_outbox")
    op.drop_table("attendance_events")
    op.drop_column("attendance_records", "last_event_at")
    op.drop_column("attendance_records", "check_out_event_id")
    op.drop_column("attendance_records", "check_in_event_id")
