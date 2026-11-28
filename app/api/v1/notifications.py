"""Notifications inbox API (P-COMM-01).

The caller's own in-app notifications on the current tenant. Parents see
rows about their own (still linked) children plus school-wide rows; a
``child_id`` that isn't one of their children is a 403. Another user's
row is a 404. The badge count (``/unread-count``) leaves out quiet rows
(present, checked out, photos, documents, routine announcements).
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.exceptions import NotFoundException
from app.models.notification import CATEGORIES, Notification
from app.models.user import Role
from app.schemas.common import APIResponse, PaginationMeta
from app.services.notification_service import InboxChild, get_notification_service
from app.utils.permissions import require_role
from app.utils.tenant_context import get_current_user_id, get_current_user_role

router = APIRouter()

_ROLES = (Role.SCHOOL_ADMIN, Role.TEACHER, Role.PARENT)


def serialize_notification(
    row: Notification, children: list[InboxChild] | None,
) -> dict:
    """One inbox row. ``open_url`` is our own redirect route (the target
    is computed server-side from the row), or None when there's nothing
    to open."""
    child = None
    if row.student_id is not None and children:
        match = next((c for c in children if c.id == row.student_id), None)
        if match is not None:
            child = {"id": str(match.id), "first_name": match.first_name}
    return {
        "id": str(row.id),
        "title": row.title,
        "body": row.body,
        "category": row.category,
        "notification_type": row.notification_type,
        "child": child,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "is_read": bool(row.is_read),
        "is_quiet": row.is_quiet,
        "open_url": f"/notifications/{row.id}/open" if row.reference_url else None,
    }


@router.get("")
@require_role(*_ROLES)
async def list_notifications(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    unread_only: bool = Query(False),
    child_id: str | None = Query(None, description="A child's id, or 'school'"),
    category: str | None = Query(None, description="One of: " + ", ".join(CATEGORIES)),
    db: AsyncSession = Depends(get_db),
):
    """The caller's inbox, newest first."""
    svc = get_notification_service()
    rows, total, children = await svc.list_inbox(
        db, get_current_user_id(), get_current_user_role(),
        child=child_id, unread_only=unread_only, category=category,
        page=page, page_size=page_size,
    )
    total_pages = (total + page_size - 1) // page_size
    return APIResponse(
        data=[serialize_notification(r, children) for r in rows],
        pagination=PaginationMeta(
            page=page, page_size=page_size, total_items=total,
            total_pages=total_pages, has_next=page < total_pages, has_prev=page > 1,
        ),
    )


@router.get("/unread-count")
@require_role(*_ROLES)
async def unread_count(db: AsyncSession = Depends(get_db)):
    """``{total, by_child: {id: n}, school: n, children: [...]}`` for the badge and chips."""
    svc = get_notification_service()
    user_id, role = get_current_user_id(), get_current_user_role()
    children = await svc.inbox_children(db, user_id, role)
    counts = await svc.inbox_unread_counts(db, user_id, role, children=children)
    counts["children"] = [
        {"id": str(c.id), "first_name": c.first_name} for c in (children or [])
    ]
    return APIResponse(data=counts)


@router.put("/read-all")
@require_role(*_ROLES)
async def mark_all_read(
    child_id: str | None = Query(None, description="Limit to one child, or 'school'"),
    db: AsyncSession = Depends(get_db),
):
    """Mark every unread row in the filter read."""
    svc = get_notification_service()
    n = await svc.mark_inbox_read_all(
        db, get_current_user_id(), get_current_user_role(), child=child_id,
    )
    return APIResponse(data={"updated": n}, message="All caught up.")


@router.put("/{notification_id}/read")
@require_role(*_ROLES)
async def mark_read(notification_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """Mark one of the caller's own rows read (404 for anyone else's)."""
    svc = get_notification_service()
    row = await svc.get_inbox_row(
        db, notification_id, get_current_user_id(), get_current_user_role(),
    )
    if row is None:
        raise NotFoundException("Notification")
    await svc.mark_as_read(db, row.id, get_current_user_id())
    return APIResponse(data={"id": str(row.id), "is_read": True})
