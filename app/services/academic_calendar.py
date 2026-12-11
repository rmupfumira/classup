"""The school's calendar: one answer to "which terms, which days off".

Before this module, ClassUp read terms from two places with different
rules (billing: country calendar only; year end: the school's own terms
only; parent calendar: country, falling back to school terms per year).
Every reader now asks this module.

Precedence (owner decision 2026-12-11,
docs/school-calendar-automation-design.md §10.2):

* **Terms** — for each year, the school's own terms
  (``tenant.settings.academic_terms``) replace the country calendar's terms
  if the school has entered any for that year. Otherwise the country
  calendar (``calendar_service``, super admin) is used.
* **Days off** — the country calendar's public holidays always count. Its
  school holidays / half-terms count only in years the country terms are
  used (a school with its own terms has its own breaks: the gaps between
  its terms). On top of either: the school's calendar items marked
  ``closes_school`` (``calendar_items``).

Results are ``calendar_service.Calendar`` objects (one per year), so the
readers that already used country calendars keep their code. ``source`` is
``"SCHOOL"`` for a year built from the school's own terms.

``merge_year`` is pure; the loaders do one cached read per country year
and one query for the school's items.
"""

from __future__ import annotations

import dataclasses
import logging
import uuid
from dataclasses import dataclass
from datetime import date
from typing import Any, Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.calendar_service import Calendar, Holiday, Term

logger = logging.getLogger(__name__)

SOURCE_SCHOOL = "SCHOOL"


@dataclass(frozen=True)
class SchoolTerm:
    """A term the school entered itself (``settings.academic_terms``)."""

    number: int
    year: int
    name: str
    start: date
    end: date


@dataclass(frozen=True)
class Item:
    """A calendar item (immutable snapshot of a ``calendar_items`` row)."""

    id: uuid.UUID
    kind: str
    title: str
    start: date
    end: date
    closes_school: bool = False
    visible_to_parents: bool = True
    description: str = ""
    scope: tuple = ()          # sorted (key, tuple(values)) pairs


def _strip_year(label: str, year: int) -> str:
    text = (label or "").strip()
    for suffix in (f" {year}", f" · {year}", f", {year}"):
        if text.endswith(suffix):
            return text[: -len(suffix)].strip()
    return text


def school_terms(settings: dict | None) -> list[SchoolTerm]:
    """The school's own terms from tenant settings (bad rows skipped)."""
    out: list[SchoolTerm] = []
    for raw in (settings or {}).get("academic_terms") or []:
        if not isinstance(raw, dict):
            continue
        try:
            start = date.fromisoformat(str(raw.get("start")))
            end = date.fromisoformat(str(raw.get("end")))
        except (TypeError, ValueError):
            continue
        if end < start:
            continue
        number = int(raw.get("number") or 0)
        year = int(raw.get("year") or start.year)
        name = _strip_year(str(raw.get("label") or ""), year) or (f"Term {number}" if number else "Term")
        out.append(SchoolTerm(number, year, name, start, end))
    return out


def merge_year(
    year: int,
    country: Calendar | None,
    own_terms: Iterable[SchoolTerm],
    items: Iterable[Item] = (),
    *,
    country_code: str = "",
) -> Calendar | None:
    """The calendar for one year (None when there are no terms at all)."""
    own = sorted((t for t in own_terms if t.year == year), key=lambda t: t.start)
    closures = [
        Holiday(i.title, i.start, i.end, "SCHOOL_HOLIDAY")
        for i in items
        if i.closes_school and i.start.year <= year <= i.end.year
    ]
    if own:
        public = [h for h in (country.holidays if country else ()) if h.type == "PUBLIC"]
        return Calendar(
            country_code=(country.country_code if country else country_code.upper()),
            year=year,
            terms=tuple(Term(t.number, t.name, t.start, t.end) for t in own),
            holidays=tuple(sorted(public + closures, key=lambda h: h.start)),
            source=SOURCE_SCHOOL,
        )
    if country is None:
        return None
    if not closures:
        return country
    return dataclasses.replace(
        country, holidays=tuple(sorted(list(country.holidays) + closures, key=lambda h: h.start)),
    )


def country_of(tenant) -> str:
    return str(((tenant.settings if tenant else None) or {}).get("country") or "ZA").upper()


# ---------------------------------------------------------------------------
# Loaders
# ---------------------------------------------------------------------------

def _item(row) -> Item:
    scope = row.scope if isinstance(row.scope, dict) else {}
    return Item(
        id=row.id, kind=row.kind, title=row.title, start=row.start_date, end=row.end_date,
        closes_school=bool(row.closes_school), visible_to_parents=bool(row.visible_to_parents),
        description=row.description or "",
        scope=tuple(sorted((k, tuple(v) if isinstance(v, list) else (v,)) for k, v in scope.items())),
    )


async def load_items(db: AsyncSession, tenant_id: uuid.UUID, start: date, end: date) -> list[Item]:
    """The school's live calendar items that overlap [start, end]."""
    from app.models.school_calendar import CalendarItem

    rows = (await db.execute(
        select(CalendarItem).where(
            CalendarItem.tenant_id == tenant_id,
            CalendarItem.deleted_at.is_(None),
            CalendarItem.start_date <= end,
            CalendarItem.end_date >= start,
        ).order_by(CalendarItem.start_date, CalendarItem.title)
    )).scalars().all()
    return [_item(r) for r in rows]


async def year_calendars(
    db: AsyncSession, tenant, years: Iterable[int], *, items: list[Item] | None = None,
) -> dict[int, Calendar | None]:
    """{year: Calendar | None} for one school."""
    from app.services import calendar_service

    wanted = sorted({int(y) for y in years})
    if not wanted or tenant is None:
        return {y: None for y in wanted}
    country = country_of(tenant)
    own = school_terms(tenant.settings)
    if items is None:
        try:
            items = await load_items(db, tenant.id, date(wanted[0], 1, 1), date(wanted[-1], 12, 31))
        except Exception:
            logger.exception("academic calendar: items could not be read")
            items = []
    out: dict[int, Calendar | None] = {}
    for y in wanted:
        try:
            cal = await calendar_service.get_calendar(db, country, y)
        except Exception:
            logger.debug("academic calendar: country calendar %s %s unreadable", country, y, exc_info=True)
            cal = None
        out[y] = merge_year(y, cal, own, items, country_code=country)
    return out


async def year_calendar(db: AsyncSession, tenant, year: int) -> Calendar | None:
    return (await year_calendars(db, tenant, [year])).get(year)


async def term_for_date(db: AsyncSession, tenant, d: date) -> Term | None:
    """The term that contains ``d`` (billing, report cards), or None."""
    cal = await year_calendar(db, tenant, d.year)
    return cal.term_for(d) if cal else None


def term_identity(term: Term) -> str:
    """Stable key of a term: ``term:<year>:<number>`` (survives date edits)."""
    return f"term:{term.start.year}:{term.number}"


def all_terms(calendars: dict[int, Calendar | None]) -> list[Term]:
    out: list[Term] = []
    for _, cal in sorted(calendars.items()):
        if cal:
            out.extend(cal.terms)
    return sorted(out, key=lambda t: t.start)


def term_by_identity(calendars: dict[int, Any], key: str) -> Term | None:
    for t in all_terms(calendars):
        if term_identity(t) == key:
            return t
    return None
