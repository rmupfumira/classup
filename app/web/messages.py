"""Message web routes for HTML pages."""

import json
import uuid

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.middleware.audit import is_prefetch_request, prefetch_declined_response
from app.services.auth_service import get_auth_service
from app.services.message_service import get_message_service
from app.templates_config import templates
from app.utils.permissions import PermissionChecker
from app.utils.tenant_context import (
    get_current_language,
    get_current_user_id_or_none,
    get_current_user_role,
)
from app.web.helpers import get_teacher_class_context
from app.web._parent_context import login_redirect, require_login

router = APIRouter(prefix="/messages")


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
async def messages_inbox(
    request: Request,
    page: int = Query(1, ge=1),
    db: AsyncSession = Depends(get_db),
):
    """Render the messages inbox page."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return login_redirect(request)

    user = await _get_current_user(db)
    if not user:
        return login_redirect(request)

    role = get_current_user_role()
    permissions = PermissionChecker(role)

    service = get_message_service()
    conversations, total = await service.get_conversations(db, page=page, page_size=20)

    total_pages = (total + 20 - 1) // 20 if total > 0 else 0

    # Teacher class context for nav
    class_ctx = {}
    if role == "TEACHER":
        class_ctx = await get_teacher_class_context(request, db)

    context = {
        "request": request,
        "user": user,
        "current_language": get_current_language(),
        "conversations": conversations,
        "total": total,
        "page": page,
        "total_pages": total_pages,
        "permissions": permissions,
    }
    context.update(class_ctx)
    if role == "PARENT":
        from app.web._parent_context import get_parent_child_context
        context.update(await get_parent_child_context(request, db))

    return templates.TemplateResponse("messages/inbox.html", context)


@router.get("/thread/{thread_id}", response_class=HTMLResponse)
async def messages_thread(
    request: Request,
    thread_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Render the conversation thread page."""
    # Opening a thread marks its messages read. A browser prefetch is not
    # the user opening it, so decline it: a non-2xx response makes the
    # browser discard the prefetch and fetch for real when the user taps.
    if is_prefetch_request(request.headers):
        return prefetch_declined_response()

    user_id = get_current_user_id_or_none()
    if not user_id:
        return login_redirect(request)

    user = await _get_current_user(db)
    if not user:
        return login_redirect(request)

    role = get_current_user_role()
    permissions = PermissionChecker(role)

    service = get_message_service()

    try:
        messages_list, total = await service.get_conversation_messages(
            db, thread_id, page=1, page_size=100,
        )
    except Exception:
        return RedirectResponse(url="/messages", status_code=302)

    # Get student and other user info from the root message
    from sqlalchemy import select
    from app.models.message import Message, MessageRecipient
    from app.models.student import Student
    from app.models.user import User
    from sqlalchemy.orm import selectinload

    root_result = await db.execute(
        select(Message)
        .options(selectinload(Message.recipients))
        .where(Message.id == thread_id)
    )
    root_msg = root_result.scalar_one_or_none()

    if not root_msg:
        return RedirectResponse(url="/messages", status_code=302)

    student_result = await db.execute(select(Student).where(Student.id == root_msg.student_id))
    student = student_result.scalar_one_or_none()

    # Determine the other user
    if root_msg.sender_id == user.id:
        other_id = root_msg.recipients[0].user_id if root_msg.recipients else None
    else:
        other_id = root_msg.sender_id

    other_user = None
    if other_id:
        other_result = await db.execute(select(User).where(User.id == other_id))
        other_user = other_result.scalar_one_or_none()

    student_name = f"{student.first_name} {student.last_name}" if student else "Unknown"
    other_user_name = f"{other_user.first_name} {other_user.last_name}" if other_user else "Unknown"
    other_user_role = other_user.role if other_user else ""
    class_name = student.school_class.name if student and student.school_class else None

    thread_subject = root_msg.subject

    # Teacher class context for nav
    class_ctx = {}
    if role == "TEACHER":
        class_ctx = await get_teacher_class_context(request, db)

    context = {
        "request": request,
        "user": user,
        "current_language": get_current_language(),
        "messages": messages_list,
        "thread_id": str(thread_id),
        "student_name": student_name,
        "other_user_name": other_user_name,
        "other_user_role": other_user_role.lower() if other_user_role else "",
        "class_name": class_name,
        "thread_subject": thread_subject,
        "permissions": permissions,
    }
    context.update(class_ctx)

    return templates.TemplateResponse("messages/thread.html", context)


@router.get("/compose", response_class=HTMLResponse)
async def messages_compose(
    request: Request,
    student_id: uuid.UUID | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Render the compose message page."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return login_redirect(request)

    user = await _get_current_user(db)
    if not user:
        return login_redirect(request)

    role = get_current_user_role()
    permissions = PermissionChecker(role)

    service = get_message_service()
    compose_context = await service.get_compose_context(db)

    # Parents: default the child to the persisted selection (P-COMM-04).
    # Only used to pre-select an option the service already offers.
    preselect_default = None
    if role == "PARENT":
        from app.web._parent_context import get_parent_child_context
        _ctx = await get_parent_child_context(request, db)
        if student_id is None and _ctx.get("selected_child_id"):
            preselect_default = str(_ctx["selected_child_id"])
        # Canonical child order (D8) for the "About your child" options.
        _order = {str(c.id): i for i, c in enumerate(_ctx.get("parent_children", []))}
        compose_context = sorted(
            compose_context,
            key=lambda item: _order.get(str(item.get("student_id")), len(_order)),
        )

    # Teacher class context for nav
    class_ctx = {}
    if role == "TEACHER":
        class_ctx = await get_teacher_class_context(request, db)

    # Role-aware copy. The same compose form powers all three roles,
    # but the labels / empty-state messaging has to swap. Teachers
    # pick a student → see their parents. Parents pick a child →
    # see their teachers. "No recipients" means "no parents yet"
    # for a teacher and "no teachers assigned to the class yet" for
    # a parent — using the wrong one is confusing and misdirects
    # the admin link.
    school_contact = None
    if role == "PARENT":
        compose_copy = {
            "student_label": "About your child",
            "student_placeholder": "Select your child...",
            "recipient_label": "To the teacher",
            "recipient_placeholder": "Select a teacher...",
            "empty_recipient_option": "No teacher for this class yet",
            "empty_hint": (
                "There's no teacher on this class to message yet. "
                "Contact the school office instead:"
            ),
            "empty_hint_link_url": None,
            "empty_hint_link_text": None,
        }
        # N-02: with no teacher to message, the page offers the office
        # (tenant phone / email) and Send stays disabled.
        from app.models import Tenant
        from app.utils.tenant_context import get_tenant_id
        tenant = await db.get(Tenant, get_tenant_id())
        if tenant is not None:
            school_contact = {"name": tenant.name, "phone": tenant.phone, "email": tenant.email}
    elif role == "TEACHER":
        compose_copy = {
            "student_label": "About Student",
            "student_placeholder": "Select a student...",
            "recipient_label": "To the parent",
            "recipient_placeholder": "Select recipient...",
            "empty_recipient_option": "No registered parents yet",
            "empty_hint": (
                "This student has no registered parents yet. The parent "
                "needs to accept their invitation (or be added) before "
                "they can receive messages."
            ),
            "empty_hint_link_url": "/students",
            "empty_hint_link_text": "Manage students",
        }
    else:  # SCHOOL_ADMIN / SUPER_ADMIN
        compose_copy = {
            "student_label": "About Student",
            "student_placeholder": "Select a student...",
            "recipient_label": "To",
            "recipient_placeholder": "Select recipient...",
            "empty_recipient_option": "No contactable users for this student yet",
            "empty_hint": (
                "This student has no registered parents or teachers yet."
            ),
            "empty_hint_link_url": "/students",
            "empty_hint_link_text": "Manage students",
        }

    context = {
        "request": request,
        "user": user,
        "current_language": get_current_language(),
        "compose_data": compose_context,
        "compose_data_json": json.dumps(compose_context),
        "preselected_student_id": str(student_id) if student_id else preselect_default,
        "permissions": permissions,
        "compose_copy": compose_copy,
        "school_contact": school_contact,
    }
    context.update(class_ctx)

    return templates.TemplateResponse("messages/compose.html", context)
