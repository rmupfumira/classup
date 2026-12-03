"""WhatsApp orchestrator, phase 5: school knowledge articles.

``knowledge_articles``: versioned rows (``article_key`` + ``version``), at
most one ``PUBLISHED`` version per key (partial unique index), body capped
at 8000 characters, GIN index on ``search``. ``search`` is a plain
``tsvector`` maintained by ``knowledge_service`` (the text-search config
differs per language and is chosen by evaluation), not a generated column.
tenant_isolation RLS policy.

Revision ID: 20261203_000104
Revises: 20261203_000103
Create Date: 2026-12-03
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import INT4RANGE, TSVECTOR, UUID

from alembic import op

revision = "20261203_000104"
down_revision = "20261203_000103"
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
        "knowledge_articles",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", UUID(as_uuid=True),
                  sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("article_key", UUID(as_uuid=True), nullable=False),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("status", sa.String(12), nullable=False, server_default="DRAFT"),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("body", sa.Text, nullable=False),
        sa.Column("category", sa.String(40), nullable=True),
        sa.Column("language", sa.String(5), nullable=False),
        sa.Column("effective_from", sa.Date, nullable=False),
        sa.Column("effective_to", sa.Date, nullable=True),
        sa.Column("review_due_at", sa.Date, nullable=False),
        sa.Column("source_file_id", UUID(as_uuid=True),
                  sa.ForeignKey("file_entities.id", ondelete="SET NULL"), nullable=True),
        sa.Column("source_pages", INT4RANGE, nullable=True),
        sa.Column("authored_by", UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("approved_by", UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("stale_reason", sa.String(40), nullable=True),
        sa.Column("search", TSVECTOR, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("tenant_id", "article_key", "version",
                            name="uq_knowledge_key_version"),
        sa.CheckConstraint("length(body) <= 8000", name="ck_knowledge_body_length"),
        sa.CheckConstraint("status IN ('DRAFT', 'IN_REVIEW', 'PUBLISHED', 'ARCHIVED')",
                           name="ck_knowledge_status"),
        sa.CheckConstraint("version >= 1", name="ck_knowledge_version"),
    )
    op.create_index("ix_knowledge_articles_tenant_id", "knowledge_articles", ["tenant_id"])
    op.create_index(
        "uq_knowledge_one_published", "knowledge_articles", ["tenant_id", "article_key"],
        unique=True,
        postgresql_where=sa.text("status = 'PUBLISHED' AND deleted_at IS NULL"),
    )
    op.create_index("ix_knowledge_search", "knowledge_articles", ["search"],
                    postgresql_using="gin")
    op.create_index("ix_knowledge_tenant_status", "knowledge_articles", ["tenant_id", "status"],
                    postgresql_where=sa.text("deleted_at IS NULL"))
    _rls().enable_tenant_rls("knowledge_articles")


def downgrade() -> None:
    _rls().disable_tenant_rls("knowledge_articles")
    op.drop_table("knowledge_articles")
