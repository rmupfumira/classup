"""School events + RSVPs API.

Staff create/edit events with a scope (school, class, or student);
parents view + RSVP to the events they're invited to. Every invitation
fires an email with an ICS attachment so parents can add it to their
own calendar in one tap.
"""

from __future__ import annotations

import logging
import secrets
import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.models import EventScope, EventType, RsvpResponse, SchoolEvent, User
from app.schemas.common import APIResponse
from app.services import event_service
from app.utils.permissions import require_role
from app.utils.tenant_context import (
    get_current_user_id,
    get_current_user_id_or_none,
    get_current_user_role,
    get_tenant_id,
)

logger = logging.getLogger(__name__)
router = APIRouter(tags=["Events"])


# ─────────────────── Schemas ───────────────────


class EventCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    description: str | None = Field(None, max_length=5000)
    event_type: str = Field(
        default=EventType.PARENT_MEETING.value,
        description="One of: " + ", ".join(t.value for t in EventType),
    )
    scope: str = Field(
        default=EventScope.SCHOOL.value,
        description="SCHOOL, CLASS, or STUDENT.",
    )
    class_id: uuid.UUID | None = None
    student_id: uuid.UUID | None = None
    starts_at: datetime
    ends_at: datetime | None = None
    location: str | None = Field(None, max_length=300)
    rsvp_required: bool = False
    rsvp_deadline: datetime | None = None
    timezone: str | None = Field(None, max_length=64, description="IANA timezone name")

    @field_validator("event_type")
    @classmethod
    def _validate_type(cls, v: str) -> str:
        try:
            return EventType(v).value
        except ValueError:
            raise ValueError(
                f"event_type must be one of: {', '.join(t.value for t in EventType)}"
            )

    @field_validator("scope")
    @classmethod
    def _validate_scope(cls, v: str) -> str:
        try:
            return EventScope(v).value
        except ValueError:
            raise ValueError(
                f"scope must be one of: {', '.join(s.value for s in EventScope)}"
            )


class EventUpdate(BaseModel):
    title: str | None = Field(None, min_length=1, max_length=200)
    description: str | None = Field(None, max_length=5000)
    location: str | None = Field(None, max_length=300)
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    rsvp_required: bool | None = None
    rsvp_deadline: datetime | None = None


class RsvpRequest(BaseModel):
    response: str = Field(..., description="YES, NO, or MAYBE")

    @field_validator("response")
    @classmethod
    def _validate(cls, v: str) -> str:
        try:
            return RsvpResponse(v.upper()).value
        except ValueError:
            raise ValueError("response must be YES, NO, or MAYBE")


# ─────────────────── Serialisation ───────────────────


def _can_edit_event(event: SchoolEvent) -> bool:
    """Admins edit any event; teachers only events they created; parents none."""
    role = get_current_user_role()
    if role in ("SCHOOL_ADMIN", "SUPER_ADMIN"):
        return True
    return role == "TEACHER" and event.created_by == get_current_user_id_or_none()


def _event_to_dict(
    event: SchoolEvent, *, include_rsvps: bool = False,
) -> dict[str, Any]:
    """Common serialiser — matches the client's expected shape."""
    out: dict[str, Any] = {
        "id": str(event.id),
        "tenant_id": str(event.tenant_id),
        "title": event.title,
        "description": event.description,
        "event_type": event.event_type,
        "scope": event.scope,
        "class_id": str(event.class_id) if event.class_id else None,
        "student_id": str(event.student_id) if event.student_id else None,
        "class_name": event.school_class.name if event.school_class else None,
        "student_name": (
            f"{event.student.first_name} {event.student.last_name}"
            if event.student else None
        ),
        "starts_at": event.starts_at.isoformat() if event.starts_at else None,
        "ends_at": event.ends_at.isoformat() if event.ends_at else None,
        "timezone": event.timezone,
        "location": event.location,
        "rsvp_required": event.rsvp_required,
        "rsvp_deadline": event.rsvp_deadline.isoformat() if event.rsvp_deadline else None,
        "cancelled_at": event.cancelled_at.isoformat() if event.cancelled_at else None,
        "when_display": event_service.format_event_when(event),
        "can_edit": _can_edit_event(event),
    }
    if include_rsvps:
        out["rsvp_summary"] = {
            r.response: sum(1 for x in event.rsvps if x.response == r.response)
            for r in event.rsvps
        }
    return out


_EVENT_ROW = {
    # kind -> (notification type, title prefix)
    "invited": ("EVENT_INVITED", "New event"),
    "updated": ("EVENT_UPDATED", "Event updated"),
    "cancelled": ("EVENT_CANCELLED", "Event cancelled"),
    "reminder_24h": ("EVENT_REMINDER", "Tomorrow"),
    "reminder_1h": ("EVENT_REMINDER", "In an hour"),
}


async def _audience_children(
    db: AsyncSession, event: SchoolEvent, parent_ids: list[uuid.UUID],
) -> dict[uuid.UUID, uuid.UUID | None]:
    """Which child each parent's event row is about.

    STUDENT scope → that student. CLASS scope → the parent's child in the
    class (one query). SCHOOL scope → none (a school-wide row).
    """
    if event.scope == EventScope.STUDENT.value and event.student_id:
        return {pid: event.student_id for pid in parent_ids}
    if event.scope == EventScope.CLASS.value and event.class_id and parent_ids:
        from sqlalchemy import select

        from app.models import ParentStudent, Student

        rows = (await db.execute(
            select(ParentStudent.parent_id, Student.id)
            .join(Student, Student.id == ParentStudent.student_id)
            .where(
                ParentStudent.parent_id.in_(parent_ids),
                Student.class_id == event.class_id,
                Student.tenant_id == event.tenant_id,
                Student.deleted_at.is_(None),
            )
            .order_by(Student.first_name, Student.id)
        )).all()
        out: dict[uuid.UUID, uuid.UUID | None] = {}
        for parent_id, student_id in rows:
            out.setdefault(parent_id, student_id)
        return out
    return {}


async def _write_event_rows(
    db: AsyncSession, event: SchoolEvent, audience: list[User], *,
    kind: str, when_display: str, commit: bool,
) -> None:
    """One in-app row per audience parent, whatever their email /
    WhatsApp preferences (the inbox is the record of truth)."""
    from app.services.notification_service import get_notification_service

    if not audience or kind not in _EVENT_ROW:
        return
    ntype, prefix = _EVENT_ROW[kind]
    parent_ids = [p.id for p in audience]
    body = when_display + (f" · {event.location}" if event.location else "")
    try:
        await get_notification_service().create_bulk_notifications(
            db=db,
            user_ids=parent_ids,
            title=f"{prefix}: {event.title}"[:255],
            body=body,
            notification_type=ntype,
            reference_type="event",
            reference_id=event.id,
            tenant_id=event.tenant_id,
            student_ids=await _audience_children(db, event, parent_ids),
            commit=commit,
        )
    except Exception:
        logger.exception("Failed to write %s in-app rows for event %s", kind, event.id)


async def _send_reminders(
    db: AsyncSession, event: SchoolEvent, *, label: str,
) -> None:
    """Fire a reminder email to every parent in the audience.

    ``label`` is "24h" or "1h" — feeds subject line + copy in the email
    template. Best-effort per parent — logged but non-fatal.
    """
    from app.services import event_service as es
    from app.services.email_service import EmailService

    audience = await es.resolve_audience(db, event)
    if not audience:
        return
    tenant = event.tenant
    tenant_name = tenant.name if tenant else "Your school"
    tz_name = event.timezone or await es.get_tenant_timezone(db, event.tenant_id)
    when_display = es.format_event_when(event, tz_name)

    email_service = EmailService()
    app_settings = get_settings()
    base = app_settings.app_base_url.rstrip("/")
    view_url = f"{base}/events/{event.id}"

    subject_prefix = "Reminder — tomorrow" if label == "24h" else "Reminder — in an hour"
    subject = f"{subject_prefix}: {event.title}"

    # In-app rows first; the caller (scan) commits with the sent-at flag.
    await _write_event_rows(
        db, event, audience, kind=f"reminder_{label}",
        when_display=when_display, commit=False,
    )

    for parent in audience:
        try:
            await email_service.send(
                to=parent.email,
                subject=subject,
                template_name="event_reminder.html",
                context={
                    "parent_name": parent.first_name or "there",
                    "tenant_name": tenant_name,
                    "event_title": event.title,
                    "event_when": when_display,
                    "event_location": event.location,
                    "view_url": view_url,
                    "label": "tomorrow" if label == "24h" else "in about an hour",
                    "app_name": app_settings.app_name,
                },
                from_name=tenant_name,
            )
        except Exception:
            logger.exception(
                "Failed to send %s reminder email to %s for event %s",
                label, parent.email, event.id,
            )
        try:
            from app.services import parent_notifier
            await parent_notifier.notify_event_reminder(
                db, parent,
                tenant_name=tenant_name,
                event_title=event.title,
                event_when=when_display,
                label=label,
                event_id=str(event.id),
            )
        except Exception:
            logger.exception(
                "Failed to send %s reminder WhatsApp to user %s for event %s",
                label, parent.id, event.id,
            )


async def _send_invitations(
    db: AsyncSession, event: SchoolEvent, *, method: str = "REQUEST",
    kind: str | None = None,
) -> None:
    """Fire the ICS email invite to every parent in the audience.

    Best-effort per parent — one failing send doesn't stop the rest.
    Runs after the create commit; nothing here can roll back the event.
    ``kind`` (invited / updated / cancelled) also writes one in-app row
    per parent; it defaults from ``method``.
    """
    from app.services import event_service as es
    from app.services.email_service import EmailService

    audience = await es.resolve_audience(db, event)
    if not audience:
        return
    tenant = event.tenant  # eager-loaded
    tenant_name = tenant.name if tenant else "Your school"
    tz_name = event.timezone or await es.get_tenant_timezone(db, event.tenant_id)

    ics = es.build_ics(
        event,
        organizer_email=tenant.email if tenant else None,
        organizer_name=tenant_name,
        method=method,
    ).encode("utf-8")

    email_service = EmailService()
    app_settings = get_settings()
    base = app_settings.app_base_url.rstrip("/")
    view_url = f"{base}/events/{event.id}"

    event_type_label = event.event_type.replace("_", " ").title()
    when_display = es.format_event_when(event, tz_name)
    deadline_display = (
        event.rsvp_deadline.strftime("%a %d %b %Y, %H:%M")
        if event.rsvp_deadline else None
    )

    await _write_event_rows(
        db, event, audience,
        kind=kind or ("cancelled" if method == "CANCEL" else "invited"),
        when_display=when_display, commit=True,
    )

    for parent in audience:
        try:
            # Signed one-tap RSVP links — parent clicks in email, lands
            # on /events/{id}/rsvp with (u, r, sig). We verify the HMAC
            # server-side before writing the RSVP, so a forged link
            # can't RSVP on someone else's behalf. Signature is
            # deterministic per (event, user, response), so the parent
            # can bookmark / revisit their own link freely.
            def _rsvp_link(response: str) -> str:
                sig = es.sign_rsvp_token(event.id, parent.id, response)
                return f"{base}/events/{event.id}/rsvp?r={response}&u={parent.id}&sig={sig}"

            rsvp_yes = _rsvp_link("YES")
            rsvp_no = _rsvp_link("NO")
            rsvp_maybe = _rsvp_link("MAYBE")
            await email_service.send_event_invitation(
                to=parent.email,
                parent_name=parent.first_name or "there",
                tenant_name=tenant_name,
                event_title=event.title,
                event_when=when_display,
                event_location=event.location,
                event_description=event.description,
                event_type_label=event_type_label,
                rsvp_required=event.rsvp_required,
                rsvp_deadline=deadline_display,
                view_url=view_url,
                rsvp_yes_url=rsvp_yes if event.rsvp_required else None,
                rsvp_no_url=rsvp_no if event.rsvp_required else None,
                rsvp_maybe_url=rsvp_maybe if event.rsvp_required else None,
                ics_bytes=ics,
                ics_filename=f"event-{event.id}.ics",
                method=method,
            )
        except Exception:
            logger.exception(
                "Failed to send event invitation email to %s for event %s",
                parent.email, event.id,
            )
        # WhatsApp — bespoke event_invited template with announcement fallback.
        try:
            from app.services import parent_notifier
            await parent_notifier.notify_event_invited(
                db, parent,
                tenant_name=tenant_name,
                event_title=event.title,
                event_when=when_display,
                event_location=event.location,
                event_id=str(event.id),
            )
        except Exception:
            logger.exception(
                "Failed to send event WhatsApp notification to user %s for event %s",
                parent.id, event.id,
            )


# ─────────────────── Endpoints ───────────────────


@router.get("/events")
@require_role("SCHOOL_ADMIN", "TEACHER")
async def list_events(
    upcoming_only: bool = Query(default=False),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    """Staff view: every event on this tenant (admins) or the events a
    teacher may see (school-wide, their classes, their own)."""
    tenant_id = get_tenant_id()
    events = await event_service.list_events(
        db, tenant_id=tenant_id, upcoming_only=upcoming_only,
        limit=limit, offset=offset,
        teacher_id=get_current_user_id() if get_current_user_role() == "TEACHER" else None,
    )
    return APIResponse(
        status="success",
        data=[_event_to_dict(e, include_rsvps=True) for e in events],
    )


@router.get("/events/my")
@require_role("PARENT", "SCHOOL_ADMIN", "TEACHER")
async def list_my_events(
    upcoming_only: bool = Query(default=True),
    db: AsyncSession = Depends(get_db),
):
    """Parent view: events the parent is invited to (union of school +
    their children's class + their children's individual events)."""
    tenant_id = get_tenant_id()
    user_id = get_current_user_id()
    events = await event_service.list_events_for_parent(
        db, parent_id=user_id, tenant_id=tenant_id, upcoming_only=upcoming_only,
    )
    # Include the parent's own RSVP state so the UI can pre-select.
    result = []
    for e in events:
        d = _event_to_dict(e)
        my = next((r for r in e.rsvps if r.user_id == user_id), None)
        d["my_rsvp"] = my.response if my else None
        result.append(d)
    return APIResponse(status="success", data=result)


@router.post("/events")
@require_role("SCHOOL_ADMIN", "TEACHER")
async def create_event(
    body: EventCreate,
    db: AsyncSession = Depends(get_db),
):
    """Create an event + fire invitations to the audience."""
    tenant_id = get_tenant_id()
    user_id = get_current_user_id()

    # Scope-vs-fk validation
    if body.scope == EventScope.CLASS.value and not body.class_id:
        raise HTTPException(status_code=400, detail="class_id is required for CLASS scope")
    if body.scope == EventScope.STUDENT.value and not body.student_id:
        raise HTTPException(status_code=400, detail="student_id is required for STUDENT scope")
    await _validate_event_target(
        db,
        body.class_id if body.scope == EventScope.CLASS.value else None,
        body.student_id if body.scope == EventScope.STUDENT.value else None,
    )

    event = await event_service.create_event(
        db,
        tenant_id=tenant_id,
        created_by=user_id,
        title=body.title,
        description=body.description,
        event_type=body.event_type,
        scope=body.scope,
        starts_at=body.starts_at,
        ends_at=body.ends_at,
        class_id=body.class_id,
        student_id=body.student_id,
        location=body.location,
        rsvp_required=body.rsvp_required,
        rsvp_deadline=body.rsvp_deadline,
        timezone_name=body.timezone,
    )
    await db.commit()
    await db.refresh(event)

    # Fire invitations AFTER commit so a failing send never rolls back
    # the created event.
    try:
        await _send_invitations(db, event, method="REQUEST")
    except Exception:
        logger.exception("Event %s created but invitations failed", event.id)

    return APIResponse(
        status="success",
        data=_event_to_dict(event, include_rsvps=True),
        message="Event created and invitations sent.",
    )


async def _get_visible_event(db: AsyncSession, event_id: uuid.UUID) -> SchoolEvent:
    """Load an event on this tenant; parents only reach events they're
    invited to, teachers only events the teacher visibility rule allows."""
    event = await event_service.get_event(db, event_id, get_tenant_id())
    role = get_current_user_role()
    if event is not None and role == "PARENT":
        if not await event_service.parent_can_see_event(db, event, get_current_user_id()):
            event = None
    elif event is not None and role == "TEACHER":
        if not await event_service.teacher_can_see_event(db, event, get_current_user_id()):
            event = None
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")
    return event


async def _get_editable_event(db: AsyncSession, event_id: uuid.UUID) -> SchoolEvent:
    """Admins edit any event; teachers only events they created."""
    event = await _get_visible_event(db, event_id)
    if get_current_user_role() == "TEACHER" and event.created_by != get_current_user_id():
        raise HTTPException(status_code=403, detail="You can only change events you created")
    return event


async def _validate_event_target(
    db: AsyncSession, class_id: uuid.UUID | None, student_id: uuid.UUID | None,
) -> None:
    """The class / student an event targets must be on this tenant and,
    for teachers, in one of their classes (service getters enforce both)."""
    from app.services.class_service import get_class_service
    from app.services.student_service import get_student_service

    if class_id:
        await get_class_service().get_class(db, class_id)
    if student_id:
        await get_student_service().get_student(db, student_id)


@router.get("/events/{event_id}")
@require_role("SCHOOL_ADMIN", "TEACHER", "PARENT")
async def get_event(
    event_id: uuid.UUID, db: AsyncSession = Depends(get_db),
):
    event = await _get_visible_event(db, event_id)
    return APIResponse(status="success", data=_event_to_dict(event, include_rsvps=True))


@router.put("/events/{event_id}")
@require_role("SCHOOL_ADMIN", "TEACHER")
async def update_event(
    event_id: uuid.UUID,
    body: EventUpdate,
    db: AsyncSession = Depends(get_db),
):
    event = await _get_editable_event(db, event_id)

    updates = body.model_dump(exclude_unset=True)
    for key, value in updates.items():
        setattr(event, key, value)
    await db.commit()
    await db.refresh(event)

    # Re-send with the same UID so calendar clients update in place.
    try:
        await _send_invitations(db, event, method="REQUEST", kind="updated")
    except Exception:
        logger.exception("Event %s updated but re-invite failed", event.id)

    return APIResponse(
        status="success",
        data=_event_to_dict(event, include_rsvps=True),
        message="Event updated. Invitations refreshed.",
    )


@router.post("/events/{event_id}/cancel")
@require_role("SCHOOL_ADMIN", "TEACHER")
async def cancel_event(
    event_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    event = await _get_editable_event(db, event_id)
    await event_service.cancel_event(db, event)
    await db.commit()
    await db.refresh(event)

    try:
        await _send_invitations(db, event, method="CANCEL")
    except Exception:
        logger.exception("Event %s cancelled but cancellation email failed", event.id)

    return APIResponse(
        status="success",
        data=_event_to_dict(event, include_rsvps=True),
        message="Event cancelled. Attendees notified.",
    )


@router.delete("/events/{event_id}")
@require_role("SCHOOL_ADMIN")
async def delete_event(
    event_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    tenant_id = get_tenant_id()
    event = await event_service.get_event(db, event_id, tenant_id)
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")
    await event_service.soft_delete_event(db, event)
    await db.commit()
    return APIResponse(status="success", message="Event deleted.")


@router.post("/events/{event_id}/rsvp")
@require_role("PARENT", "SCHOOL_ADMIN", "TEACHER")
async def rsvp_event(
    event_id: uuid.UUID,
    body: RsvpRequest,
    db: AsyncSession = Depends(get_db),
):
    """Record a parent's RSVP. Idempotent — the latest response wins."""
    tenant_id = get_tenant_id()
    user_id = get_current_user_id()
    event = await _get_visible_event(db, event_id)
    if event.is_cancelled:
        raise HTTPException(status_code=400, detail="Event is cancelled.")

    rsvp = await event_service.set_rsvp(
        db, event_id=event_id, user_id=user_id, response=body.response,
    )
    await db.commit()

    # Fire the WhatsApp RSVP confirmation (if the parent is opted in).
    # The Meta template + notifier helper have existed since the events
    # module shipped but the RSVP endpoint never actually called it —
    # 2026-11-18 audit fix. Best-effort; never blocks the response.
    try:
        from app.services import parent_notifier
        from app.models import User, Tenant
        user_row = await db.get(User, user_id)
        tenant_row = await db.get(Tenant, tenant_id) if tenant_id else None
        if user_row is not None:
            event_when = event.starts_at.strftime("%A, %d %B %Y %H:%M") if event.starts_at else ""
            await parent_notifier.notify_event_rsvp_confirmed(
                db, user_row,
                tenant_name=(tenant_row.name if tenant_row else "your school"),
                event_title=event.title,
                event_when=event_when,
                response=rsvp.response,
                event_id=str(event.id),
            )
    except Exception:
        logger.exception(
            "RSVP confirmation notification failed for event=%s user=%s",
            event_id, user_id,
        )

    return APIResponse(
        status="success",
        data={"response": rsvp.response, "responded_at": rsvp.responded_at.isoformat()},
        message="RSVP recorded.",
    )
