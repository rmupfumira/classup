"""Assessment phase 2: staff responsibilities + admission numbers.

docs/assessment-reporting-design.md §3 / §8. Adds ``staff_responsibilities``
(head / deputy head, row-level security) and ``students.admission_number``
(unique per school among live learners). No existing data changes: who may
mark a subject is computed (assessment_access), so no assignment backfill
is needed.

Revision ID: 20261211_000201
Revises: 20261211_000101
Create Date: 2026-12-11
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "20261211_000201"
down_revision = "20261211_000101"
branch_labels = None
depends_on = None


def _rls():
    path = Path(__file__).with_name("20261202_000101_tenant_rls.py")
    spec = importlib.util.spec_from_file_location("m000101_rls", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def upgrade() -> None:
    op.create_table(
        "staff_responsibilities",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", UUID(as_uuid=True),
                  sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("responsibility", sa.String(20), nullable=False),
        sa.Column("assigned_by", UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("responsibility IN ('HEAD','DEPUTY_HEAD')",
                           name="ck_staff_responsibilities_kind"),
    )
    op.create_index("ix_staff_responsibilities_tenant_id", "staff_responsibilities", ["tenant_id"])
    op.create_index("ix_staff_responsibilities_user_id", "staff_responsibilities", ["user_id"])
    op.create_index(
        "uq_staff_responsibilities_live", "staff_responsibilities",
        ["tenant_id", "user_id", "responsibility"], unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    _rls().enable_tenant_rls("staff_responsibilities")

    op.add_column("students", sa.Column("admission_number", sa.String(50), nullable=True))
    op.create_index(
        "uq_students_admission_number", "students", ["tenant_id", "admission_number"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL AND admission_number IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_students_admission_number", table_name="students")
    op.drop_column("students", "admission_number")
    _rls().disable_tenant_rls("staff_responsibilities")
    op.drop_table("staff_responsibilities")
