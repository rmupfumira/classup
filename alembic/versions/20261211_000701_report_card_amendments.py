"""Assessment phase 7: report card amendments.

docs/assessment-reporting-design.md §6.3. ``report_cards`` gains the open
amendment (reason, by, at). A card being amended goes back through the
class teacher → head → publish path; parents keep the last published
version (``published_snapshot``) until the new one is published as
version n+1. No data changes.

Revision ID: 20261211_000701
Revises: 20261211_000601
Create Date: 2026-12-11
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "20261211_000701"
down_revision = "20261211_000601"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("report_cards", sa.Column("amendment_reason", sa.Text(), nullable=True))
    op.add_column("report_cards", sa.Column("amended_by", UUID(as_uuid=True),
                                            sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True))
    op.add_column("report_cards", sa.Column("amended_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("report_cards", "amended_at")
    op.drop_column("report_cards", "amended_by")
    op.drop_column("report_cards", "amendment_reason")
