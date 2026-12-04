"""Perf A8: indexes for the inbox, invoice / payment lists, announcement
banners and WhatsApp history (docs/perf/caching-and-data-access-2026-12-05.md §4).

* ``message_recipients (user_id, message_id)`` — a user's inbox and unread
  badge (the existing unique index leads with message_id).
* ``billing_invoices (tenant_id, created_at DESC) WHERE deleted_at IS NULL``
  and the same on ``billing_payments`` — the newest-first lists.
* ``announcement_dismissals (user_id, announcement_id)`` — "which banners
  has this user dismissed" (the unique constraint leads with announcement_id).
* ``whatsapp_bot_turns (tenant_id, user_id, created_at DESC)`` — one
  parent's conversation history.

Built with ``CREATE INDEX CONCURRENTLY`` so the tables stay writable while
they build; that can't run inside a transaction, hence the autocommit
block. ``IF NOT EXISTS`` makes a re-run after an interrupted build a no-op
(an interrupted concurrent build can leave an INVALID index behind: drop it
by hand and re-run). Downgrade drops them the same way.

Revision ID: 20261205_000201
Revises: 20261205_000101
Create Date: 2026-12-05
"""

from alembic import op

revision = "20261205_000201"
down_revision = "20261205_000101"
branch_labels = None
depends_on = None

INDEXES = (
    ("ix_message_recipients_user_message", "message_recipients",
     "(user_id, message_id)", ""),
    ("ix_billing_invoices_tenant_created", "billing_invoices",
     "(tenant_id, created_at DESC)", " WHERE deleted_at IS NULL"),
    ("ix_billing_payments_tenant_created", "billing_payments",
     "(tenant_id, created_at DESC)", " WHERE deleted_at IS NULL"),
    ("ix_announcement_dismissals_user", "announcement_dismissals",
     "(user_id, announcement_id)", ""),
    ("ix_wa_turns_tenant_user_created", "whatsapp_bot_turns",
     "(tenant_id, user_id, created_at DESC)", ""),
)


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for name, table, columns, where in INDEXES:
            op.execute(
                f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {table} {columns}{where}"
            )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for name, _table, _columns, _where in reversed(INDEXES):
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
