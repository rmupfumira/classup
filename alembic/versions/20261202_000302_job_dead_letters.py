"""Dead-letter store for background jobs (F-21).

Revision ID: 20261202_000302
Revises: 20261202_000301
Create Date: 2026-12-02
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

revision = "20261202_000302"
down_revision = "20261202_000301"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "job_dead_letters",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("job_name", sa.String(100), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False, server_default="BACKGROUND"),
        sa.Column("kwargs", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("tenant_id", UUID(as_uuid=True),
                  sa.ForeignKey("tenants.id", ondelete="SET NULL"), nullable=True),
        sa.Column("error", sa.Text, nullable=False, server_default=""),
        sa.Column("attempts", sa.Integer, nullable=False, server_default="1"),
        sa.Column("failure_count", sa.Integer, nullable=False, server_default="1"),
        sa.Column("first_failed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_failed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolution", sa.String(20), nullable=True),
        sa.Column("resolved_by", UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("rerun_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
    )
    op.create_index("ix_job_dead_letters_job_name", "job_dead_letters", ["job_name"])
    op.create_index("ix_job_dead_letters_tenant_id", "job_dead_letters", ["tenant_id"])
    # The super admin list shows open rows newest first.
    op.create_index(
        "ix_job_dead_letters_open", "job_dead_letters", ["last_failed_at"],
        postgresql_where=sa.text("resolved_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_job_dead_letters_open", table_name="job_dead_letters")
    op.drop_index("ix_job_dead_letters_tenant_id", table_name="job_dead_letters")
    op.drop_index("ix_job_dead_letters_job_name", table_name="job_dead_letters")
    op.drop_table("job_dead_letters")
