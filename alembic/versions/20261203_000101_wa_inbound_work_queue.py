"""WhatsApp orchestrator, phase 1: inbound work queue, bot turns, tool audit.

* ``whatsapp_inbound_messages`` becomes the work item: ``status`` plus the
  fenced-claim columns (``claim_version``, ``claim_id``, ``claimed_at``,
  ``lease_until``, ``attempts``, ``next_attempt_at``, ``last_error_class``)
  and ``provider_ts`` (Meta's message timestamp, for sender order), with
  two partial indexes over unfinished rows.
* Backfill (design §22, contract §1):

  - processed rows → ``SKIPPED`` when the legacy pipeline superseded them,
    else ``DONE``;
  - unprocessed rows older than 6 h → ``DONE`` with
    ``last_error_class='STALE'`` and ``processed_at=now()`` (no reply is
    planned for them, so they must not wake the new dispatcher);
  - everything else stays ``RECEIVED``;
  - ``provider_ts`` from the message's own ``timestamp`` (epoch seconds)
    in ``raw_payload`` where parseable, else ``created_at``.

* ``whatsapp_bot_turns``: one row per inbound attempt that reached the
  fenced plan commit (tenant_isolation RLS, like the inbound log).
* ``ai_tool_calls`` gains ``claim_id``, ``duration_ms``, ``source`` and
  ``error_class``.

Adding columns with constant defaults is metadata-only on Postgres 11+.
The downgrade drops what was added; the stale backfill's ``processed_at``
stays set (those rows were never going to be answered).

Revision ID: 20261203_000101
Revises: 20261202_000401
Create Date: 2026-12-03
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

revision = "20261203_000101"
down_revision = "20261202_000401"
branch_labels = None
depends_on = None

SUPERSEDED = "superseded by a newer message"
PENDING_SQL = "status IN ('RECEIVED', 'PROCESSING', 'RETRY_WAIT')"


def _rls():
    path = Path(__file__).with_name("20261202_000101_tenant_rls.py")
    spec = importlib.util.spec_from_file_location("m000101_rls", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def status_backfill_sql(table: str) -> str:
    """One pass; every condition reads the pre-update row. Bind
    ``:superseded``. (A function so tests can run it on a scratch table.)"""
    return f"""
        UPDATE {table} SET
            status = CASE
                WHEN processed_at IS NOT NULL AND auto_reply_error = :superseded THEN 'SKIPPED'
                WHEN processed_at IS NOT NULL THEN 'DONE'
                WHEN created_at < now() - interval '6 hours' THEN 'DONE'
                ELSE 'RECEIVED'
            END,
            last_error_class = CASE
                WHEN processed_at IS NULL AND created_at < now() - interval '6 hours'
                THEN 'STALE' ELSE last_error_class
            END,
            processed_at = CASE
                WHEN processed_at IS NULL AND created_at < now() - interval '6 hours'
                THEN now() ELSE processed_at
            END
    """


def provider_ts_backfill_sql(table: str) -> str:
    """The stored webhook body is the full Meta envelope (or, for older
    rows, the message chunk itself). Lax jsonpath tolerates missing keys
    and non-array levels; only sane epoch seconds are used; else
    ``created_at``."""
    return f"""
        UPDATE {table} w SET provider_ts = COALESCE(
            (SELECT to_timestamp((m ->> 'timestamp')::bigint)
               FROM jsonb_path_query(
                        COALESCE(w.raw_payload, '{{}}'::jsonb),
                        'lax $.entry[*].changes[*].value.messages[*]') AS m
              WHERE m ->> 'id' = w.meta_message_id
                AND (m ->> 'timestamp') ~ '^[0-9]{{9,11}}$'
              LIMIT 1),
            CASE WHEN w.raw_payload ->> 'id' = w.meta_message_id
                  AND (w.raw_payload ->> 'timestamp') ~ '^[0-9]{{9,11}}$'
                 THEN to_timestamp((w.raw_payload ->> 'timestamp')::bigint)
            END,
            w.created_at)
    """


def upgrade() -> None:
    t = "whatsapp_inbound_messages"
    op.add_column(t, sa.Column("status", sa.String(12), nullable=False, server_default="RECEIVED"))
    op.add_column(t, sa.Column("claim_version", sa.BigInteger, nullable=False, server_default="0"))
    op.add_column(t, sa.Column("claim_id", UUID(as_uuid=True), nullable=True))
    op.add_column(t, sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(t, sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True))
    op.add_column(t, sa.Column("attempts", sa.SmallInteger, nullable=False, server_default="0"))
    op.add_column(t, sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(t, sa.Column("last_error_class", sa.String(32), nullable=True))
    op.add_column(t, sa.Column("provider_ts", sa.DateTime(timezone=True), nullable=True))

    op.execute(sa.text(status_backfill_sql(t)).bindparams(superseded=SUPERSEDED))
    op.execute(sa.text(provider_ts_backfill_sql(t)))

    op.create_index(
        "ix_wa_inbound_pending_sender", t,
        ["from_phone", "provider_ts", "created_at", "id"],
        postgresql_where=sa.text(PENDING_SQL),
    )
    op.create_index(
        "ix_wa_inbound_pending_age", t, ["created_at"],
        postgresql_where=sa.text(PENDING_SQL),
    )

    op.create_table(
        "whatsapp_bot_turns",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("inbound_message_id", UUID(as_uuid=True),
                  sa.ForeignKey("whatsapp_inbound_messages.id", ondelete="SET NULL"),
                  nullable=True),
        sa.Column("claim_id", UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", UUID(as_uuid=True),
                  sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=True),
        sa.Column("user_id", UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("mode", sa.String(16), nullable=True),
        sa.Column("route", sa.String(16), nullable=True),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("reason", sa.String(40), nullable=True),
        sa.Column("delivery_summary", sa.String(12), nullable=False, server_default="PENDING"),
        sa.Column("intents", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("model", sa.String(80), nullable=True),
        sa.Column("iterations", sa.Integer, nullable=False, server_default="0"),
        sa.Column("input_tokens", sa.Integer, nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.Integer, nullable=False, server_default="0"),
        sa.Column("cache_read_tokens", sa.Integer, nullable=False, server_default="0"),
        sa.Column("capability_calls", sa.Integer, nullable=False, server_default="0"),
        sa.Column("capability_errors", sa.Integer, nullable=False, server_default="0"),
        sa.Column("respond_rejections", sa.Integer, nullable=False, server_default="0"),
        sa.Column("prose_check_failed", sa.Boolean, nullable=False,
                  server_default=sa.text("false")),
        sa.Column("knowledge_hits", sa.Integer, nullable=False, server_default="0"),
        sa.Column("knowledge_no_answer", sa.Boolean, nullable=False,
                  server_default=sa.text("false")),
        sa.Column("queue_lag_ms", sa.Integer, nullable=True),
        sa.Column("llm_ms", sa.Integer, nullable=True),
        sa.Column("capabilities_ms", sa.Integer, nullable=True),
        sa.Column("total_ms", sa.Integer, nullable=True),
        sa.Column("prompt_version", sa.String(20), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.UniqueConstraint("claim_id", name="whatsapp_bot_turns_claim_id_key"),
    )
    op.create_index("ix_wa_turn_inbound", "whatsapp_bot_turns", ["inbound_message_id"])
    op.create_index("ix_wa_turn_tenant_created", "whatsapp_bot_turns", ["tenant_id", "created_at"])
    op.create_index("ix_wa_turn_created", "whatsapp_bot_turns", ["created_at"])
    _rls().enable_tenant_rls("whatsapp_bot_turns")

    op.add_column("ai_tool_calls", sa.Column("claim_id", UUID(as_uuid=True), nullable=True))
    op.add_column("ai_tool_calls", sa.Column("duration_ms", sa.Integer, nullable=True))
    op.add_column("ai_tool_calls", sa.Column("source", sa.String(8), nullable=True))
    op.add_column("ai_tool_calls", sa.Column("error_class", sa.String(32), nullable=True))
    op.create_index(
        "ix_ai_tool_calls_claim", "ai_tool_calls", ["claim_id"],
        postgresql_where=sa.text("claim_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_ai_tool_calls_claim", table_name="ai_tool_calls")
    op.drop_column("ai_tool_calls", "error_class")
    op.drop_column("ai_tool_calls", "source")
    op.drop_column("ai_tool_calls", "duration_ms")
    op.drop_column("ai_tool_calls", "claim_id")

    _rls().disable_tenant_rls("whatsapp_bot_turns")
    op.drop_table("whatsapp_bot_turns")

    t = "whatsapp_inbound_messages"
    op.drop_index("ix_wa_inbound_pending_age", table_name=t)
    op.drop_index("ix_wa_inbound_pending_sender", table_name=t)
    for col in ("provider_ts", "last_error_class", "next_attempt_at", "attempts",
                "lease_until", "claimed_at", "claim_id", "claim_version", "status"):
        op.drop_column(t, col)
