"""Assessment phase 6: term report cards.

docs/assessment-reporting-design.md §6 / §8. New tables (row-level security
on each): ``report_cards`` (one per learner × series: lifecycle, class
teacher remark, head comment, extras, exceptions, published snapshot) and
``report_card_versions`` (frozen published copies). No data changes:
template report cards (``daily_reports``) are untouched.

Revision ID: 20261211_000601
Revises: 20261211_000501
Create Date: 2026-12-11
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "20261211_000601"
down_revision = "20261211_000501"
branch_labels = None
depends_on = None

TABLES = ("report_cards", "report_card_versions")


def _rls():
    path = Path(__file__).with_name("20261202_000101_tenant_rls.py")
    spec = importlib.util.spec_from_file_location("m000101_rls", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _user(name):
    return sa.Column(name, UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)


def upgrade() -> None:
    op.create_table(
        "report_cards",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id", ondelete="CASCADE"),
                  nullable=False, index=True),
        sa.Column("series_id", UUID(as_uuid=True), sa.ForeignKey("assessment_series.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("exam_id", UUID(as_uuid=True), sa.ForeignKey("exams.id", ondelete="CASCADE"), nullable=False),
        sa.Column("class_id", UUID(as_uuid=True), sa.ForeignKey("school_classes.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("student_id", UUID(as_uuid=True), sa.ForeignKey("students.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="IN_PROGRESS"),
        sa.Column("class_remark", sa.Text(), nullable=True),
        _user("class_remark_by"),
        sa.Column("class_remark_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("head_comment", sa.Text(), nullable=True),
        _user("head_comment_by"),
        sa.Column("head_comment_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("extras", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("exceptions", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("return_reason", sa.Text(), nullable=True),
        _user("submitted_by"),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
        _user("approved_by"),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        _user("published_by"),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("published_snapshot", JSONB(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.UniqueConstraint("series_id", "student_id", name="uq_report_cards_series_student"),
        sa.CheckConstraint("status IN ('IN_PROGRESS','CLASS_SUBMITTED','RETURNED','APPROVED','PUBLISHED')",
                           name="ck_report_cards_status"),
    )
    op.create_index("ix_report_cards_exam_status", "report_cards", ["exam_id", "status"])
    op.create_index("ix_report_cards_student", "report_cards", ["tenant_id", "student_id"])
    op.create_table(
        "report_card_versions",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id", ondelete="CASCADE"),
                  nullable=False, index=True),
        sa.Column("report_card_id", UUID(as_uuid=True), sa.ForeignKey("report_cards.id", ondelete="CASCADE"),
                  nullable=False, index=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("snapshot", JSONB(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        _user("created_by"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.UniqueConstraint("report_card_id", "version", name="uq_report_card_versions_card_version"),
    )
    rls = _rls()
    for table in TABLES:
        rls.enable_tenant_rls(table)


def downgrade() -> None:
    rls = _rls()
    for table in TABLES:
        rls.disable_tenant_rls(table)
    op.drop_table("report_card_versions")
    op.drop_index("ix_report_cards_student", table_name="report_cards")
    op.drop_index("ix_report_cards_exam_status", table_name="report_cards")
    op.drop_table("report_cards")
