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
from app.utils.current_tenant import current_tenant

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
    tab: str = Query("all", pattern="^(all|school)$"),
    db: AsyncSession = Depends(get_db),
):
    """Render the messages inbox page.

    Staff get a second tab, "School contact": parents' messages to the
    school. The office team and admins see every one (urgent first);
    a class teacher sees the ones routed to them.
    """
    user_id = get_current_user_id_or_none()
    if not user_id:
        return login_redirect(request)

    user = await _get_current_user(db)
    if not user:
        return login_redirect(request)

    role = get_current_user_role()
    permissions = PermissionChecker(role)

    service = get_message_service()
    contact_rows: list = []
    contact_scope = None
    is_staff = role in ("SCHOOL_ADMIN", "SUPER_ADMIN", "TEACHER")
    if tab == "school" and is_staff:
        from app.services import contact_service

        tenant = await current_tenant(request, db)
        contact_scope = "all" if await contact_service.can_see_all_threads(db, tenant, user) else "mine"
        contact_rows, total = await contact_service.list_threads(
            db, tenant=tenant, viewer=user, scope=contact_scope, page=page, page_size=20,
        )
        conversations = []
    else:
        tab = "all"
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
        "contact_rows": contact_rows,
        "contact_scope": contact_scope,
        "tab": tab,
        "is_staff": is_staff,
        "total": total,
        "page": page,
        "total_pages": total_pages,
        "permissions": permissions,
    }
    context.update(class_ctx)
    if role == "PARENT":
        from app.web._parent_context import get_parent_child_context
        context.update(await get_parent_child_context(request, db))
        # Parents get the native-app inbox (docs/parent-portal-mobile-
        # redesign.md §3) plus the WhatsApp assistant invite; staff keep
        # messages/inbox.html unchanged.
        from app.services.parent_assistant import whatsapp_assistant_invite
        from app.web._parent_messages import decorate_conversations
        tz, today = await _school_clock(db)
        context["conversations"] = decorate_conversations(conversations, tz, today)
        context["wa_assistant"] = await whatsapp_assistant_invite(db, user)
        return templates.TemplateResponse("messages/parent_inbox.html", context)

    return templates.TemplateResponse("messages/inbox.html", context)


async def _school_clock(db: AsyncSession):
    """(timezone, today) for the current tenant."""
    from app.models import Tenant
    from app.utils.tenant_context import get_tenant_id
    from app.utils.tenant_dates import tenant_today, tenant_tz

    tenant = await db.get(Tenant, get_tenant_id())
    return tenant_tz(tenant), tenant_today(tenant)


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
        root_msg, messages_list, total = await service.load_thread(
            db, thread_id, page=1, page_size=100,
        )
    except Exception:
        return RedirectResponse(url="/messages", status_code=302)

    # Student (with class name) and the other side, as plain rows: the
    # page shows names only, so no relationship graph is loaded.
    from sqlalchemy import select
    from app.models.file_entity import FileEntity
    from app.models.message import MessageAttachment, MessageType
    from app.models.school_class import SchoolClass
    from app.models.student import Student
    from app.models.user import User
    from app.utils.tenant_context import get_tenant_id

    tenant_id = get_tenant_id()
    student = (await db.execute(
        select(Student.first_name, Student.last_name, SchoolClass.name.label("class_name"))
        .outerjoin(SchoolClass, SchoolClass.id == Student.class_id)
        .where(Student.id == root_msg.student_id, Student.tenant_id == tenant_id)
    )).one_or_none() if root_msg.student_id else None

    # Determine the other user
    if root_msg.sender_id == user.id:
        other_id = root_msg.recipients[0].user_id if root_msg.recipients else None
    else:
        other_id = root_msg.sender_id

    other_user = None
    if other_id:
        other_user = (await db.execute(
            select(User.first_name, User.last_name, User.role).where(User.id == other_id)
        )).one_or_none()

    student_name = f"{student.first_name} {student.last_name}" if student else "Unknown"
    other_user_name = f"{other_user.first_name} {other_user.last_name}" if other_user else "Unknown"
    other_user_role = other_user.role if other_user else ""
    class_name = student.class_name if student else None

    thread_subject = root_msg.subject

    # Contact the school: staff labels for the parent, status for staff,
    # and attachments (photos / PDFs) on any message in the thread.
    contact = None
    can_reply = True
    closed_reason = None
    if root_msg.message_type == MessageType.SCHOOL_CONTACT.value:
        from app.services import contact_service

        contact = await contact_service.thread_meta(db, root_msg, messages_list)
        if root_msg.sender_id == user.id:
            other_user_name = "School office"
            other_user_role = ""
            try:
                await contact_service.child_for_parent(db, user, root_msg.student_id)
            except Exception:
                can_reply = False
                closed_reason = (
                    "This conversation is closed because your child is no longer at the school."
                )
        if contact["is_family"]:
            student_name = "Family"
            class_name = None
    attachments: dict = {}
    if messages_list:
        att_rows = (await db.execute(
            select(
                MessageAttachment.message_id, FileEntity.id, FileEntity.original_name,
                FileEntity.content_type,
            )
            .join(FileEntity, FileEntity.id == MessageAttachment.file_entity_id)
            .where(
                MessageAttachment.message_id.in_([m.id for m in messages_list]),
                FileEntity.tenant_id == tenant_id,
                FileEntity.deleted_at.is_(None),
            )
            .order_by(MessageAttachment.display_order)
        )).all()
        for a in att_rows:
            attachments.setdefault(a.message_id, []).append({
                "id": str(a.id), "name": a.original_name,
                "is_image": a.content_type.startswith("image/"),
            })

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
        "contact": contact,
        "attachments": attachments,
        "can_reply": can_reply,
        "closed_reason": closed_reason,
    }
    context.update(class_ctx)

    if role == "PARENT":
        # Full-screen chat for parents: day separators + a Sent / Seen
        # receipt on their last message. Same data and JS as staff.
        from app.web._parent_messages import initials, thread_items
        tz, today = await _school_clock(db)
        from app.models.message import MessageRecipient
        own_ids = [m.id for m in messages_list if m.sender_id == user.id]
        read_ids = set((await db.execute(
            select(MessageRecipient.message_id).where(
                MessageRecipient.message_id.in_(own_ids), MessageRecipient.is_read.is_(True))
        )).scalars()) if own_ids else set()
        context["chat_items"] = thread_items(messages_list, user.id, tz, today, read_ids)
        context["other_initials"] = initials(other_user_name)
        context["is_office"] = bool(contact) and other_user_name == "School office"
        return templates.TemplateResponse("messages/parent_thread.html", context)

    return templates.TemplateResponse("messages/thread.html", context)


@router.get("/compose", response_class=HTMLResponse)
async def messages_compose(
    request: Request,
    student_id: uuid.UUID | None = None,
    to: str | None = Query(None, pattern="^(teacher|school)$"),
    topic: str | None = Query(None, max_length=30),
    db: AsyncSession = Depends(get_db),
):
    """Render the compose message page.

    ``?to=school&topic=ABSENCE`` pre-selects the office and a topic chip
    (e.g. from the absence modal's "longer than 15 school days" link).
    """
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
    contact_ctx = None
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
        tenant = await current_tenant(request, db)
        if tenant is not None:
            school_contact = {"name": tenant.name, "phone": tenant.phone, "email": tenant.email}
        from app.services import contact_service
        if contact_service.contact_enabled(tenant):
            contact_ctx = {
                "topics": [
                    {"code": c, "label": contact_service.TOPICS[c].label,
                     "to_class_teacher": contact_service.TOPICS[c].to_class_teacher}
                    for c in contact_service.TOPIC_ORDER
                ],
                "default_to": to or "",
                "default_topic": topic if topic in contact_service.TOPICS else "",
                "max_chars": contact_service.MAX_BODY_CHARS,
            }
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
        "contact_ctx": contact_ctx,
        "contact_ctx_json": json.dumps(contact_ctx) if contact_ctx else "null",
    }
    context.update(class_ctx)
    if role == "PARENT":
        from app.services.parent_assistant import whatsapp_assistant_invite
        context["wa_assistant"] = await whatsapp_assistant_invite(db, user)

    return templates.TemplateResponse("messages/compose.html", context)
