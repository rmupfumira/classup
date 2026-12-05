"""School knowledge pages (Settings → School knowledge; SCHOOL_ADMIN only).

The library list, the upload and write forms, the version review page and
the approval settings. Thin wrappers: pages read through the knowledge
service and every action goes through ``/api/v1/knowledge`` from the
browser (API-first). Gated on the ``whatsapp_ai_enabled`` feature at the
router include. Labels come from ``knowledge_labels`` (no internal codes
on screen).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings as app_settings
from app.database import get_db
from app.exceptions import NotFoundException
from app.models.knowledge import (
    SECTION_BODY_MAX,
    KnowledgeDocumentVersion,
    StaleReason,
    VersionStatus,
)
from app.models.user import Role, User
from app.services.auth_service import get_auth_service
from app.services.knowledge_ingest import STUCK_AFTER
from app.services.knowledge_service import (
    CATEGORY_MAX,
    PDF_MAX_BYTES,
    QUERY_MAX_CHARS,
    TITLE_MAX,
    DocumentView,
    get_knowledge_service,
    is_served,
)
from app.services.knowledge_text import DOCX_MIME
from app.services.wa_bot.capabilities.knowledge import citation_text
from app.templates_config import templates
from app.utils.tenant_context import (
    get_current_language,
    get_current_user_id_or_none,
    get_current_user_role,
    get_tenant_id,
)
from app.utils.tenant_dates import tenant_today, tenant_tz
from app.web import knowledge_labels as kl
from app.utils.current_tenant import current_tenant

router = APIRouter(prefix="/settings/knowledge", tags=["knowledge"])

# Library filters: "all", "attention" or a friendly state.
STATE_FILTERS: tuple[str, ...] = (
    "all", "attention", "draft", "needs_review", "processing", "in_review", "approved",
    "published", "withdrawn", "archived", "failed",
)
# The "approved" filter also matches approved versions waiting for their date.
_FILTER_MATCHES = {"approved": {"approved", "scheduled"}}


def _require_auth(request: Request):
    """Login redirect that keeps ``?next=`` (deep links survive login)."""
    if get_current_user_id_or_none():
        return None
    next_url = request.url.path
    if request.url.query:
        next_url += "?" + request.url.query
    response = RedirectResponse(url=f"/login?next={quote(next_url, safe='/?&=')}",
                                status_code=302)
    response.delete_cookie("access_token")
    return response


def _guard(request: Request):
    """Login redirect, or the dashboard for anyone but a school admin."""
    if (redirect := _require_auth(request)) is not None:
        return redirect
    if get_current_user_role() not in (Role.SCHOOL_ADMIN.value, Role.SUPER_ADMIN.value):
        return RedirectResponse(url="/dashboard", status_code=302)
    return None


def upload_limit_bytes() -> int:
    return min(PDF_MAX_BYTES, app_settings.max_upload_size_bytes)


async def _context(request: Request, db: AsyncSession, active: str) -> dict:
    user = await get_auth_service().get_current_user(db, get_current_user_id_or_none())
    tenant = await current_tenant(request, db)
    tz = tenant_tz(tenant)

    def local(d):
        return d.astimezone(tz) if isinstance(d, datetime) else d

    return {
        "request": request,
        "user": user,
        "tenant": tenant,
        "today": tenant_today(tenant),
        "current_language": get_current_language(),
        # Afrikaans only for South African schools (jurisdiction rule).
        "languages": await get_knowledge_service().languages_for(db, tenant),
        "active_tab": "knowledge",
        "kb_active": active,
        # Times are shown in the school's timezone.
        "fmt_date": lambda d: kl.format_date(local(d)),
        "local": local,
        "limits": {"title": TITLE_MAX, "category": CATEGORY_MAX, "body": SECTION_BODY_MAX,
                   "query": QUERY_MAX_CHARS, "upload_bytes": upload_limit_bytes(),
                   "upload_mb": upload_limit_bytes() // (1024 * 1024)},
    }


async def _names(db: AsyncSession, ids) -> dict[uuid.UUID, str]:
    ids = {i for i in ids if i}
    if not ids:
        return {}
    rows = (await db.execute(
        select(User.id, User.first_name, User.last_name).where(
            User.tenant_id == get_tenant_id(), User.id.in_(ids))
    )).all()
    return {r.id: f"{r.first_name} {r.last_name}".strip() for r in rows}


# ---------------------------------------------------------------------------
# Library
# ---------------------------------------------------------------------------

def filter_summaries(summaries: list[kl.DocumentSummary], state: str,
                     language: str | None) -> list[kl.DocumentSummary]:
    out = summaries
    if language:
        out = [s for s in out if s.document.language == language]
    if state == "attention":
        out = [s for s in out if s.attention]
    elif state != "all":
        wanted = _FILTER_MATCHES.get(state, {state})
        out = [s for s in out if s.states & wanted]
    return out


@router.get("", response_class=HTMLResponse)
async def knowledge_index(request: Request, state: str = "all", language: str | None = None,
                          db: AsyncSession = Depends(get_db)):
    if (redirect := _guard(request)) is not None:
        return redirect
    ctx = await _context(request, db, "library")
    state = state if state in STATE_FILTERS else "all"
    language = language if language in ctx["languages"] else None
    lang = ctx["current_language"]
    views = await get_knowledge_service().list_documents(db)
    summaries = [kl.summarise(v, ctx["today"], lang) for v in views]
    counts = {f: len(filter_summaries(summaries, f, language)) for f in STATE_FILTERS}
    ctx.update({
        "summaries": filter_summaries(summaries, state, language),
        "total": len(summaries),
        "state_filter": state,
        "language_filter": language,
        "filters": STATE_FILTERS,
        "counts": counts,
    })
    return templates.TemplateResponse("knowledge/index.html", ctx)


# ---------------------------------------------------------------------------
# Upload / write / settings
# ---------------------------------------------------------------------------

@router.get("/upload", response_class=HTMLResponse)
async def knowledge_upload(request: Request, document: uuid.UUID | None = None,
                           db: AsyncSession = Depends(get_db)):
    if (redirect := _guard(request)) is not None:
        return redirect
    ctx = await _context(request, db, "upload")
    views = await get_knowledge_service().list_documents(db, include_archived=False)
    # A new version can only be added while no other version is being prepared.
    replaceable = sorted((v for v in views if v.open_version is None),
                         key=lambda v: v.document.title.lower())
    ctx.update({
        "replaceable": replaceable,
        "busy": [v for v in views if v.open_version is not None],
        "selected_document": document if any(v.document.id == document for v in replaceable)
        else None,
        # Word uploads can be switched off (KNOWLEDGE_DOCX_ENABLED, rollback).
        "upload_formats": upload_formats(),
    })
    return templates.TemplateResponse("knowledge/upload.html", ctx)


def upload_formats() -> dict[str, str]:
    """What the file picker accepts and the extensions the page checks."""
    if app_settings.knowledge_docx_enabled:
        return {"accept": f"application/pdf,.pdf,{DOCX_MIME},.docx", "extensions": "pdf,docx"}
    return {"accept": "application/pdf,.pdf", "extensions": "pdf"}


@router.get("/new", response_class=HTMLResponse)
async def knowledge_new(request: Request, db: AsyncSession = Depends(get_db)):
    if (redirect := _guard(request)) is not None:
        return redirect
    ctx = await _context(request, db, "write")
    return templates.TemplateResponse("knowledge/edit.html", ctx)


@router.get("/approvals", response_class=HTMLResponse)
async def knowledge_approvals(request: Request, db: AsyncSession = Depends(get_db)):
    if (redirect := _guard(request)) is not None:
        return redirect
    ctx = await _context(request, db, "approvals")
    ctx["approval"] = await get_knowledge_service().approval_rule(db)
    return templates.TemplateResponse("knowledge/approvals.html", ctx)


# ---------------------------------------------------------------------------
# Version review
# ---------------------------------------------------------------------------

def is_stuck(version: KnowledgeDocumentVersion, now: datetime | None = None) -> bool:
    now = now or datetime.now(UTC)
    return (version.status in (VersionStatus.UPLOADED.value, VersionStatus.EXTRACTING.value)
            and version.updated_at < now - STUCK_AFTER)


def available_actions(view: DocumentView, version: KnowledgeDocumentVersion, today,
                      approval: dict | None, *, stuck: bool = False) -> set[str]:
    """The actions the version page offers for this state (the API still
    enforces every rule; this only hides what cannot work)."""
    doc = view.document
    st = version.status
    archived = doc.archived_at is not None
    acts: set[str] = set()
    if st == VersionStatus.EXTRACTION_FAILED.value or stuck:
        acts |= {"retry", "replace_file"}
    if st in (VersionStatus.UPLOADED.value, VersionStatus.EXTRACTING.value,
              VersionStatus.EXTRACTION_FAILED.value, VersionStatus.EXTRACTED.value):
        acts.add("delete")
    if st == VersionStatus.EXTRACTED.value:
        acts |= {"submit", "edit_sections", "edit_dates"}
    if st == VersionStatus.IN_REVIEW.value:
        acts |= {"return", "approve"}
    if st == VersionStatus.APPROVED.value:
        ended = version.effective_to is not None and version.effective_to < today
        if version.effective_from <= today and not ended and not archived:
            acts.add("publish")
        elif version.effective_from > today:
            acts.add("scheduled")
    if kl.needs_countersign(version) and approval and approval.get("can_countersign"):
        acts.add("countersign")
    if st == VersionStatus.PUBLISHED.value and doc.published_version_id == version.id:
        acts.add("withdraw")
    if (st == VersionStatus.PUBLISHED.value
            and version.stale_reason in (None, StaleReason.REVIEW_OVERDUE.value)):
        acts.add("renew_review")
    if not archived and view.open_version is None:
        acts.add("new_version")
    if not archived:
        acts.add("archive")
    return acts


def version_format(version: KnowledgeDocumentVersion) -> str | None:
    """``"docx"``, ``"pdf"`` (an upload) or None (a typed document)."""
    if version.mime_type == DOCX_MIME:
        return "docx"
    return "pdf" if version.mime_type else None


def report_summary(version: KnowledgeDocumentVersion) -> dict | None:
    report = version.extraction_report if isinstance(version.extraction_report, dict) else None
    if report and report.get("format") == "docx":
        if report.get("failure") or not report.get("sections"):
            return None
        return {
            "format": "docx",
            "paragraphs": int(report.get("paragraphs") or 0),
            "tables": int(report.get("tables") or 0),
            "chars": int(report.get("chars") or 0),
            "sections": report.get("sections") or 0,
        }
    if not report or not report.get("pages"):
        return None
    pages = report.get("pages") or []
    return {
        "pages": report.get("page_count") or len(pages),
        "chars": sum(int(p.get("chars") or 0) for p in pages),
        "low_text_pages": list(report.get("low_text_pages") or []),
        "empty_pages": list(report.get("empty_pages") or []),
        "table_pages": list(report.get("table_pages") or []),
        "sections": report.get("sections") or 0,
    }


@router.get("/versions/{version_id}", response_class=HTMLResponse)
async def knowledge_version(version_id: uuid.UUID, request: Request,
                            db: AsyncSession = Depends(get_db)):
    if (redirect := _guard(request)) is not None:
        return redirect
    svc = get_knowledge_service()
    version = await svc.get_version(db, version_id)       # 404 for another school's id
    view = await svc.document_view(db, version.document_id)
    doc = view.document
    ctx = await _context(request, db, "library")
    lang, today = ctx["current_language"], ctx["today"]
    sections = await svc.sections(db, version.id)
    events = sorted(await svc.events(db, doc.id), key=lambda e: e.created_at, reverse=True)
    approval = await svc.approval_check(db, version)
    stuck = is_stuck(version)
    names = await _names(db, {
        *(e.actor_user_id for e in events),
        *(u for v in view.versions for u in (v.created_by, v.submitted_by, v.approved_by,
                                             v.countersigned_by, v.withdrawn_by)),
    })
    version_nos = {v.id: v.version_no for v in view.versions}
    fmt = version_format(version)
    report = report_summary(version)
    ctx.update({
        "fmt": fmt,
        "view": view,
        "doc": doc,
        "v": version,
        "badge": kl.version_badge(version, today, lang),
        "flags": kl.version_flags(doc, version, today, lang),
        "served": is_served(doc, version, today, file_ok=await svc.file_available(db, version)),
        "processing": version.status in (VersionStatus.UPLOADED.value,
                                         VersionStatus.EXTRACTING.value) and not stuck,
        "stuck": stuck,
        "failure": kl.failure_label((version.extraction_report or {}).get("failure"), lang,
                                    fmt=fmt)
        if version.status == VersionStatus.EXTRACTION_FAILED.value or stuck else None,
        "sections": [{
            "s": s,
            "pages": kl.page_range(s.page_start, s.page_end, lang),
            "warnings": [kl.warning_label(w, lang, document_language=doc.language)
                         for w in (s.warnings or [])],
            # Exactly what a parent's answer would cite (in the document's language).
            "citation": citation_text(doc.title, version.effective_from, doc.language,
                                      version_no=version.version_no, section_heading=s.heading,
                                      page_start=s.page_start, page_end=s.page_end),
        } for s in sections],
        "warning_count": sum(len(s.warnings or []) for s in sections),
        "report": report,
        # Mixed PDF: the pages that look scanned and were not read.
        "scanned_notice": kl.scanned_pages_notice(report.get("low_text_pages") or [], lang)
        if report and version.status != VersionStatus.EXTRACTION_FAILED.value else None,
        "approval": approval,
        "approval_rule": await svc.approval_rule(db),
        "actions": available_actions(view, version, today, approval, stuck=stuck),
        "history": [(x, kl.version_badge(x, today, lang)) for x in view.versions],
        "events": [{
            "e": e,
            "label": kl.event_label(e.event, e.detail, lang),
            "actor": names.get(e.actor_user_id) if e.actor_user_id else None,
            "version_no": version_nos.get(e.version_id),
        } for e in events],
        "names": names,
    })
    return templates.TemplateResponse("knowledge/version.html", ctx)


@router.get("/{document_id}", response_class=HTMLResponse)
async def knowledge_document(document_id: uuid.UUID, request: Request,
                             version: uuid.UUID | None = None,
                             db: AsyncSession = Depends(get_db)):
    """A document link (notifications use it): open the version that
    needs work, else the published one, else the latest."""
    if (redirect := _guard(request)) is not None:
        return redirect
    view = await get_knowledge_service().document_view(db, document_id)
    selected = next((v for v in view.versions if v.id == version), None) or \
        view.open_version or view.published or view.latest
    if selected is None:
        raise NotFoundException("Document")
    return RedirectResponse(url=f"/settings/knowledge/versions/{selected.id}", status_code=302)
