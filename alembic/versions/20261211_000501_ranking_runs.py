"""Assessment phase 5: ranking runs.

docs/assessment-reporting-design.md §5 / §8. New table ``ranking_runs``
(row-level security): every computation of class / grade positions for a
series, with the policy, an input hash and the results. Ranking policy
itself lives in ``tenant.settings.academics.ranking`` (no migration).

Revision ID: 20261211_000501
Revises: 20261211_000401
Create Date: 2026-12-11
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "20261211_000501"
down_revision = "20261211_000401"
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
        "ranking_runs",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id", ondelete="CASCADE"),
                  nullable=False, index=True),
        sa.Column("series_id", UUID(as_uuid=True), sa.ForeignKey("assessment_series.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("scope", sa.String(10), nullable=False),
        sa.Column("kind", sa.String(12), nullable=False),
        sa.Column("class_id", UUID(as_uuid=True), sa.ForeignKey("school_classes.id", ondelete="SET NULL"),
                  nullable=True),
        sa.Column("grade_level_id", UUID(as_uuid=True), sa.ForeignKey("grade_levels.id", ondelete="SET NULL"),
                  nullable=True),
        sa.Column("policy", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("inputs_hash", sa.String(64), nullable=False),
        sa.Column("results", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("created_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("scope IN ('CLASS','GRADE')", name="ck_ranking_runs_scope"),
        sa.CheckConstraint("kind IN ('PROVISIONAL','FINAL')", name="ck_ranking_runs_kind"),
    )
    op.create_index("ix_ranking_runs_series_scope", "ranking_runs", ["series_id", "scope", "kind", "created_at"])
    _rls().enable_tenant_rls("ranking_runs")


def downgrade() -> None:
    _rls().disable_tenant_rls("ranking_runs")
    op.drop_index("ix_ranking_runs_series_scope", table_name="ranking_runs")
    op.drop_table("ranking_runs")
