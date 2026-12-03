"""School knowledge articles API (SCHOOL_ADMIN only; design §13).

Authoring, review, approval and staleness for the policy articles the
WhatsApp assistant may quote, plus PDF import and a search preview that
shows admins exactly what the assistant would cite. Gated on the
``whatsapp_ai_enabled`` feature (router include in ``app/api/v1``).
"""

import uuid
from datetime import date, datetime

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.exceptions import ValidationException
from app.models.file_entity import FileEntity
from app.models.knowledge_article import KNOWLEDGE_BODY_MAX, KnowledgeArticle, KnowledgeStatus
from app.models.tenant import Tenant
from app.models.user import Role, User
from app.schemas.common import APIResponse
from app.services.knowledge_service import (
    CATEGORY_MAX,
    PDF_MAX_BYTES,
    QUERY_MAX_CHARS,
    TITLE_MAX,
    KnowledgeHit,
    get_knowledge_service,
    pages_tuple,
)
from app.utils.permissions import require_role
from app.utils.tenant_context import get_tenant_id
from app.utils.tenant_dates import tenant_today

router = APIRouter(prefix="/knowledge", tags=["Knowledge"])


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

class ArticleCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=TITLE_MAX)
    body: str = Field(min_length=1, max_length=KNOWLEDGE_BODY_MAX)
    language: str = Field(pattern="^(en|af)$")
    category: str | None = Field(default=None, max_length=CATEGORY_MAX)
    effective_from: date | None = None
    effective_to: date | None = None
    review_due_at: date | None = None


class ArticleUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=1, max_length=TITLE_MAX)
    body: str | None = Field(default=None, min_length=1, max_length=KNOWLEDGE_BODY_MAX)
    language: str | None = Field(default=None, pattern="^(en|af)$")
    category: str | None = Field(default=None, max_length=CATEGORY_MAX)
    effective_from: date | None = None
    effective_to: date | None = None
    review_due_at: date | None = None


class RenewReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    review_due_at: date | None = None


class KnowledgeSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    require_second_approver: bool


class PageRange(BaseModel):
    first: int
    last: int


class ArticleOut(BaseModel):
    id: uuid.UUID
    article_key: uuid.UUID
    version: int
    status: str
    title: str
    body: str
    category: str | None
    language: str
    effective_from: date
    effective_to: date | None
    review_due_at: date
    source_file_id: uuid.UUID | None
    source_file_name: str | None
    source_pages: PageRange | None
    authored_by: uuid.UUID
    author_name: str | None
    submitted_at: datetime | None
    approved_by: uuid.UUID | None
    approver_name: str | None
    approved_at: datetime | None
    stale_reason: str | None
    served: bool                     # would the assistant quote it today
    created_at: datetime
    updated_at: datetime


class SearchHitOut(BaseModel):
    article_id: uuid.UUID
    title: str
    version: int
    language: str
    effective_from: date
    excerpt: str
    source_pages: PageRange | None
    rank: float
    coverage: float
    cross_language: bool


class SearchOut(BaseModel):
    query_language: str
    no_answer: bool
    searched_languages: list[str]
    hits: list[SearchHitOut]


class SourceOut(BaseModel):
    file_id: uuid.UUID
    name: str
    uploaded_at: datetime
    articles: int
    deleted: bool


class ImportOut(BaseModel):
    file_id: uuid.UUID
    pages: int
    replaced_articles: int
    drafts: list[ArticleOut]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _range(value) -> PageRange | None:
    pages = pages_tuple(value)
    return PageRange(first=pages[0], last=pages[1]) if pages else None


def _served(a: KnowledgeArticle, today: date) -> bool:
    return (
        a.status == KnowledgeStatus.PUBLISHED.value
        and a.stale_reason is None
        and a.effective_from <= today
        and (a.effective_to is None or a.effective_to >= today)
        and a.review_due_at >= today
    )


async def _out(db: AsyncSession, articles: list[KnowledgeArticle]) -> list[ArticleOut]:
    tenant_id = get_tenant_id()
    tenant = await db.get(Tenant, tenant_id)
    today = tenant_today(tenant)
    user_ids = {a.authored_by for a in articles} | {a.approved_by for a in articles if a.approved_by}
    names: dict[uuid.UUID, str] = {}
    if user_ids:
        rows = (await db.execute(
            select(User.id, User.first_name, User.last_name).where(
                User.tenant_id == tenant_id, User.id.in_(user_ids))
        )).all()
        names = {r.id: f"{r.first_name} {r.last_name}".strip() for r in rows}
    file_ids = {a.source_file_id for a in articles if a.source_file_id}
    files: dict[uuid.UUID, str] = {}
    if file_ids:
        rows = (await db.execute(
            select(FileEntity.id, FileEntity.original_name).where(
                FileEntity.tenant_id == tenant_id, FileEntity.id.in_(file_ids))
        )).all()
        files = {r.id: r.original_name for r in rows}
    return [
        ArticleOut(
            id=a.id, article_key=a.article_key, version=a.version, status=a.status,
            title=a.title, body=a.body, category=a.category, language=a.language,
            effective_from=a.effective_from, effective_to=a.effective_to,
            review_due_at=a.review_due_at, source_file_id=a.source_file_id,
            source_file_name=files.get(a.source_file_id) if a.source_file_id else None,
            source_pages=_range(a.source_pages), authored_by=a.authored_by,
            author_name=names.get(a.authored_by), submitted_at=a.submitted_at,
            approved_by=a.approved_by,
            approver_name=names.get(a.approved_by) if a.approved_by else None,
            approved_at=a.approved_at, stale_reason=a.stale_reason,
            served=_served(a, today), created_at=a.created_at, updated_at=a.updated_at,
        )
        for a in articles
    ]


async def _one(db: AsyncSession, article: KnowledgeArticle) -> ArticleOut:
    await db.refresh(article)
    return (await _out(db, [article]))[0]


def _hit_out(hit: KnowledgeHit) -> SearchHitOut:
    pages = hit.source_pages
    return SearchHitOut(
        article_id=hit.article_id, title=hit.title, version=hit.version,
        language=hit.language, effective_from=hit.effective_from, excerpt=hit.excerpt,
        source_pages=PageRange(first=pages[0], last=pages[1]) if pages else None,
        rank=round(hit.rank, 4), coverage=round(hit.coverage, 3),
        cross_language=hit.cross_language,
    )


# ---------------------------------------------------------------------------
# Collection-level routes (before /{article_id})
# ---------------------------------------------------------------------------

@router.get("", response_model=APIResponse[list[ArticleOut]])
@require_role(Role.SCHOOL_ADMIN)
async def list_articles(
    status: str | None = Query(None, pattern="^(DRAFT|IN_REVIEW|PUBLISHED|ARCHIVED)$"),
    language: str | None = Query(None, pattern="^(en|af)$"),
    stale: bool = Query(False),
    db: AsyncSession = Depends(get_db),
):
    """The latest version of every article, or every version in ``status``."""
    rows = await get_knowledge_service().list_articles(
        db, status=status, language=language, stale_only=stale)
    return APIResponse(data=await _out(db, rows))


@router.post("", response_model=APIResponse[ArticleOut])
@require_role(Role.SCHOOL_ADMIN)
async def create_article(data: ArticleCreate, db: AsyncSession = Depends(get_db)):
    article = await get_knowledge_service().create_draft(db, **data.model_dump())
    return APIResponse(data=await _one(db, article), message="Draft saved")


@router.get("/settings", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN)
async def get_settings(db: AsyncSession = Depends(get_db)):
    return APIResponse(data=await get_knowledge_service().approval_rule(db))


@router.put("/settings", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN)
async def update_settings(data: KnowledgeSettings, db: AsyncSession = Depends(get_db)):
    svc = get_knowledge_service()
    await svc.update_settings(db, require_second_approver=data.require_second_approver)
    return APIResponse(data=await svc.approval_rule(db), message="Settings saved")


@router.get("/search", response_model=APIResponse[SearchOut])
@require_role(Role.SCHOOL_ADMIN)
async def search_preview(
    q: str = Query(..., min_length=1, max_length=QUERY_MAX_CHARS),
    language: str = Query("en", pattern="^(en|af)$"),
    db: AsyncSession = Depends(get_db),
):
    """What the assistant would quote for this question (published,
    eligible articles only, same thresholds)."""
    result = await get_knowledge_service().search(db, get_tenant_id(), q, language)
    return APIResponse(data=SearchOut(
        query_language=result.query_language, no_answer=result.no_answer,
        searched_languages=list(result.searched_languages),
        hits=[_hit_out(h) for h in result.hits],
    ))


@router.get("/sources", response_model=APIResponse[list[SourceOut]])
@require_role(Role.SCHOOL_ADMIN)
async def list_sources(db: AsyncSession = Depends(get_db)):
    """PDF documents articles were imported from (for "replaces")."""
    tenant_id = get_tenant_id()
    rows = (await db.execute(
        select(FileEntity.id, FileEntity.original_name, FileEntity.created_at,
               FileEntity.deleted_at, func.count(KnowledgeArticle.id))
        .join(KnowledgeArticle, KnowledgeArticle.source_file_id == FileEntity.id)
        .where(FileEntity.tenant_id == tenant_id, KnowledgeArticle.tenant_id == tenant_id,
               KnowledgeArticle.deleted_at.is_(None))
        .group_by(FileEntity.id, FileEntity.original_name, FileEntity.created_at,
                  FileEntity.deleted_at)
        .order_by(FileEntity.created_at.desc())
    )).all()
    return APIResponse(data=[
        SourceOut(file_id=r[0], name=r[1], uploaded_at=r[2], deleted=r[3] is not None,
                  articles=r[4])
        for r in rows
    ])


@router.post("/import-pdf", response_model=APIResponse[ImportOut])
@require_role(Role.SCHOOL_ADMIN)
async def import_pdf(
    file: UploadFile = File(...),
    language: str = Form(..., pattern="^(en|af)$"),
    category: str | None = Form(None, max_length=CATEGORY_MAX),
    effective_from: date | None = Form(None),
    replaces_file_id: uuid.UUID | None = Form(None),
    db: AsyncSession = Depends(get_db),
):
    """Store a policy PDF and propose DRAFT articles with page ranges."""
    content = await file.read(PDF_MAX_BYTES + 1)
    if len(content) > PDF_MAX_BYTES:
        raise ValidationException([{"field": "file", "message": "The PDF is too large."}])
    result = await get_knowledge_service().import_pdf(
        db, content=content, filename=file.filename or "document.pdf", language=language,
        category=category or None, effective_from=effective_from,
        replaces_file_id=replaces_file_id,
    )
    drafts = await _out(db, result.articles)
    return APIResponse(
        data=ImportOut(file_id=result.file.id, pages=result.pages,
                       replaced_articles=result.replaced_articles, drafts=drafts),
        message=f"{len(drafts)} draft(s) created",
    )


# ---------------------------------------------------------------------------
# One article
# ---------------------------------------------------------------------------

@router.get("/{article_id}", response_model=APIResponse[ArticleOut])
@require_role(Role.SCHOOL_ADMIN)
async def get_article(article_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    article = await get_knowledge_service().get_article(db, article_id)
    return APIResponse(data=(await _out(db, [article]))[0])


@router.get("/{article_id}/versions", response_model=APIResponse[list[ArticleOut]])
@require_role(Role.SCHOOL_ADMIN)
async def article_versions(article_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    svc = get_knowledge_service()
    article = await svc.get_article(db, article_id)
    return APIResponse(data=await _out(db, await svc.versions(db, article.article_key)))


@router.put("/{article_id}", response_model=APIResponse[ArticleOut])
@require_role(Role.SCHOOL_ADMIN)
async def update_article(article_id: uuid.UUID, data: ArticleUpdate,
                         db: AsyncSession = Depends(get_db)):
    article = await get_knowledge_service().update_draft(
        db, article_id, data.model_dump(exclude_unset=True))
    return APIResponse(data=await _one(db, article), message="Draft saved")


@router.post("/{article_id}/submit", response_model=APIResponse[ArticleOut])
@require_role(Role.SCHOOL_ADMIN)
async def submit_article(article_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    article = await get_knowledge_service().submit_for_review(db, article_id)
    return APIResponse(data=await _one(db, article), message="Submitted for review")


@router.post("/{article_id}/return-to-draft", response_model=APIResponse[ArticleOut])
@require_role(Role.SCHOOL_ADMIN)
async def return_article(article_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    article = await get_knowledge_service().return_to_draft(db, article_id)
    return APIResponse(data=await _one(db, article), message="Returned to draft")


@router.post("/{article_id}/approve", response_model=APIResponse[ArticleOut])
@require_role(Role.SCHOOL_ADMIN)
async def approve_article(article_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    article = await get_knowledge_service().approve(db, article_id)
    return APIResponse(data=await _one(db, article), message="Published")


@router.post("/{article_id}/archive", response_model=APIResponse[ArticleOut])
@require_role(Role.SCHOOL_ADMIN)
async def archive_article(article_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    article = await get_knowledge_service().archive(db, article_id)
    return APIResponse(data=await _one(db, article), message="Archived")


@router.post("/{article_id}/new-version", response_model=APIResponse[ArticleOut])
@require_role(Role.SCHOOL_ADMIN)
async def new_version(article_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    article = await get_knowledge_service().new_version(db, article_id)
    return APIResponse(data=await _one(db, article), message="New draft version created")


@router.post("/{article_id}/renew-review", response_model=APIResponse[ArticleOut])
@require_role(Role.SCHOOL_ADMIN)
async def renew_review(article_id: uuid.UUID, data: RenewReview,
                       db: AsyncSession = Depends(get_db)):
    article = await get_knowledge_service().renew_review(db, article_id, data.review_due_at)
    return APIResponse(data=await _one(db, article), message="Review renewed")


@router.delete("/{article_id}", response_model=APIResponse)
@require_role(Role.SCHOOL_ADMIN)
async def delete_article(article_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    await get_knowledge_service().delete_draft(db, article_id)
    return APIResponse(message="Draft deleted")
