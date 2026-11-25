"""Year end stage two: teacher recommendations, parent notice, teacher moves.

Revision ID: 20261126_000001
Revises: 20261125_000001
Create Date: 2026-11-26
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261126_000001"
down_revision = "20261125_000001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("year_rollover_items", sa.Column("recommended_outcome", sa.String(20)))
    op.add_column("year_rollover_items", sa.Column("recommendation_note", sa.Text()))
    op.add_column("year_rollover_items", sa.Column(
        "recommended_by", postgresql.UUID(as_uuid=True),
        sa.ForeignKey("users.id", ondelete="SET NULL")))
    op.add_column("year_rollovers", sa.Column(
        "parents_notified_at", sa.DateTime(timezone=True)))
    op.add_column("year_rollovers", sa.Column("teacher_moves", postgresql.JSONB()))


def downgrade() -> None:
    op.drop_column("year_rollovers", "teacher_moves")
    op.drop_column("year_rollovers", "parents_notified_at")
    op.drop_column("year_rollover_items", "recommended_by")
    op.drop_column("year_rollover_items", "recommendation_note")
    op.drop_column("year_rollover_items", "recommended_outcome")
