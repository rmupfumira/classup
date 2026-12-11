""""School opens tomorrow": the built-in calendar automation
(comms.school_opens → school_opening_reminders.send_for_term)."""

from __future__ import annotations

import uuid
from datetime import date, datetime, time, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import NotificationOutbox, ParentStudent, SchoolClass, Student, Tenant, User
from app.models.notification import Notification, category_for
from app.models.user import Role
from app.services import calendar_service
from app.services.calendar_service import Calendar, Term
from app.models.school_calendar import Automation, AutomationRun
from app.services import automation_engine as engine
from app.services.school_opening_reminders import reminder_id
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
    return {"tenant": test_tenant.id, "pat": pat.id, "sam": sam.id}


async def _at(db, tenant_id, day: date, hour: int) -> datetime:
    tenant = await db.get(Tenant, tenant_id)
    return datetime.combine(day, time(hour, 0), tzinfo=tenant_tz(tenant))


async def _builtin(db, tid):
    return (await db.execute(select(Automation).where(
        Automation.tenant_id == tid, Automation.template_key == "school_opens_tomorrow"))).scalar_one_or_none()


async def _tick(db, tid, plan_at: datetime, run_at: datetime) -> list:
    """The two jobs: plan (hourly), then run what is due."""
    await engine.plan_school(db, tid, plan_at)
    await db.commit()
    claimed = await engine.claim_school(db, tid, run_at)
    await db.commit()
    for rid, att in claimed:
        await engine.execute_run(rid, att, now=run_at)
    db.expire_all()
    return claimed


async def _notes(db, tenant_id):
    return list((await db.execute(select(Notification).where(
        Notification.tenant_id == tenant_id, Notification.notification_type == "TERM_OPENING"))).scalars())


async def _outbox(db, tenant_id):
    return list((await db.execute(select(NotificationOutbox).where(
        NotificationOutbox.tenant_id == tenant_id, NotificationOutbox.source_type == "term_opening"))).scalars())


async def test_every_school_gets_the_builtin_once(db, school):
    tid = school["tenant"]
    await engine.plan_school(db, tid, await _at(db, tid, date(2026, 4, 1), 9))
    await db.commit()
    auto = await _builtin(db, tid)
    assert auto.status == "ACTIVE" and auto.offset_days == -1 and auto.run_at_local == "16:00"
    assert auto.action == "comms.school_opens"
    # Archived by the school: never re-created.
    auto.status = "ARCHIVED"
    await db.commit()
    await engine.plan_school(db, tid, await _at(db, tid, date(2026, 4, 2), 9))
    await db.commit()
    n = (await db.execute(select(Automation).where(
        Automation.tenant_id == tid, Automation.template_key == "school_opens_tomorrow"))).scalars().all()
    assert len(n) == 1 and n[0].status == "ARCHIVED"
    # The ideas list doesn't offer it a second time.
    from app.services.automation_service import template_list
    assert "school_opens_tomorrow" not in {t["key"] for t in template_list()}


async def test_sent_the_afternoon_before_to_current_parents(db, school):
    tid = school["tenant"]
    claimed = await _tick(db, tid, await _at(db, tid, date(2026, 4, 20), 9),
                          await _at(db, tid, date(2026, 4, 27), 16) + timedelta(minutes=2))
    assert len(claimed) == 1
    run = (await db.execute(select(AutomationRun).where(AutomationRun.tenant_id == tid))).scalar_one()
    assert run.status == "SUCCEEDED", run.error
    assert run.result["summary"] == "Sent to 2 parents"
    notes = await _notes(db, tid)
    assert {n.user_id for n in notes} == {school["pat"], school["sam"]}
    n = notes[0]
    assert n.title == "School opens tomorrow"
    assert n.body.startswith("Term 2 2026 starts tomorrow, ") and "28 Apr" in n.body
    assert n.reference_url == "/school-calendar"
    assert category_for(n.notification_type) == "announcement"
    rows = await _outbox(db, tid)
    assert sorted((r.channel, r.recipient_user_id == school["pat"]) for r in rows) == [
        ("EMAIL", False), ("EMAIL", True), ("WHATSAPP", True)]
    assert all(r.kind == "announcement" and r.source_id == reminder_id(tid, TERM2) for r in rows)
    tenant = await db.get(Tenant, tid)
    assert tenant.settings["school_year"]["opening_reminder_for"] == "2026-04-28"


async def test_only_once_per_term_even_with_two_automations(db, school):
    tid = school["tenant"]
    await engine.plan_school(db, tid, await _at(db, tid, date(2026, 4, 20), 9))
    await db.commit()
    auto = await _builtin(db, tid)
    db.add(Automation(id=uuid.uuid4(), tenant_id=tid, name="Copy", trigger_event="term.started",
                      offset_days=-1, run_at_local="17:00", action="comms.school_opens",
                      params=dict(auto.params), status="ACTIVE", activated_at=auto.activated_at))
    await db.commit()
    await _tick(db, tid, await _at(db, tid, date(2026, 4, 21), 9),
                await _at(db, tid, date(2026, 4, 27), 17) + timedelta(minutes=2))
    runs = (await db.execute(select(AutomationRun).where(AutomationRun.tenant_id == tid))).scalars().all()
    assert sorted(r.status for r in runs) == ["SKIPPED", "SUCCEEDED"]
    assert len(await _notes(db, tid)) == 2
    assert len(await _outbox(db, tid)) == 3


async def test_not_before_its_time(db, school):
    tid = school["tenant"]
    claimed = await _tick(db, tid, await _at(db, tid, date(2026, 4, 20), 9),
                          await _at(db, tid, date(2026, 4, 27), 15))
    assert claimed == [] and await _notes(db, tid) == []


async def test_first_term_after_a_term_without_holiday_is_skipped(db, school, monkeypatch):
    back_to_back = Calendar(country_code="ZA", year=2026, terms=(
        Term(1, "Term 1", date(2026, 1, 13), date(2026, 4, 27)),
        Term(2, "Term 2", TERM2, date(2026, 8, 6)),
    ), holidays=())

    async def fake(_db, _country, year):
        return back_to_back if year == 2026 else None

    monkeypatch.setattr(calendar_service, "get_calendar", fake)
    tid = school["tenant"]
    await _tick(db, tid, await _at(db, tid, date(2026, 4, 20), 9),
                await _at(db, tid, date(2026, 4, 27), 16) + timedelta(minutes=2))
    run = (await db.execute(select(AutomationRun).where(AutomationRun.tenant_id == tid))).scalar_one()
    assert run.status == "SKIPPED" and run.result["summary"] == "No holiday before this term"
    assert await _notes(db, tid) == []


async def test_school_without_term_dates_plans_nothing(db, school, monkeypatch):
    async def none(_db, _country, year):
        return None

    monkeypatch.setattr(calendar_service, "get_calendar", none)
    tid = school["tenant"]
    assert await _tick(db, tid, await _at(db, tid, date(2026, 4, 20), 9),
                       await _at(db, tid, date(2026, 4, 27), 18)) == []


def test_old_job_is_gone():
    from app import job_definitions  # noqa: F401
    from app.jobs import get_job

    with pytest.raises(KeyError):
        get_job("term_opening_reminders")
