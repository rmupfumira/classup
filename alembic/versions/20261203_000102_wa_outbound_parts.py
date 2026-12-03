"""WhatsApp orchestrator, phase 2: outbound parts, attempts, delivery events.

* ``whatsapp_outbound_messages`` becomes the part table: send ``state``
  (existing rows were accepted, or errored → ``FAILED``),
  ``delivery_status``, ordering (``part_seq``), ``kind``, ``dedupe_key``
  (unique when set), ``payload`` (text/buttons or a media recipe), the part
  claim fields and ``correction_of_part_id``. Legacy and template rows keep
  the new columns null or defaulted.
* ``whatsapp_outbound_attempts``: one row per send attempt, written before
  the HTTP call; ``attempt_id`` goes out as ``biz_opaque_callback_data``.
* ``whatsapp_delivery_events``: Meta receipts stored verbatim, deduped on
  ``(meta_message_id, status, meta_timestamp)`` (NULLS NOT DISTINCT).

The two new tables are platform tables (no ``tenant_id``; the part carries
the tenant), so they get no RLS policy.

Revision ID: 20261203_000102
Revises: 20261203_000101
Create Date: 2026-12-03
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

revision = "20261203_000102"
down_revision = "20261203_000101"
branch_labels = None
depends_on = None

T = "whatsapp_outbound_messages"


def upgrade() -> None:
    op.add_column(T, sa.Column("state", sa.String(12), nullable=False, server_default="ACCEPTED"))
    op.add_column(T, sa.Column("delivery_status", sa.String(10), nullable=False,
                               server_default="NONE"))
    op.add_column(T, sa.Column("status_conflict", sa.Boolean, nullable=False,
                               server_default=sa.text("false")))
    op.add_column(T, sa.Column("part_seq", sa.SmallInteger, nullable=True))
    op.add_column(T, sa.Column("kind", sa.String(24), nullable=True))
    op.add_column(T, sa.Column("dedupe_key", sa.String(160), nullable=True))
    op.add_column(T, sa.Column("payload", JSONB, nullable=True))
    op.add_column(T, sa.Column("duplicate_tolerant", sa.Boolean, nullable=False,
                               server_default=sa.text("true")))
    op.add_column(T, sa.Column("deliver_before", sa.DateTime(timezone=True), nullable=True))
    op.add_column(T, sa.Column("planned_claim_version", sa.BigInteger, nullable=True))
    op.add_column(T, sa.Column("claim_id", UUID(as_uuid=True), nullable=True))
    op.add_column(T, sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True))
    op.add_column(T, sa.Column("attempts", sa.SmallInteger, nullable=False, server_default="0"))
    op.add_column(T, sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(T, sa.Column("reconcile_until", sa.DateTime(timezone=True), nullable=True))
    op.add_column(T, sa.Column("failure_reason", sa.String(40), nullable=True))
    op.add_column(T, sa.Column(
        "correction_of_part_id", UUID(as_uuid=True),
        sa.ForeignKey(f"{T}.id", ondelete="SET NULL",
                      name="fk_wa_outbound_correction_of"),
        nullable=True,
    ))
    op.add_column(T, sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True))

    # Existing sends that errored without a wamid never reached Meta.
    op.execute(sa.text(
        f"UPDATE {T} SET state = 'FAILED' "
        "WHERE error IS NOT NULL AND meta_message_id IS NULL"
    ))

    op.create_index("uq_wa_outbound_dedupe", T, ["dedupe_key"], unique=True,
                    postgresql_where=sa.text("dedupe_key IS NOT NULL"))
    op.create_index("ix_wa_outbound_meta_id", T, ["meta_message_id"])
    op.create_index(
        "ix_wa_outbound_pending", T, ["to_phone", "created_at", "part_seq"],
        postgresql_where=sa.text("state IN ('PENDING', 'SENDING', 'RETRY_WAIT', 'UNKNOWN')"),
    )
    op.create_index("ix_wa_outbound_inbound", T, ["inbound_message_id"],
                    postgresql_where=sa.text("inbound_message_id IS NOT NULL"))
    op.create_index("ix_wa_outbound_correction_of", T, ["correction_of_part_id"],
                    postgresql_where=sa.text("correction_of_part_id IS NOT NULL"))

    op.create_table(
        "whatsapp_outbound_attempts",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("part_id", UUID(as_uuid=True),
                  sa.ForeignKey(f"{T}.id", ondelete="CASCADE"), nullable=False),
        sa.Column("attempt_no", sa.SmallInteger, nullable=False),
        sa.Column("attempt_id", UUID(as_uuid=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("outcome", sa.String(12), nullable=False, server_default="PENDING"),
        sa.Column("http_status", sa.Integer, nullable=True),
        sa.Column("error_code", sa.Integer, nullable=True),
        sa.Column("error_class", sa.String(32), nullable=True),
        sa.Column("meta_message_id", sa.String(128), nullable=True),
        sa.Column("media_id", sa.String(128), nullable=True),
        sa.Column("duplicate_confirmed", sa.Boolean, nullable=False,
                  server_default=sa.text("false")),
        sa.UniqueConstraint("attempt_id", name="uq_wa_attempt_attempt_id"),
        sa.UniqueConstraint("part_id", "attempt_no", name="uq_wa_attempt_part_no"),
    )
    op.create_index("ix_wa_attempt_meta_id", "whatsapp_outbound_attempts", ["meta_message_id"])

    op.create_table(
        "whatsapp_delivery_events",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("meta_message_id", sa.String(128), nullable=False),
        sa.Column("attempt_id", UUID(as_uuid=True), nullable=True),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("meta_timestamp", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_code", sa.Integer, nullable=True),
        sa.Column("error_title", sa.String(200), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("part_id", UUID(as_uuid=True),
                  sa.ForeignKey(f"{T}.id", ondelete="SET NULL"), nullable=True),
        sa.Column("matched_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("meta_message_id", "status", "meta_timestamp",
                            name="uq_wa_delivery_event",
                            postgresql_nulls_not_distinct=True),
    )
    op.create_index("ix_wa_delivery_event_attempt", "whatsapp_delivery_events", ["attempt_id"])
    op.create_index("ix_wa_delivery_event_part", "whatsapp_delivery_events", ["part_id"])
    op.create_index("ix_wa_delivery_event_unmatched", "whatsapp_delivery_events",
                    ["received_at"], postgresql_where=sa.text("part_id IS NULL"))


def downgrade() -> None:
    op.drop_table("whatsapp_delivery_events")
    op.drop_table("whatsapp_outbound_attempts")
    for name in ("ix_wa_outbound_correction_of", "ix_wa_outbound_inbound",
                 "ix_wa_outbound_pending", "ix_wa_outbound_meta_id", "uq_wa_outbound_dedupe"):
        op.drop_index(name, table_name=T)
    op.drop_constraint("fk_wa_outbound_correction_of", T, type_="foreignkey")
    for col in ("updated_at", "correction_of_part_id", "failure_reason", "reconcile_until",
                "next_attempt_at", "attempts", "lease_until", "claim_id",
                "planned_claim_version", "deliver_before", "duplicate_tolerant", "payload",
                "dedupe_key", "kind", "part_seq", "status_conflict", "delivery_status",
                "state"):
        op.drop_column(T, col)
