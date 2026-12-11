"""Assessment phase 4: series, subject structures, submissions, comments.

docs/assessment-reporting-design.md §4.1 / §8. New tables (row-level security
on each): ``assessment_series``, ``subject_structures``,
``subject_submissions``, ``subject_comments``. New columns:
``exams.series_id`` (SET NULL), ``exam_subjects.component_kind``. No data
changes: existing exams stay stand-alone (series_id NULL).

Revision ID: 20261211_000401
Revises: 20261211_000301
Create Date: 2026-12-11
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "20261211_000401"
down_revision = "20261211_000301"
branch_labels = None
depends_on = None

TABLES = ("assessment_series", "subject_structures", "subject_submissions", "subject_comments")


def _rls():
    path = Path(__file__).with_name("20261202_000101_tenant_rls.py")
    spec = importlib.util.spec_from_file_location("m000101_rls", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _ts():
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
    ]


def _tenant():
    return sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id", ondelete="CASCADE"),
                     nullable=False, index=True)


def upgrade() -> None:
    op.create_table(
        "assessment_series",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        _tenant(),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("academic_year", sa.String(10), nullable=False),
        sa.Column("term", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False, server_default="END_OF_TERM"),
        sa.Column("grade_level_ids", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("counts_for_report", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("status", sa.String(10), nullable=False, server_default="DRAFT"),
        sa.Column("marks_open_on", sa.Date(), nullable=True),
        sa.Column("submission_deadline", sa.Date(), nullable=True),
        sa.Column("term_ends_on", sa.Date(), nullable=True),
        sa.Column("created_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        *_ts(),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("term BETWEEN 1 AND 4", name="ck_assessment_series_term"),
        sa.CheckConstraint("kind IN ('END_OF_TERM','MID_TERM','CONTINUOUS')", name="ck_assessment_series_kind"),
        sa.CheckConstraint("status IN ('DRAFT','OPEN','CLOSED')", name="ck_assessment_series_status"),
    )
    op.create_index(
        "uq_assessment_series_live", "assessment_series", ["tenant_id", "academic_year", "term", "name"],
        unique=True, postgresql_where=sa.text("deleted_at IS NULL"),
    )

    op.create_table(
        "subject_structures",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        _tenant(),
        sa.Column("series_id", UUID(as_uuid=True), sa.ForeignKey("assessment_series.id", ondelete="CASCADE"),
                  nullable=False, index=True),
        sa.Column("grade_level_id", UUID(as_uuid=True), sa.ForeignKey("grade_levels.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("subject_id", UUID(as_uuid=True), sa.ForeignKey("subjects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("components", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("aggregation", sa.String(10), nullable=False, server_default="SUM"),
        *_ts(),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("aggregation IN ('SUM','WEIGHTED')", name="ck_subject_structures_aggregation"),
    )
    op.create_index(
        "uq_subject_structures_live", "subject_structures", ["series_id", "grade_level_id", "subject_id"],
        unique=True, postgresql_where=sa.text("deleted_at IS NULL"),
    )

    op.create_table(
        "subject_submissions",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        _tenant(),
        sa.Column("exam_id", UUID(as_uuid=True), sa.ForeignKey("exams.id", ondelete="CASCADE"),
                  nullable=False, index=True),
        sa.Column("subject_id", UUID(as_uuid=True), sa.ForeignKey("subjects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("status", sa.String(10), nullable=False, server_default="DRAFT"),
        sa.Column("submitted_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decided_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("return_reason", sa.Text(), nullable=True),
        *_ts(),
        sa.UniqueConstraint("exam_id", "subject_id", name="uq_subject_submissions_exam_subject"),
        sa.CheckConstraint("status IN ('DRAFT','SUBMITTED','ACCEPTED','RETURNED')",
                           name="ck_subject_submissions_status"),
    )

    op.create_table(
        "subject_comments",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        _tenant(),
        sa.Column("exam_id", UUID(as_uuid=True), sa.ForeignKey("exams.id", ondelete="CASCADE"),
                  nullable=False, index=True),
        sa.Column("student_id", UUID(as_uuid=True), sa.ForeignKey("students.id", ondelete="CASCADE"), nullable=False),
        sa.Column("subject_id", UUID(as_uuid=True), sa.ForeignKey("subjects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("author_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        *_ts(),
        sa.UniqueConstraint("exam_id", "student_id", "subject_id", name="uq_subject_comments_exam_student_subject"),
    )

    op.add_column("exams", sa.Column(
        "series_id", UUID(as_uuid=True), sa.ForeignKey("assessment_series.id", ondelete="SET NULL"), nullable=True,
    ))
    op.create_index("ix_exams_series_id", "exams", ["series_id"])
    op.add_column("exam_subjects", sa.Column("component_kind", sa.String(20), nullable=True))

    rls = _rls()
    for table in TABLES:
        rls.enable_tenant_rls(table)


def downgrade() -> None:
    rls = _rls()
    for table in TABLES:
        rls.disable_tenant_rls(table)
    op.drop_column("exam_subjects", "component_kind")
    op.drop_index("ix_exams_series_id", table_name="exams")
    op.drop_column("exams", "series_id")
    op.drop_table("subject_comments")
    op.drop_table("subject_submissions")
    op.drop_index("uq_subject_structures_live", table_name="subject_structures")
    op.drop_table("subject_structures")
    op.drop_index("uq_assessment_series_live", table_name="assessment_series")
    op.drop_table("assessment_series")
