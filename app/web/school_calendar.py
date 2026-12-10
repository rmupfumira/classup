"""/school-calendar: the school year for families (and staff): term or
holidays now, when the next term opens, and every term, holiday and day
off this year (``school_year_view``; API ``/api/v1/school-calendar``)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.services import school_year_view as syv
from app.services.auth_service import get_auth_service
from app.templates_config import templates
from app.utils.current_tenant import current_tenant
from app.utils.tenant_context import get_current_language, get_current_user_id_or_none
from app.web._parent_context import login_redirect

router = APIRouter()


@router.get("/school-calendar", response_class=HTMLResponse)
async def school_calendar_page(request: Request, db: AsyncSession = Depends(get_db)):
    user_id = get_current_user_id_or_none()
    user = await get_auth_service().get_current_user(db, user_id) if user_id else None
    if user is None or user.tenant_id is None:
        return login_redirect(request)
    tenant = await current_tenant(request, db)
    view = await syv.load_view(db, tenant)
    return templates.TemplateResponse(
        "school_calendar/index.html",
        {
            "request": request,
            "user": user,
            "tenant": tenant,
            "view": view,
            "summary": syv.summarise(view) if view else None,
            "fmt_span": syv.fmt_span,
            "current_language": get_current_language(),
        },
    )
