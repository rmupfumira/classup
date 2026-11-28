"""Notifications inbox web routes (P-COMM-01).

* ``GET /notifications`` — the full inbox page (desktop + no-JS fallback
  for the bell sheet). Filter chips are plain links (``?child=``).
* ``GET /notifications/{id}/open`` — marks the caller's row read, then
  302s to an internal path computed on the server from the row's
  ``reference_type`` / ``reference_id`` (never from the request). For a
  parent's child-scoped row it goes through ``/dashboard/select-child``
  so the selected child switches to the row's child. Signed-out taps keep
  ``?next=`` through login. Someone else's (or a hidden) row is a 404.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.exceptions import NotFoundException
from app.middleware.audit import is_prefetch_request, prefetch_declined_response
from app.services.auth_service import get_auth_service
from app.services.notification_service import SCHOOL_FILTER, get_notification_service
from app.templates_config import templates
from app.utils.permissions import PermissionChecker
from app.utils.tenant_context import (
    get_current_language,
    get_current_user_id_or_none,
    get_current_user_role,
)
from app.web._parent_context import login_redirect, safe_next_path

router = APIRouter(prefix="/notifications")

PAGE_SIZE = 30


def _require_auth(request: Request):
    """Login redirect that keeps ``?next=`` (deep links from email/WhatsApp)."""
    if not get_current_user_id_or_none():
        return login_redirect(request)
    return None


def _tenant_tz(request: Request) -> ZoneInfo:
    tenant = getattr(request.state, "tenant", None)
    name = ((getattr(tenant, "settings", None) or {}).get("timezone")) or "Africa/Johannesburg"
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def _group(created: datetime, now: datetime) -> str:
    if created.date() == now.date():
        return "Today"
    if created.date() >= (now - timedelta(days=6)).date():
        return "This week"
    return "Earlier"


def _relative(created: datetime, now: datetime) -> str:
    delta = now - created
    secs = max(0, int(delta.total_seconds()))
    if secs < 60:
        return "now"
    if secs < 3600:
        return f"{secs // 60}m"
    if created.date() == now.date():
        return f"{secs // 3600}h"
    if created.date() >= (now - timedelta(days=6)).date():
        return created.strftime("%a")
    return f"{created.day} {created.strftime('%b')}"


@router.get("", response_class=HTMLResponse)
async def notifications_page(
    request: Request,
    child: str | None = Query(None),
    page: int = Query(1, ge=1),
    db: AsyncSession = Depends(get_db),
):
    """Full inbox page, newest first, grouped Today / This week / Earlier."""
    redirect = _require_auth(request)
    if redirect:
        return redirect
    user_id = get_current_user_id_or_none()
    try:
        user = await get_auth_service().get_current_user(db, user_id)
    except Exception:
        user = None
    if not user:
        return login_redirect(request)

    role = get_current_user_role()
    svc = get_notification_service()
    children = await svc.inbox_children(db, user_id, role)

    # A chip for another family's child (or junk) falls back to "All".
    active = ""
    if child == SCHOOL_FILTER:
        active = SCHOOL_FILTER
    elif child and children and any(str(c.id) == child for c in children):
        active = child

    rows, total, _ = await svc.list_inbox(
        db, user_id, role, child=active or None,
        page=page, page_size=PAGE_SIZE, children=children,
    )
    counts = await svc.inbox_unread_counts(db, user_id, role, children=children)

    tz = _tenant_tz(request)
    now = datetime.now(timezone.utc).astimezone(tz)
    by_id = {c.id: c for c in (children or [])}
    groups: list[dict] = []
    for row in rows:
        created = row.created_at or datetime.now(timezone.utc)
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        created = created.astimezone(tz)
        label = _group(created, now)
        if not groups or groups[-1]["label"] != label:
            groups.append({"label": label, "rows": []})
        child_row = by_id.get(row.student_id) if row.student_id else None
        groups[-1]["rows"].append({
            "id": str(row.id),
            "title": row.title,
            "body": row.body,
            "category": row.category,
            "child_name": child_row.first_name if child_row else None,
            "is_read": bool(row.is_read),
            # Quiet rows never get the unread dot (they don't count either).
            "loud": not row.is_read and not row.is_quiet,
            "when": _relative(created, now),
            "when_iso": created.isoformat(),
        })

    chips = []
    if children and len(children) > 1:
        chips.append({"key": "", "label": "All", "count": counts["total"]})
        chips += [
            {"key": str(c.id), "label": c.first_name, "count": counts["by_child"].get(str(c.id), 0)}
            for c in children
        ]
        chips.append({"key": SCHOOL_FILTER, "label": "School", "count": counts["school"]})
    active_unread = (
        counts["total"] if not active
        else counts["school"] if active == SCHOOL_FILTER
        else counts["by_child"].get(active, 0)
    )

    total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    return templates.TemplateResponse("notifications/index.html", {
        "request": request,
        "user": user,
        "current_language": get_current_language(),
        "permissions": PermissionChecker(role),
        "groups": groups,
        "chips": chips,
        "active_child": active,
        "unread_total": counts["total"],
        "active_unread": active_unread,
        "total": total,
        "page": page,
        "total_pages": total_pages,
    })


@router.get("/{notification_id}/open")
async def open_notification(
    request: Request,
    notification_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Mark read + redirect to the row's target (server-computed, relative)."""
    # A browser prefetch is not the person opening it: decline it so the
    # row isn't marked read behind their back.
    if is_prefetch_request(request.headers):
        return prefetch_declined_response()
    redirect = _require_auth(request)
    if redirect:
        return redirect

    user_id = get_current_user_id_or_none()
    role = get_current_user_role()
    svc = get_notification_service()
    row = await svc.get_inbox_row(db, notification_id, user_id, role)
    if row is None:
        raise NotFoundException("Notification")

    if not row.is_read:
        await svc.mark_as_read(db, row.id, user_id)

    # reference_url only ever yields an internal path; safe_next_path is
    # a second guard so nothing can ever point off-site.
    target = safe_next_path(row.reference_url, default="/notifications")
    if role == "PARENT" and row.student_id is not None:
        target = (
            f"/dashboard/select-child?child_id={row.student_id}"
            f"&next={quote(target, safe='/')}"
        )
    return RedirectResponse(url=target, status_code=302)
