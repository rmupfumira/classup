"""Year-end pages: rollover (admin), suggestions (class teacher), leavers (admin)."""

from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.tenant import Tenant
from app.models.user import Role
from app.services.auth_service import get_auth_service
from app.templates_config import templates
from app.utils.permissions import PermissionChecker
from app.utils.tenant_context import (
    get_current_language,
    get_current_user_id_or_none,
    get_tenant_id_or_none,
)

router = APIRouter(prefix="/year-end")


async def _render(request: Request, db: AsyncSession, by_role: dict[str, str]):
    user_id = get_current_user_id_or_none()
    if not user_id:
        next_url = request.url.path
        if request.url.query:
            next_url += "?" + request.url.query
        return RedirectResponse(f"/login?next={quote(next_url, safe='/?&=')}", status_code=302)
    user = await get_auth_service().get_current_user(db, user_id)
    tenant_id = get_tenant_id_or_none()
    if user.role not in by_role or tenant_id is None:
        return RedirectResponse("/dashboard", status_code=302)
    return templates.TemplateResponse(by_role[user.role], {
        "request": request,
        "user": user,
        "tenant": await db.get(Tenant, tenant_id),
        "permissions": PermissionChecker(user.role),
        "current_language": get_current_language(),
    })


@router.get("", response_class=HTMLResponse)
async def year_end_page(request: Request, db: AsyncSession = Depends(get_db)):
    return await _render(request, db, {
        Role.SCHOOL_ADMIN.value: "year_end/index.html",
        Role.TEACHER.value: "year_end/teacher.html",
    })


@router.get("/leavers", response_class=HTMLResponse)
async def leavers_page(request: Request, db: AsyncSession = Depends(get_db)):
    return await _render(request, db, {Role.SCHOOL_ADMIN.value: "year_end/leavers.html"})
