"""Accounting: every transaction is in its bank account's currency.

Transactions used to be saved with the column default (USD) whatever
their bank held, so reports labelled them wrongly. Copy each bank's
currency onto its transactions. Amounts are not touched.

Revision ID: 20261126_000002
Revises: 20261126_000001
Create Date: 2026-11-26
"""

from alembic import op

revision = "20261126_000002"
down_revision = "20261126_000001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        UPDATE accounting_transactions AS t
        SET currency = b.currency
        FROM bank_accounts AS b
        WHERE b.id = t.bank_account_id
          AND t.currency IS DISTINCT FROM b.currency
    """)


def downgrade() -> None:
    # The old values were the column default, not real data: nothing to restore.
    pass
