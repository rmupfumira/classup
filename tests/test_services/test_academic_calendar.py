"""One calendar for every module (app/services/academic_calendar.py).

Owner decision 2026-12-11: the school's own terms win for a year they
cover; the country calendar is used otherwise; country public holidays
always count; school closures (calendar items) are added on top.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Tenant
from app.models.school_calendar import CalendarItem
from app.services import academic_calendar as ac
from app.services import calendar_service
from app.services.absence_service import load_school_calendar
from app.services.calendar_service import Calendar, Holiday, Term

COUNTRY_2027 = Calendar(
    country_code="ZA", year=2027,
    terms=(
        Term(1, "Term 1", date(2027, 1, 13), date(2027, 3, 26)),
        Term(2, "Term 2", date(2027, 4, 6), date(2027, 6, 25)),
    ),
    holidays=(
        Holiday("Freedom Day", date(2027, 4, 27), date(2027, 4, 27), "PUBLIC"),
        Holiday("Autumn break", date(2027, 3, 27), date(2027, 4, 5), "SCHOOL_HOLIDAY"),
    ),
)

OWN_2027 = [
    {"number": 1, "year": 2027, "label": "Term 1 2027", "start": "2027-01-20", "end": "2027-04-01"},
    {"number": 2, "year": 2027, "label": "Term 2", "start": "2027-04-20", "end": "2027-07-02"},
]


def _item(kind="HOLIDAY", start=date(2027, 5, 14), end=None, closes=True, title="Staff day"):
    return ac.Item(id=uuid.uuid4(), kind=kind, title=title, start=start, end=end or start,
                   closes_school=closes)


# ---------------------------------------------------------------- pure rules

def test_country_calendar_when_school_has_no_terms_for_that_year():
    cal = ac.merge_year(2027, COUNTRY_2027, ac.school_terms({"academic_terms": []}))
    assert cal is COUNTRY_2027


def test_school_terms_win_for_their_year():
    cal = ac.merge_year(2027, COUNTRY_2027, ac.school_terms({"academic_terms": OWN_2027}))
    assert cal.source == ac.SOURCE_SCHOOL
    assert [(t.number, t.name, t.start) for t in cal.terms] == [
        (1, "Term 1", date(2027, 1, 20)), (2, "Term 2", date(2027, 4, 20)),
    ]
    # Country public holidays still count; its school breaks don't.
    assert [h.name for h in cal.holidays] == ["Freedom Day"]
    assert cal.term_for(date(2027, 4, 15)) is None            # the school's own break
    assert cal.term_for(date(2027, 1, 15)) is None            # before the school starts
    assert cal.term_for(date(2027, 3, 30)).number == 1        # country term 1 already over


def test_school_terms_of_another_year_dont_replace_this_year():
    own = ac.school_terms({"academic_terms": [{**OWN_2027[0], "year": 2028,
                                                 "start": "2028-01-15", "end": "2028-03-30"}]})
    assert ac.merge_year(2027, COUNTRY_2027, own) is COUNTRY_2027


def test_school_terms_without_country_calendar():
    cal = ac.merge_year(2027, None, ac.school_terms({"academic_terms": OWN_2027}), country_code="zw")
    assert cal.country_code == "ZW" and len(cal.terms) == 2 and cal.holidays == ()


def test_nothing_at_all_is_none():
    assert ac.merge_year(2027, None, []) is None


def test_closures_are_added_to_either_source():
    staff_day = _item()
    exam = _item(kind="EXAM_PERIOD", closes=False, title="Exams")
    country = ac.merge_year(2027, COUNTRY_2027, [], [staff_day, exam])
    assert "Staff day" in [h.name for h in country.holidays]
    assert "Exams" not in [h.name for h in country.holidays]
    own = ac.merge_year(2027, COUNTRY_2027, ac.school_terms({"academic_terms": OWN_2027}), [staff_day])
    assert [h.name for h in own.holidays] == ["Freedom Day", "Staff day"]


def test_bad_school_term_rows_are_skipped():
    terms = ac.school_terms({"academic_terms": [
        {"number": 1, "start": "nope", "end": "2027-02-01"},
        {"number": 2, "start": "2027-03-01", "end": "2027-02-01"},
        "junk",
        {"number": 3, "start": "2027-07-01", "end": "2027-09-01"},
    ]})
    assert [(t.number, t.year, t.name) for t in terms] == [(3, 2027, "Term 3")]


def test_term_identity_is_year_and_number():
    assert ac.term_identity(Term(3, "Term 3", date(2027, 7, 1), date(2027, 9, 1))) == "term:2027:3"
    cals = {2027: ac.merge_year(2027, COUNTRY_2027, [])}
    assert ac.term_by_identity(cals, "term:2027:2").start == date(2027, 4, 6)
    assert ac.term_by_identity(cals, "term:2027:9") is None


# ---------------------------------------------------------------- loaders

@pytest.fixture
def country(monkeypatch):
    async def fake(_db, _country, year):
        return COUNTRY_2027 if year == 2027 else None
    monkeypatch.setattr(calendar_service, "get_calendar", fake)


async def _with_terms(db: AsyncSession, tenant: Tenant, terms) -> Tenant:
    tenant.settings = {**(tenant.settings or {}), "academic_terms": terms}
    await db.commit()
    return tenant


async def test_loader_reads_the_schools_closures(db, test_tenant, country):
    db.add(CalendarItem(tenant_id=test_tenant.id, kind="HOLIDAY", title="Founders' day",
                        start_date=date(2027, 5, 14), end_date=date(2027, 5, 14), closes_school=True))
    db.add(CalendarItem(tenant_id=test_tenant.id, kind="HOLIDAY", title="Removed",
                        start_date=date(2027, 5, 17), end_date=date(2027, 5, 17), closes_school=True,
                        deleted_at=datetime(2027, 1, 1, tzinfo=timezone.utc)))
    await db.commit()
    cal = await ac.year_calendar(db, test_tenant, 2027)
    names = [h.name for h in cal.holidays]
    assert "Founders' day" in names and "Removed" not in names


async def test_loader_ignores_other_schools_items(db, test_tenant, country):
    other = Tenant(id=uuid.uuid4(), name="Other", slug=f"o-{uuid.uuid4().hex[:6]}",
                   email="o@o.test", education_type="PRIMARY_SCHOOL", settings={})
    db.add(other)
    await db.flush()
    db.add(CalendarItem(tenant_id=other.id, kind="HOLIDAY", title="Not ours",
                        start_date=date(2027, 5, 14), end_date=date(2027, 5, 14), closes_school=True))
    await db.commit()
    try:
        cal = await ac.year_calendar(db, test_tenant, 2027)
        assert "Not ours" not in [h.name for h in cal.holidays]
    finally:
        await db.delete(other)
        await db.commit()


async def test_term_for_date_prefers_school_terms(db, test_tenant, country):
    assert (await ac.term_for_date(db, test_tenant, date(2027, 4, 8))).number == 2   # country
    await _with_terms(db, test_tenant, OWN_2027)
    assert await ac.term_for_date(db, test_tenant, date(2027, 4, 8)) is None         # own break
    assert (await ac.term_for_date(db, test_tenant, date(2027, 4, 21))).number == 2


async def test_billing_period_uses_the_schools_terms(db, test_tenant, country):
    from app.services.billing_service import get_billing_service

    await _with_terms(db, test_tenant, OWN_2027)
    data = SimpleNamespace(billing_period_start=date(2027, 1, 25), billing_period_end=date(2027, 4, 1),
                           due_date=date(2027, 1, 31))
    period = await get_billing_service()._billing_period(db, test_tenant, data)
    assert (period.term_number, period.term_label, period.term_year) == (1, "Term 1 2027", 2027)
    # 15 Jan is country term 1 but before the school's own term 1 starts.
    data.billing_period_start = date(2027, 1, 15)
    period = await get_billing_service()._billing_period(db, test_tenant, data)
    assert period.term_number is None


async def test_absences_use_the_schools_terms(db, test_tenant, country):
    await _with_terms(db, test_tenant, OWN_2027)
    sc = await load_school_calendar(db, test_tenant, [2027])
    assert sc.why_not(date(2027, 4, 13)) == "holiday"       # own break (country: term 2)
    assert sc.why_not(date(2027, 4, 1)) is None             # own term 1 (country: break)
    assert sc.why_not(date(2027, 4, 27)) == "holiday"       # Freedom Day (public)


async def test_year_start_uses_the_school_calendar(db, test_tenant, country):
    from app.services.year_end_service import YearEndService

    svc = YearEndService()
    assert await svc.year_start(db, 2027) == date(2027, 1, 13)       # country
    await _with_terms(db, test_tenant, OWN_2027)
    assert await svc.year_start(db, 2027) == date(2027, 1, 20)       # own terms
    assert await svc.year_start(db, 2031) == date(2031, 1, 1)        # nothing known
