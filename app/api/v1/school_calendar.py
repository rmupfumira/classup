"""School calendar for families and staff: term or holidays, when the
next term opens, upcoming days off, and the year at a glance
(``app/services/school_year_view.py``)."""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.user import Role
from app.schemas.common import APIResponse
from app.services import school_year_view as syv
from app.utils.current_tenant import current_tenant
from app.utils.permissions import require_role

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
