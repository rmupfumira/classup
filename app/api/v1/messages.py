"""Message API endpoints for teacher-parent conversations."""

import uuid

from fastapi import APIRouter, Depends, File, Query, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.user import Role
from app.schemas.common import APIResponse, PaginationMeta
from app.schemas.message import (
    ContactSettingsUpdate,
    ContactThreadSummary,
    ConversationSummary,
    MessageCreate,
    MessageReply,
    MessageResponse,
    UnreadCountResponse,
)
from app.services.message_service import get_message_service
from app.utils.permissions import require_role
from app.utils.tenant_context import get_current_user_id, get_tenant_id

router = APIRouter()


def _build_message_response(message, ack: str | None = None) -> MessageResponse:
    """Build a message response from a Message model."""
    return MessageResponse(
        id=message.id,
        sender_id=message.sender_id,
        sender_name=(
            f"{message.sender.first_name} {message.sender.last_name}"
            if message.sender else None
        ),
        sender_role=message.sender.role if message.sender else None,
        message_type=message.message_type,
        subject=message.subject,
        body=message.body,
        student_id=message.student_id,
        student_name=(
            f"{message.student.first_name} {message.student.last_name}"
            if message.student else None
        ),
        class_name=message.school_class.name if message.school_class else None,
        parent_message_id=message.parent_message_id,
        status=message.status,
        is_read=any(
            r.is_read for r in message.recipients
            if r.user_id == get_current_user_id()
        ) if message.recipients else True,
        source=getattr(message, "source", None),
        topic=getattr(message, "topic", None),
        reference=getattr(message, "reference", None),
        is_urgent=bool(getattr(message, "is_urgent", False)),
        ack=ack,
        created_at=message.created_at,
        updated_at=message.updated_at,
    )


@router.get("", response_model=APIResponse[list[ConversationSummary]])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER, Role.PARENT)
async def list_conversations(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
):
    """List conversations (inbox)."""
    service = get_message_service()
    conversations, total = await service.get_conversations(db, page=page, page_size=page_size)

    total_pages = (total + page_size - 1) // page_size if total > 0 else 0

    return APIResponse(
        data=[ConversationSummary(**c) for c in conversations],
        pagination=PaginationMeta(
            page=page,
            page_size=page_size,
            total_items=total,
            total_pages=total_pages,
            has_next=page < total_pages,
            has_prev=page > 1,
        ),
    )


@router.get("/unread-count", response_model=APIResponse[UnreadCountResponse])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER, Role.PARENT)
async def get_unread_count(
    db: AsyncSession = Depends(get_db),
):
    """Get unread message count."""
    service = get_message_service()
    count = await service.get_unread_count(db)
    return APIResponse(data=UnreadCountResponse(count=count))


@router.get("/compose-context", response_model=APIResponse[list])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER, Role.PARENT)
async def get_compose_context(
    db: AsyncSession = Depends(get_db),
):
    """Get students and recipients for compose form."""
    service = get_message_service()
    context = await service.get_compose_context(db)
    return APIResponse(data=context)


@router.get("/thread/{thread_id}", response_model=APIResponse[list[MessageResponse]])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER, Role.PARENT)
async def get_thread(
    thread_id: uuid.UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
):
    """Get conversation messages (thread)."""
    service = get_message_service()
    messages, total = await service.get_conversation_messages(
        db, thread_id, page=page, page_size=page_size,
    )

    total_pages = (total + page_size - 1) // page_size if total > 0 else 0

    return APIResponse(
        data=[_build_message_response(m) for m in messages],
        pagination=PaginationMeta(
            page=page,
            page_size=page_size,
            total_items=total,
            total_pages=total_pages,
            has_next=page < total_pages,
            has_prev=page > 1,
        ),
    )


@router.post("", response_model=APIResponse[MessageResponse])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER, Role.PARENT)
async def send_message(
    data: MessageCreate,
    db: AsyncSession = Depends(get_db),
):
    """Send a new message.

    ``to="school"`` (parents): Contact the school. Recipients come from
    the topic routing on the server; ``recipient_id`` is ignored.
    """
    service = get_message_service()
    if data.to == "school":
        result = await service.send_school_contact(db, data.model_dump())
        await db.refresh(result.message)
        return APIResponse(
            data=_build_message_response(result.message, ack=result.ack_text),
            message=f"Sent to the school. Ref {result.reference}",
        )
    message = await service.send_message(db, data.model_dump())
    return APIResponse(
        data=_build_message_response(message),
        message="Message sent",
    )


@router.post("/thread/{thread_id}/reply", response_model=APIResponse[MessageResponse])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER, Role.PARENT)
async def reply_to_thread(
    thread_id: uuid.UUID,
    data: MessageReply,
    db: AsyncSession = Depends(get_db),
):
    """Reply to a conversation thread."""
    service = get_message_service()
    message = await service.reply_to_thread(
        db, thread_id, data.body, attachment_file_ids=data.attachment_file_ids,
    )
    await db.refresh(message)
    return APIResponse(
        data=_build_message_response(message),
        message="Reply sent",
    )


@router.put("/thread/{thread_id}/read", response_model=APIResponse)
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER, Role.PARENT)
async def mark_thread_read(
    thread_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Mark conversation as read."""
    service = get_message_service()
    count = await service.mark_conversation_read(db, thread_id)
    return APIResponse(message=f"Marked {count} messages as read")


# ---------------------------------------------------------------------------
# Contact the school
# ---------------------------------------------------------------------------

async def _me_and_tenant(db: AsyncSession):
    from app.exceptions import NotFoundException
    from app.models import Tenant, User

    tenant = await db.get(Tenant, get_tenant_id())
    me = await db.get(User, get_current_user_id())
    if tenant is None or me is None:
        raise NotFoundException("User")
    return me, tenant


@router.get("/contact-threads", response_model=APIResponse[list[ContactThreadSummary]])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER)
async def list_contact_threads(
    scope: str = Query("mine", pattern="^(mine|all)$"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
):
    """Staff Contact inbox. ``scope=all`` is the whole school (office team
    and admins only, 403 otherwise); ``mine`` is threads routed to you.
    Urgent threads first, then latest activity."""
    from app.services import contact_service

    me, tenant = await _me_and_tenant(db)
    rows, total = await contact_service.list_threads(
        db, tenant=tenant, viewer=me, scope=scope, page=page, page_size=page_size,
    )
    total_pages = (total + page_size - 1) // page_size if total > 0 else 0
    return APIResponse(
        data=[ContactThreadSummary(**r.as_dict()) for r in rows],
        pagination=PaginationMeta(
            page=page, page_size=page_size, total_items=total, total_pages=total_pages,
            has_next=page < total_pages, has_prev=page > 1,
        ),
    )


@router.post("/contact-attachments", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER, Role.PARENT)
async def upload_contact_attachment(
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
):
    """One photo (JPEG/PNG, 5 MB) or PDF (10 MB) for a school conversation.
    The type is checked from the file content, not its name."""
    from app.services import contact_service

    content = await file.read(contact_service.ALLOWED_MEDIA["application/pdf"][0] + 1)
    entity = await contact_service.store_attachment(
        db, tenant_id=get_tenant_id(), uploaded_by=get_current_user_id(),
        content=content, filename=file.filename,
    )
    await db.commit()
    return APIResponse(data={
        "id": str(entity.id), "name": entity.original_name,
        "content_type": entity.content_type, "size": entity.file_size,
    })


def _settings_payload(tenant) -> dict:
    from app.services import contact_service

    cfg = contact_service.contact_settings(tenant)
    features = (tenant.settings or {}).get("features") or {}
    return {
        "enabled": bool(cfg.get("enabled", True)),
        "office_inbox_user_ids": cfg["office_inbox_user_ids"],
        "office_days": list(cfg["office_hours"].get("days") or []),
        "office_start": cfg["office_hours"].get("start") or "07:30",
        "office_end": cfg["office_hours"].get("end") or "16:00",
        "reply_expectation_text": cfg.get("reply_expectation_text") or "",
        "emergency_phone": ((tenant.settings or {}).get("contact_school") or {}).get(
            "emergency_phone") or "",
        "replies_as_link_only": bool(cfg.get("replies_as_link_only")),
        "whatsapp_enabled": bool(features.get("whatsapp_contact_school", True)),
    }


@router.get("/contact-settings", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN)
async def get_contact_settings(db: AsyncSession = Depends(get_db)):
    """Settings -> Messaging (Contact the school)."""
    _me, tenant = await _me_and_tenant(db)
    return APIResponse(data=_settings_payload(tenant))


@router.put("/contact-settings", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN)
async def update_contact_settings(
    data: ContactSettingsUpdate,
    db: AsyncSession = Depends(get_db),
):
    """Save Settings -> Messaging. Office team ids must be active staff of
    this school; unknown ids are rejected."""
    from sqlalchemy import select

    from app.exceptions import ValidationException
    from app.models import User

    _me, tenant = await _me_and_tenant(db)
    ids = list(dict.fromkeys(data.office_inbox_user_ids))
    if ids:
        found = set((await db.execute(select(User.id).where(
            User.id.in_(ids), User.tenant_id == tenant.id, User.is_active.is_(True),
            User.deleted_at.is_(None),
            User.role.in_((Role.SCHOOL_ADMIN.value, Role.TEACHER.value)),
        ))).scalars())
        if found != set(ids):
            raise ValidationException("Pick office team members from this school's staff.")
    settings = dict(tenant.settings or {})
    settings["office_inbox_user_ids"] = [str(i) for i in ids]
    settings["contact_school"] = {
        **(settings.get("contact_school") or {}),
        "enabled": data.enabled,
        "include_class_teacher": True,
        "office_hours": {"days": data.office_days, "start": data.office_start,
                         "end": data.office_end},
        "reply_expectation_text": data.reply_expectation_text.strip(),
        "emergency_phone": data.emergency_phone.strip(),
        "replies_as_link_only": data.replies_as_link_only,
    }
    features = dict(settings.get("features") or {})
    features["whatsapp_contact_school"] = data.whatsapp_enabled
    settings["features"] = features
    tenant.settings = settings
    await db.commit()
    await db.refresh(tenant)
    return APIResponse(data=_settings_payload(tenant), message="Messaging settings saved")
