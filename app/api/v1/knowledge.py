"""School knowledge API (SCHOOL_ADMIN only; design §9, K1).

Documents, versions and sections: upload a policy PDF or Word document
(extracted by the ``knowledge_ingest`` job) or type a document, review and
correct its sections, submit / return / approve / publish, withdraw or
archive, countersign self-approvals, renew reviews, retry failed
extraction, and a search preview through the retrieval port that shows admins exactly what
the WhatsApp assistant would quote. Gated on the ``whatsapp_ai_enabled``
feature (router include in ``app/api/v1``).
"""

import uuid
from datetime import date, datetime
from typing import Any

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.exceptions import ValidationException
from app.models.file_entity import FileEntity
from app.models.knowledge import (
    HEADING_MAX,
    SECTION_BODY_MAX,
    WITHDRAW_REASON_MAX,
    KnowledgeDocument,
    KnowledgeDocumentVersion,
    KnowledgeEvent,
    KnowledgeSection,
)
from app.models.tenant import Tenant
from app.models.user import Role, User
from app.schemas.common import APIResponse
from app.services.knowledge_service import (
    CATEGORY_MAX,
    PDF_MAX_BYTES,
    QUERY_MAX_CHARS,
    TITLE_MAX,
    DocumentView,
    get_knowledge_service,
    is_served,
)
from app.services.wa_bot import retrieval
from app.utils.permissions import require_role
from app.utils.tenant_context import get_tenant_id
from app.utils.tenant_dates import tenant_today

router = APIRouter(prefix="/knowledge", tags=["Knowledge"])

_STATUS_PATTERN = ("^(UPLOADED|EXTRACTING|EXTRACTION_FAILED|EXTRACTED|IN_REVIEW|APPROVED|"
                   "PUBLISHED|SUPERSEDED|WITHDRAWN|ARCHIVED)$")


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

class DocumentCreate(BaseModel):
    """An authored (typed) document: one section."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=TITLE_MAX)
    body: str = Field(min_length=1, max_length=SECTION_BODY_MAX)
    language: str = Field(pattern="^(en|af)$")
    category: str | None = Field(default=None, max_length=CATEGORY_MAX)
    effective_from: date | None = None
    effective_to: date | None = None
    review_due_at: date | None = None


class DocumentUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=1, max_length=TITLE_MAX)
    category: str | None = Field(default=None, max_length=CATEGORY_MAX)


class NewVersion(BaseModel):
    """The next version of a document: a copy of the published version's
    sections, or one section with ``body``."""

    model_config = ConfigDict(extra="forbid")

    body: str | None = Field(default=None, min_length=1, max_length=SECTION_BODY_MAX)
    effective_from: date | None = None
    effective_to: date | None = None
    review_due_at: date | None = None


class VersionUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    effective_from: date | None = None
    effective_to: date | None = None
    review_due_at: date | None = None


class SectionEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    body: str = Field(min_length=1, max_length=SECTION_BODY_MAX)
    heading: str | None = Field(default=None, max_length=HEADING_MAX)


class ReturnBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str | None = Field(default=None, max_length=WITHDRAW_REASON_MAX)


class WithdrawBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=WITHDRAW_REASON_MAX)


class RenewReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    review_due_at: date | None = None


class KnowledgeSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    require_second_approver: bool | None = None
    allow_self_approval: bool | None = None


class VersionOut(BaseModel):
    id: uuid.UUID
    document_id: uuid.UUID
    version_no: int
    status: str
    served: bool                       # would the assistant quote it today
    source_file_id: uuid.UUID | None
    source_file_name: str | None
    content_sha256: str | None
    mime_type: str | None
    page_count: int | None
    extractor: str | None
    extractor_version: str | None
    effective_from: date
    effective_to: date | None
    review_due_at: date
    stale_reason: str | None
    index_generation: int
    created_by: uuid.UUID | None
    created_by_name: str | None
    submitted_by: uuid.UUID | None
    submitted_at: datetime | None
    approved_by: uuid.UUID | None
    approved_by_name: str | None
    approved_at: datetime | None
    self_approved: bool
    countersigned_by: uuid.UUID | None
    countersigned_at: datetime | None
    published_at: datetime | None
    superseded_at: datetime | None
    withdrawn_by: uuid.UUID | None
    withdrawn_at: datetime | None
    withdraw_reason: str | None
    archived_at: datetime | None
    failure: dict[str, Any] | None     # extraction_report.failure
    created_at: datetime
    updated_at: datetime


class DocumentOut(BaseModel):
    id: uuid.UUID
    title: str
    category: str | None
    language: str
    origin: str
    published_version_id: uuid.UUID | None
    archived: bool
    published: VersionOut | None
    latest: VersionOut | None
    needs_countersign: bool
    created_at: datetime
    updated_at: datetime


class DocumentDetailOut(DocumentOut):
    versions: list[VersionOut]


class SectionOut(BaseModel):
    id: uuid.UUID
    ordinal: int
    heading: str | None
    body: str
    page_start: int | None
    page_end: int | None
    has_table: bool
    warnings: list[dict[str, Any]]
    edited_by: uuid.UUID | None
    edited_at: datetime | None


class EventOut(BaseModel):
    id: uuid.UUID
    version_id: uuid.UUID | None
    event: str
    actor_user_id: uuid.UUID | None
    actor_name: str | None
    detail: dict[str, Any]
    created_at: datetime


class VersionDetailOut(VersionOut):
    document: DocumentOut
    sections: list[SectionOut]
    warnings: list[dict[str, Any]]           # per section, flattened with ordinal
    extraction_report: dict[str, Any] | None
    chunks: int
    events: list[EventOut]


class SearchHitOut(BaseModel):
    document_id: uuid.UUID
    version_id: uuid.UUID
    version_no: int
    section_id: uuid.UUID
    chunk_id: uuid.UUID
    title: str
    section_heading: str | None
    page_start: int | None
    page_end: int | None
    language: str
    effective_from: date
    excerpt: str
    scores: dict[str, float]
    cross_language: bool


class SearchOut(BaseModel):
    query_language: str
    no_answer: bool
    reason: str
    strategy: str
    searched_languages: list[str]
    hits: list[SearchHitOut]


class SimilarHitOut(BaseModel):
    document_id: uuid.UUID
    version_id: uuid.UUID
    version_no: int
    section_id: uuid.UUID
    title: str
    section_heading: str | None
    page_start: int | None
    page_end: int | None
    excerpt: str


class SimilarSectionOut(BaseModel):
    section_id: uuid.UUID
    ordinal: int
    heading: str | None
    hits: list[SimilarHitOut]


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

async def _names(db: AsyncSession, ids: set) -> dict[uuid.UUID, str]:
    ids = {i for i in ids if i}
    if not ids:
        return {}
    rows = (await db.execute(
        select(User.id, User.first_name, User.last_name).where(
            User.tenant_id == get_tenant_id(), User.id.in_(ids))
    )).all()
    return {r.id: f"{r.first_name} {r.last_name}".strip() for r in rows}


async def _files(db: AsyncSession, versions: list[KnowledgeDocumentVersion]) -> dict:
    ids = {v.source_file_id for v in versions if v.source_file_id}
    if not ids:
        return {}
    rows = (await db.execute(
        select(FileEntity.id, FileEntity.original_name, FileEntity.deleted_at).where(
            FileEntity.tenant_id == get_tenant_id(), FileEntity.id.in_(ids))
    )).all()
    return {r.id: (r.original_name, r.deleted_at is None) for r in rows}


class _Ctx:
    def __init__(self, today: date, names: dict, files: dict):
        self.today, self.names, self.files = today, names, files

    def version(self, doc: KnowledgeDocument, v: KnowledgeDocumentVersion) -> VersionOut:
        file = self.files.get(v.source_file_id) if v.source_file_id else None
        file_ok = (v.source_file_id is None and v.mime_type is None) or bool(file and file[1])
        report = v.extraction_report or {}
        return VersionOut(
            id=v.id, document_id=v.document_id, version_no=v.version_no, status=v.status,
            served=is_served(doc, v, self.today, file_ok=file_ok),
            source_file_id=v.source_file_id, source_file_name=file[0] if file else None,
            content_sha256=v.content_sha256, mime_type=v.mime_type, page_count=v.page_count,
            extractor=v.extractor, extractor_version=v.extractor_version,
            effective_from=v.effective_from, effective_to=v.effective_to,
            review_due_at=v.review_due_at, stale_reason=v.stale_reason,
            index_generation=v.index_generation, created_by=v.created_by,
            created_by_name=self.names.get(v.created_by), submitted_by=v.submitted_by,
            submitted_at=v.submitted_at, approved_by=v.approved_by,
            approved_by_name=self.names.get(v.approved_by), approved_at=v.approved_at,
            self_approved=v.self_approved, countersigned_by=v.countersigned_by,
            countersigned_at=v.countersigned_at, published_at=v.published_at,
            superseded_at=v.superseded_at, withdrawn_by=v.withdrawn_by,
            withdrawn_at=v.withdrawn_at, withdraw_reason=v.withdraw_reason,
            archived_at=v.archived_at,
            failure=report.get("failure") if isinstance(report, dict) else None,
            created_at=v.created_at, updated_at=v.updated_at,
        )

    def document(self, view: DocumentView) -> DocumentOut:
        doc = view.document
        published, latest = view.published, view.latest
        return DocumentOut(
            id=doc.id, title=doc.title, category=doc.category, language=doc.language,
            origin=doc.origin, published_version_id=doc.published_version_id,
            archived=doc.archived_at is not None,
            published=self.version(doc, published) if published else None,
            latest=self.version(doc, latest) if latest else None,
            needs_countersign=any(v.self_approved and v.countersigned_at is None
                                  and v.status in ("APPROVED", "PUBLISHED")
                                  for v in view.versions),
            created_at=doc.created_at, updated_at=doc.updated_at,
        )


async def _ctx(db: AsyncSession, views: list[DocumentView]) -> _Ctx:
    tenant = await db.get(Tenant, get_tenant_id())
    versions = [v for view in views for v in view.versions]
    names = await _names(db, {u for v in versions for u in (v.created_by, v.approved_by)})
    return _Ctx(tenant_today(tenant), names, await _files(db, versions))


async def _document_detail(db: AsyncSession, document_id: uuid.UUID) -> DocumentDetailOut:
    view = await get_knowledge_service().document_view(db, document_id)
    ctx = await _ctx(db, [view])
    base = ctx.document(view)
    return DocumentDetailOut(**base.model_dump(),
                             versions=[ctx.version(view.document, v) for v in view.versions])


async def _version_out(db: AsyncSession, version_id: uuid.UUID) -> VersionOut:
    svc = get_knowledge_service()
    version = await svc.get_version(db, version_id)
    view = await svc.document_view(db, version.document_id)
    ctx = await _ctx(db, [view])
    return ctx.version(view.document, version)


def _section_out(s: KnowledgeSection) -> SectionOut:
    return SectionOut(id=s.id, ordinal=s.ordinal, heading=s.heading, body=s.body,
                      page_start=s.page_start, page_end=s.page_end, has_table=s.has_table,
                      warnings=list(s.warnings or []), edited_by=s.edited_by,
                      edited_at=s.edited_at)


async def _version_detail(db: AsyncSession, version_id: uuid.UUID) -> VersionDetailOut:
    svc = get_knowledge_service()
    version = await svc.get_version(db, version_id)
    view = await svc.document_view(db, version.document_id)
    sections = await svc.sections(db, version.id)
    events: list[KnowledgeEvent] = await svc.events(db, view.document.id, version_id=version.id)
    ctx = await _ctx(db, [view])
    ctx.names.update(await _names(db, {e.actor_user_id for e in events}))
    base = ctx.version(view.document, version)
    return VersionDetailOut(
        **base.model_dump(),
        document=ctx.document(view),
        sections=[_section_out(s) for s in sections],
        warnings=[{**w, "section_id": str(s.id), "ordinal": s.ordinal}
                  for s in sections for w in (s.warnings or [])],
        extraction_report=version.extraction_report,
        chunks=await svc.chunk_count(db, version),
        events=[EventOut(id=e.id, version_id=e.version_id, event=e.event,
                         actor_user_id=e.actor_user_id,
                         actor_name=ctx.names.get(e.actor_user_id), detail=e.detail or {},
                         created_at=e.created_at) for e in events],
    )


# ---------------------------------------------------------------------------
# Collection-level routes
# ---------------------------------------------------------------------------

@router.get("/documents", response_model=APIResponse[list[DocumentOut]])
@require_role(Role.SCHOOL_ADMIN)
async def list_documents(
    status: str | None = Query(None, pattern=_STATUS_PATTERN),
    language: str | None = Query(None, pattern="^(en|af)$"),
    stale: bool = Query(False),
    needs_countersign: bool = Query(False),
    db: AsyncSession = Depends(get_db),
):
    """Every document with its published and latest version."""
    views = await get_knowledge_service().list_documents(
        db, status=status, language=language, stale_only=stale,
        needs_countersign=needs_countersign)
    ctx = await _ctx(db, views)
    return APIResponse(data=[ctx.document(v) for v in views])


@router.post("/documents", response_model=APIResponse[VersionDetailOut])
@require_role(Role.SCHOOL_ADMIN)
async def create_document(data: DocumentCreate, db: AsyncSession = Depends(get_db)):
    """A typed document: version 1 is ready for review at once."""
    version = await get_knowledge_service().create_authored(db, **data.model_dump())
    return APIResponse(data=await _version_detail(db, version.id), message="Document saved")


@router.post("/documents/upload", response_model=APIResponse[VersionOut])
@require_role(Role.SCHOOL_ADMIN)
async def upload_document(
    file: UploadFile = File(...),
    language: str | None = Form(None, pattern="^(en|af)$"),
    title: str | None = Form(None, max_length=TITLE_MAX),
    category: str | None = Form(None, max_length=CATEGORY_MAX),
    effective_from: date | None = Form(None),
    effective_to: date | None = Form(None),
    review_due_at: date | None = Form(None),
    document_id: uuid.UUID | None = Form(None),
    db: AsyncSession = Depends(get_db),
):
    """Store a policy PDF or Word (.docx) file; extraction runs in the
    background (poll the version until it is EXTRACTED or
    EXTRACTION_FAILED). With ``document_id`` it becomes the next version of
    that document."""
    content = await file.read(PDF_MAX_BYTES + 1)
    if len(content) > PDF_MAX_BYTES:
        raise ValidationException([{"field": "file", "message": "The file is too large."}])
    version = await get_knowledge_service().upload(
        db, content=content, filename=file.filename or "document.pdf", language=language,
        title=title or None, category=category or None, effective_from=effective_from,
        effective_to=effective_to, review_due_at=review_due_at, document_id=document_id,
    )
    return APIResponse(data=await _version_out(db, version.id),
                       message="Uploaded; the document is being read")


@router.get("/settings", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN)
async def get_settings(db: AsyncSession = Depends(get_db)):
    return APIResponse(data=await get_knowledge_service().approval_rule(db))


@router.put("/settings", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN)
async def update_settings(data: KnowledgeSettings, db: AsyncSession = Depends(get_db)):
    svc = get_knowledge_service()
    await svc.update_settings(db, **data.model_dump())
    return APIResponse(data=await svc.approval_rule(db), message="Settings saved")


@router.get("/search", response_model=APIResponse[SearchOut])
@require_role(Role.SCHOOL_ADMIN)
async def search_preview(
    q: str = Query(..., min_length=1, max_length=QUERY_MAX_CHARS),
    language: str = Query("en", pattern="^(en|af)$"),
    db: AsyncSession = Depends(get_db),
):
    """What the assistant would quote for this question (through the
    retrieval port: published, eligible content only, same thresholds)."""
    tenant_id = get_tenant_id()
    languages, today = await retrieval.school_scope(db, tenant_id)
    result = await retrieval.get_retriever().retrieve(
        db, tenant_id=tenant_id, query=q, language=language, languages=languages, today=today)
    return APIResponse(data=SearchOut(
        query_language=result.query_language, no_answer=result.no_answer, reason=result.reason,
        strategy=result.strategy, searched_languages=list(result.searched_languages),
        hits=[SearchHitOut(
            document_id=h.document_id, version_id=h.version_id, version_no=h.version_no,
            section_id=h.section_id, chunk_id=h.chunk_id, title=h.title,
            section_heading=h.section_heading, page_start=h.page_start, page_end=h.page_end,
            language=h.language, effective_from=h.effective_from, excerpt=h.excerpt,
            scores={k: round(v, 4) for k, v in h.scores.items()},
            cross_language=h.cross_language,
        ) for h in result.hits],
    ))


# ---------------------------------------------------------------------------
# One document
# ---------------------------------------------------------------------------

@router.get("/documents/{document_id}", response_model=APIResponse[DocumentDetailOut])
@require_role(Role.SCHOOL_ADMIN)
async def get_document(document_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    return APIResponse(data=await _document_detail(db, document_id))


@router.put("/documents/{document_id}", response_model=APIResponse[DocumentDetailOut])
@require_role(Role.SCHOOL_ADMIN)
async def update_document(document_id: uuid.UUID, data: DocumentUpdate,
                          db: AsyncSession = Depends(get_db)):
    await get_knowledge_service().update_document(db, document_id, **data.model_dump())
    return APIResponse(data=await _document_detail(db, document_id), message="Saved")


@router.post("/documents/{document_id}/versions", response_model=APIResponse[VersionDetailOut])
@require_role(Role.SCHOOL_ADMIN)
async def new_version(document_id: uuid.UUID, data: NewVersion,
                      db: AsyncSession = Depends(get_db)):
    """A new typed version (the published one keeps answering until this
    one is published). For a new PDF / DOCX use ``/documents/upload`` with
    ``document_id``."""
    version = await get_knowledge_service().new_authored_version(
        db, document_id, **data.model_dump())
    return APIResponse(data=await _version_detail(db, version.id),
                       message="New version created")


@router.get("/documents/{document_id}/events", response_model=APIResponse[list[EventOut]])
@require_role(Role.SCHOOL_ADMIN)
async def document_events(document_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """The document's activity log (every version), oldest first."""
    svc = get_knowledge_service()
    await svc.get_document(db, document_id)          # 404 for another school's id
    events = await svc.events(db, document_id)
    names = await _names(db, {e.actor_user_id for e in events})
    return APIResponse(data=[
        EventOut(id=e.id, version_id=e.version_id, event=e.event, actor_user_id=e.actor_user_id,
                 actor_name=names.get(e.actor_user_id), detail=e.detail or {},
                 created_at=e.created_at) for e in events])


@router.post("/documents/{document_id}/archive", response_model=APIResponse[DocumentDetailOut])
@require_role(Role.SCHOOL_ADMIN)
async def archive_document(document_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    await get_knowledge_service().archive_document(db, document_id)
    return APIResponse(data=await _document_detail(db, document_id), message="Archived")


# ---------------------------------------------------------------------------
# One version
# ---------------------------------------------------------------------------

@router.get("/versions/{version_id}", response_model=APIResponse[VersionDetailOut])
@require_role(Role.SCHOOL_ADMIN)
async def get_version(version_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """Sections, warnings, extraction report and the version's audit."""
    return APIResponse(data=await _version_detail(db, version_id))


@router.get("/versions/{version_id}/similar",
            response_model=APIResponse[list[SimilarSectionOut]])
@require_role(Role.SCHOOL_ADMIN)
async def similar_published(version_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """"Similar published content" (design §10.7): per section, the
    closest live sections of the school's other documents, so a reviewer
    can withdraw or replace a document this one contradicts."""
    rows = await get_knowledge_service().similar_published(db, version_id)
    return APIResponse(data=[SimilarSectionOut(
        section_id=r["section"].id, ordinal=r["section"].ordinal, heading=r["section"].heading,
        hits=[SimilarHitOut(
            document_id=h.document_id, version_id=h.version_id, version_no=h.version_no,
            section_id=h.section_id, title=h.title, section_heading=h.section_heading,
            page_start=h.page_start, page_end=h.page_end, excerpt=h.excerpt,
        ) for h in r["hits"]],
    ) for r in rows])


@router.put("/versions/{version_id}", response_model=APIResponse[VersionOut])
@require_role(Role.SCHOOL_ADMIN)
async def update_version(version_id: uuid.UUID, data: VersionUpdate,
                         db: AsyncSession = Depends(get_db)):
    await get_knowledge_service().update_version(
        db, version_id, data.model_dump(exclude_unset=True))
    return APIResponse(data=await _version_out(db, version_id), message="Saved")


@router.delete("/versions/{version_id}", response_model=APIResponse)
@require_role(Role.SCHOOL_ADMIN)
async def delete_version(version_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    await get_knowledge_service().delete_version(db, version_id)
    return APIResponse(message="Version deleted")


@router.put("/versions/{version_id}/sections/{section_id}",
            response_model=APIResponse[SectionOut])
@require_role(Role.SCHOOL_ADMIN)
async def edit_section(version_id: uuid.UUID, section_id: uuid.UUID, data: SectionEdit,
                       db: AsyncSession = Depends(get_db)):
    section = await get_knowledge_service().edit_section(
        db, version_id, section_id, body=data.body, heading=data.heading)
    return APIResponse(data=_section_out(section), message="Section saved")


async def _transition(db: AsyncSession, version_id: uuid.UUID, message: str):
    return APIResponse(data=await _version_out(db, version_id), message=message)


@router.post("/versions/{version_id}/submit", response_model=APIResponse[VersionOut])
@require_role(Role.SCHOOL_ADMIN)
async def submit_version(version_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    await get_knowledge_service().submit(db, version_id)
    return await _transition(db, version_id, "Submitted for review")


@router.post("/versions/{version_id}/return", response_model=APIResponse[VersionOut])
@require_role(Role.SCHOOL_ADMIN)
async def return_version(version_id: uuid.UUID, data: ReturnBody | None = None,
                         db: AsyncSession = Depends(get_db)):
    await get_knowledge_service().return_to_author(
        db, version_id, reason=data.reason if data else None)
    return await _transition(db, version_id, "Returned for changes")


@router.post("/versions/{version_id}/approve", response_model=APIResponse[VersionOut])
@require_role(Role.SCHOOL_ADMIN)
async def approve_version(version_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    await get_knowledge_service().approve(db, version_id)
    return await _transition(db, version_id, "Approved")


@router.post("/versions/{version_id}/publish", response_model=APIResponse[VersionOut])
@require_role(Role.SCHOOL_ADMIN)
async def publish_version(version_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    await get_knowledge_service().publish(db, version_id)
    return await _transition(db, version_id, "Published")


@router.post("/versions/{version_id}/withdraw", response_model=APIResponse[VersionOut])
@require_role(Role.SCHOOL_ADMIN)
async def withdraw_version(version_id: uuid.UUID, data: WithdrawBody,
                           db: AsyncSession = Depends(get_db)):
    await get_knowledge_service().withdraw(db, version_id, reason=data.reason)
    return await _transition(db, version_id, "Withdrawn")


@router.post("/versions/{version_id}/countersign", response_model=APIResponse[VersionOut])
@require_role(Role.SCHOOL_ADMIN)
async def countersign_version(version_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    await get_knowledge_service().countersign(db, version_id)
    return await _transition(db, version_id, "Countersigned")


@router.post("/versions/{version_id}/renew-review", response_model=APIResponse[VersionOut])
@require_role(Role.SCHOOL_ADMIN)
async def renew_review(version_id: uuid.UUID, data: RenewReview,
                       db: AsyncSession = Depends(get_db)):
    await get_knowledge_service().renew_review(db, version_id, data.review_due_at)
    return await _transition(db, version_id, "Review renewed")


@router.post("/versions/{version_id}/retry", response_model=APIResponse[VersionOut])
@require_role(Role.SCHOOL_ADMIN)
async def retry_version(version_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    await get_knowledge_service().retry_ingestion(db, version_id)
    return await _transition(db, version_id, "Reading the document again")
