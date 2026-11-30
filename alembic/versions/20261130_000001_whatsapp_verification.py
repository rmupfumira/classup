"""WhatsApp number verification (F-02): users.whatsapp_verified_at + consent
columns, whatsapp_link_codes table, and the legacy verification rule.

Legacy rule: an existing user counts as verified (source LEGACY,
verified_at = their latest inbound message) only when
whatsapp_inbound_messages shows a non-system message from exactly their
saved WhatsApp number (same digits) in the last 90 days. Everyone else
starts unverified and has to connect from Profile → WhatsApp.

Revision ID: 20261130_000001
Revises: 20261128_000002
Create Date: 2026-11-30
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "20261130_000001"
down_revision = "20261128_000002"
branch_labels = None
depends_on = None


# Kept as a constant so tests can run the exact statement. Idempotent:
# only touches users with no verification yet.
LEGACY_VERIFY_SQL = """
UPDATE users AS u
SET whatsapp_verified_at = x.last_at,
    whatsapp_consent_at = COALESCE(u.whatsapp_consent_at, x.last_at),
    whatsapp_consent_source = 'LEGACY',
    whatsapp_consent_version = 'legacy'
FROM (
    SELECT u2.id AS user_id, max(m.created_at) AS last_at
    FROM users AS u2
    JOIN whatsapp_inbound_messages AS m
      ON regexp_replace(m.from_phone, '[^0-9]', '', 'g')
       = regexp_replace(u2.whatsapp_phone, '[^0-9]', '', 'g')
    WHERE u2.whatsapp_phone IS NOT NULL
      AND regexp_replace(u2.whatsapp_phone, '[^0-9]', '', 'g') <> ''
      AND u2.deleted_at IS NULL
      AND m.message_type <> 'system'
      AND m.created_at >= now() - interval '90 days'
    GROUP BY u2.id
) AS x
WHERE u.id = x.user_id
  AND u.whatsapp_verified_at IS NULL
"""


def upgrade() -> None:
    op.add_column("users", sa.Column(
        "whatsapp_verified_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("users", sa.Column(
        "whatsapp_consent_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("users", sa.Column(
        "whatsapp_consent_source", sa.String(20), nullable=True))
    op.add_column("users", sa.Column(
        "whatsapp_consent_version", sa.String(20), nullable=True))

    op.create_table(
        "whatsapp_link_codes",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", UUID(as_uuid=True),
                  sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("phone_digits", sa.String(20), nullable=False),
        sa.Column("code_hash", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("failed_attempts", sa.Integer(), nullable=False,
                  server_default=sa.text("0")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
    )
    op.create_index("ix_whatsapp_link_codes_tenant_id", "whatsapp_link_codes", ["tenant_id"])
    op.create_index(
        "idx_whatsapp_link_codes_phone_open", "whatsapp_link_codes", ["phone_digits"],
        postgresql_where=sa.text("used_at IS NULL"),
    )
    op.create_index(
        "idx_whatsapp_link_codes_user_created", "whatsapp_link_codes",
        ["user_id", "created_at"],
    )

    op.execute(LEGACY_VERIFY_SQL)


def downgrade() -> None:
    op.drop_index("idx_whatsapp_link_codes_user_created", table_name="whatsapp_link_codes")
    op.drop_index("idx_whatsapp_link_codes_phone_open", table_name="whatsapp_link_codes")
    op.drop_index("ix_whatsapp_link_codes_tenant_id", table_name="whatsapp_link_codes")
    op.drop_table("whatsapp_link_codes")
    op.drop_column("users", "whatsapp_consent_version")
    op.drop_column("users", "whatsapp_consent_source")
    op.drop_column("users", "whatsapp_consent_at")
    op.drop_column("users", "whatsapp_verified_at")
