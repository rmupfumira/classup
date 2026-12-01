"""Payment integrity (audit F-03, F-06, F-07).

- ``payment_events``: one row per processed gateway payment event,
  UNIQUE(provider, event_key) — the dedupe boundary for Paystack, Yoco
  and Paynow subscription payments.
- ``billing_payments.idempotency_key`` + partial UNIQUE(tenant_id,
  idempotency_key) so a double-submitted fee payment returns the original.
- partial UNIQUE(tenant_id, reference_number) on live payments. Existing
  duplicates are kept but renamed: every live duplicate after the oldest
  gets `` [dup-N]`` appended to its reference (blank references become
  NULL first). No payment row is removed or changed in amount.
- ``billing_invoice_counters`` (tenant, year) -> last INV-YYYY-NNNN number,
  seeded from the highest existing number.

Revision ID: 20261201_000001
Revises: 20261130_000002
Create Date: 2026-12-01
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261201_000001"
down_revision = "20261130_000002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ── Gateway payment events (F-03) ──────────────────────────────
    op.create_table(
        "payment_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("provider", sa.String(30), nullable=False),
        sa.Column("event_key", sa.String(255), nullable=False),
        sa.Column("event_type", sa.String(50), nullable=True),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=True),
        sa.Column("platform_invoice_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("platform_invoices.id", ondelete="SET NULL"), nullable=True),
        sa.Column("amount", sa.Numeric(12, 2), nullable=True),
        sa.Column("currency", sa.String(3), nullable=True),
        sa.Column("payload_hash", sa.String(64), nullable=True),
        sa.Column("outcome", sa.String(20), nullable=False, server_default="IGNORED"),
        sa.Column("detail", sa.Text(), nullable=True),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
    )
    op.create_index("uq_payment_events_provider_key", "payment_events",
                    ["provider", "event_key"], unique=True)
    op.create_index("idx_payment_events_tenant", "payment_events", ["tenant_id"])

    # ── Fee payments (F-06) ────────────────────────────────────────
    op.add_column("billing_payments",
                  sa.Column("idempotency_key", postgresql.UUID(as_uuid=True), nullable=True))
    op.create_index(
        "uq_billing_payments_idempotency_key", "billing_payments",
        ["tenant_id", "idempotency_key"], unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )

    op.execute(
        "UPDATE billing_payments SET reference_number = NULL "
        "WHERE reference_number IS NOT NULL AND btrim(reference_number) = ''"
    )
    # Keep the oldest live payment's reference; rename later duplicates.
    op.execute(
        """
        WITH ranked AS (
            SELECT id,
                   row_number() OVER (
                       PARTITION BY tenant_id, reference_number
                       ORDER BY created_at, id
                   ) AS rn
            FROM billing_payments
            WHERE reference_number IS NOT NULL AND deleted_at IS NULL
        )
        UPDATE billing_payments p
        SET reference_number = left(p.reference_number, 85) || ' [dup-' || r.rn || ']'
        FROM ranked r
        WHERE p.id = r.id AND r.rn > 1
        """
    )
    op.create_index(
        "uq_billing_payments_reference", "billing_payments",
        ["tenant_id", "reference_number"], unique=True,
        postgresql_where=sa.text("reference_number IS NOT NULL AND deleted_at IS NULL"),
    )

    # ── Invoice number counters (F-07) ─────────────────────────────
    op.create_table(
        "billing_invoice_counters",
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("year", sa.Integer(), primary_key=True),
        sa.Column("last_number", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
    )
    op.execute(
        r"""
        INSERT INTO billing_invoice_counters (tenant_id, year, last_number)
        SELECT tenant_id,
               substring(invoice_number from '^INV-([0-9]{4})-[0-9]+$')::int,
               max(substring(invoice_number from '^INV-[0-9]{4}-([0-9]+)$')::int)
        FROM billing_invoices
        WHERE invoice_number ~ '^INV-[0-9]{4}-[0-9]{1,9}$'
        GROUP BY 1, 2
        """
    )


def downgrade() -> None:
    op.drop_table("billing_invoice_counters")
    op.drop_index("uq_billing_payments_reference", table_name="billing_payments")
    op.drop_index("uq_billing_payments_idempotency_key", table_name="billing_payments")
    op.drop_column("billing_payments", "idempotency_key")
    op.drop_index("idx_payment_events_tenant", table_name="payment_events")
    op.drop_index("uq_payment_events_provider_key", table_name="payment_events")
    op.drop_table("payment_events")
