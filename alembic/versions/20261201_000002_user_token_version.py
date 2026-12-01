"""users.token_version — per-user session generation (F-09).

Embedded in access and refresh tokens as ``tv``; bumping it revokes every
token issued before the bump.

Revision ID: 20261201_000002
Revises: 20261201_000001
Create Date: 2026-12-01
"""

import sqlalchemy as sa
from alembic import op

revision = "20261201_000002"
down_revision = "20261201_000001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("token_version", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )


def downgrade() -> None:
    op.drop_column("users", "token_version")
