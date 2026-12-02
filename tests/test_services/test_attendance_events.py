"""Attendance engine: idempotent, concurrent-safe, auditable event processing.

Covers app/services/attendance_events_service.py and the sync endpoint
(POST /api/v1/attendance/events/sync): idempotency (same event, reused id,
resent batch after a lost response, Idempotency-Key bulk saves), business
duplicates and stale offline events, concurrency across sessions (two
devices, check-in vs check-out, several teachers at once), partial batches,
security (other school, other class, parents) and timestamp validation,
plus the outbox rows the engine writes in the attendance transaction.

"Now" is pinned to Wed 25 Nov 2026 08:00 UTC (10:00 in Harare).
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, event, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import async_session_factory, engine
from app.main import app
from app.models import AttendanceEvent, AttendanceRecord, NotificationOutbox, SchoolClass, Student, Tenant, User
from app.models.notification import Notification
from app.models.school_class import TeacherClass
from app.models.student import ParentStudent
from app.models.user import Role
from app.services.attendance_events_service import (
    AttendanceCommand,
    SyncStatus,
    date_phrase,
    get_attendance_events_service,
)
from app.utils import tenant_dates
from app.utils.security import create_access_token, hash_password
from app.utils.tenant_context import _current_user_id, _current_user_role, _tenant_id

NOW = datetime(2026, 11, 25, 8, 0, tzinfo=timezone.utc)  # Wednesday
DAY = date(2026, 11, 25)
DEVICE = "device-test-0001"


@pytest.fixture(autouse=True)
def pinned(monkeypatch):
    monkeypatch.setattr(tenant_dates, "now_utc", lambda: NOW)
    # Nothing in these tests sends; the outbox job is exercised elsewhere.
    from app.services import notification_outbox_service as outbox

    kicked: list = []

    async def fake_kick(db):
        kicked.extend(db.info.pop(outbox._KICK_KEY, set()))

    monkeypatch.setattr(outbox, "kick_pending", fake_kick)
    monkeypatch.setattr("app.api.v1.attendance.kick_pending", fake_kick)
    return kicked


# ---------------------------------------------------------------------------
# A small school: two classes, a teacher each, children with parents
# ---------------------------------------------------------------------------

async def _make_school(db: AsyncSession, *, kids_per_class: int = 3, classes: int = 2) -> dict:
    tid = uuid.uuid4()
    slug = f"att-{tid.hex[:8]}"
    db.add(Tenant(id=tid, name="Sync Primary", slug=slug, email=f"o@{slug}.test",
                  education_type="PRIMARY_SCHOOL", is_active=True, onboarding_completed=True,
                  settings={"features": {"attendance_tracking": True}, "timezone": "Africa/Harare"}))
    await db.flush()

    def user(role, first):
        return User(id=uuid.uuid4(), tenant_id=tid, email=f"{first.lower()}-{uuid.uuid4().hex[:6]}@{slug}.test",
                    password_hash=hash_password("x"), first_name=first, last_name="Test",
                    role=role, is_active=True, language="en")

    admin = user(Role.SCHOOL_ADMIN.value, "Ada")
    db.add(admin)
    school = {"tenant_id": tid, "admin": admin, "classes": [], "teachers": [], "kids": [], "parents": {}}
    for c in range(classes):
        cls = SchoolClass(id=uuid.uuid4(), tenant_id=tid, name=f"Class {c}", is_active=True)
        teacher = user(Role.TEACHER.value, f"Tess{c}")
        db.add_all([cls, teacher])
        await db.flush()
        db.add(TeacherClass(id=uuid.uuid4(), teacher_id=teacher.id, class_id=cls.id, is_primary=True))
        school["classes"].append(cls)
        school["teachers"].append(teacher)
        kids = []
        for k in range(kids_per_class):
            kid = Student(id=uuid.uuid4(), tenant_id=tid, first_name=f"Kid{c}{k}", last_name="Moyo",
                          class_id=cls.id, is_active=True)
            parent = user(Role.PARENT.value, f"Pam{c}{k}")
            parent.whatsapp_phone = f"+26377{uuid.uuid4().int % 10**7:07d}"
            parent.whatsapp_opted_in = True
            db.add_all([kid, parent])
            await db.flush()
            db.add(ParentStudent(id=uuid.uuid4(), parent_id=parent.id, student_id=kid.id,
                                 relationship_type="PARENT", is_primary=True))
            kids.append(kid)
            school["parents"][kid.id] = parent
        school["kids"].append(kids)
    await db.commit()
    return school


@pytest_asyncio.fixture
async def school(db: AsyncSession):
    s = await _make_school(db)
    token = _tenant_id.set(s["tenant_id"])
    try:
        yield s
    finally:
        _tenant_id.reset(token)
        await db.rollback()
        await db.execute(delete(Tenant).where(Tenant.id == s["tenant_id"]))
        await db.commit()


class _As:
    """Run as a user (tenant + user + role context vars)."""

    def __init__(self, user: User):
        self.user = user

    def __enter__(self):
        self.tokens = (_tenant_id.set(self.user.tenant_id), _current_user_id.set(self.user.id),
                       _current_user_role.set(self.user.role))
        return self

    def __exit__(self, *exc):
        _tenant_id.reset(self.tokens[0])
        _current_user_id.reset(self.tokens[1])
        _current_user_role.reset(self.tokens[2])


def cmd(kid, cls, action="MARK", status="PRESENT", *, at=None, event_id=None, day=DAY, **kw):
    return AttendanceCommand(
        event_id=event_id or uuid.uuid4(), student_id=kid.id, class_id=cls.id if cls else None,
        attendance_date=day, action=action, status=status, occurred_at=at or NOW - timedelta(minutes=5),
        **kw,
    )


async def run(user, commands, *, device=DEVICE):
    """One request: own session, process, commit (like the endpoint)."""
    with _As(user):
        async with async_session_factory() as s:
            outcome = await get_attendance_events_service().process(s, commands, device_id=device)
            await s.commit()
            return outcome.results


async def fresh(db, stmt):
    await db.commit()
    rows = list((await db.execute(stmt.execution_options(populate_existing=True))).scalars())
    await db.commit()
    return rows


async def count(db, model, *where) -> int:
    await db.commit()
    n = (await db.execute(select(func.count()).select_from(model).where(*where))).scalar_one()
    await db.commit()
    return n


def _token(user: User) -> str:
    return create_access_token(user.id, user.tenant_id, user.role, f"{user.first_name} {user.last_name}")


async def api(user, path, **kw) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        cookies={"access_token": _token(user)}, headers={"Accept": "application/json"},
    ) as client:
        return await client.post(path, **kw)


def wire(c: AttendanceCommand, **extra) -> dict:
    return {"event_id": str(c.event_id), "student_id": str(c.student_id),
            "class_id": str(c.class_id) if c.class_id else None,
            "attendance_date": c.attendance_date.isoformat(), "action": c.action,
            "status": c.status, "occurred_at": c.occurred_at.isoformat(), **extra}


# ---------------------------------------------------------------------------
# Basics + audit trail
# ---------------------------------------------------------------------------

async def test_mark_creates_the_day_and_an_audited_event(db, school):
    teacher, cls, kid = school["teachers"][0], school["classes"][0], school["kids"][0][0]
    c = cmd(kid, cls, status="ABSENT", offline=True)
    [res] = await run(teacher, [c])

    assert res.status == SyncStatus.ACCEPTED
    assert res.record["status"] == "ABSENT"
    [rec] = await fresh(db, select(AttendanceRecord).where(AttendanceRecord.student_id == kid.id))
    assert rec.id == res.record_id and rec.recorded_by == teacher.id
    assert rec.last_event_at == c.occurred_at

    [ev] = await fresh(db, select(AttendanceEvent).where(AttendanceEvent.event_id == c.event_id))
    assert ev.outcome == "ACCEPTED" and ev.actor_user_id == teacher.id
    assert ev.device_id == DEVICE and ev.offline is True and ev.source == "MANUAL"
    assert ev.occurred_at == c.occurred_at and ev.received_at is not None and ev.processed_at is not None
    assert ev.attendance_record_id == rec.id and ev.previous_status is None and ev.is_correction is False


async def test_check_in_and_check_out_record_times_and_event_links(db, school):
    teacher, cls, kid = school["teachers"][0], school["classes"][0], school["kids"][0][0]
    cin = cmd(kid, cls, "CHECK_IN", None, at=NOW - timedelta(hours=3))
    cout = cmd(kid, cls, "CHECK_OUT", None, at=NOW - timedelta(minutes=1))
    res = await run(teacher, [cout, cin])  # applied in device-time order
    assert [r.status for r in res] == [SyncStatus.ACCEPTED, SyncStatus.ACCEPTED]
    [rec] = await fresh(db, select(AttendanceRecord).where(AttendanceRecord.student_id == kid.id))
    assert rec.status == "PRESENT"
    assert rec.check_in_time == cin.occurred_at and rec.check_in_event_id == cin.event_id
    assert rec.check_out_time == cout.occurred_at and rec.check_out_event_id == cout.event_id


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------

async def test_same_event_submitted_repeatedly_is_processed_once(db, school):
    teacher, cls, kid = school["teachers"][0], school["classes"][0], school["kids"][0][0]
    c = cmd(kid, cls, status="ABSENT")
    first = await run(teacher, [c])
    again = await run(teacher, [c])
    third = await run(teacher, [c, c])  # even twice in one batch

    assert first[0].status == SyncStatus.ACCEPTED
    assert again[0].status == SyncStatus.ALREADY_PROCESSED and again[0].record_id == first[0].record_id
    assert {r.status for r in third} == {SyncStatus.ALREADY_PROCESSED}
    assert await count(db, AttendanceEvent, AttendanceEvent.event_id == c.event_id) == 1
    assert await count(db, AttendanceRecord, AttendanceRecord.student_id == kid.id) == 1
    # One email + one WhatsApp for the one parent, however often it's sent.
    assert await count(db, NotificationOutbox, NotificationOutbox.tenant_id == school["tenant_id"]) == 2
    assert await count(db, Notification, Notification.student_id == kid.id) == 1


async def test_same_event_id_with_different_data_is_a_conflict(db, school):
    teacher, cls, kid = school["teachers"][0], school["classes"][0], school["kids"][0][0]
    c = cmd(kid, cls, status="ABSENT")
    await run(teacher, [c])
    tampered = cmd(kid, cls, status="PRESENT", event_id=c.event_id, at=c.occurred_at)
    [res] = await run(teacher, [tampered])
    assert res.status == SyncStatus.CONFLICT and "different" in res.reason
    [rec] = await fresh(db, select(AttendanceRecord).where(AttendanceRecord.student_id == kid.id))
    assert rec.status == "ABSENT"


async def test_resent_batch_after_a_lost_response_changes_nothing(db, school):
    """The server committed but the device timed out and sends it all again."""
    teacher, cls = school["teachers"][0], school["classes"][0]
    batch = [cmd(k, cls, status=s) for k, s in zip(school["kids"][0], ["PRESENT", "ABSENT", "LATE"])]
    await run(teacher, batch)
    outbox_before = await count(db, NotificationOutbox, NotificationOutbox.tenant_id == school["tenant_id"])
    resend = await run(teacher, batch)
    assert {r.status for r in resend} == {SyncStatus.ALREADY_PROCESSED}
    assert await count(db, NotificationOutbox, NotificationOutbox.tenant_id == school["tenant_id"]) == outbox_before
    assert await count(db, AttendanceEvent, AttendanceEvent.tenant_id == school["tenant_id"]) == 3


async def test_bulk_with_idempotency_key_is_recognised_on_retry(db, school):
    teacher, cls, kid = school["teachers"][0], school["classes"][0], school["kids"][0][0]
    body = {"class_id": str(cls.id), "date": DAY.isoformat(),
            "records": [{"student_id": str(kid.id), "status": "ABSENT", "notes": ""}]}
    headers = {"Idempotency-Key": "register-save-1"}
    r1 = await api(teacher, "/api/v1/attendance/bulk", json=body, headers=headers)
    r2 = await api(teacher, "/api/v1/attendance/bulk", json=body, headers=headers)
    assert r1.status_code == r2.status_code == 200
    assert r2.json()["data"]["success_count"] == 1, r2.json()
    assert await count(db, AttendanceEvent, AttendanceEvent.student_id == kid.id) == 1

    body["records"][0]["status"] = "PRESENT"  # same key, different data
    r3 = await api(teacher, "/api/v1/attendance/bulk", json=body, headers=headers)
    assert r3.json()["data"]["error_count"] == 1
    assert "different" in r3.json()["data"]["errors"][0]["error"]


# ---------------------------------------------------------------------------
# Business duplicates, corrections, stale offline events
# ---------------------------------------------------------------------------

async def test_resaving_the_same_status_does_not_re_alert_parents(db, school):
    teacher, cls, kid = school["teachers"][0], school["classes"][0], school["kids"][0][0]
    await run(teacher, [cmd(kid, cls, status="ABSENT", at=NOW - timedelta(minutes=9))])
    [res] = await run(teacher, [cmd(kid, cls, status="ABSENT", at=NOW - timedelta(minutes=2))])
    assert res.status == SyncStatus.DUPLICATE
    assert await count(db, NotificationOutbox, NotificationOutbox.tenant_id == school["tenant_id"]) == 2
    assert await count(db, Notification, Notification.student_id == kid.id) == 1
    # The duplicate is still in the audit trail.
    assert await count(db, AttendanceEvent, AttendanceEvent.outcome == "DUPLICATE",
                       AttendanceEvent.student_id == kid.id) == 1


async def test_correction_keeps_history_and_only_tells_parents_once_per_change(db, school):
    teacher, cls, kid = school["teachers"][0], school["classes"][0], school["kids"][0][0]
    await run(teacher, [cmd(kid, cls, status="ABSENT", at=NOW - timedelta(minutes=30))])
    [res] = await run(teacher, [cmd(kid, cls, status="PRESENT", at=NOW - timedelta(minutes=5))])
    assert res.status == SyncStatus.ACCEPTED and res.record["status"] == "PRESENT"
    assert res.record["check_in_time"] is not None

    events = await fresh(db, select(AttendanceEvent).where(AttendanceEvent.student_id == kid.id)
                         .order_by(AttendanceEvent.occurred_at))
    assert [(e.status, e.previous_status, e.is_correction) for e in events] == [
        ("ABSENT", None, False), ("PRESENT", "ABSENT", True)]
    # In-app for both changes; email/WhatsApp only for the absence.
    assert await count(db, Notification, Notification.student_id == kid.id) == 2
    assert await count(db, NotificationOutbox, NotificationOutbox.tenant_id == school["tenant_id"]) == 2


async def test_delayed_offline_event_cannot_overwrite_a_newer_mark(db, school):
    """Device A marked absent offline at 07:50; device B marked present at
    07:55 online. A syncs later: B's newer decision stands."""
    t0, t1 = school["teachers"][0], school["admin"]
    cls, kid = school["classes"][0], school["kids"][0][0]
    await run(t1, [cmd(kid, cls, status="PRESENT", at=NOW - timedelta(minutes=5))], device="device-b-00001")
    [late] = await run(t0, [cmd(kid, cls, status="ABSENT", at=NOW - timedelta(minutes=10), offline=True)])
    assert late.status == SyncStatus.CONFLICT and late.record["status"] == "PRESENT"
    [rec] = await fresh(db, select(AttendanceRecord).where(AttendanceRecord.student_id == kid.id))
    assert rec.status == "PRESENT"
    [ev] = await fresh(db, select(AttendanceEvent).where(AttendanceEvent.outcome == "CONFLICT",
                                                         AttendanceEvent.student_id == kid.id))
    assert ev.offline is True and ev.previous_status == "PRESENT"


async def test_check_out_rules(db, school):
    teacher, cls, kid = school["teachers"][0], school["classes"][0], school["kids"][0][0]
    [not_in] = await run(teacher, [cmd(kid, cls, "CHECK_OUT", None)])
    assert not_in.status == SyncStatus.CONFLICT

    await run(teacher, [cmd(kid, cls, "CHECK_IN", None, at=NOW - timedelta(hours=2))])
    [early] = await run(teacher, [cmd(kid, cls, "CHECK_OUT", None, at=NOW - timedelta(hours=3))])
    assert early.status == SyncStatus.REJECTED
    [ok] = await run(teacher, [cmd(kid, cls, "CHECK_OUT", None, at=NOW - timedelta(minutes=1))])
    [twice] = await run(teacher, [cmd(kid, cls, "CHECK_OUT", None, at=NOW)])
    assert ok.status == SyncStatus.ACCEPTED and twice.status == SyncStatus.DUPLICATE
    kinds = await fresh(db, select(NotificationOutbox.kind).where(
        NotificationOutbox.tenant_id == school["tenant_id"]))
    assert kinds.count("attendance_pickup") == 2  # email + WhatsApp, once


async def test_excused_that_confirms_a_parent_report_is_not_echoed(db, school, monkeypatch):
    from app.services import absence_service

    teacher, cls, kid = school["teachers"][0], school["classes"][0], school["kids"][0][0]

    async def covering(self, db, ids, day):
        return {kid.id: type("R", (), {"id": None, "reason_code": "SICK"})()} if kid.id in ids else {}

    monkeypatch.setattr(absence_service.AbsenceService, "active_reports_covering", covering)
    monkeypatch.setattr("app.services.absence_service.apply_report_to_record", lambda *a: None)
    [res] = await run(teacher, [cmd(kid, cls, status="EXCUSED")])
    assert res.status == SyncStatus.ACCEPTED
    assert await count(db, Notification, Notification.student_id == kid.id) == 0
    assert await count(db, NotificationOutbox, NotificationOutbox.tenant_id == school["tenant_id"]) == 0


async def test_in_app_text_names_the_real_day(db, school):
    teacher, cls, kid = school["teachers"][0], school["classes"][0], school["kids"][0][0]
    monday = date(2026, 11, 23)
    await run(teacher, [cmd(kid, cls, status="LATE", day=monday)])
    [note] = await fresh(db, select(Notification).where(Notification.student_id == kid.id))
    assert note.body.endswith("marked late on Monday 23 November.")
    assert date_phrase(DAY, DAY) == "today" and date_phrase(DAY - timedelta(days=1), DAY) == "yesterday"


# ---------------------------------------------------------------------------
# Partial batches, validation, security
# ---------------------------------------------------------------------------

async def test_one_bad_event_never_sinks_the_batch(db, school):
    teacher, cls = school["teachers"][0], school["classes"][0]
    kid0, kid1, kid2 = school["kids"][0]
    stranger = Student(id=uuid.uuid4(), tenant_id=school["tenant_id"], first_name="X", last_name="Y")
    batch = [
        cmd(kid0, cls, status="PRESENT"),
        cmd(stranger, cls, status="PRESENT"),                               # unknown child
        cmd(kid1, cls, status="PRESENT", at=NOW + timedelta(hours=2)),      # device clock ahead
        cmd(kid2, cls, status="SLEEPING"),                                  # bad status
    ]
    res = await run(teacher, batch)
    assert [r.status for r in res] == [SyncStatus.ACCEPTED, SyncStatus.REJECTED,
                                       SyncStatus.REJECTED, SyncStatus.REJECTED]
    assert "future" in res[2].reason
    # Rejections for real children are kept in the audit trail.
    assert await count(db, AttendanceEvent, AttendanceEvent.outcome == "REJECTED",
                       AttendanceEvent.tenant_id == school["tenant_id"]) == 2


@pytest.mark.parametrize("at, day, why", [
    (NOW - timedelta(days=20), DAY, "Too old"),
    (NOW - timedelta(minutes=1), DAY + timedelta(days=1), "future date"),
    (NOW - timedelta(minutes=1), date(2026, 11, 22), "Sunday"),
])
async def test_invalid_times_and_dates_are_rejected(db, school, at, day, why):
    teacher, cls, kid = school["teachers"][0], school["classes"][0], school["kids"][0][0]
    [res] = await run(teacher, [cmd(kid, cls, at=at, day=day)])
    assert res.status == SyncStatus.REJECTED and why in res.reason
    assert await count(db, AttendanceRecord, AttendanceRecord.student_id == kid.id) == 0


async def test_time_without_a_timezone_is_rejected(db, school):
    teacher, cls, kid = school["teachers"][0], school["classes"][0], school["kids"][0][0]
    [res] = await run(teacher, [cmd(kid, cls, at=datetime(2026, 11, 25, 7, 0))])
    assert res.status == SyncStatus.REJECTED and "timezone" in res.reason


async def test_teacher_cannot_mark_another_class(db, school):
    teacher = school["teachers"][0]
    other_cls, other_kid = school["classes"][1], school["kids"][1][0]
    [res] = await run(teacher, [cmd(other_kid, other_cls)])
    assert res.status == SyncStatus.REJECTED
    # Naming their own class doesn't help either.
    [res2] = await run(teacher, [cmd(other_kid, school["classes"][0])])
    assert res2.status == SyncStatus.REJECTED
    assert await count(db, AttendanceRecord, AttendanceRecord.student_id == other_kid.id) == 0


async def test_other_schools_child_is_invisible(db, school):
    other = await _make_school(db, kids_per_class=1, classes=1)
    try:
        foreign_kid, foreign_cls = other["kids"][0][0], other["classes"][0]
        [res] = await run(school["admin"], [cmd(foreign_kid, foreign_cls, status="ABSENT")])
        assert res.status == SyncStatus.REJECTED and res.reason == "Student not found"
        assert await count(db, AttendanceRecord, AttendanceRecord.student_id == foreign_kid.id) == 0
        assert await count(db, AttendanceEvent, AttendanceEvent.student_id == foreign_kid.id) == 0
        assert await count(db, NotificationOutbox, NotificationOutbox.tenant_id == other["tenant_id"]) == 0
    finally:
        await db.rollback()
        await db.execute(delete(Tenant).where(Tenant.id == other["tenant_id"]))
        await db.commit()


async def test_event_ids_are_scoped_per_school(db, school):
    """Another school's device can't block or read an event id used here."""
    other = await _make_school(db, kids_per_class=1, classes=1)
    try:
        shared_id = uuid.uuid4()
        here = cmd(school["kids"][0][0], school["classes"][0], event_id=shared_id)
        there = cmd(other["kids"][0][0], other["classes"][0], event_id=shared_id)
        [a] = await run(school["admin"], [here])
        [b] = await run(other["admin"], [there])
        assert a.status == b.status == SyncStatus.ACCEPTED
        assert b.record["student_id"] == str(other["kids"][0][0].id)
    finally:
        await db.rollback()
        await db.execute(delete(Tenant).where(Tenant.id == other["tenant_id"]))
        await db.commit()


async def test_sync_endpoint_contract_and_roles(db, school):
    teacher, cls, kid = school["teachers"][0], school["classes"][0], school["kids"][0][0]
    parent = school["parents"][kid.id]
    c = cmd(kid, cls, status="ABSENT")
    body = {"device_id": DEVICE, "events": [wire(c, offline=True)]}

    r = await api(teacher, "/api/v1/attendance/events/sync", json=body)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["results"][0]["status"] == "ACCEPTED"
    assert data["results"][0]["record"]["status"] == "ABSENT" and data["server_time"]
    r_again = await api(teacher, "/api/v1/attendance/events/sync", json=body)
    assert r_again.json()["data"]["results"][0]["status"] == "ALREADY_PROCESSED"

    assert (await api(parent, "/api/v1/attendance/events/sync", json=body)).status_code == 403
    too_many = {"device_id": DEVICE, "events": [wire(cmd(kid, cls)) for _ in range(201)]}
    assert (await api(teacher, "/api/v1/attendance/events/sync", json=too_many)).status_code == 422
    bad_device = {"device_id": "x y", "events": [wire(cmd(kid, cls))]}
    assert (await api(teacher, "/api/v1/attendance/events/sync", json=bad_device)).status_code == 422


async def test_client_supplied_actor_and_tenant_are_ignored(db, school):
    """The actor is the signed-in user; extra fields can't change it."""
    teacher, cls, kid = school["teachers"][0], school["classes"][0], school["kids"][0][0]
    c = cmd(kid, cls)
    body = {"device_id": DEVICE, "events": [wire(c, actor_user_id=str(school["admin"].id),
                                                tenant_id=str(uuid.uuid4()))]}
    r = await api(teacher, "/api/v1/attendance/events/sync", json=body)
    assert r.json()["data"]["results"][0]["status"] == "ACCEPTED"
    [ev] = await fresh(db, select(AttendanceEvent).where(AttendanceEvent.event_id == c.event_id))
    assert ev.actor_user_id == teacher.id and ev.tenant_id == school["tenant_id"]


# ---------------------------------------------------------------------------
# Concurrency (separate sessions, real Postgres locks)
# ---------------------------------------------------------------------------

async def test_two_devices_check_in_the_same_child_at_once(db, school):
    teacher, admin = school["teachers"][0], school["admin"]
    cls, kid = school["classes"][0], school["kids"][0][0]
    a = cmd(kid, cls, "CHECK_IN", None, at=NOW - timedelta(minutes=3))
    b = cmd(kid, cls, "CHECK_IN", None, at=NOW - timedelta(minutes=2))
    ra, rb = await asyncio.gather(run(teacher, [a], device="device-a-0001"),
                                  run(admin, [b], device="device-b-0001"))
    statuses = sorted([ra[0].status.value, rb[0].status.value])
    assert statuses == ["ACCEPTED", "DUPLICATE"]
    [rec] = await fresh(db, select(AttendanceRecord).where(AttendanceRecord.student_id == kid.id))
    winner = a if ra[0].status == SyncStatus.ACCEPTED else b
    assert rec.check_in_event_id == winner.event_id and rec.check_in_time == winner.occurred_at
    assert ra[0].record_id == rb[0].record_id == rec.id


async def test_same_event_from_two_requests_at_once_is_applied_once(db, school):
    teacher, cls, kid = school["teachers"][0], school["classes"][0], school["kids"][0][0]
    c = cmd(kid, cls, status="ABSENT")
    ra, rb = await asyncio.gather(run(teacher, [c]), run(teacher, [c]))
    assert sorted([ra[0].status.value, rb[0].status.value]) == ["ACCEPTED", "ALREADY_PROCESSED"]
    assert await count(db, NotificationOutbox, NotificationOutbox.tenant_id == school["tenant_id"]) == 2


async def test_concurrent_check_in_and_check_out_leave_a_valid_day(db, school):
    teacher, admin = school["teachers"][0], school["admin"]
    cls = school["classes"][0]
    for kid in school["kids"][0]:
        cin = cmd(kid, cls, "CHECK_IN", None, at=NOW - timedelta(hours=1))
        cout = cmd(kid, cls, "CHECK_OUT", None, at=NOW - timedelta(minutes=1))
        rin, rout = await asyncio.gather(run(teacher, [cin]), run(admin, [cout]))
        assert rin[0].status == SyncStatus.ACCEPTED
        assert rout[0].status in (SyncStatus.ACCEPTED, SyncStatus.CONFLICT)
        [rec] = await fresh(db, select(AttendanceRecord).where(AttendanceRecord.student_id == kid.id))
        assert rec.status == "PRESENT" and rec.check_in_time is not None
        if rout[0].status == SyncStatus.ACCEPTED:
            assert rec.check_out_time is not None and rec.check_out_time >= rec.check_in_time
        else:
            assert rec.check_out_time is None


async def test_morning_peak_several_teachers_sync_at_once(db):
    """Four classes of 30 sync full registers concurrently (with a resend)."""
    s = await _make_school(db, kids_per_class=30, classes=4)
    try:
        batches = []
        for teacher, cls, kids in zip(s["teachers"], s["classes"], s["kids"]):
            batches.append((teacher, [cmd(k, cls, status="ABSENT" if i % 10 == 0 else "PRESENT",
                                          at=NOW - timedelta(minutes=10, seconds=i))
                                      for i, k in enumerate(kids)]))
        started = time.perf_counter()
        results = await asyncio.gather(*(run(t, b) for t, b in batches),
                                       *(run(t, b) for t, b in batches[:2]))  # two devices retry
        elapsed = time.perf_counter() - started
        flat = [r.status for batch in results for r in batch]
        assert flat.count(SyncStatus.ACCEPTED) == 120
        assert flat.count(SyncStatus.ALREADY_PROCESSED) == 60
        assert await count(db, AttendanceRecord, AttendanceRecord.tenant_id == s["tenant_id"]) == 120
        # 12 absences x (email + WhatsApp)
        assert await count(db, NotificationOutbox, NotificationOutbox.tenant_id == s["tenant_id"]) == 24
        assert elapsed < 30, f"peak sync took {elapsed:.1f}s"
    finally:
        await db.rollback()
        await db.execute(delete(Tenant).where(Tenant.id == s["tenant_id"]))
        await db.commit()


async def test_a_class_register_sync_uses_a_bounded_number_of_queries(db):
    """No N+1 in loading: the per-event work is constant, the set-up is a
    handful of queries whatever the class size."""
    s = await _make_school(db, kids_per_class=40, classes=1)
    statements = 0

    def counter(*_a, **_k):
        nonlocal statements
        statements += 1

    try:
        teacher, cls, kids = s["teachers"][0], s["classes"][0], s["kids"][0]
        batch = [cmd(k, cls, status="PRESENT") for k in kids]
        event.listen(engine.sync_engine, "before_cursor_execute", counter)
        try:
            res = await run(teacher, batch)
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", counter)
        assert {r.status for r in res} == {SyncStatus.ACCEPTED}
        per_event = statements / len(batch)
        assert per_event < 16, f"{statements} statements for {len(batch)} events"
    finally:
        await db.rollback()
        await db.execute(delete(Tenant).where(Tenant.id == s["tenant_id"]))
        await db.commit()


# ---------------------------------------------------------------------------
# Outbox rows (written with the attendance; one per event/channel/parent)
# ---------------------------------------------------------------------------

async def test_outbox_rows_are_written_with_the_change_and_deduplicated(db, school, pinned):
    teacher, cls, kid = school["teachers"][0], school["classes"][0], school["kids"][0][0]
    parent = school["parents"][kid.id]
    c = cmd(kid, cls, status="LATE")
    await run(teacher, [c])
    rows = await fresh(db, select(NotificationOutbox).where(
        NotificationOutbox.tenant_id == school["tenant_id"]))
    assert {(r.channel, r.recipient_user_id, r.status, r.kind) for r in rows} == {
        ("EMAIL", parent.id, "PENDING", "attendance_alert"),
        ("WHATSAPP", parent.id, "PENDING", "attendance_alert"),
    }
    assert rows[0].payload["status"] == "LATE" and rows[0].payload["date"] == DAY.isoformat()
    # The database refuses a second row for the same event/channel/parent.
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    with _As(teacher):
        async with async_session_factory() as s:
            await s.execute(pg_insert(NotificationOutbox).values(
                id=uuid.uuid4(), tenant_id=rows[0].tenant_id, channel=rows[0].channel,
                kind=rows[0].kind, recipient_user_id=parent.id, source_type="attendance_event",
                source_id=rows[0].source_id, dedupe_key=rows[0].dedupe_key, payload={},
                status="PENDING", attempts=0,
            ).on_conflict_do_nothing(constraint="uq_notification_outbox_dedupe"))
            await s.commit()
    assert await count(db, NotificationOutbox, NotificationOutbox.tenant_id == school["tenant_id"]) == 2


async def test_rolled_back_attendance_leaves_no_notification(db, school):
    teacher, cls, kid = school["teachers"][0], school["classes"][0], school["kids"][0][0]
    with _As(teacher):
        async with async_session_factory() as s:
            await get_attendance_events_service().process(s, [cmd(kid, cls, status="ABSENT")])
            await s.rollback()
    assert await count(db, NotificationOutbox, NotificationOutbox.tenant_id == school["tenant_id"]) == 0
    assert await count(db, Notification, Notification.student_id == kid.id) == 0
    assert await count(db, AttendanceEvent, AttendanceEvent.student_id == kid.id) == 0


async def test_endpoint_queues_the_send_after_commit(db, school, pinned):
    teacher, cls, kid = school["teachers"][0], school["classes"][0], school["kids"][0][0]
    body = {"device_id": DEVICE, "events": [wire(cmd(kid, cls, status="ABSENT"))]}
    await api(teacher, "/api/v1/attendance/events/sync", json=body)
    assert {ch for _tid, ch in pinned} == {"EMAIL", "WHATSAPP"}
