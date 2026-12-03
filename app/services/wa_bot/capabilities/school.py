"""School capabilities: ``children``, ``class_teacher``, ``announcements``,
``school_events`` and ``school_information``.

- children: ``parent_dashboard_service.load_children`` (live links) plus
  each class's primary teacher from ``class_service``;
- class_teacher: ``class_service.get_class`` / ``get_class_teachers``;
- announcements: ``announcement_service.get_announcements`` (parent view,
  active only). Titles and bodies are staff text: UNTRUSTED_TEXT facts;
- school_events: ``event_service.list_events_for_parent`` (upcoming);
- school_information: the tenant's contact fields and
  ``contact_service.contact_settings``.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field

from app.services.wa_bot import cards
from app.services.wa_bot.capabilities import _common as c
from app.services.wa_bot.capabilities.registry import (
    CapabilityCall,
    CapabilityKind,
    CapabilitySpec,
    register,
)
from app.services.wa_bot.capabilities.runtime import CapabilityResult, FactSpec
from app.services.wa_bot.facts import FactKind

UNTRUSTED_MAX = 500   # staff text handed to the model (as whatsapp_bot_tools)


def _untrusted(label: str, text: str) -> FactSpec:
    """Staff text as an UNTRUSTED_TEXT fact, cleaned like knowledge
    excerpts: no control / zero-width / bidi characters (hidden
    instructions, spoofed text direction) and no ``{...}`` that could pass
    for a fact placeholder, capped at ``UNTRUSTED_MAX``."""
    from app.services.knowledge_service import sanitize_untrusted

    text = sanitize_untrusted(text or "", UNTRUSTED_MAX)
    return FactSpec(FactKind.UNTRUSTED_TEXT, text, text, label)


def _name(label: str, text: str) -> FactSpec:
    return FactSpec(FactKind.NAME, text, text, label)


async def primary_teacher_name(session, class_id: uuid.UUID | None) -> tuple[str | None, str | None]:
    """(class name, primary teacher's name) via class_service."""
    if class_id is None:
        return None, None
    from app.exceptions import NotFoundException
    from app.services.class_service import get_class_service

    svc = get_class_service()
    try:
        school_class = await svc.get_class(session, class_id, light=True)
    except NotFoundException:
        return None, None
    teachers = await svc.get_class_teachers(session, class_id, school_class=school_class)
    if not teachers:
        return school_class.name, None
    user, _link = teachers[0]          # primary first (service order)
    return school_class.name, f"{user.first_name} {user.last_name}".strip()


# ---------------------------------------------------------------------------
# children
# ---------------------------------------------------------------------------

class ChildrenRequest(BaseModel):
    model_config = c.STRICT


class ChildItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    handle: str
    student_id: uuid.UUID
    first_name: str
    last_name: str
    class_name: str | None
    teacher_name: str | None


class ChildrenResult(CapabilityResult):
    children: tuple[ChildItem, ...]

    def facts(self, locale: str) -> tuple[FactSpec, ...]:
        out = [c.count_fact("children_count", len(self.children))]
        for ch in self.children:
            out.append(_name(f"{ch.handle}_first_name", ch.first_name))
            if ch.class_name:
                out.append(_name(f"{ch.handle}_class", ch.class_name))
            if ch.teacher_name:
                out.append(_name(f"{ch.handle}_teacher", ch.teacher_name))
        return tuple(out)

    def model_summary(self) -> dict[str, Any]:
        return {"handles": [ch.handle for ch in self.children]}


async def _children(call: CapabilityCall) -> ChildrenResult:
    items = []
    for ref in call.context.children:
        first, full, class_id = await c.student_names(call.session, call.context.tenant_id,
                                                     ref.student_id)
        class_name, teacher = await primary_teacher_name(call.session, class_id)
        items.append(ChildItem(
            handle=ref.handle, student_id=ref.student_id, first_name=first,
            last_name=full[len(first):].strip(), class_name=class_name, teacher_name=teacher,
        ))
    return ChildrenResult(children=tuple(items))


# ---------------------------------------------------------------------------
# class_teacher
# ---------------------------------------------------------------------------

class TeacherRequest(BaseModel):
    model_config = c.STRICT


class TeacherResult(CapabilityResult):
    card_kind = "teacher"

    child_name: str
    class_name: str | None
    teacher_name: str | None

    def facts(self, locale: str) -> tuple[FactSpec, ...]:
        out = []
        if self.class_name:
            out.append(_name("class_name", self.class_name))
        if self.teacher_name:
            out.append(_name("teacher_name", self.teacher_name))
        if not out:
            out.append(c.no_data_fact("class"))
        return tuple(out)

    def card(self, locale: str) -> str:
        return cards.teacher_card(self.child_name, self.teacher_name, self.class_name,
                                  c.base_url(), locale)


async def _class_teacher(call: CapabilityCall) -> TeacherResult:
    _first, full, class_id = await c.student_names(call.session, call.context.tenant_id,
                                                  call.child.student_id)
    class_name, teacher = await primary_teacher_name(call.session, class_id)
    return TeacherResult(child_name=full, class_name=class_name, teacher_name=teacher)


# ---------------------------------------------------------------------------
# announcements
# ---------------------------------------------------------------------------

class AnnouncementsRequest(BaseModel):
    model_config = c.STRICT

    limit: int = Field(default=5, ge=1, le=10)


class AnnouncementItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    title: str
    body: str
    is_pinned: bool
    created_at: datetime
    class_name: str | None


class AnnouncementsResult(CapabilityResult):
    card_kind = "announcements"

    items: tuple[AnnouncementItem, ...]

    def facts(self, locale: str) -> tuple[FactSpec, ...]:
        out = [c.count_fact("announcement_count", len(self.items))]
        for a in self.items:
            out.append(_untrusted("announcement_title", a.title))
            out.append(_untrusted("announcement_body", a.body))
            out.append(c.date_fact("announcement_date", a.created_at.date(), locale))
        if not self.items:
            out.append(c.no_data_fact("announcements"))
        return tuple(out)

    def card(self, locale: str) -> str:
        return cards.announcements_card(
            [cards.AnnouncementLine(a.title, a.body, a.is_pinned, a.created_at, a.class_name)
             for a in self.items], locale,
        )


async def _announcements(call: CapabilityCall) -> AnnouncementsResult:
    from app.services.announcement_service import get_announcement_service

    rows, _total = await get_announcement_service().get_announcements(
        call.session, active_only=True, page=1, page_size=call.request.limit,
    )
    return AnnouncementsResult(items=tuple(
        AnnouncementItem(title=a.title, body=a.body or "", is_pinned=bool(a.is_pinned),
                         created_at=a.created_at,
                         class_name=a.school_class.name if a.school_class else None)
        for a in rows
    ))


# ---------------------------------------------------------------------------
# school_events
# ---------------------------------------------------------------------------

class EventsRequest(BaseModel):
    model_config = c.STRICT


class EventItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    title: str
    starts_at: datetime          # school-local
    location: str | None
    rsvp_required: bool


def _zone(name: str | None, fallback: str) -> ZoneInfo:
    for candidate in (name, fallback, "Africa/Johannesburg"):
        if not candidate:
            continue
        try:
            return ZoneInfo(candidate)
        except (ZoneInfoNotFoundError, ValueError):
            continue
    return ZoneInfo("UTC")


class EventsResult(CapabilityResult):
    card_kind = "events"

    events: tuple[EventItem, ...]

    def facts(self, locale: str) -> tuple[FactSpec, ...]:
        out = [c.count_fact("event_count", len(self.events))]
        for e in self.events:
            out.append(_untrusted("event_title", e.title))
            out.append(FactSpec(
                FactKind.DATETIME, e.starts_at,
                f"{cards.fmt_date(e.starts_at, locale, 'day')} {e.starts_at.strftime('%H:%M')}",
                "event_starts_at",
            ))
        if not self.events:
            out.append(c.no_data_fact("events"))
        return tuple(out)

    def card(self, locale: str) -> str:
        return cards.events_card(
            [cards.EventLine(e.title, e.starts_at, e.location, e.rsvp_required)
             for e in self.events], locale,
        )


async def _school_events(call: CapabilityCall) -> EventsResult:
    from app.services.event_service import list_events_for_parent

    tenant = await c.tenant_row(call.session, call.context.tenant_id)
    tenant_tz = (tenant.settings or {}).get("timezone") or ""
    events = await list_events_for_parent(
        call.session, parent_id=call.context.user_id, tenant_id=call.context.tenant_id,
        upcoming_only=True, limit=10,
    )
    return EventsResult(events=tuple(
        EventItem(title=e.title, starts_at=e.starts_at.astimezone(_zone(e.timezone, tenant_tz)),
                  location=e.location, rsvp_required=bool(e.rsvp_required))
        for e in events
    ))


# ---------------------------------------------------------------------------
# school_information
# ---------------------------------------------------------------------------

_DAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _office_hours(hours: dict) -> str | None:
    days = hours.get("days")
    if not days:
        return None
    try:
        idx = sorted({int(d) for d in days})
    except (TypeError, ValueError):
        return None
    if idx == list(range(idx[0], idx[-1] + 1)) and len(idx) > 2:
        span = f"{_DAY_NAMES[idx[0]]}–{_DAY_NAMES[idx[-1]]}"
    else:
        span = ", ".join(_DAY_NAMES[i] for i in idx if 0 <= i < 7)
    start, end = hours.get("start"), hours.get("end")
    return f"{span} {start}–{end}" if start and end else span


class SchoolInfoRequest(BaseModel):
    model_config = c.STRICT


class SchoolInfoResult(CapabilityResult):
    card_kind = "school_info"

    school_name: str
    phone: str | None
    email: str | None
    address: str | None
    office_hours: str | None
    emergency_phone: str | None
    reply_expectation: str | None

    def facts(self, locale: str) -> tuple[FactSpec, ...]:
        out = [_name("school_name", self.school_name)]
        for label in ("phone", "email", "address", "office_hours", "emergency_phone"):
            value = getattr(self, label)
            if value:
                out.append(_name(label, value))
        return tuple(out)

    def card(self, locale: str) -> str:
        return cards.school_info_card(
            self.school_name, phone=self.phone, email=self.email, address=self.address,
            office_hours=self.office_hours, emergency_phone=self.emergency_phone,
            reply_expectation=self.reply_expectation, locale=locale,
        )


async def _school_information(call: CapabilityCall) -> SchoolInfoResult:
    from app.services.contact_service import contact_settings

    tenant = await c.tenant_row(call.session, call.context.tenant_id)
    settings = contact_settings(tenant)
    return SchoolInfoResult(
        school_name=tenant.name, phone=tenant.phone or None, email=tenant.email or None,
        address=tenant.address or None,
        office_hours=_office_hours(settings.get("office_hours") or {}),
        emergency_phone=settings.get("emergency_phone") or None,
        reply_expectation=settings.get("reply_expectation_text") or None,
    )


CHILDREN = register(CapabilitySpec(
    name="children", kind=CapabilityKind.READ, request_model=ChildrenRequest,
    result_model=ChildrenResult, handler=_children,
))
CLASS_TEACHER = register(CapabilitySpec(
    name="class_teacher", kind=CapabilityKind.READ, request_model=TeacherRequest,
    result_model=TeacherResult, handler=_class_teacher, child_scoped=True,
))
ANNOUNCEMENTS = register(CapabilitySpec(
    name="announcements", kind=CapabilityKind.READ, request_model=AnnouncementsRequest,
    result_model=AnnouncementsResult, handler=_announcements,
))
SCHOOL_EVENTS = register(CapabilitySpec(
    name="school_events", kind=CapabilityKind.READ, request_model=EventsRequest,
    result_model=EventsResult, handler=_school_events,
))
SCHOOL_INFORMATION = register(CapabilitySpec(
    name="school_information", kind=CapabilityKind.READ, request_model=SchoolInfoRequest,
    result_model=SchoolInfoResult, handler=_school_information,
))
