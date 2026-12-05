"""School-finance phase 2: fee structures.

- billing_fee_categories (school-configurable grouping, optional income
  category for accounting), seeded per school on first use, not here;
- billing_fee_items: category, grade scope, effective dates, optional flag,
  overrides_fee_item_id (a grade/class amount that replaces a school-wide fee);
- billing_fee_assignments: per-learner override / exemption / opt-in;
- billing_fee_adjustments: discounts, bursaries, scholarships, sibling and
  staff discounts;
- billing_invoice_items: tenant_id + student_id (backfilled from the
  invoice; closes the row-level-security gap), line_type, period_key
  (one charge per learner per fee per period) and adjustment_id.

Additive only; existing rows keep working (period_key NULL = not guarded).

Revision ID: 20261205_000301
Revises: 20261205_000201
Create Date: 2026-12-05
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "20261205_000301"
down_revision = "20261205_000201"
branch_labels = None
depends_on = None

NEW_TENANT_TABLES = (
    "billing_fee_categories",
    "billing_fee_assignments",
    "billing_fee_adjustments",
    "billing_invoice_items",
)


def _rls():
    path = Path(__file__).with_name("20261202_000101_tenant_rls.py")
    spec = importlib.util.spec_from_file_location("m000101_rls", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _tenant_cols():
    return [
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", UUID(as_uuid=True),
                  sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    ]


def upgrade() -> None:
    op.create_table(
        "billing_fee_categories",
        *_tenant_cols(),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("description", sa.Text, nullable=True),
        sa.Column("income_account_id", UUID(as_uuid=True),
                  sa.ForeignKey("chart_accounts.id", ondelete="SET NULL"), nullable=True),
        sa.Column("display_order", sa.Integer, nullable=False, server_default="0"),
        sa.Column("is_active", sa.Boolean, nullable=False, server_default=sa.text("true")),
    )
    op.create_index(
        "uq_billing_fee_categories_name", "billing_fee_categories",
        ["tenant_id", sa.text("lower(name)")], unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )

    op.add_column("billing_fee_items", sa.Column(
        "category_id", UUID(as_uuid=True),
        sa.ForeignKey("billing_fee_categories.id", ondelete="SET NULL"), nullable=True))
    op.add_column("billing_fee_items", sa.Column(
        "grade_level_id", UUID(as_uuid=True),
        sa.ForeignKey("grade_levels.id", ondelete="SET NULL"), nullable=True))
    op.add_column("billing_fee_items", sa.Column("effective_from", sa.Date, nullable=True))
    op.add_column("billing_fee_items", sa.Column("effective_to", sa.Date, nullable=True))
    op.add_column("billing_fee_items", sa.Column(
        "is_optional", sa.Boolean, nullable=False, server_default=sa.text("false")))
    op.add_column("billing_fee_items", sa.Column(
        "overrides_fee_item_id", UUID(as_uuid=True),
        sa.ForeignKey("billing_fee_items.id", ondelete="SET NULL"), nullable=True))

    op.create_table(
        "billing_fee_assignments",
        *_tenant_cols(),
        sa.Column("student_id", UUID(as_uuid=True),
                  sa.ForeignKey("students.id", ondelete="NO ACTION"), nullable=False, index=True),
        sa.Column("fee_item_id", UUID(as_uuid=True),
                  sa.ForeignKey("billing_fee_items.id", ondelete="NO ACTION"), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=True),
        sa.Column("effective_from", sa.Date, nullable=True),
        sa.Column("effective_to", sa.Date, nullable=True),
        sa.Column("reason", sa.Text, nullable=True),
        sa.Column("created_by", UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
    )
    op.create_index(
        "uq_billing_fee_assignments_student_fee", "billing_fee_assignments",
        ["tenant_id", "student_id", "fee_item_id"], unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )

    op.create_table(
        "billing_fee_adjustments",
        *_tenant_cols(),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("method", sa.String(10), nullable=False),
        sa.Column("value", sa.Numeric(12, 2), nullable=False),
        sa.Column("scope", sa.String(10), nullable=False, server_default="ALL"),
        sa.Column("grade_level_id", UUID(as_uuid=True),
                  sa.ForeignKey("grade_levels.id", ondelete="SET NULL"), nullable=True),
        sa.Column("class_id", UUID(as_uuid=True),
                  sa.ForeignKey("school_classes.id", ondelete="SET NULL"), nullable=True),
        sa.Column("student_id", UUID(as_uuid=True),
                  sa.ForeignKey("students.id", ondelete="NO ACTION"), nullable=True),
        sa.Column("fee_item_id", UUID(as_uuid=True),
                  sa.ForeignKey("billing_fee_items.id", ondelete="SET NULL"), nullable=True),
        sa.Column("category_id", UUID(as_uuid=True),
                  sa.ForeignKey("billing_fee_categories.id", ondelete="SET NULL"), nullable=True),
        sa.Column("sibling_position", sa.Integer, nullable=True),
        sa.Column("effective_from", sa.Date, nullable=True),
        sa.Column("effective_to", sa.Date, nullable=True),
        sa.Column("is_active", sa.Boolean, nullable=False, server_default=sa.text("true")),
        sa.Column("notes", sa.Text, nullable=True),
    )
    op.create_index("ix_billing_fee_adjustments_tenant_active", "billing_fee_adjustments",
                    ["tenant_id"], postgresql_where=sa.text("deleted_at IS NULL AND is_active"))

    op.add_column("billing_invoice_items", sa.Column(
        "tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=True))
    op.add_column("billing_invoice_items", sa.Column("student_id", UUID(as_uuid=True), nullable=True))
    op.add_column("billing_invoice_items", sa.Column(
        "line_type", sa.String(20), nullable=False, server_default="FEE"))
    op.add_column("billing_invoice_items", sa.Column("period_key", sa.String(40), nullable=True))
    op.add_column("billing_invoice_items", sa.Column(
        "adjustment_id", UUID(as_uuid=True),
        sa.ForeignKey("billing_fee_adjustments.id", ondelete="SET NULL"), nullable=True))
    op.execute(
        "UPDATE billing_invoice_items i SET tenant_id = v.tenant_id, student_id = v.student_id "
        "FROM billing_invoices v WHERE v.id = i.invoice_id AND i.tenant_id IS NULL"
    )
    op.create_index("ix_billing_invoice_items_tenant_id", "billing_invoice_items", ["tenant_id"])
    op.create_index(
        "uq_billing_invoice_items_period", "billing_invoice_items",
        ["tenant_id", "student_id", "fee_item_id", "period_key"], unique=True,
        postgresql_where=sa.text("period_key IS NOT NULL AND line_type = 'FEE'"),
    )

    rls = _rls()
    for table in NEW_TENANT_TABLES:
        rls.enable_tenant_rls(table)


def downgrade() -> None:
    rls = _rls()
    for table in NEW_TENANT_TABLES:
        rls.disable_tenant_rls(table)
    op.drop_index("uq_billing_invoice_items_period", table_name="billing_invoice_items")
    op.drop_index("ix_billing_invoice_items_tenant_id", table_name="billing_invoice_items")
    for col in ("adjustment_id", "period_key", "line_type", "student_id", "tenant_id"):
        op.drop_column("billing_invoice_items", col)
    op.drop_table("billing_fee_adjustments")
    op.drop_table("billing_fee_assignments")
    for col in ("overrides_fee_item_id", "is_optional", "effective_to", "effective_from", "grade_level_id", "category_id"):
        op.drop_column("billing_fee_items", col)
    op.drop_table("billing_fee_categories")
