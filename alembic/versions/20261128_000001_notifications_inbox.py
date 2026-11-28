"""Notifications inbox: student_id, archived_at and an inbox index.

Revision ID: 20261128_000001
Revises: 20261126_000003
Create Date: 2026-11-28
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261128_000001"
down_revision = "20261126_000003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("notifications", sa.Column(
        "student_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.create_foreign_key(
        "fk_notifications_student_id", "notifications", "students",
        ["student_id"], ["id"], ondelete="SET NULL",
    )
    op.add_column("notifications", sa.Column(
        "archived_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index(
        "idx_notifications_inbox", "notifications",
        ["tenant_id", "user_id", "is_read", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("idx_notifications_inbox", table_name="notifications")
    op.drop_column("notifications", "archived_at")
    op.drop_constraint("fk_notifications_student_id", "notifications", type_="foreignkey")
    op.drop_column("notifications", "student_id")
