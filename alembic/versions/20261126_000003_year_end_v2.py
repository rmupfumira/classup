"""Year end v2: automatic move-up runs with a stored report.

Revision ID: 20261126_000003
Revises: 20261126_000002
Create Date: 2026-11-26
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261126_000003"
down_revision = "20261126_000002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("year_rollovers", sa.Column(
        "trigger", sa.String(10), nullable=False, server_default="MANUAL"))
    op.add_column("year_rollovers", sa.Column("report", postgresql.JSONB()))
    op.add_column("year_rollovers", sa.Column("subject_teacher_moves", postgresql.JSONB()))
    op.add_column("year_rollovers", sa.Column(
        "problems_dismissed_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("year_rollovers", "problems_dismissed_at")
    op.drop_column("year_rollovers", "subject_teacher_moves")
    op.drop_column("year_rollovers", "report")
    op.drop_column("year_rollovers", "trigger")
