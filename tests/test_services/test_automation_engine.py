"""Calendar automation engine: plan, claim, run, retry, miss
(app/services/automation_engine.py)."""

from __future__ import annotations

import dataclasses
import uuid
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Notification, Tenant, User
from app.models.announcement import Announcement
from app.models.school_calendar import Automation, AutomationRun, CalendarItem
from app.services import automation_actions as actions_mod
from app.services import automation_engine as engine
from app.services import calendar_service

UTC = timezone.utc
EXAMS = date(2027, 6, 7)                # Monday
# Planned for 7 days before, 07:00 Harare (UTC+2) = 05:00 UTC on 31 May.
DUE = datetime(2027, 5, 31, 5, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def no_country_calendar(monkeypatch):
    async def none(_db, _country, _year):
        return None
    monkeypatch.setattr(calendar_service, "get_calendar", none)


@pytest_asyncio.fixture
async def school(db: AsyncSession, test_tenant: Tenant, test_admin: User) -> SimpleNamespace:
    """Plain ids (ORM objects expire on every commit in these tests)."""
    ids = SimpleNamespace(id=test_tenant.id, admin=test_admin.id)
    test_tenant.settings = {**(test_tenant.settings or {}), "academic_terms": [
        {"number": 1, "year": 2027, "label": "Term 1", "start": "2027-01-20", "end": "2027-04-01"},
        {"number": 2, "year": 2027, "label": "Term 2", "start": "2027-04-20", "end": "2027-07-02"},
    ]}
    await db.commit()
    return ids


async def _exams(db, tenant, start=EXAMS) -> uuid.UUID:
    iid = uuid.uuid4()
    item = CalendarItem(id=iid, tenant_id=tenant.id, kind="EXAM_PERIOD", title="Mid-year exams",
                        start_date=start, end_date=start + timedelta(days=11))
    db.add(item)
    await db.commit()
    return iid


async def _auto(db, tenant, admin=None, *, action="comms.announce", status="ACTIVE", offset=-7,
                params=None, conditions=None, activated=datetime(2027, 1, 1, tzinfo=UTC),
                event="exam_period.started") -> Automation:
    aid = uuid.uuid4()
    auto = Automation(
        id=aid, tenant_id=tenant.id, name="Exam notice", trigger_event=event, offset_days=offset,
        run_at_local="07:00", action=action, status=status, activated_at=activated,
        params=params or {"title": "{title} start {start}", "body": "Until {end}.", "severity": "INFO"},
        conditions=conditions or [], created_by=tenant.admin, updated_by=tenant.admin,
    )
    db.add(auto)
    await db.commit()
    return aid


async def _runs(db, aid) -> list[AutomationRun]:
    db.expire_all()
    return list((await db.execute(select(AutomationRun).where(
        AutomationRun.automation_id == aid).order_by(AutomationRun.due_at)
        .execution_options(populate_existing=True))).scalars())


async def _plan(db, tenant, now):
    out = await engine.plan_school(db, tenant.id, now)
    await db.commit()
    return out


async def _claim_and_run(db, tenant, now):
    claimed = await engine.claim_school(db, tenant.id, now)
    await db.commit()
    return [await engine.execute_run(rid, att, now=now) for rid, att in claimed]


# ------------------------------------------------------------------ planning

async def test_plans_once_per_occurrence(db, school, test_admin):
    await _exams(db, school)
    auto = await _auto(db, school, test_admin)
    now = datetime(2027, 5, 1, tzinfo=UTC)
    assert (await _plan(db, school, now)) == {"planned": 1}
    assert (await _plan(db, school, now)) == {}             # idempotent
    [run] = await _runs(db, auto)
    assert run.status == "PLANNED" and run.due_at == DUE
    assert run.occurrence_key.startswith("exam_period.started@item:")
    assert run.milestone_snapshot["title"] == "Mid-year exams"
    assert run.late_limit_at == DUE + timedelta(hours=24)


async def test_beyond_the_horizon_is_not_planned_yet(db, school, test_admin):
    await _exams(db, school)
    auto = await _auto(db, school, test_admin)
    await _plan(db, school, datetime(2027, 3, 1, tzinfo=UTC))   # 91 days ahead
    assert await _runs(db, auto) == []


async def test_dates_before_switching_on_are_never_planned(db, school, test_admin):
    await _exams(db, school)
    auto = await _auto(db, school, test_admin, activated=DUE + timedelta(hours=1))
    await _plan(db, school, DUE + timedelta(hours=2))           # inside the late limit
    assert await _runs(db, auto) == []


async def test_moved_date_moves_the_run_and_removed_date_cancels_it(db, school, test_admin):
    item = await _exams(db, school)
    auto = await _auto(db, school, test_admin)
    now = datetime(2027, 5, 1, tzinfo=UTC)
    await _plan(db, school, now)
    await db.execute(update(CalendarItem).where(CalendarItem.id == item).values(
        start_date=EXAMS + timedelta(days=7), end_date=EXAMS + timedelta(days=14)))
    await db.commit()
    assert (await _plan(db, school, now)) == {"moved": 1}
    [run] = await _runs(db, auto)
    assert run.due_at == DUE + timedelta(days=7)
    await db.execute(update(CalendarItem).where(CalendarItem.id == item).values(deleted_at=now))
    await db.commit()
    assert (await _plan(db, school, now)) == {"cancelled": 1}
    [run] = await _runs(db, auto)
    assert run.status == "CANCELLED" and "no longer on the calendar" in run.note


async def test_filter_and_inactive_automations(db, school, test_admin):
    paused = await _auto(db, school, test_admin, status="PAUSED", event="term.ended", offset=0)
    only_2 = await _auto(db, school, test_admin, event="term.ended", offset=0)
    await db.execute(update(Automation).where(Automation.id == only_2).values(
        milestone_filter={"term_numbers": [2]}))
    await db.commit()
    await _plan(db, school, datetime(2027, 3, 1, tzinfo=UTC))
    assert await _runs(db, paused) == []
    assert await _runs(db, only_2) == []                        # term 1 ends 1 Apr: filtered out
    await _plan(db, school, datetime(2027, 6, 1, tzinfo=UTC))
    [run] = await _runs(db, only_2)
    assert run.occurrence_key == "term.ended@term:2027:2"


# ------------------------------------------------------------------ running

async def test_runs_once_and_publishes_one_announcement(db, school, test_admin):
    await _exams(db, school)
    auto = await _auto(db, school, test_admin)
    await _plan(db, school, datetime(2027, 5, 1, tzinfo=UTC))
    assert await _claim_and_run(db, school, DUE - timedelta(minutes=1)) == []   # not due yet
    assert await _claim_and_run(db, school, DUE + timedelta(minutes=3)) == ["SUCCEEDED"]
    assert await _claim_and_run(db, school, DUE + timedelta(minutes=8)) == []   # nothing left
    [run] = await _runs(db, auto)
    assert run.status == "SUCCEEDED" and run.attempts == 1
    anns = list((await db.execute(select(Announcement).where(
        Announcement.automation_run_id == run.id))).scalars())
    assert len(anns) == 1
    assert anns[0].title == "Mid-year exams start Mon 7 June 2027"
    assert anns[0].created_by == school.admin
    assert run.result["details"]["announcement_id"] == str(anns[0].id)


async def test_late_run_is_missed_and_admins_are_told(db, school, test_admin):
    await _exams(db, school)
    auto = await _auto(db, school, test_admin)
    await _plan(db, school, datetime(2027, 5, 1, tzinfo=UTC))
    assert await _claim_and_run(db, school, DUE + timedelta(hours=25)) == []
    [run] = await _runs(db, auto)
    assert run.status == "MISSED"
    assert (await db.execute(select(func.count()).select_from(Announcement).where(
        Announcement.tenant_id == school.id))).scalar_one() == 0
    notes = (await db.execute(select(Notification.title).where(
        Notification.user_id == school.admin,
        Notification.notification_type == "AUTOMATION_FAILED"))).scalars().all()
    assert notes == ["Automation was missed: Exam notice"]


async def test_error_retries_then_fails(db, school, test_admin, monkeypatch):
    await _exams(db, school)
    auto = await _auto(db, school, test_admin)
    await _plan(db, school, datetime(2027, 5, 1, tzinfo=UTC))
    calls = []

    async def boom(ctx):
        calls.append(1)
        raise RuntimeError("provider down")

    monkeypatch.setitem(actions_mod.ACTIONS, "comms.announce",
                        dataclasses.replace(actions_mod.ACTIONS["comms.announce"], run=boom))
    dead = []

    async def fake_dead(run, error):
        dead.append(error)
    monkeypatch.setattr(engine, "_dead_letter", fake_dead)

    t = DUE + timedelta(minutes=1)
    assert await _claim_and_run(db, school, t) == ["RETRY_WAIT"]
    [run] = await _runs(db, auto)
    assert run.error.startswith("RuntimeError: provider down")
    # Retry waits are relative to the real clock: run it once its wait is over.
    t2 = run.due_at + timedelta(seconds=1)
    assert await _claim_and_run(db, school, t2) == ["RETRY_WAIT"]
    [run] = await _runs(db, auto)
    assert await _claim_and_run(db, school, run.due_at + timedelta(seconds=1)) == ["FAILED"]
    [run] = await _runs(db, auto)
    assert run.status == "FAILED" and run.attempts == 3 and len(calls) == 3
    assert dead == [run.error]


async def test_stale_claim_is_fenced_off(db, school, test_admin):
    await _exams(db, school)
    auto = await _auto(db, school, test_admin)
    await _plan(db, school, datetime(2027, 5, 1, tzinfo=UTC))
    t = DUE + timedelta(minutes=1)
    [(run_id, attempt)] = await engine.claim_school(db, school.id, t)
    await db.commit()
    # The worker dies; the lease runs out and another worker re-claims it.
    later = t + engine.LEASE + timedelta(minutes=1)
    [(_, attempt2)] = await engine.claim_school(db, school.id, later)
    await db.commit()
    assert attempt2 == attempt + 1
    assert await engine.execute_run(run_id, attempt, now=later) == "LOST"
    assert await engine.execute_run(run_id, attempt2, now=later) == "SUCCEEDED"
    [run] = await _runs(db, auto)
    assert run.status == "SUCCEEDED"


async def test_paused_before_it_runs_is_cancelled(db, school, test_admin):
    await _exams(db, school)
    auto = await _auto(db, school, test_admin)
    await _plan(db, school, datetime(2027, 5, 1, tzinfo=UTC))
    await db.execute(update(Automation).where(Automation.id == auto).values(status="PAUSED"))
    await db.commit()
    assert await _claim_and_run(db, school, DUE + timedelta(minutes=1)) == ["CANCELLED"]


async def test_school_day_condition_skips_weekends(db, school, test_admin):
    await _exams(db, school, start=date(2027, 6, 13))           # Sunday → due Sunday 6 June
    auto = await _auto(db, school, test_admin, conditions=[{"type": "school_day"}])
    await _plan(db, school, datetime(2027, 5, 1, tzinfo=UTC))
    [run] = await _runs(db, auto)
    assert await _claim_and_run(db, school, run.due_at + timedelta(minutes=1)) == ["SKIPPED"]
    [run] = await _runs(db, auto)
    assert run.result["summary"] == "Not a school day."


async def test_staff_reminder_reaches_teachers_only(db, school, test_admin, test_teacher):
    teacher_id = test_teacher.id
    await _exams(db, school)
    auto = await _auto(db, school, test_admin, action="staff.notify",
                       params={"title": "Exams on {start}", "body": "Set papers.", "roles": ["TEACHER"]})
    await _plan(db, school, datetime(2027, 5, 1, tzinfo=UTC))
    assert await _claim_and_run(db, school, DUE + timedelta(minutes=1)) == ["SUCCEEDED"]
    rows = (await db.execute(select(Notification.user_id, Notification.title).where(
        Notification.notification_type == "STAFF_REMINDER",
        Notification.tenant_id == school.id))).all()
    assert rows == [(teacher_id, "Exams on Mon 7 June 2027")]


async def test_audit_row_for_each_finished_run(db, school, test_admin):
    from app.models import AuditLog

    await _exams(db, school)
    await _auto(db, school, test_admin)
    await _plan(db, school, datetime(2027, 5, 1, tzinfo=UTC))
    await _claim_and_run(db, school, DUE + timedelta(minutes=1))
    row = (await db.execute(select(AuditLog).where(
        AuditLog.tenant_id == school.id, AuditLog.action == "automation.run.succeeded"))).scalar_one()
    assert row.user_role == "SYSTEM" and row.details["automation"] == "Exam notice"


async def test_requeue_puts_a_failed_run_back(db, school, test_admin):
    await _exams(db, school)
    auto = await _auto(db, school, test_admin)
    await _plan(db, school, datetime(2027, 5, 1, tzinfo=UTC))
    [run] = await _runs(db, auto)
    run.status, run.attempts = "FAILED", 3
    await db.commit()
    assert await engine.requeue(run.id) is True
    assert await engine.requeue(run.id) is False                # only FAILED / MISSED
    [run] = await _runs(db, auto)
    assert (run.status, run.attempts, run.late_limit_at) == ("PLANNED", 0, None)
