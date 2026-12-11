"""School calendar items: create, change, remove, list.

Dates a school keeps itself beside its terms (closures, exam weeks,
registration, fee deadlines, meetings, events). School admins write;
teachers and parents read (parents only items marked visible to them).
Every query is filtered by the caller's tenant.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import NotFoundException, ValidationException
from app.models.school_calendar import ITEM_KINDS, CalendarItem
from app.utils.tenant_context import get_tenant_id

KIND_LABELS = {
    "HOLIDAY": "School closed",
    "EXAM_PERIOD": "Exams",
    "ASSESSMENT_PERIOD": "Assessments",
    "REGISTRATION": "Registration",
    "FEE_DEADLINE": "Fee deadline",
    "MEETING": "Meeting",
    "EVENT": "Event",
    "OTHER": "Other",
}

MAX_SPAN_DAYS = 366
TITLE_MAX = 160
DESCRIPTION_MAX = 2000
_SCOPE_KEYS = ("class_ids", "grade_levels")


def _invalid(field: str, message: str) -> ValidationException:
    return ValidationException([{"field": field, "message": message}])


def _clean(values: dict, current: CalendarItem | None = None) -> dict:
    """Validated column values (raises ValidationException)."""
    out: dict = {}
    if "kind" in values or current is None:
        kind = str(values.get("kind") or "").upper()
        if kind not in ITEM_KINDS:
            raise _invalid("kind", "Choose what kind of date this is.")
        out["kind"] = kind
    if "title" in values or current is None:
        title = str(values.get("title") or "").strip()
        if not title:
            raise _invalid("title", "Give the date a name.")
        if len(title) > TITLE_MAX:
            raise _invalid("title", f"Keep the name under {TITLE_MAX} characters.")
        out["title"] = title
    if "description" in values:
        text = str(values.get("description") or "").strip()
        if len(text) > DESCRIPTION_MAX:
            raise _invalid("description", f"Keep the note under {DESCRIPTION_MAX} characters.")
        out["description"] = text or None
    start = values.get("start_date", current.start_date if current else None)
    end = values.get("end_date", current.end_date if current else None) or start
    if isinstance(start, str):
        start = date.fromisoformat(start)
    if isinstance(end, str):
        end = date.fromisoformat(end)
    if start is None:
        raise _invalid("start_date", "Choose the date.")
    if end < start:
        raise _invalid("end_date", "The last day can't be before the first day.")
    if (end - start).days >= MAX_SPAN_DAYS:
        raise _invalid("end_date", "A calendar date can cover at most a year.")
    out["start_date"], out["end_date"] = start, end
    for flag in ("closes_school", "visible_to_parents"):
        if flag in values:
            out[flag] = bool(values[flag])
    if "scope" in values:
        raw = values.get("scope") or {}
        if not isinstance(raw, dict):
            raise _invalid("scope", "Unknown scope.")
        scope = {}
        for key in _SCOPE_KEYS:
            vals = raw.get(key)
            if vals:
                scope[key] = [str(v) for v in vals][:200]
        out["scope"] = scope
    if out.get("kind", current.kind if current else None) == "HOLIDAY" and "closes_school" not in out \
            and current is None:
        out["closes_school"] = True
    return out


async def list_items(db: AsyncSession, start: date, end: date, *,
                     parents_only: bool = False) -> list[CalendarItem]:
    q = select(CalendarItem).where(
        CalendarItem.tenant_id == get_tenant_id(),
        CalendarItem.deleted_at.is_(None),
        CalendarItem.start_date <= end,
        CalendarItem.end_date >= start,
    )
    if parents_only:
        q = q.where(CalendarItem.visible_to_parents.is_(True))
    return list((await db.execute(q.order_by(CalendarItem.start_date, CalendarItem.title))).scalars())


async def get_item(db: AsyncSession, item_id: uuid.UUID) -> CalendarItem:
    item = (await db.execute(select(CalendarItem).where(
        CalendarItem.id == item_id,
        CalendarItem.tenant_id == get_tenant_id(),
        CalendarItem.deleted_at.is_(None),
    ))).scalar_one_or_none()
    if item is None:
        raise NotFoundException("Calendar date")
    return item


async def create_item(db: AsyncSession, values: dict, *, user_id: uuid.UUID | None) -> CalendarItem:
    item = CalendarItem(tenant_id=get_tenant_id(), created_by=user_id, **_clean(values))
    db.add(item)
    await db.flush()
    return item


async def update_item(db: AsyncSession, item_id: uuid.UUID, values: dict) -> CalendarItem:
    item = await get_item(db, item_id)
    for key, value in _clean(values, item).items():
        setattr(item, key, value)
    await db.flush()
    return item


async def delete_item(db: AsyncSession, item_id: uuid.UUID) -> None:
    item = await get_item(db, item_id)
    item.deleted_at = datetime.now(timezone.utc)
    await db.flush()
