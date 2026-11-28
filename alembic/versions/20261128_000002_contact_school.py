"""Contact the school: messages.source / topic / is_urgent / reference.

Revision ID: 20261128_000002
Revises: 20261128_000001
Create Date: 2026-11-28
"""

import sqlalchemy as sa
from alembic import op

revision = "20261128_000002"
down_revision = "20261128_000001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("messages", sa.Column(
        "source", sa.String(10), nullable=False, server_default="WEB"))
    op.add_column("messages", sa.Column("topic", sa.String(30), nullable=True))
    op.add_column("messages", sa.Column(
        "is_urgent", sa.Boolean(), nullable=False, server_default=sa.text("false")))
    op.add_column("messages", sa.Column("reference", sa.String(20), nullable=True))
    op.create_index(
        "uq_messages_tenant_reference", "messages", ["tenant_id", "reference"],
        unique=True, postgresql_where=sa.text("reference IS NOT NULL"),
    )
    op.create_index(
        "idx_messages_tenant_type_root", "messages", ["tenant_id", "message_type"],
        postgresql_where=sa.text("parent_message_id IS NULL AND deleted_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("idx_messages_tenant_type_root", table_name="messages")
    op.drop_index("uq_messages_tenant_reference", table_name="messages")
    op.drop_column("messages", "reference")
    op.drop_column("messages", "is_urgent")
    op.drop_column("messages", "topic")
    op.drop_column("messages", "source")
