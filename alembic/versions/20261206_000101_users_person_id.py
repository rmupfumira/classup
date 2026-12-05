"""Multi-school parents: users.person_id + users.contact_choice_pending.

``person_id`` links the per-school user rows of one person. It is set only
by the verified "add this school to my account" flow (a valid session for
the invited email, or the person's existing ClassUp password) — never by
email equality alone. Password, password reset and two-factor changes
apply to every row with the same person_id; the school switcher lists them.

``contact_choice_pending`` marks a row created by joining a second school:
the school's dashboard asks how that school may reach the parent (consent
is per school) until they answer.

Nothing is backfilled.

Revision ID: 20261206_000101
Revises: 20261205_000301
Create Date: 2026-12-06
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "20261206_000101"
down_revision = "20261205_000301"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("person_id", UUID(as_uuid=True), nullable=True))
    op.create_index(
        "idx_users_person_id", "users", ["person_id"],
        postgresql_where=sa.text("person_id IS NOT NULL"),
    )
    op.add_column(
        "users",
        sa.Column("contact_choice_pending", sa.Boolean(), nullable=False,
                  server_default=sa.text("false")),
    )


def downgrade() -> None:
    op.drop_column("users", "contact_choice_pending")
    op.drop_index("idx_users_person_id", table_name="users")
    op.drop_column("users", "person_id")
