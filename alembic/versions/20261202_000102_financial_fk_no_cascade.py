"""Financial rows never vanish through a cascading delete (F-20).

``billing_invoices`` and ``billing_payments`` were ON DELETE CASCADE from
``students`` and ``users``, payments cascaded from their invoice, and
``platform_invoices`` cascaded from ``tenant_subscriptions``. One hard
delete of a student, user, invoice or subscription silently took the
money records with it.

These FKs become NO ACTION: a direct delete of the parent row is refused
while financial rows point at it (the app soft-deletes invoices and
payments, and refuses to purge a student who has any). NO ACTION rather
than RESTRICT because the check runs at the end of the statement, so the
deliberate whole-school purge (``DELETE FROM tenants`` cascading through
every ``tenant_id``) still works. Invoice line items keep CASCADE: they
are part of the invoice row, which is itself protected.

Revision ID: 20261202_000102
Revises: 20261202_000101
Create Date: 2026-12-02
"""

from __future__ import annotations

from alembic import op

revision = "20261202_000102"
down_revision = "20261202_000101"
branch_labels = None
depends_on = None

# (table, constraint, column, referenced table)
FKS = (
    ("billing_invoices", "billing_invoices_student_id_fkey", "student_id", "students"),
    ("billing_invoices", "billing_invoices_created_by_fkey", "created_by", "users"),
    ("billing_payments", "billing_payments_invoice_id_fkey", "invoice_id", "billing_invoices"),
    ("billing_payments", "billing_payments_student_id_fkey", "student_id", "students"),
    ("billing_payments", "billing_payments_recorded_by_fkey", "recorded_by", "users"),
    ("platform_invoices", "platform_invoices_subscription_id_fkey", "subscription_id",
     "tenant_subscriptions"),
)


def _set(ondelete: str) -> None:
    for table, name, column, ref in FKS:
        op.drop_constraint(name, table, type_="foreignkey")
        op.create_foreign_key(
            name, table, ref, [column], ["id"], ondelete=ondelete,
        )


def upgrade() -> None:
    _set("NO ACTION")


def downgrade() -> None:
    _set("CASCADE")
