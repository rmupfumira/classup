"""School knowledge: documents, versions, sections, chunks and events
(design §8.3, K1).

* ``knowledge_documents`` — the stable identity ("Parent Handbook").
  ``published_version_id`` is **the single switch for what is searchable**.
* ``knowledge_document_versions`` — what was uploaded or authored,
  reviewed and approved. Immutable once ``PUBLISHED``. State machine in
  ``knowledge_service`` (design §9.6).
* ``knowledge_sections`` — what a reviewer reads, edits and the bot cites.
* ``knowledge_chunks`` — what search indexes; derived, rebuildable. Only
  chunks whose ``generation`` equals the version's ``index_generation``
  are live (atomic re-index, §9.7).
* ``knowledge_events`` — append-only audit of every lifecycle action.

Every table carries ``tenant_id`` with the ``tenant_isolation`` RLS policy
and composite foreign keys ``(tenant_id, …)``, so a chunk can never point
at another school's version. Constraints and indexes are created by
migration ``20261205_000101``; the ones declared here mirror it.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy import text as sa_text  # KnowledgeChunk has a column named "text"
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

SECTION_BODY_MAX = 8000
HEADING_MAX = 300
WITHDRAW_REASON_MAX = 500


class DocumentOrigin(StrEnum):
    UPLOAD = "UPLOAD"
    AUTHORED = "AUTHORED"


class VersionStatus(StrEnum):
    UPLOADED = "UPLOADED"
    EXTRACTING = "EXTRACTING"
    EXTRACTION_FAILED = "EXTRACTION_FAILED"
    EXTRACTED = "EXTRACTED"
    IN_REVIEW = "IN_REVIEW"
    APPROVED = "APPROVED"
    PUBLISHED = "PUBLISHED"
    SUPERSEDED = "SUPERSEDED"
    WITHDRAWN = "WITHDRAWN"
    ARCHIVED = "ARCHIVED"


# A document has at most one version in these states at a time (partial
# unique index ``uq_kdv_one_open``): the one being prepared.
OPEN_STATUSES: tuple[str, ...] = (
    VersionStatus.UPLOADED.value, VersionStatus.EXTRACTING.value,
    VersionStatus.EXTRACTION_FAILED.value, VersionStatus.EXTRACTED.value,
    VersionStatus.IN_REVIEW.value, VersionStatus.APPROVED.value,
)
TERMINAL_STATUSES: tuple[str, ...] = (
    VersionStatus.SUPERSEDED.value, VersionStatus.WITHDRAWN.value,
    VersionStatus.ARCHIVED.value,
)


class StaleReason(StrEnum):
    SOURCE_DELETED = "SOURCE_DELETED"
    REVIEW_OVERDUE = "REVIEW_OVERDUE"


class KnowledgeEventType(StrEnum):
    CREATED = "CREATED"                    # authored document / new authored version
    UPLOADED = "UPLOADED"
    EXTRACTION_STARTED = "EXTRACTION_STARTED"
    EXTRACTED = "EXTRACTED"
    EXTRACTION_FAILED = "EXTRACTION_FAILED"
    SECTION_EDITED = "SECTION_EDITED"
    SUBMITTED = "SUBMITTED"
    RETURNED = "RETURNED"
    APPROVED = "APPROVED"
    COUNTERSIGNED = "COUNTERSIGNED"
    PUBLISHED = "PUBLISHED"
    SUPERSEDED = "SUPERSEDED"
    WITHDRAWN = "WITHDRAWN"
    ARCHIVED = "ARCHIVED"
    DELETED = "DELETED"                    # a draft version removed
    REVIEW_RENEWED = "REVIEW_RENEWED"
    MARKED_STALE = "MARKED_STALE"
    REINDEXED = "REINDEXED"


class WarningCode(StrEnum):
    CURRENCY_VALUES = "CURRENCY_VALUES"
    LOW_TEXT_PAGE = "LOW_TEXT_PAGE"
    LANGUAGE_MISMATCH = "LANGUAGE_MISMATCH"
    INSTRUCTIONS_TO_AI = "INSTRUCTIONS_TO_AI"
    TABLE = "TABLE"


def _in(values) -> str:
    return ", ".join(f"'{v}'" for v in values)


class KnowledgeDocument(Base):
    __tablename__ = "knowledge_documents"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_kdoc_tenant_id"),
        CheckConstraint(f"origin IN ({_in(DocumentOrigin)})", name="ck_kdoc_origin"),
        ForeignKeyConstraint(
            ["tenant_id", "published_version_id"],
            ["knowledge_document_versions.tenant_id", "knowledge_document_versions.id"],
            name="fk_kdoc_published_version", use_alter=True,
        ),
        ForeignKeyConstraint(["tenant_id", "created_by"], ["users.tenant_id", "users.id"],
                             name="fk_kdoc_created_by"),
        Index("ix_kdoc_tenant", "tenant_id"),
        Index("ix_kdoc_published", "tenant_id", "published_version_id",
              postgresql_where=text("published_version_id IS NOT NULL AND deleted_at IS NULL")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True,
                                          default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    category: Mapped[str | None] = mapped_column(String(40), nullable=True)
    language: Mapped[str] = mapped_column(String(5), nullable=False)
    origin: Mapped[str] = mapped_column(String(10), nullable=False)
    published_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False,
                                                 server_default=text("now()"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False,
                                                 server_default=text("now()"))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class KnowledgeDocumentVersion(Base):
    __tablename__ = "knowledge_document_versions"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_kdv_tenant_id"),
        UniqueConstraint("document_id", "version_no", name="uq_kdv_document_version"),
        ForeignKeyConstraint(["tenant_id", "document_id"],
                             ["knowledge_documents.tenant_id", "knowledge_documents.id"],
                             name="fk_kdv_document", ondelete="CASCADE"),
        ForeignKeyConstraint(["tenant_id", "source_file_id"],
                             ["file_entities.tenant_id", "file_entities.id"],
                             name="fk_kdv_source_file"),
        CheckConstraint(f"status IN ({_in(VersionStatus)})", name="ck_kdv_status"),
        CheckConstraint(f"stale_reason IS NULL OR stale_reason IN ({_in(StaleReason)})",
                        name="ck_kdv_stale_reason"),
        CheckConstraint("version_no >= 1", name="ck_kdv_version_no"),
        CheckConstraint("effective_to IS NULL OR effective_to >= effective_from",
                        name="ck_kdv_dates"),
        Index("uq_kdv_sha256", "tenant_id", "content_sha256", unique=True,
              postgresql_where=text("content_sha256 IS NOT NULL AND status <> 'ARCHIVED' "
                                    "AND deleted_at IS NULL")),
        Index("uq_kdv_one_open", "document_id", unique=True,
              postgresql_where=text(f"status IN ({_in(OPEN_STATUSES)}) AND deleted_at IS NULL")),
        Index("ix_kdv_tenant_status", "tenant_id", "status"),
        Index("ix_kdv_source_file", "tenant_id", "source_file_id",
              postgresql_where=text("source_file_id IS NOT NULL")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True,
                                          default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    document_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    source_file_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    content_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    mime_type: Mapped[str | None] = mapped_column(String(100), nullable=True)
    page_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    extractor: Mapped[str | None] = mapped_column(String(40), nullable=True)
    extractor_version: Mapped[str | None] = mapped_column(String(40), nullable=True)
    extraction_report: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    effective_from: Mapped[date] = mapped_column(Date, nullable=False)
    effective_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    review_due_at: Mapped[date] = mapped_column(Date, nullable=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    submitted_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approved_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    self_approved: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False,
                                                server_default=text("false"))
    countersigned_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True),
                                                               nullable=True)
    countersigned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True),
                                                              nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True),
                                                           nullable=True)
    withdrawn_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    withdrawn_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    withdraw_reason: Mapped[str | None] = mapped_column(String(WITHDRAW_REASON_MAX),
                                                        nullable=True)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    stale_reason: Mapped[str | None] = mapped_column(String(40), nullable=True)
    index_generation: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                                  server_default="0")
    # Sweep re-enqueues of a stuck ingestion (max 3, then STUCK).
    ingest_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                                 server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False,
                                                 server_default=text("now()"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False,
                                                 server_default=text("now()"))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class KnowledgeSection(Base):
    __tablename__ = "knowledge_sections"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_ksec_tenant_id"),
        UniqueConstraint("version_id", "ordinal", name="uq_ksec_version_ordinal"),
        ForeignKeyConstraint(["tenant_id", "version_id"],
                             ["knowledge_document_versions.tenant_id",
                              "knowledge_document_versions.id"],
                             name="fk_ksec_version", ondelete="CASCADE"),
        CheckConstraint(f"length(body) <= {SECTION_BODY_MAX}", name="ck_ksec_body_length"),
        Index("ix_ksec_version", "tenant_id", "version_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True,
                                          default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    version_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    heading: Mapped[str | None] = mapped_column(String(HEADING_MAX), nullable=True)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    page_start: Mapped[int | None] = mapped_column(Integer, nullable=True)
    page_end: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # [[char offset in body, page number], ...] where each page's text
    # starts; null after a reviewer edit (chunks then use the section range).
    page_offsets: Mapped[list[Any] | None] = mapped_column(JSONB, nullable=True)
    has_table: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False,
                                            server_default=text("false"))
    warnings: Mapped[list[Any]] = mapped_column(JSONB, nullable=False, default=list,
                                                server_default=text("'[]'::jsonb"))
    edited_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False,
                                                 server_default=text("now()"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False,
                                                 server_default=text("now()"))


class KnowledgeChunk(Base):
    __tablename__ = "knowledge_chunks"
    __table_args__ = (
        UniqueConstraint("version_id", "generation", "ordinal", name="uq_kchunk_ordinal"),
        ForeignKeyConstraint(["tenant_id", "version_id"],
                             ["knowledge_document_versions.tenant_id",
                              "knowledge_document_versions.id"],
                             name="fk_kchunk_version", ondelete="CASCADE"),
        ForeignKeyConstraint(["tenant_id", "section_id"],
                             ["knowledge_sections.tenant_id", "knowledge_sections.id"],
                             name="fk_kchunk_section", ondelete="CASCADE"),
        Index("ix_kchunk_search", "search", postgresql_using="gin"),
        Index("ix_kchunk_eligible", "tenant_id", "version_id", "generation", "language"),
        Index("ix_kchunk_section", "tenant_id", "section_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True,
                                          default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    version_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    section_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    page_start: Mapped[int | None] = mapped_column(Integer, nullable=True)
    page_end: Mapped[int | None] = mapped_column(Integer, nullable=True)
    language: Mapped[str] = mapped_column(String(5), nullable=False)
    # Built by knowledge_ingest with the language's text-search config:
    # document title + section heading A, text B, category C.
    search: Mapped[str] = mapped_column(TSVECTOR, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False,
                                                 server_default=sa_text("now()"))


class KnowledgeEvent(Base):
    __tablename__ = "knowledge_events"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "document_id"],
                             ["knowledge_documents.tenant_id", "knowledge_documents.id"],
                             name="fk_kevent_document", ondelete="CASCADE"),
        ForeignKeyConstraint(["tenant_id", "version_id"],
                             ["knowledge_document_versions.tenant_id",
                              "knowledge_document_versions.id"],
                             name="fk_kevent_version"),
        CheckConstraint(f"event IN ({_in(KnowledgeEventType)})", name="ck_kevent_event"),
        Index("ix_kevent_document", "tenant_id", "document_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True,
                                          default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    document_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    version_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    event: Mapped[str] = mapped_column(String(30), nullable=False)
    # Never document text: ids, counts, codes, reasons typed by staff.
    detail: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict,
                                                   server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False,
                                                 server_default=text("now()"))
