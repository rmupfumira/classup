"""School-finance phase 5: payments, credits, refunds.

- billing_payment_allocations: a payment split over one or more invoices;
  what is not matched is the learner's account credit;
- billing_credit_notes (CN-YYYY-NNNN per school, numbered from
  billing_number_counters) and billing_refunds;
- billing_payments: invoice_id nullable (a payment can arrive before it
  is matched to an invoice) + reversed_at / reversal_reason / reversed_by;
- billing_invoices.amount_credited; billing_fee_items.income_account_id;
- accounting_transactions: one payment may now have several rows (one per
  income category, counter-entries for later matching and reversals), so
  the unique key on billing_payment_id goes; + billing_refund_id (unique)
  and billing_event;
- system account 4950 "Fee refunds" (contra-income) for every school that
  has a chart of accounts.

Data: every existing payment gets one allocation row for the invoice it
was recorded against (a removed payment's row is released with it), so
invoice amount_paid and balance stay exactly as they were. Matches on an
invoice that was already cancelled (or deleted) are then released, so
that money reads as the learner's account credit, as a cancel does from
now on (staff balances already counted it so). Existing auto-linked
accounting rows are marked billing_event = 'PAYMENT'.

Downgrade: the new tables and columns go. Books stay as they are: extra
accounting rows of a payment lose their billing link (they stay as plain
entries) so the old one-row-per-payment key can come back, and refund
rows stay as plain money-out entries. Reversed payments are marked
removed (deleted_at), the old meaning. A payment that was never matched
to an invoice gets its first allocation's invoice; if any payment still
has no invoice the downgrade stops (match or remove it first) rather
than lose money.

Revision ID: 20261206_000201
Revises: 20261206_000101
Create Date: 2026-12-06
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "20261206_000201"
down_revision = "20261206_000101"
branch_labels = None
depends_on = None

NEW_TENANT_TABLES = (
    "billing_payment_allocations", "billing_credit_notes", "billing_refunds",
    "billing_number_counters",
)


# One allocation per existing payment, for the invoice it was recorded
# against; a removed payment's allocation is released with it. Re-runnable
# (a payment that already has an allocation is skipped). ``{extra}`` lets
# the migration test narrow it to one school.
BACKFILL_ALLOCATIONS_SQL = """
    INSERT INTO billing_payment_allocations
        (id, tenant_id, payment_id, invoice_id, student_id, amount, source,
         allocated_by, release_reason, created_at, updated_at, deleted_at)
    SELECT gen_random_uuid(), p.tenant_id, p.id, p.invoice_id, p.student_id, p.amount,
           'MIGRATION', p.recorded_by,
           CASE WHEN p.deleted_at IS NOT NULL THEN 'Payment removed' END,
           p.created_at, now(), p.deleted_at
    FROM billing_payments p
    WHERE p.invoice_id IS NOT NULL AND p.amount > 0
      AND NOT EXISTS (SELECT 1 FROM billing_payment_allocations a WHERE a.payment_id = p.id)
      {extra}
"""

# Money matched to an invoice that was cancelled (or deleted) before this
# phase stays on record as a released match: like a cancel from now on, it
# is the learner's account credit (staff balances already counted it as
# credit). Stored invoice figures are not touched.
RELEASE_CANCELLED_SQL = """
    UPDATE billing_payment_allocations a
    SET deleted_at = now(), updated_at = now(),
        release_reason = 'Invoice cancelled before payments were matched to invoices'
    FROM billing_invoices i
    WHERE a.invoice_id = i.id AND a.deleted_at IS NULL AND a.source = 'MIGRATION'
      AND (i.status = 'CANCELLED' OR i.deleted_at IS NOT NULL)
      {extra}
"""


def _rls():
    path = Path(__file__).with_name("20261202_000101_tenant_rls.py")
    spec = importlib.util.spec_from_file_location("m000101_rls", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    ]


def _tenant_fk() -> sa.Column:
    return sa.Column("tenant_id", UUID(as_uuid=True),
                     sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)


def upgrade() -> None:
    # --- existing tables -------------------------------------------------
    op.alter_column("billing_payments", "invoice_id", nullable=True)
    op.add_column("billing_payments", sa.Column("reversed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("billing_payments", sa.Column("reversal_reason", sa.Text, nullable=True))
    op.add_column("billing_payments", sa.Column(
        "reversed_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="NO ACTION"),
        nullable=True))
    op.add_column("billing_invoices", sa.Column(
        "amount_credited", sa.Numeric(12, 2), nullable=False, server_default=sa.text("0")))
    op.add_column("billing_fee_items", sa.Column(
        "income_account_id", UUID(as_uuid=True),
        sa.ForeignKey("chart_accounts.id", ondelete="SET NULL"), nullable=True))

    # --- new tables --------------------------------------------------------
    op.create_table(
        "billing_payment_allocations",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        _tenant_fk(),
        sa.Column("payment_id", UUID(as_uuid=True),
                  sa.ForeignKey("billing_payments.id", ondelete="NO ACTION"), nullable=False),
        sa.Column("invoice_id", UUID(as_uuid=True),
                  sa.ForeignKey("billing_invoices.id", ondelete="NO ACTION"), nullable=False),
        sa.Column("student_id", UUID(as_uuid=True),
                  sa.ForeignKey("students.id", ondelete="NO ACTION"), nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("source", sa.String(20), nullable=False, server_default="PAYMENT"),
        sa.Column("allocated_by", UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("release_reason", sa.String(200), nullable=True),
        *_timestamps(),
        sa.CheckConstraint("amount > 0", name="ck_billing_payment_allocations_positive"),
    )
    for name, col in (("payment", "payment_id"), ("invoice", "invoice_id"), ("student", "student_id")):
        op.create_index(f"ix_billing_payment_allocations_{name}", "billing_payment_allocations",
                        ["tenant_id", col], postgresql_where=sa.text("deleted_at IS NULL"))

    op.create_table(
        "billing_credit_notes",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        _tenant_fk(),
        sa.Column("credit_note_number", sa.String(30), nullable=False),
        sa.Column("invoice_id", UUID(as_uuid=True),
                  sa.ForeignKey("billing_invoices.id", ondelete="NO ACTION"), nullable=False),
        sa.Column("student_id", UUID(as_uuid=True),
                  sa.ForeignKey("students.id", ondelete="NO ACTION"), nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("reason", sa.Text, nullable=False),
        sa.Column("issued_on", sa.Date, nullable=False),
        sa.Column("issued_by", UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="NO ACTION"), nullable=False),
        *_timestamps(),
        sa.CheckConstraint("amount > 0", name="ck_billing_credit_notes_positive"),
    )
    op.create_index("uq_billing_credit_notes_number", "billing_credit_notes",
                    ["tenant_id", "credit_note_number"], unique=True)
    for name, col in (("invoice", "invoice_id"), ("student", "student_id")):
        op.create_index(f"ix_billing_credit_notes_{name}", "billing_credit_notes",
                        ["tenant_id", col], postgresql_where=sa.text("deleted_at IS NULL"))

    op.create_table(
        "billing_refunds",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        _tenant_fk(),
        sa.Column("student_id", UUID(as_uuid=True),
                  sa.ForeignKey("students.id", ondelete="NO ACTION"), nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("payment_method", sa.String(30), nullable=False, server_default="EFT"),
        sa.Column("reference_number", sa.String(100), nullable=True),
        sa.Column("refund_date", sa.Date, nullable=False),
        sa.Column("reason", sa.Text, nullable=False),
        sa.Column("refunded_by", UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="NO ACTION"), nullable=False),
        sa.Column("idempotency_key", UUID(as_uuid=True), nullable=True),
        *_timestamps(),
        sa.CheckConstraint("amount > 0", name="ck_billing_refunds_positive"),
    )
    op.create_index("ix_billing_refunds_student", "billing_refunds", ["tenant_id", "student_id"],
                    postgresql_where=sa.text("deleted_at IS NULL"))
    op.create_index("uq_billing_refunds_idempotency_key", "billing_refunds",
                    ["tenant_id", "idempotency_key"], unique=True,
                    postgresql_where=sa.text("idempotency_key IS NOT NULL"))

    op.create_table(
        "billing_number_counters",
        sa.Column("tenant_id", UUID(as_uuid=True),
                  sa.ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("prefix", sa.String(10), primary_key=True),
        sa.Column("year", sa.Integer, primary_key=True),
        sa.Column("last_number", sa.Integer, nullable=False, server_default="0"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
    )

    rls = _rls()
    for table in NEW_TENANT_TABLES:
        rls.enable_tenant_rls(table)

    # --- accounting -------------------------------------------------------
    op.drop_constraint("uq_accounting_tx_billing_payment", "accounting_transactions", type_="unique")
    op.add_column("accounting_transactions", sa.Column(
        "billing_refund_id", UUID(as_uuid=True),
        sa.ForeignKey("billing_refunds.id", ondelete="SET NULL"), nullable=True))
    op.create_unique_constraint("uq_accounting_tx_billing_refund", "accounting_transactions",
                                ["billing_refund_id"])
    op.add_column("accounting_transactions", sa.Column("billing_event", sa.String(20), nullable=True))
    op.execute("UPDATE accounting_transactions SET billing_event = 'PAYMENT' "
               "WHERE billing_payment_id IS NOT NULL")

    # 4950 Fee refunds (contra-income, system) for every school with a chart.
    op.execute(
        """
        INSERT INTO chart_accounts (id, tenant_id, code, name, type, description, is_active,
                                    is_system, invoice_only, display_order, created_at, updated_at)
        SELECT gen_random_uuid(), t.tenant_id, '4950', 'Fee refunds', 'INCOME',
               'School fees paid back to families. Reduces fee income.',
               true, true, true, t.next_order, now(), now()
        FROM (
            SELECT tenant_id, COALESCE(MAX(display_order), 0) + 1 AS next_order
            FROM chart_accounts GROUP BY tenant_id
        ) t
        WHERE NOT EXISTS (
            SELECT 1 FROM chart_accounts c WHERE c.tenant_id = t.tenant_id AND c.code = '4950'
        )
        """
    )

    # --- data: one allocation per existing payment -------------------------
    op.execute(BACKFILL_ALLOCATIONS_SQL.format(extra=""))
    op.execute(RELEASE_CANCELLED_SQL.format(extra=""))


def downgrade() -> None:
    bind = op.get_bind()
    # Unmatched payments: their first allocation's invoice, else stop.
    op.execute(
        """
        UPDATE billing_payments p SET invoice_id = a.invoice_id
        FROM (
            SELECT DISTINCT ON (payment_id) payment_id, invoice_id
            FROM billing_payment_allocations ORDER BY payment_id, created_at
        ) a
        WHERE p.invoice_id IS NULL AND a.payment_id = p.id
        """
    )
    left = bind.execute(sa.text(
        "SELECT count(*) FROM billing_payments WHERE invoice_id IS NULL AND deleted_at IS NULL"
    )).scalar()
    if left:
        raise RuntimeError(
            f"{left} payment(s) are not matched to any invoice. Match them to an invoice "
            "(or remove them) before downgrading below 20261206_000201."
        )
    # A removed payment that never had an invoice: nothing older code can show.
    op.execute("DELETE FROM accounting_transactions WHERE billing_payment_id IN ("
               "SELECT id FROM billing_payments WHERE invoice_id IS NULL)")
    op.execute("DELETE FROM billing_payments WHERE invoice_id IS NULL")
    # Reversed payments become removed payments (the old meaning).
    op.execute("UPDATE billing_payments SET deleted_at = reversed_at "
               "WHERE reversed_at IS NOT NULL AND deleted_at IS NULL")

    # Accounting: keep the books, restore one billing link per payment.
    op.execute(
        """
        UPDATE accounting_transactions t SET billing_payment_id = NULL
        WHERE t.billing_payment_id IS NOT NULL AND t.id <> (
            SELECT t2.id FROM accounting_transactions t2
            WHERE t2.billing_payment_id = t.billing_payment_id
            ORDER BY (COALESCE(t2.billing_event, '') = 'PAYMENT') DESC, t2.created_at, t2.id
            LIMIT 1
        )
        """
    )
    op.drop_column("accounting_transactions", "billing_event")
    op.drop_constraint("uq_accounting_tx_billing_refund", "accounting_transactions", type_="unique")
    op.drop_column("accounting_transactions", "billing_refund_id")
    op.create_unique_constraint("uq_accounting_tx_billing_payment", "accounting_transactions",
                                ["billing_payment_id"])

    rls = _rls()
    for table in NEW_TENANT_TABLES:
        rls.disable_tenant_rls(table)
    op.drop_table("billing_number_counters")
    op.drop_index("uq_billing_refunds_idempotency_key", table_name="billing_refunds")
    op.drop_index("ix_billing_refunds_student", table_name="billing_refunds")
    op.drop_table("billing_refunds")
    for name in ("invoice", "student"):
        op.drop_index(f"ix_billing_credit_notes_{name}", table_name="billing_credit_notes")
    op.drop_index("uq_billing_credit_notes_number", table_name="billing_credit_notes")
    op.drop_table("billing_credit_notes")
    for name in ("payment", "invoice", "student"):
        op.drop_index(f"ix_billing_payment_allocations_{name}", table_name="billing_payment_allocations")
    op.drop_table("billing_payment_allocations")

    # 4950 stays when it carries entries (system accounts are not deletable
    # in older code either); an unused one goes.
    op.execute(
        "DELETE FROM chart_accounts c WHERE c.code = '4950' AND c.is_system "
        "AND NOT EXISTS (SELECT 1 FROM accounting_transactions t WHERE t.account_id = c.id)"
    )
    op.drop_column("billing_fee_items", "income_account_id")
    op.drop_column("billing_invoices", "amount_credited")
    op.drop_column("billing_payments", "reversed_by")
    op.drop_column("billing_payments", "reversal_reason")
    op.drop_column("billing_payments", "reversed_at")
    op.alter_column("billing_payments", "invoice_id", nullable=False)
