"""School knowledge articles for the WhatsApp assistant (design §13).

LEGACY (K1, 2026-12-05): replaced by app.models.knowledge (documents,
versions, sections, chunks). The table stays, unused, until a later
release drops it; migration 20261205_000101 backfilled its rows.

Policy prose only (structured facts come from READ capabilities). Versions
are rows: ``article_key`` is the stable identity, ``version`` increments,
and at most one version per key is ``PUBLISHED`` (partial unique index).
Lifecycle DRAFT → IN_REVIEW → PUBLISHED → ARCHIVED; publishing a new
version archives the previous one in the same transaction.

``search`` is a plain ``tsvector`` column maintained by
``knowledge_service`` (not a generated column): the text-search
configuration differs per language and is chosen by evaluation.

Retrieval eligibility: PUBLISHED, effective today, review not overdue,
``stale_reason`` null, not deleted. Tenant RLS applies.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from enum import StrEnum

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import INT4RANGE, TSVECTOR, UUID, Range
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import TenantScopedModel

KNOWLEDGE_BODY_MAX = 8000


class KnowledgeStatus(StrEnum):
    DRAFT = "DRAFT"
    IN_REVIEW = "IN_REVIEW"
    PUBLISHED = "PUBLISHED"
    ARCHIVED = "ARCHIVED"


class KnowledgeStaleReason(StrEnum):
    SOURCE_DELETED = "SOURCE_DELETED"
    SOURCE_REPLACED = "SOURCE_REPLACED"
    REVIEW_OVERDUE = "REVIEW_OVERDUE"


class KnowledgeArticle(TenantScopedModel):
    __tablename__ = "knowledge_articles"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "article_key", "version", name="uq_knowledge_key_version"
        ),
        Index(
            "uq_knowledge_one_published",
            "tenant_id", "article_key",
            unique=True,
            postgresql_where=text("status = 'PUBLISHED' AND deleted_at IS NULL"),
        ),
        Index("ix_knowledge_search", "search", postgresql_using="gin"),
        Index(
            "ix_knowledge_tenant_status",
            "tenant_id", "status",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        CheckConstraint(
            f"length(body) <= {KNOWLEDGE_BODY_MAX}", name="ck_knowledge_body_length"
        ),
        CheckConstraint(
            "status IN ('DRAFT', 'IN_REVIEW', 'PUBLISHED', 'ARCHIVED')",
            name="ck_knowledge_status",
        ),
        CheckConstraint("version >= 1", name="ck_knowledge_version"),
    )

    article_key: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(
        String(12), nullable=False,
        default=KnowledgeStatus.DRAFT.value, server_default=KnowledgeStatus.DRAFT.value,
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    category: Mapped[str | None] = mapped_column(String(40), nullable=True)
    language: Mapped[str] = mapped_column(String(5), nullable=False)
    effective_from: Mapped[date] = mapped_column(Date, nullable=False)
    effective_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    review_due_at: Mapped[date] = mapped_column(Date, nullable=False)
    source_file_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("file_entities.id", ondelete="SET NULL"), nullable=True,
    )
    # Page range of the source PDF, e.g. [3,5) (sqlalchemy Range[int]).
    source_pages: Mapped[Range[int] | None] = mapped_column(INT4RANGE, nullable=True)
    authored_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id"), nullable=False,
    )
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approved_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    stale_reason: Mapped[str | None] = mapped_column(String(40), nullable=True)
    # Maintained by knowledge_service with the language's text-search config.
    search: Mapped[str | None] = mapped_column(TSVECTOR, nullable=True)
