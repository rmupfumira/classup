"""Knowledge ingestion jobs (design §9.2, §9.4, §9.7).

* ``ingest_version`` — the ``knowledge_ingest`` background job body.
  1. Claim: ``UPLOADED``/``EXTRACTING`` → ``EXTRACTING`` (short
     transaction, ``EXTRACTION_STARTED`` event). Any other state: skip
     (idempotent).
  2. Read the file from R2 (an R2 error raises: the job framework
     retries, then the sweep).
  3. Extract with pypdf (PDF) or python-docx (DOCX, by the version's
     ``mime_type``) in a worker thread (``PDF_PARSE_TIMEOUT_S`` deadline,
     ``PDF_PARSE_CONCURRENCY`` parses of either format per process),
     structure sections, chunk. PDF pages that look scanned are left out
     and listed in the report; a PDF with only such pages is ``NO_TEXT``.
  4. **One transaction**: sections + chunks of generation g +
     ``EXTRACTED`` + ``index_generation = g`` + report + event. A crash
     before the commit leaves nothing; a re-run starts again.
  A deterministic failure (not a PDF / DOCX, encrypted, corrupt, no text,
  timeout, too large, file gone) ends ``EXTRACTION_FAILED`` with the reason in
  ``extraction_report.failure``. Nothing becomes searchable before
  approval and publishing either way.
* ``sweep`` — the ``knowledge_ingest_sweep`` scheduled job (every 10
  minutes): re-enqueues versions stuck in ``UPLOADED``/``EXTRACTING`` for
  more than ``STUCK_AFTER`` (at most ``MAX_REQUEUES`` times, then
  ``EXTRACTION_FAILED``/``STUCK``), indexes versions that have sections but
  no generation yet (the K1 backfill), and deletes chunks of generations
  older than each version's ``index_generation``.
* ``reindex_version`` — the ``knowledge_reindex`` job body: builds
  generation g+1 and switches ``index_generation`` in one transaction.
"""

from __future__ import annotations

import logging
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, delete, exists, select

from app.models.file_entity import FileEntity
from app.models.knowledge import (
    KnowledgeChunk,
    KnowledgeDocument,
    KnowledgeDocumentVersion,
    KnowledgeEventType,
    KnowledgeSection,
    VersionStatus,
)
from app.services import knowledge_service as ks
from app.services import knowledge_text as kt

logger = logging.getLogger(__name__)

STUCK_AFTER = timedelta(minutes=15)
MAX_REQUEUES = 3
_CLAIMABLE = (VersionStatus.UPLOADED.value, VersionStatus.EXTRACTING.value)


def _session():
    from app.database import async_session_factory

    return async_session_factory()


def _scope(tenant_id: uuid.UUID):
    from app.utils.rls import tenant_scope

    return tenant_scope(tenant_id)


async def _locked(db, tenant_id: uuid.UUID, version_id: uuid.UUID):
    """(version, document) locked, or (None, None)."""
    document_id = (await db.execute(
        select(KnowledgeDocumentVersion.document_id).where(
            KnowledgeDocumentVersion.tenant_id == tenant_id,
            KnowledgeDocumentVersion.id == version_id,
        )
    )).scalar_one_or_none()
    if document_id is None:
        return None, None
    svc = ks.get_knowledge_service()
    await svc._lock_document(db, tenant_id, document_id)
    doc = (await db.execute(
        select(KnowledgeDocument).where(KnowledgeDocument.tenant_id == tenant_id,
                                        KnowledgeDocument.id == document_id)
        .with_for_update().execution_options(populate_existing=True)
    )).scalar_one()
    version = (await db.execute(
        select(KnowledgeDocumentVersion).where(KnowledgeDocumentVersion.tenant_id == tenant_id,
                                               KnowledgeDocumentVersion.id == version_id)
        .with_for_update().execution_options(populate_existing=True)
    )).scalar_one()
    return version, doc


Extraction = kt.PdfExtraction | kt.DocxExtraction


def _extractor(fmt: str) -> tuple[str, str]:
    if fmt == "docx":
        return "python-docx", kt.docx_version()
    return "pypdf", kt.pypdf_version()


def build_report(extraction: Extraction | None, *, sections: int = 0, chunks: int = 0,
                 failure: kt.ExtractionError | None = None,
                 section_warnings: Counter | None = None,
                 fmt: str | None = None) -> dict[str, Any]:
    """The version's ``extraction_report`` (counts and codes, no text).

    PDF: per page chars / images / table lines; ``low_text_pages`` are the
    probable scans whose text was not read (``LOW_TEXT_PAGE``). DOCX: no
    pages; paragraph, heading and table counts, and the number of sections
    with a table (``TABLE``)."""
    fmt = fmt or (extraction.format if extraction is not None else "pdf")
    name, version = _extractor(fmt)
    counts = section_warnings or Counter()
    warnings: list[dict[str, Any]] = []
    report: dict[str, Any] = {"format": fmt, "extractor": name, "extractor_version": version}
    if fmt == "docx":
        docx = extraction if isinstance(extraction, kt.DocxExtraction) else None
        if counts.get("TABLE"):
            warnings.append({"code": "TABLE", "sections": counts["TABLE"]})
        report.update({
            "page_count": None,
            "pages": [],
            "paragraphs": docx.paragraphs if docx else 0,
            "headings": docx.headings if docx else 0,
            "tables": docx.tables if docx else 0,
            "chars": docx.chars if docx else 0,
            "text_pages": 0, "empty_pages": [], "low_text_pages": [], "table_pages": [],
        })
    else:
        pages = list(extraction.pages) if isinstance(extraction, kt.PdfExtraction) else []
        low = [p.number for p in pages if p.low_text]
        empty = [p.number for p in pages if not p.text.strip()]
        tables = [p.number for p in pages if p.has_table]
        if low:
            warnings.append({"code": "LOW_TEXT_PAGE", "pages": low})
        if tables:
            warnings.append({"code": "TABLE", "pages": tables})
        report.update({
            "page_count": len(pages),
            "pages": [{"page": p.number, "chars": p.chars, "images": p.images,
                       "table_lines": p.table_lines, "low_text": p.low_text} for p in pages],
            "text_pages": len(pages) - len(empty) - len([n for n in low if n not in empty]),
            "empty_pages": empty,
            "low_text_pages": low,
            "table_pages": tables,
        })
    for code, n in sorted(counts.items()):
        if code not in ("LOW_TEXT_PAGE", "TABLE"):
            warnings.append({"code": code, "sections": n})
    report.update({
        "sections": sections,
        "chunks": chunks,
        "warnings": warnings,
        "failure": ({"code": failure.code, "message": failure.message}
                    if failure is not None else None),
        "finished_at": datetime.now(UTC).isoformat(),
    })
    return report


async def _fail(tenant_id: uuid.UUID, version_id: uuid.UUID, error: kt.ExtractionError,
                extraction: Extraction | None = None, fmt: str = "pdf") -> bool:
    svc = ks.get_knowledge_service()
    async with _session() as db:
        version, doc = await _locked(db, tenant_id, version_id)
        if version is None or version.deleted_at is not None or version.status not in _CLAIMABLE:
            await db.rollback()
            return False
        if fmt == "pdf" and version.mime_type == kt.DOCX_MIME:
            fmt = "docx"          # the sweep's STUCK path does not know the format
        if fmt == "docx" and error.message == kt.ExtractionError.MESSAGES.get(error.code) \
                and error.code in kt.ExtractionError.DOCX_MESSAGES:
            error = kt.ExtractionError(error.code, kt.ExtractionError.DOCX_MESSAGES[error.code])
        version.status = VersionStatus.EXTRACTION_FAILED.value
        version.extraction_report = build_report(extraction, failure=error, fmt=fmt)
        version.extractor, version.extractor_version = _extractor(fmt)
        if extraction is not None and extraction.page_count is not None:
            version.page_count = extraction.page_count
        version.updated_at = datetime.now(UTC)
        await svc._event(db, doc, version, KnowledgeEventType.EXTRACTION_FAILED, None,
                         {"code": error.code, "format": fmt})
        await db.commit()
    logger.info("knowledge: extraction failed for version %s (%s, %s, tenant %s)",
                version_id, fmt, error.code, tenant_id)
    return True


async def ingest_version(version_id: uuid.UUID | str, tenant_id: uuid.UUID | str) -> str:
    """Extract, structure, chunk and index one uploaded version. Returns
    ``extracted``, ``failed`` or ``skipped``."""
    version_id, tenant_id = uuid.UUID(str(version_id)), uuid.UUID(str(tenant_id))
    with _scope(tenant_id):
        return await _ingest(version_id, tenant_id)


async def _ingest(version_id: uuid.UUID, tenant_id: uuid.UUID) -> str:
    from app.services.file_service import get_file_service

    svc = ks.get_knowledge_service()
    # 1. Claim.
    async with _session() as db:
        version, doc = await _locked(db, tenant_id, version_id)
        if version is None or version.deleted_at is not None or version.status not in _CLAIMABLE:
            await db.rollback()
            return "skipped"
        version.status = VersionStatus.EXTRACTING.value
        version.updated_at = datetime.now(UTC)
        await svc._event(db, doc, version, KnowledgeEventType.EXTRACTION_STARTED, None,
                         {"attempt": version.ingest_attempts + 1})
        file = None
        if version.source_file_id is not None:
            file = (await db.execute(
                select(FileEntity).where(FileEntity.tenant_id == tenant_id,
                                         FileEntity.id == version.source_file_id)
            )).scalar_one_or_none()
        language = doc.language
        fmt = "docx" if version.mime_type == kt.DOCX_MIME else "pdf"
        await db.commit()

    if file is None or file.deleted_at is not None:
        await _fail(tenant_id, version_id, kt.ExtractionError("SOURCE_MISSING"), fmt=fmt)
        return "failed"
    # 2. The bytes (R2 errors propagate: the job is retried).
    content = await get_file_service().read_bytes(file)

    # 3. Extract and structure (pure, outside any transaction).
    extraction: Extraction | None = None
    try:
        if fmt == "docx":
            extraction = await ks.extract_docx_async(content)
            drafts = kt.structure_docx(extraction, language)
        else:
            extraction = await ks.extract_pdf_async(content)
            # Only probable scans (or nothing) → NO_TEXT: OCR is not available (D-3).
            if not extraction.usable_pages:
                raise kt.ExtractionError("NO_TEXT")
            drafts = kt.structure_sections(extraction.pages, language)
        if not drafts:
            raise kt.ExtractionError("NO_TEXT")
        if len(drafts) > kt.MAX_SECTIONS:
            raise kt.ExtractionError("TOO_LARGE")
    except kt.ExtractionError as error:
        await _fail(tenant_id, version_id, error, extraction, fmt=fmt)
        return "failed"

    # 4. One transaction: sections + chunks + EXTRACTED + generation.
    async with _session() as db:
        version, doc = await _locked(db, tenant_id, version_id)
        if (version is None or version.deleted_at is not None
                or version.status != VersionStatus.EXTRACTING.value):
            await db.rollback()
            return "skipped"
        chunks = await svc._replace_sections(db, doc, version, drafts)
        warning_counts = Counter(w["code"] for d in drafts for w in d.warnings)
        version.status = VersionStatus.EXTRACTED.value
        version.page_count = extraction.page_count
        version.extractor, version.extractor_version = _extractor(fmt)
        version.extraction_report = build_report(
            extraction, sections=len(drafts), chunks=chunks, section_warnings=warning_counts,
            fmt=fmt)
        version.updated_at = datetime.now(UTC)
        await svc._event(db, doc, version, KnowledgeEventType.EXTRACTED, None, {
            "sections": len(drafts), "chunks": chunks, "pages": extraction.page_count,
            "format": fmt, "generation": version.index_generation,
            "warnings": dict(warning_counts),
            "low_text_pages": list(extraction.low_text_pages),
        })
        await db.commit()
    logger.info("knowledge: extracted version %s: %d sections, %d chunks (tenant %s)",
                version_id, len(drafts), chunks, tenant_id)
    return "extracted"


async def reindex_version(version_id: uuid.UUID | str, tenant_id: uuid.UUID | str, *,
                          configs: dict[str, ks.SearchConfig] | None = None,
                          reason: str = "reindex") -> int | None:
    """Generation g+1 for one version, switched atomically. Returns the
    chunk count, or None when the version has nothing to index."""
    version_id, tenant_id = uuid.UUID(str(version_id)), uuid.UUID(str(tenant_id))
    svc = ks.get_knowledge_service()
    with _scope(tenant_id):
        async with _session() as db:
            version, doc = await _locked(db, tenant_id, version_id)
            if (version is None or version.deleted_at is not None
                    or version.status not in ks.INDEXED_STATUSES):
                await db.rollback()
                return None
            count = await svc._reindex_locked(db, doc, version, actor=None, reason=reason,
                                              configs=configs)
            await db.commit()
            return count


async def reindex_tenant(tenant_id: uuid.UUID, *,
                         configs: dict[str, ks.SearchConfig] | None = None,
                         reason: str = "reindex") -> int:
    """Re-index every indexed version of a school (after a search
    configuration change). Returns the number of versions."""
    with _scope(tenant_id):
        async with _session() as db:
            ids = list((await db.execute(
                select(KnowledgeDocumentVersion.id).where(
                    KnowledgeDocumentVersion.tenant_id == tenant_id,
                    KnowledgeDocumentVersion.deleted_at.is_(None),
                    KnowledgeDocumentVersion.status.in_(ks.INDEXED_STATUSES),
                )
            )).scalars().all())
    done = 0
    for vid in ids:
        if await reindex_version(vid, tenant_id, configs=configs, reason=reason) is not None:
            done += 1
        await delete_old_generations(tenant_id)
    return done


async def delete_old_generations(tenant_id: uuid.UUID) -> int:
    kdv, kchunk = KnowledgeDocumentVersion, KnowledgeChunk
    with _scope(tenant_id):
        async with _session() as db:
            result = await db.execute(
                delete(kchunk).where(
                    kchunk.tenant_id == tenant_id,
                    exists().where(kdv.tenant_id == tenant_id, kdv.id == kchunk.version_id,
                                   kchunk.generation < kdv.index_generation),
                ).execution_options(synchronize_session=False)
            )
            await db.commit()
            return result.rowcount or 0


async def _tenants_with_work(now: datetime) -> list[uuid.UUID]:
    """Schools with stuck uploads, unindexed versions or old chunk
    generations (one cross-school lookup; the work is tenant-scoped)."""
    from app.utils.rls import rls_bypass

    kdv, kchunk, ksec = KnowledgeDocumentVersion, KnowledgeChunk, KnowledgeSection
    stuck = select(kdv.tenant_id).where(kdv.deleted_at.is_(None), kdv.status.in_(_CLAIMABLE),
                                      kdv.updated_at < now - STUCK_AFTER)
    unindexed = select(kdv.tenant_id).where(
        kdv.deleted_at.is_(None), kdv.status.in_(ks.INDEXED_STATUSES), kdv.index_generation == 0,
        exists().where(ksec.tenant_id == kdv.tenant_id, ksec.version_id == kdv.id))
    old = select(kchunk.tenant_id).join(kdv, and_(kdv.tenant_id == kchunk.tenant_id, kdv.id == kchunk.version_id)) \
        .where(kchunk.generation < kdv.index_generation)
    with rls_bypass("jobs: find schools with knowledge ingestion work"):
        async with _session() as db:
            rows = (await db.execute(stuck.union(unindexed, old))).scalars().all()
    return sorted(set(rows), key=str)


async def sweep(*, now: datetime | None = None) -> dict[str, Any]:
    """The ``knowledge_ingest_sweep`` job body (idempotent)."""
    from app.jobs import enqueue

    now = now or datetime.now(UTC)
    out: dict[str, Any] = {}
    for tenant_id in await _tenants_with_work(now):
        stats = {"requeued": 0, "stuck": 0, "indexed": 0, "old_chunks_deleted": 0}
        try:
            with _scope(tenant_id):
                async with _session() as db:
                    kdv = KnowledgeDocumentVersion
                    stuck = list((await db.execute(
                        select(kdv).where(kdv.tenant_id == tenant_id, kdv.deleted_at.is_(None),
                                        kdv.status.in_(_CLAIMABLE),
                                        kdv.updated_at < now - STUCK_AFTER)
                        .with_for_update(skip_locked=True)
                    )).scalars().all())
                    requeue, give_up = [], []
                    for v in stuck:
                        if v.ingest_attempts >= MAX_REQUEUES:
                            give_up.append(v.id)
                        else:
                            v.ingest_attempts += 1
                            v.updated_at = datetime.now(UTC)
                            requeue.append(v.id)
                    unindexed = list((await db.execute(
                        select(kdv.id).where(
                            kdv.tenant_id == tenant_id, kdv.deleted_at.is_(None),
                            kdv.status.in_(ks.INDEXED_STATUSES), kdv.index_generation == 0,
                            exists().where(KnowledgeSection.tenant_id == tenant_id,
                                           KnowledgeSection.version_id == kdv.id))
                    )).scalars().all())
                    await db.commit()
                for vid in give_up:
                    if await _fail(tenant_id, vid, kt.ExtractionError("STUCK")):
                        stats["stuck"] += 1
                for vid in requeue:
                    await enqueue("knowledge_ingest", version_id=str(vid),
                                  tenant_id=str(tenant_id))
                    stats["requeued"] += 1
                for vid in unindexed:
                    if await reindex_version(vid, tenant_id, reason="backfill") is not None:
                        stats["indexed"] += 1
                stats["old_chunks_deleted"] = await delete_old_generations(tenant_id)
        except Exception:
            logger.exception("knowledge sweep failed for tenant %s", tenant_id)
            out[str(tenant_id)] = "failed"
            continue
        if any(stats.values()):
            out[str(tenant_id)] = stats
    return out
