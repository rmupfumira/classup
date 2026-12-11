"""School calendar for families and staff: term or holidays, when the
next term opens, upcoming days off, and the year at a glance
(``app/services/school_year_view.py``)."""

from __future__ import annotations

import uuid as _uuid
from datetime import date, timedelta

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.exceptions import ValidationException
from app.models.school_calendar import ITEM_KINDS
from app.models.user import Role
from app.schemas.common import APIResponse
from app.services import calendar_items_service as items_svc
from app.services import school_year_view as syv
from app.utils.current_tenant import current_tenant
from app.utils.permissions import require_role
from app.utils.tenant_context import get_current_user_id, get_current_user_role

router = APIRouter(prefix="/school-calendar", tags=["School calendar"])


class TermOut(BaseModel):
    name: str
    start: date
    end: date


class DayOffOut(BaseModel):
    name: str
    kind: str
    kind_label: str
    start: date
    end: date


class YearRowOut(BaseModel):
    kind: str
    name: str
    start: date
    end: date
    is_now: bool
    is_past: bool


class SummaryOut(BaseModel):
    tone: str
    headline: str
    lines: list[str]


class SchoolCalendarOut(BaseModel):
    published: bool
    today: date | None = None
    state: str | None = None
    summary: SummaryOut | None = None
    current_term: TermOut | None = None
    next_term: TermOut | None = None
    days_until_open: int | None = None
    school_days_left: int | None = None
    day_off_today: DayOffOut | None = None
    upcoming: list[DayOffOut] = []
    year: list[YearRowOut] = []


def _term(t):
    return TermOut(name=t.name, start=t.start, end=t.end) if t else None


def _off(o):
    return DayOffOut(name=o.name or o.kind_label, kind=o.kind, kind_label=o.kind_label,
                     start=o.start, end=o.end) if o else None


def to_out(view) -> SchoolCalendarOut:
    if view is None:
        return SchoolCalendarOut(published=False)
    s = syv.summarise(view)
    return SchoolCalendarOut(
        published=True, today=view.today, state=view.state,
        summary=SummaryOut(tone=s.tone, headline=s.headline, lines=list(s.lines)),
        current_term=_term(view.current_term), next_term=_term(view.next_term),
        days_until_open=view.days_until_open, school_days_left=view.school_days_left,
        day_off_today=_off(view.day_off_today),
        upcoming=[_off(o) for o in view.upcoming],
        year=[YearRowOut(kind=r.kind, name=r.name, start=r.start, end=r.end,
                         is_now=r.is_now, is_past=r.is_past) for r in view.year_rows],
    )


@router.get("", response_model=APIResponse[SchoolCalendarOut])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER, Role.PARENT)
async def school_calendar(request: Request, db: AsyncSession = Depends(get_db)):
    tenant = await current_tenant(request, db)
    return APIResponse(data=to_out(await syv.load_view(db, tenant)))


# ---------------------------------------------------------------------------
# Calendar items (school closures, exam weeks, registration, deadlines...)
# ---------------------------------------------------------------------------

class CalendarItemOut(BaseModel):
    id: _uuid.UUID
    kind: str
    title: str
    description: str | None = None
    start_date: date
    end_date: date
    closes_school: bool
    visible_to_parents: bool
    scope: dict = {}


class CalendarItemIn(BaseModel):
    kind: str = Field(..., description=f"One of {', '.join(ITEM_KINDS)}")
    title: str
    description: str | None = None
    start_date: date
    end_date: date | None = None
    closes_school: bool | None = None
    visible_to_parents: bool = True
    scope: dict = {}


class CalendarItemPatch(BaseModel):
    kind: str | None = None
    title: str | None = None
    description: str | None = None
    start_date: date | None = None
    end_date: date | None = None
    closes_school: bool | None = None
    visible_to_parents: bool | None = None
    scope: dict | None = None


def _item_out(i) -> CalendarItemOut:
    return CalendarItemOut(
        id=i.id, kind=i.kind, title=i.title, description=i.description,
        start_date=i.start_date, end_date=i.end_date, closes_school=i.closes_school,
        visible_to_parents=i.visible_to_parents, scope=i.scope or {},
    )


@router.get("/items", response_model=APIResponse[list[CalendarItemOut]])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER, Role.PARENT)
async def list_calendar_items(
    request: Request,
    start: date | None = Query(None),
    end: date | None = Query(None),
    db: AsyncSession = Depends(get_db),
):
    from app.utils.tenant_dates import tenant_today

    if start is None or end is None:
        today = tenant_today(await current_tenant(request, db))
        start = start or date(today.year, 1, 1)
        end = end or date(today.year + 1, 12, 31)
    if end < start or (end - start) > timedelta(days=800):
        raise ValidationException("Choose a range of at most two years.")
    parents_only = get_current_user_role() == Role.PARENT.value
    rows = await items_svc.list_items(db, start, end, parents_only=parents_only)
    return APIResponse(data=[_item_out(i) for i in rows])


@router.post("/items", response_model=APIResponse[CalendarItemOut], status_code=201)
@require_role(Role.SCHOOL_ADMIN)
async def create_calendar_item(request: Request, body: CalendarItemIn, db: AsyncSession = Depends(get_db)):
    values = body.model_dump()
    if values.get("closes_school") is None:
        values.pop("closes_school")
    item = await items_svc.create_item(db, values, user_id=get_current_user_id())
    await db.commit()
    return APIResponse(data=_item_out(item), message="Date added to the calendar.")


@router.put("/items/{item_id}", response_model=APIResponse[CalendarItemOut])
@require_role(Role.SCHOOL_ADMIN)
async def update_calendar_item(request: Request, item_id: _uuid.UUID, body: CalendarItemPatch,
                               db: AsyncSession = Depends(get_db)):
    item = await items_svc.update_item(db, item_id, body.model_dump(exclude_unset=True))
    await db.commit()
    return APIResponse(data=_item_out(item), message="Calendar date saved.")


@router.delete("/items/{item_id}", response_model=APIResponse[None])
@require_role(Role.SCHOOL_ADMIN)
async def delete_calendar_item(request: Request, item_id: _uuid.UUID, db: AsyncSession = Depends(get_db)):
    await items_svc.delete_item(db, item_id)
    await db.commit()
    return APIResponse(data=None, message="Calendar date removed.")
