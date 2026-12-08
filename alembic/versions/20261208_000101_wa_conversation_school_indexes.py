"""Indexes for the super admin WhatsApp conversations page, which is now
always filtered by school.

* ``whatsapp_inbound_messages (tenant_id, from_phone, created_at)``
* ``whatsapp_outbound_messages (tenant_id, to_phone, created_at)``

One school's threads are read by school, grouped by phone and ordered by
time, so the page's cost follows that school's traffic rather than the
whole platform's. Built ``CONCURRENTLY`` (tables stay writable) with
``IF NOT EXISTS`` so a re-run is a no-op; an interrupted build can leave an
INVALID index: drop it by hand and re-run. Downgrade drops them.

Revision ID: 20261208_000101
Revises: 20261206_000301
Create Date: 2026-12-08
"""

from alembic import op

revision = "20261208_000101"
down_revision = "20261206_000301"
branch_labels = None
depends_on = None

INDEXES = (
    ("ix_wa_inbound_tenant_phone_created", "whatsapp_inbound_messages",
     "(tenant_id, from_phone, created_at)"),
    ("ix_wa_outbound_tenant_phone_created", "whatsapp_outbound_messages",
     "(tenant_id, to_phone, created_at)"),
)


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for name, table, columns in INDEXES:
            op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {table} {columns}")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for name, _table, _columns in reversed(INDEXES):
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
