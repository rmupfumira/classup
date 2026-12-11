"""/school-calendar: the school year for families (and staff): term or
holidays now, when the next term opens, and every term, holiday and day
off this year (``school_year_view``; API ``/api/v1/school-calendar``)."""

from __future__ import annotations

from datetime import date, timedelta

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.user import Role
from app.services import calendar_items_service as items_svc
from app.services import school_year_view as syv
from app.services.auth_service import get_auth_service
from app.templates_config import templates
from app.utils.current_tenant import current_tenant
from app.utils.tenant_context import get_current_language, get_current_user_id_or_none
from app.utils.tenant_dates import tenant_today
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
    today = tenant_today(tenant)
    is_admin = user.role == Role.SCHOOL_ADMIN.value
    # Dates the school keeps itself: from 60 days back to the end of next year.
    items = await items_svc.list_items(
        db, today - timedelta(days=60), date(today.year + 1, 12, 31),
        parents_only=user.role == Role.PARENT.value,
    )
    return templates.TemplateResponse(
        "school_calendar/index.html",
        {
            "request": request,
            "user": user,
            "tenant": tenant,
            "view": view,
            "summary": syv.summarise(view) if view else None,
            "fmt_span": syv.fmt_span,
            "items": items,
            "today": today,
            "is_admin": is_admin,
            "kind_labels": items_svc.KIND_LABELS,
            "current_language": get_current_language(),
        },
    )
