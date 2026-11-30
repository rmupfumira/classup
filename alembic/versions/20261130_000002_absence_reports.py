"""Parent multi-day absence reports (P-ATT-03).

New ``absence_reports`` table; ``attendance_records.absence_report_id``
and ``attendance_records.parent_reason`` so the parent's reason lives
apart from the staff-only register note (N-05).

Revision ID: 20261130_000002
Revises: 20261130_000001
Create Date: 2026-11-30
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261130_000002"
down_revision = "20261130_000001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "absence_reports",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("student_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("students.id", ondelete="CASCADE"), nullable=False),
        sa.Column("reported_by", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("end_date", sa.Date(), nullable=False),
        sa.Column("reason_code", sa.String(20), nullable=False, server_default="OTHER"),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="ACTIVE"),
        sa.Column("withdrawn_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
    )
    op.create_index(
        "idx_absence_reports_tenant_student_start", "absence_reports",
        ["tenant_id", "student_id", "start_date"],
    )
    op.add_column("attendance_records", sa.Column(
        "absence_report_id", postgresql.UUID(as_uuid=True),
        sa.ForeignKey("absence_reports.id", ondelete="SET NULL",
                      name="fk_attendance_records_absence_report_id"),
        nullable=True,
    ))
    op.add_column("attendance_records", sa.Column("parent_reason", sa.String(20), nullable=True))


def downgrade() -> None:
    op.drop_column("attendance_records", "parent_reason")
    op.drop_constraint(
        "fk_attendance_records_absence_report_id", "attendance_records", type_="foreignkey")
    op.drop_column("attendance_records", "absence_report_id")
    op.drop_index("idx_absence_reports_tenant_student_start", table_name="absence_reports")
    op.drop_table("absence_reports")
