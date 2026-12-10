""""School opens tomorrow" (app/services/school_opening_reminders.py)."""

from __future__ import annotations

import uuid
from datetime import date, datetime, time

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import NotificationOutbox, ParentStudent, SchoolClass, Student, Tenant, User
from app.models.notification import Notification, category_for
from app.models.user import Role
from app.services import calendar_service
from app.services.calendar_service import Calendar, Term
from app.services.school_opening_reminders import SEND_HOUR, reminder_id, run_for_school
from app.utils.security import hash_password
from app.utils.tenant_dates import tenant_tz

TERM2 = date(2026, 4, 28)
CAL = Calendar(country_code="ZA", year=2026, terms=(
    Term(1, "Term 1", date(2026, 1, 13), date(2026, 4, 2)),
    Term(2, "Term 2", TERM2, date(2026, 8, 6)),
), holidays=())


@pytest.fixture(autouse=True)
def calendar(monkeypatch):
    async def fake(_db, _country, year):
        return CAL if year == 2026 else None

    monkeypatch.setattr(calendar_service, "get_calendar", fake)


def _user(tenant_id, first, *, active=True, wa=False):
    return User(id=uuid.uuid4(), tenant_id=tenant_id, email=f"{first.lower()}-{uuid.uuid4().hex[:6]}@term.test",
                password_hash=hash_password("x"), first_name=first, last_name="Fam",
                role=Role.PARENT.value, is_active=active,
                whatsapp_phone="+27820000001" if wa else None, whatsapp_opted_in=wa)


@pytest_asyncio.fixture
async def school(db: AsyncSession, test_tenant: Tenant, test_class: SchoolClass):
    pat = _user(test_tenant.id, "Pat", wa=True)
    sam = _user(test_tenant.id, "Sam")
    gone = _user(test_tenant.id, "Gone", active=False)
    left = _user(test_tenant.id, "Left")   # only child has left the school
    kid = Student(id=uuid.uuid4(), tenant_id=test_tenant.id, first_name="Kid", last_name="Fam",
                  class_id=test_class.id, is_active=True)
    old = Student(id=uuid.uuid4(), tenant_id=test_tenant.id, first_name="Old", last_name="Fam",
                  class_id=test_class.id, is_active=False)
    db.add_all([pat, sam, gone, left, kid, old])
    await db.flush()
    for parent, child in ((pat, kid), (sam, kid), (gone, kid), (left, old)):
        db.add(ParentStudent(id=uuid.uuid4(), parent_id=parent.id, student_id=child.id,
                             relationship_type="PARENT", is_primary=True))
    await db.commit()
    return {"tenant": test_tenant, "pat": pat, "sam": sam, "gone": gone, "left": left}


def _at(tenant, day: date, hour: int) -> datetime:
    return datetime.combine(day, time(hour, 0), tzinfo=tenant_tz(tenant))


async def _notes(db, tenant_id):
    return list((await db.execute(select(Notification).where(
        Notification.tenant_id == tenant_id, Notification.notification_type == "TERM_OPENING"))).scalars())


async def _outbox(db, tenant_id):
    return list((await db.execute(select(NotificationOutbox).where(
        NotificationOutbox.tenant_id == tenant_id, NotificationOutbox.source_type == "term_opening"))).scalars())


async def test_sent_the_afternoon_before_to_current_parents(db, school):
    tenant = school["tenant"]
    stats = await run_for_school(db, tenant.id, now=_at(tenant, date(2026, 4, 27), SEND_HOUR))
    await db.commit()
    assert stats == {"parents": 2, "outbox": 3}
    notes = await _notes(db, tenant.id)
    assert {n.user_id for n in notes} == {school["pat"].id, school["sam"].id}
    n = notes[0]
    assert n.title == "School opens tomorrow"
    assert n.body == "Term 2 starts tomorrow, Tue 28 Apr. We look forward to seeing everyone back."
    assert n.reference_url == "/school-calendar"
    assert category_for(n.notification_type) == "announcement"
    rows = await _outbox(db, tenant.id)
    assert sorted((r.channel, r.recipient_user_id == school["pat"].id) for r in rows) == [
        ("EMAIL", False), ("EMAIL", True), ("WHATSAPP", True)]
    assert all(r.kind == "announcement" and r.source_id == reminder_id(tenant.id, TERM2) for r in rows)
    wa = next(r for r in rows if r.channel == "WHATSAPP")
    assert wa.payload["subject"] == "School opens tomorrow: Term 2 starts Tue 28 Apr."
    await db.refresh(tenant)
    assert tenant.settings["school_year"]["opening_reminder_for"] == "2026-04-28"


async def test_only_once_per_term(db, school):
    tenant = school["tenant"]
    assert await run_for_school(db, tenant.id, now=_at(tenant, date(2026, 4, 27), SEND_HOUR))
    await db.commit()
    assert await run_for_school(db, tenant.id, now=_at(tenant, date(2026, 4, 27), 20)) is None
    await db.commit()
    assert len(await _notes(db, tenant.id)) == 2
    assert len(await _outbox(db, tenant.id)) == 3


@pytest.mark.parametrize("day,hour", [
    (date(2026, 4, 27), SEND_HOUR - 1),   # too early in the day
    (date(2026, 4, 26), 18),              # two days before
    (date(2026, 4, 28), 18),              # the first day itself
    (date(2026, 5, 4), 18),               # in term
])
async def test_nothing_on_other_days_or_hours(db, school, day, hour):
    tenant = school["tenant"]
    assert await run_for_school(db, tenant.id, now=_at(tenant, day, hour)) is None
    assert await _notes(db, tenant.id) == []


async def test_school_without_term_dates_sends_nothing(db, school, monkeypatch):
    async def none(_db, _country, year):
        return None

    monkeypatch.setattr(calendar_service, "get_calendar", none)
    tenant = school["tenant"]
    assert await run_for_school(db, tenant.id, now=_at(tenant, date(2026, 4, 27), 18)) is None


def test_job_is_registered():
    from app import job_definitions  # noqa: F401
    from app.jobs import get_job

    assert get_job("term_opening_reminders").name == "term_opening_reminders"
