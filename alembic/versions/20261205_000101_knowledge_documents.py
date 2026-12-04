"""Knowledge K1: documents, versions, sections, chunks, events; citations
on bot turns (design §8.3, §8.4 as simplified 2026-12-04).

* ``knowledge_documents`` / ``knowledge_document_versions`` /
  ``knowledge_sections`` / ``knowledge_chunks`` / ``knowledge_events``,
  each with the ``tenant_isolation`` RLS policy and composite foreign keys
  ``(tenant_id, …)`` (``UNIQUE (tenant_id, id)`` is added to
  ``file_entities`` for the source-file reference).
* Duplicate guard: ``UNIQUE (tenant_id, content_sha256)`` among
  non-archived, non-deleted versions. One open (being prepared) version
  per document. GIN index on ``knowledge_chunks.search``; indexes for the
  eligibility join (published pointer, generation, language).
* ``whatsapp_bot_turns.citations`` (jsonb, ``[]``) and ``answer_mode``.
* **Backfill** (no dual-write; no school uses the system yet): every live
  ``knowledge_articles`` row becomes a version of a document (document id
  = ``article_key``, version id = article id) with one section, following
  the §8.4 mapping. Chunks are *not* built here: the versions get
  ``index_generation = 0`` and the ``knowledge_ingest_sweep`` job (every
  10 minutes, or ``python -m app.jobs run knowledge_ingest_sweep``)
  re-indexes them with the app's per-language text configuration.
* ``knowledge_articles`` is left in place, unused; a later release drops
  it.

Downgrade drops the new tables and columns. ``knowledge_articles`` is
untouched by both directions, so content created after the upgrade is
lost on downgrade (acceptable before go-live; see the operations doc).

Revision ID: 20261205_000101
Revises: 20261203_000104
Create Date: 2026-12-05
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

from alembic import op

revision = "20261205_000101"
down_revision = "20261203_000104"
branch_labels = None
depends_on = None

TABLES = ("knowledge_documents", "knowledge_document_versions", "knowledge_sections",
          "knowledge_chunks", "knowledge_events")

STATUSES = ("UPLOADED", "EXTRACTING", "EXTRACTION_FAILED", "EXTRACTED", "IN_REVIEW",
            "APPROVED", "PUBLISHED", "SUPERSEDED", "WITHDRAWN", "ARCHIVED")
OPEN = ("UPLOADED", "EXTRACTING", "EXTRACTION_FAILED", "EXTRACTED", "IN_REVIEW", "APPROVED")
EVENTS = ("CREATED", "UPLOADED", "EXTRACTION_STARTED", "EXTRACTED", "EXTRACTION_FAILED",
          "SECTION_EDITED", "SUBMITTED", "RETURNED", "APPROVED", "COUNTERSIGNED", "PUBLISHED",
          "SUPERSEDED", "WITHDRAWN", "ARCHIVED", "DELETED", "REVIEW_RENEWED", "MARKED_STALE",
          "REINDEXED")


def _in(values) -> str:
    return ", ".join(f"'{v}'" for v in values)


def _rls():
    path = Path(__file__).with_name("20261202_000101_tenant_rls.py")
    spec = importlib.util.spec_from_file_location("m000101_rls", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def upgrade() -> None:
    op.create_unique_constraint("uq_file_entities_tenant_id", "file_entities",
                                ["tenant_id", "id"])

    op.execute(
        """
        CREATE TABLE knowledge_documents (
            id                   uuid PRIMARY KEY,
            tenant_id            uuid NOT NULL REFERENCES tenants (id) ON DELETE CASCADE,
            title                varchar(200) NOT NULL,
            category             varchar(40) NULL,
            language             varchar(5) NOT NULL,
            origin               varchar(10) NOT NULL,
            published_version_id uuid NULL,
            created_by           uuid NULL,
            archived_at          timestamptz NULL,
            created_at           timestamptz NOT NULL DEFAULT now(),
            updated_at           timestamptz NOT NULL DEFAULT now(),
            deleted_at           timestamptz NULL,
            CONSTRAINT uq_kdoc_tenant_id UNIQUE (tenant_id, id),
            CONSTRAINT ck_kdoc_origin CHECK (origin IN ('UPLOAD', 'AUTHORED')),
            CONSTRAINT fk_kdoc_created_by FOREIGN KEY (tenant_id, created_by)
                REFERENCES users (tenant_id, id) ON DELETE SET NULL (created_by)
        )
        """
    )
    op.execute("CREATE INDEX ix_kdoc_tenant ON knowledge_documents (tenant_id)")

    def actor(col: str) -> str:
        return (f"CONSTRAINT fk_kdv_{col} FOREIGN KEY (tenant_id, {col}) "
                f"REFERENCES users (tenant_id, id) ON DELETE SET NULL ({col})")

    op.execute(
        f"""
        CREATE TABLE knowledge_document_versions (
            id                 uuid PRIMARY KEY,
            tenant_id          uuid NOT NULL REFERENCES tenants (id) ON DELETE CASCADE,
            document_id        uuid NOT NULL,
            version_no         integer NOT NULL,
            status             varchar(20) NOT NULL,
            source_file_id     uuid NULL,
            content_sha256     varchar(64) NULL,
            mime_type          varchar(100) NULL,
            page_count         integer NULL,
            extractor          varchar(40) NULL,
            extractor_version  varchar(40) NULL,
            extraction_report  jsonb NULL,
            effective_from     date NOT NULL,
            effective_to       date NULL,
            review_due_at      date NOT NULL,
            created_by         uuid NULL,
            submitted_by       uuid NULL,
            submitted_at       timestamptz NULL,
            approved_by        uuid NULL,
            approved_at        timestamptz NULL,
            self_approved      boolean NOT NULL DEFAULT false,
            countersigned_by   uuid NULL,
            countersigned_at   timestamptz NULL,
            published_at       timestamptz NULL,
            superseded_at      timestamptz NULL,
            withdrawn_by       uuid NULL,
            withdrawn_at       timestamptz NULL,
            withdraw_reason    varchar(500) NULL,
            archived_at        timestamptz NULL,
            stale_reason       varchar(40) NULL,
            index_generation   integer NOT NULL DEFAULT 0,
            ingest_attempts    integer NOT NULL DEFAULT 0,
            created_at         timestamptz NOT NULL DEFAULT now(),
            updated_at         timestamptz NOT NULL DEFAULT now(),
            deleted_at         timestamptz NULL,
            CONSTRAINT uq_kdv_tenant_id UNIQUE (tenant_id, id),
            CONSTRAINT uq_kdv_document_version UNIQUE (document_id, version_no),
            CONSTRAINT fk_kdv_document FOREIGN KEY (tenant_id, document_id)
                REFERENCES knowledge_documents (tenant_id, id) ON DELETE CASCADE,
            CONSTRAINT fk_kdv_source_file FOREIGN KEY (tenant_id, source_file_id)
                REFERENCES file_entities (tenant_id, id) ON DELETE SET NULL (source_file_id),
            {actor("created_by")},
            {actor("submitted_by")},
            {actor("approved_by")},
            {actor("countersigned_by")},
            {actor("withdrawn_by")},
            CONSTRAINT ck_kdv_status CHECK (status IN ({_in(STATUSES)})),
            CONSTRAINT ck_kdv_stale_reason CHECK (
                stale_reason IS NULL OR stale_reason IN ('SOURCE_DELETED', 'REVIEW_OVERDUE')),
            CONSTRAINT ck_kdv_version_no CHECK (version_no >= 1),
            CONSTRAINT ck_kdv_dates CHECK (effective_to IS NULL OR effective_to >= effective_from)
        )
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_kdv_sha256 ON knowledge_document_versions "
        "(tenant_id, content_sha256) WHERE content_sha256 IS NOT NULL "
        "AND status <> 'ARCHIVED' AND deleted_at IS NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_kdv_one_open ON knowledge_document_versions (document_id) "
        f"WHERE status IN ({_in(OPEN)}) AND deleted_at IS NULL"
    )
    op.execute("CREATE INDEX ix_kdv_tenant_status ON knowledge_document_versions "
               "(tenant_id, status)")
    op.execute("CREATE INDEX ix_kdv_source_file ON knowledge_document_versions "
               "(tenant_id, source_file_id) WHERE source_file_id IS NOT NULL")

    # The published pointer: added after the versions table (circular).
    op.execute(
        "ALTER TABLE knowledge_documents ADD CONSTRAINT fk_kdoc_published_version "
        "FOREIGN KEY (tenant_id, published_version_id) "
        "REFERENCES knowledge_document_versions (tenant_id, id)"
    )
    op.execute(
        "CREATE INDEX ix_kdoc_published ON knowledge_documents (tenant_id, published_version_id) "
        "WHERE published_version_id IS NOT NULL AND deleted_at IS NULL"
    )

    op.execute(
        """
        CREATE TABLE knowledge_sections (
            id           uuid PRIMARY KEY,
            tenant_id    uuid NOT NULL REFERENCES tenants (id) ON DELETE CASCADE,
            version_id   uuid NOT NULL,
            ordinal      integer NOT NULL,
            heading      varchar(300) NULL,
            body         text NOT NULL,
            page_start   integer NULL,
            page_end     integer NULL,
            page_offsets jsonb NULL,
            has_table    boolean NOT NULL DEFAULT false,
            warnings     jsonb NOT NULL DEFAULT '[]'::jsonb,
            edited_by    uuid NULL,
            edited_at    timestamptz NULL,
            created_at   timestamptz NOT NULL DEFAULT now(),
            updated_at   timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT uq_ksec_tenant_id UNIQUE (tenant_id, id),
            CONSTRAINT uq_ksec_version_ordinal UNIQUE (version_id, ordinal),
            CONSTRAINT fk_ksec_version FOREIGN KEY (tenant_id, version_id)
                REFERENCES knowledge_document_versions (tenant_id, id) ON DELETE CASCADE,
            CONSTRAINT fk_ksec_edited_by FOREIGN KEY (tenant_id, edited_by)
                REFERENCES users (tenant_id, id) ON DELETE SET NULL (edited_by),
            CONSTRAINT ck_ksec_body_length CHECK (length(body) <= 8000)
        )
        """
    )
    op.execute("CREATE INDEX ix_ksec_version ON knowledge_sections (tenant_id, version_id)")

    op.execute(
        """
        CREATE TABLE knowledge_chunks (
            id          uuid PRIMARY KEY,
            tenant_id   uuid NOT NULL REFERENCES tenants (id) ON DELETE CASCADE,
            version_id  uuid NOT NULL,
            section_id  uuid NOT NULL,
            generation  integer NOT NULL,
            ordinal     integer NOT NULL,
            text        text NOT NULL,
            page_start  integer NULL,
            page_end    integer NULL,
            language    varchar(5) NOT NULL,
            search      tsvector NOT NULL,
            created_at  timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT uq_kchunk_ordinal UNIQUE (version_id, generation, ordinal),
            CONSTRAINT fk_kchunk_version FOREIGN KEY (tenant_id, version_id)
                REFERENCES knowledge_document_versions (tenant_id, id) ON DELETE CASCADE,
            CONSTRAINT fk_kchunk_section FOREIGN KEY (tenant_id, section_id)
                REFERENCES knowledge_sections (tenant_id, id) ON DELETE CASCADE
        )
        """
    )
    op.execute("CREATE INDEX ix_kchunk_search ON knowledge_chunks USING gin (search)")
    op.execute("CREATE INDEX ix_kchunk_eligible ON knowledge_chunks "
               "(tenant_id, version_id, generation, language)")
    op.execute("CREATE INDEX ix_kchunk_section ON knowledge_chunks (tenant_id, section_id)")

    op.execute(
        f"""
        CREATE TABLE knowledge_events (
            id            uuid PRIMARY KEY,
            tenant_id     uuid NOT NULL REFERENCES tenants (id) ON DELETE CASCADE,
            document_id   uuid NOT NULL,
            version_id    uuid NULL,
            actor_user_id uuid NULL REFERENCES users (id) ON DELETE SET NULL,
            event         varchar(30) NOT NULL,
            detail        jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            created_at    timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT fk_kevent_document FOREIGN KEY (tenant_id, document_id)
                REFERENCES knowledge_documents (tenant_id, id) ON DELETE CASCADE,
            CONSTRAINT fk_kevent_version FOREIGN KEY (tenant_id, version_id)
                REFERENCES knowledge_document_versions (tenant_id, id)
                ON DELETE SET NULL (version_id),
            CONSTRAINT ck_kevent_event CHECK (event IN ({_in(EVENTS)}))
        )
        """
    )
    op.execute("CREATE INDEX ix_kevent_document ON knowledge_events "
               "(tenant_id, document_id, created_at)")

    rls = _rls()
    for table in TABLES:
        rls.enable_tenant_rls(table)

    op.execute("ALTER TABLE whatsapp_bot_turns "
               "ADD COLUMN citations jsonb NOT NULL DEFAULT '[]'::jsonb")
    op.execute("ALTER TABLE whatsapp_bot_turns ADD COLUMN answer_mode varchar(16) NULL")

    _backfill()


def _backfill() -> None:
    """``knowledge_articles`` → documents / versions / sections / events
    (design §8.4). Deleted rows are skipped."""
    live = "a.deleted_at IS NULL"
    # One document per article key: the published version's title, else the latest's.
    op.execute(
        f"""
        INSERT INTO knowledge_documents
            (id, tenant_id, title, category, language, origin, created_by,
             created_at, updated_at)
        SELECT DISTINCT ON (a.tenant_id, a.article_key)
               a.article_key, a.tenant_id, a.title, a.category, a.language,
               CASE WHEN EXISTS (
                        SELECT 1 FROM knowledge_articles b
                         WHERE b.tenant_id = a.tenant_id AND b.article_key = a.article_key
                           AND b.deleted_at IS NULL
                           AND (b.source_file_id IS NOT NULL OR b.source_pages IS NOT NULL))
                    THEN 'UPLOAD' ELSE 'AUTHORED' END,
               (SELECT b.authored_by FROM knowledge_articles b
                 WHERE b.tenant_id = a.tenant_id AND b.article_key = a.article_key
                 ORDER BY b.version LIMIT 1),
               (SELECT min(b.created_at) FROM knowledge_articles b
                 WHERE b.tenant_id = a.tenant_id AND b.article_key = a.article_key),
               now()
          FROM knowledge_articles a
         WHERE {live}
         ORDER BY a.tenant_id, a.article_key, (a.status = 'PUBLISHED') DESC, a.version DESC
        """
    )
    later_publish = (
        "EXISTS (SELECT 1 FROM knowledge_articles b WHERE b.tenant_id = a.tenant_id "
        "AND b.article_key = a.article_key AND b.version > a.version "
        "AND b.status IN ('PUBLISHED', 'ARCHIVED') AND b.deleted_at IS NULL)"
    )
    op.execute(
        f"""
        INSERT INTO knowledge_document_versions
            (id, tenant_id, document_id, version_no, status, source_file_id, mime_type,
             extractor, extraction_report, effective_from, effective_to, review_due_at,
             created_by, submitted_by, submitted_at, approved_by, approved_at,
             self_approved, published_at, superseded_at, archived_at, stale_reason,
             index_generation, created_at, updated_at)
        SELECT a.id, a.tenant_id, a.article_key, a.version,
               CASE
                 WHEN a.stale_reason = 'SOURCE_REPLACED' AND a.status = 'PUBLISHED'
                      THEN 'SUPERSEDED'
                 WHEN a.stale_reason = 'SOURCE_REPLACED' AND a.status IN ('DRAFT', 'IN_REVIEW')
                      THEN 'ARCHIVED'
                 WHEN a.status = 'DRAFT' THEN 'EXTRACTED'
                 WHEN a.status = 'IN_REVIEW' THEN 'IN_REVIEW'
                 WHEN a.status = 'PUBLISHED' THEN 'PUBLISHED'
                 WHEN a.status = 'ARCHIVED' AND {later_publish} THEN 'SUPERSEDED'
                 ELSE 'ARCHIVED'
               END,
               a.source_file_id,
               CASE WHEN a.source_file_id IS NOT NULL OR a.source_pages IS NOT NULL
                    THEN 'application/pdf' END,
               'backfill',
               jsonb_build_object('backfilled', true, 'article_id', a.id::text),
               a.effective_from,
               CASE WHEN a.effective_to >= a.effective_from THEN a.effective_to END,
               a.review_due_at,
               a.authored_by,
               CASE WHEN a.submitted_at IS NOT NULL THEN a.authored_by END,
               a.submitted_at,
               a.approved_by, a.approved_at,
               (a.approved_by IS NOT NULL AND a.approved_by = a.authored_by),
               CASE WHEN a.status IN ('PUBLISHED', 'ARCHIVED') THEN a.approved_at END,
               CASE WHEN (a.status = 'ARCHIVED' AND {later_publish})
                         OR (a.status = 'PUBLISHED' AND a.stale_reason = 'SOURCE_REPLACED')
                    THEN a.updated_at END,
               CASE WHEN a.status = 'ARCHIVED' AND NOT {later_publish} THEN a.updated_at END,
               CASE WHEN a.stale_reason IN ('SOURCE_DELETED', 'REVIEW_OVERDUE')
                    THEN a.stale_reason END,
               0, a.created_at, a.updated_at
          FROM knowledge_articles a
         WHERE {live}
        """
    )
    op.execute(
        f"""
        INSERT INTO knowledge_sections
            (id, tenant_id, version_id, ordinal, heading, body, page_start, page_end,
             created_at, updated_at)
        SELECT gen_random_uuid(), a.tenant_id, a.id, 1,
               CASE WHEN a.title <> d.title THEN left(a.title, 300) END,
               a.body,
               lower(a.source_pages),
               CASE WHEN a.source_pages IS NOT NULL THEN upper(a.source_pages) - 1 END,
               a.created_at, a.updated_at
          FROM knowledge_articles a
          JOIN knowledge_documents d ON d.tenant_id = a.tenant_id AND d.id = a.article_key
         WHERE {live}
        """
    )
    op.execute(
        """
        UPDATE knowledge_documents d SET published_version_id = v.id
          FROM knowledge_document_versions v
         WHERE v.tenant_id = d.tenant_id AND v.document_id = d.id AND v.status = 'PUBLISHED'
        """
    )
    op.execute(
        """
        UPDATE knowledge_documents d SET archived_at = now()
         WHERE NOT EXISTS (SELECT 1 FROM knowledge_document_versions v
                            WHERE v.tenant_id = d.tenant_id AND v.document_id = d.id
                              AND v.status <> 'ARCHIVED')
        """
    )
    # Synthetic audit rows, marked backfilled (no document text).
    detail = "jsonb_build_object('backfilled', true, 'article_id', a.id::text)"
    op.execute(
        f"""
        INSERT INTO knowledge_events
            (id, tenant_id, document_id, version_id, actor_user_id, event, detail, created_at)
        SELECT gen_random_uuid(), a.tenant_id, a.article_key, a.id, a.authored_by,
               CASE WHEN a.source_file_id IS NOT NULL OR a.source_pages IS NOT NULL
                    THEN 'UPLOADED' ELSE 'CREATED' END, {detail}, a.created_at
          FROM knowledge_articles a WHERE {live}
        UNION ALL
        SELECT gen_random_uuid(), a.tenant_id, a.article_key, a.id, a.authored_by,
               'SUBMITTED', {detail}, a.submitted_at
          FROM knowledge_articles a WHERE {live} AND a.submitted_at IS NOT NULL
        UNION ALL
        SELECT gen_random_uuid(), a.tenant_id, a.article_key, a.id, a.approved_by,
               'APPROVED', {detail}, a.approved_at
          FROM knowledge_articles a WHERE {live} AND a.approved_at IS NOT NULL
        UNION ALL
        SELECT gen_random_uuid(), a.tenant_id, a.article_key, a.id, a.approved_by,
               'PUBLISHED', {detail}, a.approved_at
          FROM knowledge_articles a WHERE {live} AND a.approved_at IS NOT NULL
               AND a.status IN ('PUBLISHED', 'ARCHIVED')
        """
    )


def downgrade() -> None:
    op.execute("ALTER TABLE whatsapp_bot_turns DROP COLUMN IF EXISTS answer_mode")
    op.execute("ALTER TABLE whatsapp_bot_turns DROP COLUMN IF EXISTS citations")
    rls = _rls()
    for table in reversed(TABLES):
        rls.disable_tenant_rls(table)
    op.execute("DROP TABLE knowledge_events")
    op.execute("DROP TABLE knowledge_chunks")
    op.execute("DROP TABLE knowledge_sections")
    op.execute("ALTER TABLE knowledge_documents DROP CONSTRAINT fk_kdoc_published_version")
    op.execute("DROP TABLE knowledge_document_versions")
    op.execute("DROP TABLE knowledge_documents")
    op.drop_constraint("uq_file_entities_tenant_id", "file_entities", type_="unique")
