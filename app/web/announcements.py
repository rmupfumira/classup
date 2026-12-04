"""Announcement web routes for HTML pages."""

import uuid

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.user import Role
from app.services.announcement_service import get_announcement_service
from app.services.auth_service import get_auth_service
from app.services.class_service import get_class_service
from app.templates_config import templates
from app.utils.permissions import PermissionChecker
from app.utils.tenant_context import (
    get_tenant_id,
    get_current_language,
    get_current_user_id_or_none,
    get_current_user_role,
)
from app.web.helpers import get_teacher_class_context
from app.web._parent_context import login_redirect, require_login

router = APIRouter(prefix="/announcements")


async def _get_current_user(db: AsyncSession):
    """Get the current user from the database."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return None
    auth_service = get_auth_service()
    try:
        return await auth_service.get_current_user(db, user_id)
    except Exception:
        return None


@router.get("", response_class=HTMLResponse)
async def announcements_list(
    request: Request,
    level: str | None = None,
    severity: str | None = None,
    class_id: uuid.UUID | None = None,
    active_only: bool = False,
    page: int = Query(1, ge=1),
    db: AsyncSession = Depends(get_db),
):
    """Render the announcements list page."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return login_redirect(request)

    user = await _get_current_user(db)
    if not user:
        return login_redirect(request)

    role = get_current_user_role()
    permissions = PermissionChecker(role)

    service = get_announcement_service()
    announcements, total = await service.get_announcements(
        db,
        level=level,
        severity=severity,
        class_id=class_id,
        active_only=active_only,
        page=page,
        page_size=20,
    )

    total_pages = (total + 20 - 1) // 20

    # Get classes for filter dropdown
    classes = []
    class_service = get_class_service()
    try:
        if role == "TEACHER":
            classes = await class_service.get_my_classes(db, light=True)
        elif role in ("SCHOOL_ADMIN", "SUPER_ADMIN"):
            classes_result, _ = await class_service.get_classes(db, page=1, page_size=100, light=True)
            classes = list(classes_result)
    except Exception:
        pass

    # Teacher class context for nav
    class_ctx = {}
    if role == "TEACHER":
        class_ctx = await get_teacher_class_context(request, db)

    context = {
        "request": request,
        "user": user,
        "current_language": get_current_language(),
        "announcements": announcements,
        "total": total,
        "page": page,
        "total_pages": total_pages,
        "classes": classes,
        "permissions": permissions,
        # Current filter values
        "filter_level": level,
        "filter_severity": severity,
        "filter_class_id": str(class_id) if class_id else None,
        "filter_active_only": active_only,
    }
    context.update(class_ctx)

    if role == "PARENT":
        # P-COMM-03: label class notices by child and pin recent urgent
        # ones first (re-ordering the already-scoped page only).
        from datetime import datetime, timedelta, timezone
        from app.models import Tenant
        from app.web._parent_context import get_parent_child_context
        child_ctx = await get_parent_child_context(request, db)
        class_children: dict[str, list[str]] = {}
        for c in child_ctx.get("parent_children", []):
            if c.class_id:
                class_children.setdefault(str(c.class_id), []).append(c.first_name)
        cutoff = datetime.now(timezone.utc) - timedelta(days=14)

        def _pinned(a) -> bool:
            created = a.created_at
            if created is not None and created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            return a.severity in ("URGENT", "EMERGENCY") and created is not None and created >= cutoff

        context["announcements"] = sorted(
            announcements, key=lambda a: (0 if _pinned(a) else 1),
        )
        context["pinned_ids"] = {str(a.id) for a in announcements if _pinned(a)}
        context["class_children"] = class_children
        tenant = await db.get(Tenant, get_tenant_id())
        context["school_name"] = tenant.name if tenant else ""
        context.update(child_ctx)

    return templates.TemplateResponse("announcements/list.html", context)


@router.get("/create", response_class=HTMLResponse)
async def announcements_create(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Render the create announcement form."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return login_redirect(request)

    user = await _get_current_user(db)
    if not user:
        return login_redirect(request)

    role = get_current_user_role()
    permissions = PermissionChecker(role)

    if not permissions.can_send_class_announcements():
        return RedirectResponse(url="/announcements", status_code=302)

    # Get classes for dropdown
    classes = []
    class_service = get_class_service()
    try:
        if role == "TEACHER":
            classes = await class_service.get_my_classes(db, light=True)
        elif role in ("SCHOOL_ADMIN", "SUPER_ADMIN"):
            classes_result, _ = await class_service.get_classes(db, page=1, page_size=100, light=True)
            classes = list(classes_result)
    except Exception:
        pass

    # Teacher class context for nav
    class_ctx = {}
    if role == "TEACHER":
        class_ctx = await get_teacher_class_context(request, db)

    context = {
        "request": request,
        "user": user,
        "current_language": get_current_language(),
        "classes": classes,
        "permissions": permissions,
    }
    context.update(class_ctx)

    return templates.TemplateResponse("announcements/create.html", context)


@router.get("/{announcement_id}", response_class=HTMLResponse)
async def announcement_detail(
    request: Request,
    announcement_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Render the announcement detail page."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return login_redirect(request)

    user = await _get_current_user(db)
    if not user:
        return login_redirect(request)

    role = get_current_user_role()
    permissions = PermissionChecker(role)

    service = get_announcement_service()
    try:
        announcement = await service.get_announcement(db, announcement_id)
    except Exception:
        return RedirectResponse(url="/announcements", status_code=302)

    # Teacher class context for nav
    class_ctx = {}
    if role == "TEACHER":
        class_ctx = await get_teacher_class_context(request, db)

    context = {
        "request": request,
        "user": user,
        "current_language": get_current_language(),
        "announcement": announcement,
        "permissions": permissions,
    }
    context.update(class_ctx)

    return templates.TemplateResponse("announcements/detail.html", context)
