"""School knowledge pages (Settings → School knowledge; SCHOOL_ADMIN only).

Thin wrappers: every action goes through ``/api/v1/knowledge``. Gated on
the ``whatsapp_ai_enabled`` feature at the router include. (K1 keeps these
pages minimal; the full review UI is a follow-up.)
"""

import uuid
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.exceptions import NotFoundException
from app.models.knowledge import VersionStatus
from app.models.tenant import Tenant
from app.models.user import Role
from app.services.auth_service import get_auth_service
from app.services.knowledge_service import get_knowledge_service, is_served
from app.templates_config import templates
from app.utils.tenant_context import (
    get_current_language,
    get_current_user_id_or_none,
    get_current_user_role,
    get_tenant_id,
)
from app.utils.tenant_dates import tenant_today

router = APIRouter(prefix="/settings/knowledge", tags=["knowledge"])

_FILTERS = ("ALL", "EXTRACTED", "IN_REVIEW", "APPROVED", "PUBLISHED", "EXTRACTION_FAILED",
            "STALE")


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


def _not_admin() -> bool:
    return get_current_user_role() not in (Role.SCHOOL_ADMIN.value, Role.SUPER_ADMIN.value)


async def _context(request: Request, db: AsyncSession) -> dict:
    user = await get_auth_service().get_current_user(db, get_current_user_id_or_none())
    tenant = await db.get(Tenant, get_tenant_id())
    return {
        "request": request,
        "user": user,
        "tenant": tenant,
        "today": tenant_today(tenant),
        "current_language": get_current_language(),
        # Afrikaans only for South African schools (jurisdiction rule).
        "languages": await get_knowledge_service().languages_for(db, tenant),
        "active_tab": "knowledge",
    }


@router.get("", response_class=HTMLResponse)
async def knowledge_index(request: Request, status: str = "ALL",
                          db: AsyncSession = Depends(get_db)):
    if (redirect := _require_auth(request)) is not None:
        return redirect
    if _not_admin():
        return RedirectResponse(url="/dashboard", status_code=302)
    status = status if status in _FILTERS else "ALL"
    svc = get_knowledge_service()
    if status == "ALL":
        views = await svc.list_documents(db)
    elif status == "STALE":
        views = await svc.list_documents(db, stale_only=True)
    else:
        views = await svc.list_documents(db, status=status)
    ctx = await _context(request, db)
    ctx.update({
        "views": views,
        "status_filter": status,
        "filters": _FILTERS,
        "counts": await svc.counts(db),
        "approval": await svc.approval_rule(db),
    })
    return templates.TemplateResponse("knowledge/index.html", ctx)


@router.get("/new", response_class=HTMLResponse)
async def knowledge_new(request: Request, db: AsyncSession = Depends(get_db)):
    if (redirect := _require_auth(request)) is not None:
        return redirect
    if _not_admin():
        return RedirectResponse(url="/dashboard", status_code=302)
    ctx = await _context(request, db)
    return templates.TemplateResponse("knowledge/edit.html", ctx)


@router.get("/{document_id}", response_class=HTMLResponse)
async def knowledge_detail(document_id: uuid.UUID, request: Request,
                           version: uuid.UUID | None = None,
                           db: AsyncSession = Depends(get_db)):
    if (redirect := _require_auth(request)) is not None:
        return redirect
    if _not_admin():
        return RedirectResponse(url="/dashboard", status_code=302)
    svc = get_knowledge_service()
    try:
        view = await svc.document_view(db, document_id)
    except NotFoundException:
        return RedirectResponse(url="/settings/knowledge", status_code=302)
    selected = next((v for v in view.versions if v.id == version), None) or \
        view.open_version or view.published or view.latest
    ctx = await _context(request, db)
    ctx.update({
        "view": view,
        "selected": selected,
        "sections": await svc.sections(db, selected.id) if selected else [],
        "served": {v.id: is_served(view.document, v, ctx["today"]) for v in view.versions},
        "processing": selected is not None and selected.status in (
            VersionStatus.UPLOADED.value, VersionStatus.EXTRACTING.value),
        "approval": await svc.approval_rule(db),
    })
    return templates.TemplateResponse("knowledge/document.html", ctx)
