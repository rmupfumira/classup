"""P-ATT-03: parent multi-day absence reports (docs/parent-ux-assessment-v2.md §5.3).

Owner rulings under test: Q-A1 (a report is not a decision — the
teacher's register save is), Q-A2 (5 school days back; never change a
teacher's Present/Late), Q-A3 (15 school days max → office), Q-A5 (lazy:
no register rows for unmarked days), Q-N05 (teacher register notes are
staff-only), N-12 (tenant-local "today").

"Now" is pinned to Wed 25 Nov 2026 10:00 in Harare through
``app.utils.tenant_dates.now_utc``; the jurisdiction calendar is faked.

Fixture school (WP6): parent Pam has Leo (Lions, teacher Tess) and Tia
(Tigers, teacher Tom); Otto's children are Lara (Lions) and Toby (Tigers).
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import date, datetime, timezone

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.main import app
from app.models import AttendanceRecord, Student, Tenant, User
from app.models.absence_report import AbsenceReport
from app.models.notification import Notification
from app.models.student import ParentStudent
from app.models.user import Role
from app.services import absence_service as abs_svc
from app.services import calendar_service
from app.services.calendar_service import Calendar, Holiday, Term
from app.utils import tenant_dates
from app.utils.security import create_access_token, hash_password

from tests.contact_fixtures import fakes  # noqa: F401  (fixture)
from tests.test_api.test_route_speed_wp6 import school  # noqa: F401  (fixture)

NOW = datetime(2026, 11, 25, 8, 0, tzinfo=timezone.utc)   # Wed 25 Nov, 10:00 Harare
WED = date(2026, 11, 25)
_QUERIES = re.compile(r'desc="(\d+) queries')


def d(day: int, month: int = 11) -> date:
    return date(2026, month, day)


@pytest.fixture(autouse=True)
def pinned(monkeypatch):
    """Pin "now" and replace the jurisdiction calendar (default: none,
    so every weekday is a school day)."""
    state = {"now": NOW, "calendar": None}
    monkeypatch.setattr(tenant_dates, "now_utc", lambda: state["now"])

    async def fake_get_calendar(_db, _country, year):
        cal = state["calendar"]
        return cal if cal is not None and cal.year == year else None

    monkeypatch.setattr(calendar_service, "get_calendar", fake_get_calendar)
    return state


def _token(user: User) -> str:
    return create_access_token(user.id, user.tenant_id, user.role, f"{user.first_name} {user.last_name}")


async def _call(user: User, method: str, path: str, **kw) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        cookies={"access_token": _token(user)}, headers={"Accept": "application/json"},
    ) as client:
        return await client.request(method, path, **kw)


async def _report(user, student, start, end=None, reason="SICK", note=None) -> httpx.Response:
    body = {"student_id": str(student.id), "start_date": start.isoformat(),
            "reason_code": reason, "note": note}
    if end is not None:
        body["end_date"] = end.isoformat()
    return await _call(user, "POST", "/api/v1/attendance/absence-reports", json=body)


async def _save(user, cls, day, records) -> httpx.Response:
    return await _call(user, "POST", "/api/v1/attendance/bulk", json={
        "class_id": str(cls.id), "date": day.isoformat(),
        "records": [{"student_id": str(s.id), "status": st, "notes": n} for s, st, n in records],
    })


async def _all(db: AsyncSession, stmt) -> list:
    """Fresh rows (the API wrote them on another session), then end the
    transaction so the fixture teardown's rollback expires nothing."""
    await db.commit()
    rows = list((await db.execute(stmt.execution_options(populate_existing=True))).scalars())
    await db.commit()
    return rows


async def _records(db: AsyncSession, student, start, end) -> list[AttendanceRecord]:
    return await _all(db, select(AttendanceRecord).where(
        AttendanceRecord.student_id == student.id,
        AttendanceRecord.date >= start, AttendanceRecord.date <= end,
    ))


async def _mark(db, school, student, cls, day, status, notes=None):  # noqa: F811
    rec = AttendanceRecord(
        id=uuid.uuid4(), tenant_id=school["tenant"].id, student_id=student.id,
        class_id=cls.id, date=day, status=status, notes=notes,
        recorded_by=school["other_teacher"].id,
    )
    db.add(rec)
    await db.commit()
    return rec


def _err(resp) -> dict:
    return (resp.json().get("errors") or [{}])[0]


# ---------------------------------------------------------------------------
# School days (unit)
# ---------------------------------------------------------------------------

class TestSchoolDays:
    def test_weekdays_without_a_calendar(self):
        cal = abs_svc.SchoolCalendar()
        assert cal.school_days(d(27), d(1, 12)) == [d(27), d(30), d(1, 12)]
        assert cal.why_not(d(28)) == "weekend"

    def test_terms_and_holidays_from_the_calendar(self):
        cal = abs_svc.SchoolCalendar(calendars={2026: Calendar(
            "ZA", 2026,
            terms=(Term(4, "Term 4", d(6, 10), d(4, 12)),),
            holidays=(Holiday("Reconciliation", d(26), d(26)),),
        )})
        assert cal.why_not(d(26)) == "holiday"           # public holiday in term
        assert cal.why_not(d(7, 12)) == "holiday"        # after the term ended
        assert cal.school_days(d(25), d(27)) == [d(25), d(27)]

    def test_tenant_terms_when_no_jurisdiction_calendar(self):
        cal = abs_svc.SchoolCalendar(tenant_terms=[(d(1, 9), d(27))])
        assert cal.is_school_day(d(27)) and not cal.is_school_day(d(30))

    def test_lookback_counts_school_days(self):
        cal = abs_svc.SchoolCalendar()
        assert cal.school_days_back(WED, 5) == d(18)      # Tue, Mon, Fri, Thu, Wed

    def test_range_text(self):
        assert abs_svc.fmt_range(d(23), d(25)) == "Mon 23 – Wed 25 Nov"
        assert abs_svc.fmt_range(d(30), d(1, 12)) == "Mon 30 Nov – Tue 1 Dec"
        assert abs_svc.fmt_range(d(25), d(25)) == "Wed 25 Nov"


# ---------------------------------------------------------------------------
# Creating a report
# ---------------------------------------------------------------------------

class TestCreate:
    async def test_range_writes_no_register_rows(self, db, school, fakes):  # noqa: F811
        resp = await _report(school["parent"], school["tia"], d(30), d(2, 12), note="Flu")
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["school_days"] == ["2026-11-30", "2026-12-01", "2026-12-02"]
        assert data["report"]["status"] == "ACTIVE"
        assert [x["state"] for x in data["report"]["days"]] == ["REPORTED"] * 3
        assert "Tom Tigers (Tigers WP6)" in data["receipt"]
        assert await _records(db, school["tia"], d(30), d(2, 12)) == []   # Q-A5 lazy

    async def test_weekend_left_out(self, school, fakes):  # noqa: F811
        resp = await _report(school["parent"], school["tia"], d(27), d(1, 12))
        assert resp.json()["data"]["school_days"] == ["2026-11-27", "2026-11-30", "2026-12-01"]

    async def test_weekend_only_and_holiday_rejected(self, school, fakes, pinned):  # noqa: F811
        resp = await _report(school["parent"], school["tia"], d(28), d(29))
        assert resp.status_code == 422 and _err(resp)["code"] == "weekend"
        pinned["calendar"] = Calendar("ZA", 2026, terms=(Term(4, "Term 4", d(6, 10), d(4, 12)),),
                                      holidays=())
        resp = await _report(school["parent"], school["tia"], d(7, 12), d(11, 12))
        assert resp.status_code == 422 and _err(resp)["code"] == "holiday"
        assert "school holiday" in _err(resp)["message"]

    async def test_fifteen_school_day_cap(self, school, fakes):  # noqa: F811
        ok = await _report(school["parent"], school["tia"], d(25), d(15, 12))   # 15 weekdays
        assert ok.status_code == 200, ok.text
        assert len(ok.json()["data"]["school_days"]) == 15
        too_long = await _report(school["parent"], school["leo"], d(26), d(17, 12))  # 16
        assert too_long.status_code == 422
        err = _err(too_long)
        assert err["code"] == "too_long" and err["school_days"] == 16
        assert err["contact_url"] == "/messages/compose?to=school&topic=ABSENCE"

    async def test_five_school_days_back(self, school, fakes):  # noqa: F811
        resp = await _report(school["parent"], school["tia"], d(17), d(17))
        assert resp.status_code == 422 and _err(resp)["code"] == "too_old"
        resp = await _report(school["parent"], school["tia"], d(18), d(19))
        assert resp.status_code == 200, resp.text

    async def test_never_changes_present_or_late(self, db, school, fakes):  # noqa: F811
        tia, tigers = school["tia"], school["tigers"]
        await _mark(db, school, tia, tigers, d(23), "PRESENT")
        await _mark(db, school, tia, tigers, d(24), "ABSENT")
        only_present = await _report(school["parent"], tia, d(23), d(23))
        assert only_present.status_code == 409 and _err(only_present)["code"] == "already_marked"

        resp = await _report(school["parent"], tia, d(23), d(24))
        assert resp.status_code == 200, resp.text
        conflicts = {c["date"]: c for c in resp.json()["data"]["conflicts"]}
        assert conflicts["2026-11-23"]["reason_added"] is False
        assert conflicts["2026-11-24"]["reason_added"] is True
        recs = {r.date: r for r in await _records(db, tia, d(23), d(24))}
        assert recs[d(23)].status == "PRESENT" and recs[d(23)].parent_reason is None
        assert recs[d(24)].status == "ABSENT" and recs[d(24)].parent_reason == "SICK"
        assert recs[d(24)].absence_report_id is not None

    async def test_overlap_is_409_with_the_first_report(self, school, fakes):  # noqa: F811
        first = await _report(school["parent"], school["tia"], d(30), d(2, 12))
        clash = await _report(school["parent"], school["tia"], d(1, 12), d(4, 12))
        assert clash.status_code == 409
        err = _err(clash)
        assert err["code"] == "overlap"
        assert err["report"]["id"] == first.json()["data"]["report"]["id"]
        assert "Mon 30 Nov – Wed 2 Dec" in err["message"]

    async def test_end_before_start(self, school, fakes):  # noqa: F811
        resp = await _report(school["parent"], school["tia"], d(30), d(27))
        assert resp.status_code == 422 and _err(resp)["code"] == "bad_range"

    async def test_old_single_day_endpoint_files_a_report(self, db, school, fakes):  # noqa: F811
        resp = await _call(school["parent"], "POST", "/api/v1/attendance/report-absence", json={
            "student_id": str(school["tia"].id), "date": "2026-11-26", "reason": "Sick with flu"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["report"]["reason_code"] == "SICK"
        assert await _records(db, school["tia"], d(26), d(26)) == []


# ---------------------------------------------------------------------------
# Permissions and tenant isolation
# ---------------------------------------------------------------------------

class TestAccess:
    async def test_another_familys_child_is_403(self, school, fakes):  # noqa: F811
        resp = await _report(school["other_parent"], school["tia"], d(30))
        assert resp.status_code == 403
        assert (await _call(school["other_parent"], "GET",
                            f"/api/v1/attendance/absence-reports?student_id={school['tia'].id}")).status_code == 403

    async def test_staff_cannot_file(self, school, fakes):  # noqa: F811
        assert (await _report(school["other_teacher"], school["tia"], d(30))).status_code == 403

    async def test_other_tenants_child_is_404(self, db, school, fakes):  # noqa: F811
        other = Tenant(id=uuid.uuid4(), name="Elsewhere", slug=f"else-{uuid.uuid4().hex[:8]}",
                       email="x@else.test", settings={}, is_active=True, onboarding_completed=True)
        db.add(other)
        await db.flush()
        stranger = Student(id=uuid.uuid4(), tenant_id=other.id, first_name="Sam",
                           last_name="Else", is_active=True)
        db.add(stranger)
        await db.commit()
        try:
            assert (await _report(school["parent"], stranger, d(30))).status_code == 404
            assert (await _call(school["admin"], "GET",
                                f"/api/v1/attendance/absence-reports?student_id={stranger.id}")).status_code == 404
        finally:
            await db.execute(delete(Tenant).where(Tenant.id == other.id))
            await db.commit()

    async def test_list_scoping_and_note_privacy(self, db, school, fakes):  # noqa: F811
        await _report(school["parent"], school["tia"], d(30), d(1, 12), note="Fever, seeing GP")
        path = f"/api/v1/attendance/absence-reports?student_id={school['tia'].id}"
        tom = await _call(school["other_teacher"], "GET", path)
        assert tom.status_code == 200 and tom.json()["data"][0]["note"] == "Fever, seeing GP"
        assert (await _call(school["teacher"], "GET", path)).status_code == 404   # Lions teacher
        assert (await _call(school["admin"], "GET", path)).json()["data"][0]["note"]
        # A co-parent sees the report and its reason code, not the note.
        co = User(id=uuid.uuid4(), tenant_id=school["tenant"].id, email=f"co-{uuid.uuid4().hex[:6]}@wp6.test",
                  password_hash=hash_password("x"), first_name="Cora", last_name="Parent",
                  role=Role.PARENT.value, is_active=True, language="en")
        db.add(co)
        await db.flush()
        db.add(ParentStudent(id=uuid.uuid4(), parent_id=co.id, student_id=school["tia"].id,
                             relationship_type="PARENT", is_primary=False))
        await db.commit()
        row = (await _call(co, "GET", path)).json()["data"][0]
        assert row["reason_code"] == "SICK" and row["note"] is None and row["reported_by_me"] is False
        # ...and can't withdraw it.
        resp = await _call(co, "POST", f"/api/v1/attendance/absence-reports/{row['id']}/withdraw")
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------

class TestNotifications:
    async def test_fan_out_and_receipt(self, db, school, fakes):  # noqa: F811
        resp = await _report(school["parent"], school["tia"], d(30), d(2, 12), note="Private detail")
        assert resp.status_code == 200

        rows = await _all(db, select(Notification).where(
            Notification.tenant_id == school["tenant"].id,
            Notification.notification_type.in_(["ABSENCE_REPORTED", "ABSENCE_REPORT_RECEIPT"]),
        ))
        by_user = {}
        for n in rows:
            by_user.setdefault(n.user_id, []).append(n)
        tom, admin, parent = school["other_teacher"], school["admin"], school["parent"]
        assert [n.notification_type for n in by_user[tom.id]] == ["ABSENCE_REPORTED"]
        assert [n.notification_type for n in by_user[admin.id]] == ["ABSENCE_REPORTED"]  # office
        assert [n.notification_type for n in by_user[parent.id]] == ["ABSENCE_REPORT_RECEIPT"]
        assert school["teacher"].id not in by_user                 # Lions teacher: not Tia's
        assert all(n.student_id == school["tia"].id for n in rows)
        assert all("Private detail" not in (n.body or "") for n in rows)
        assert "Mon 30 Nov – Wed 2 Dec" in by_user[tom.id][0].body

        # Staff rows count toward the badge; the parent's receipt is quiet.
        from app.services.notification_service import get_notification_service
        from app.utils.tenant_context import _current_user_id, _current_user_role, _tenant_id
        svc = get_notification_service()
        t1 = _tenant_id.set(school["tenant"].id)
        try:
            for user, expected in ((tom, 1), (parent, 0)):
                u1, r1 = _current_user_id.set(user.id), _current_user_role.set(user.role)
                try:
                    counted = await svc.get_unread_count(db, user.id)
                finally:
                    _current_user_id.reset(u1)
                    _current_user_role.reset(r1)
                if expected:
                    assert counted >= expected
                else:
                    assert counted == 0
        finally:
            _tenant_id.reset(t1)
            await db.commit()

        templates = [(e["to"], e["template"]) for e in fakes.emails]
        assert (tom.email, "admin_notification.html") in templates
        assert (admin.email, "admin_notification.html") in templates
        assert (parent.email, "absence_receipt.html") in templates
        assert all("Private detail" not in json.dumps(e["context"], default=str) for e in fakes.emails)

    async def test_receipt_email_renders(self):
        from app.services.email_service import EmailService
        html = EmailService()._render_template("absence_receipt.html", {
            "parent_name": "Pam", "student_name": "Tia Parentkid", "range_text": "Mon 30 Nov – Wed 2 Dec",
            "school_days": ["Mon 30 Nov", "Tue 1 Dec", "Wed 2 Dec"], "reason": "Sick",
            "recipient": "Tom Tigers (Tigers WP6)", "tenant_name": "WP6", "app_name": "ClassUp",
        })
        assert "Tom Tigers (Tigers WP6)" in html and "Tue 1 Dec" in html


# ---------------------------------------------------------------------------
# The teacher's register
# ---------------------------------------------------------------------------

async def _register_html(user, cls, day) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        cookies={"access_token": _token(user)},
    ) as client:
        await client.get(f"/attendance?class_id={cls.id}&target_date={day.isoformat()}")  # warm
        return await client.get(f"/attendance?class_id={cls.id}&target_date={day.isoformat()}")


class TestRegister:
    async def test_overlay_preselects_excused(self, db, school, fakes):  # noqa: F811
        await _report(school["parent"], school["tia"], d(25), d(27), note="Chickenpox")
        resp = await _register_html(school["other_teacher"], school["tigers"], WED)
        html = resp.text
        assert "Parent reported &middot; Sick &middot; day 1 of 3" in html
        assert "Chickenpox" in html                                   # class teacher sees the note
        assert "1 pupil reported absent by parents today" in html
        assert f"attendanceData['{school['tia'].id}'] = {{" in html
        block = html.split(f"attendanceData['{school['tia'].id}']", 1)[1][:200]
        assert '"EXCUSED"' in block
        assert "Staff note (not shown to parents)" in html
        # The overlay doesn't count as a marked day.
        assert await _records(db, school["tia"], WED, WED) == []

    async def test_teacher_save_decides_and_clears_badge(self, db, school, fakes):  # noqa: F811
        await _report(school["parent"], school["tia"], d(25), d(27))
        resp = await _save(school["other_teacher"], school["tigers"], WED,
                           [(school["tia"], "PRESENT", None)])
        assert resp.json()["data"]["success_count"] == 1
        rec = (await _records(db, school["tia"], WED, WED))[0]
        assert rec.status == "PRESENT" and rec.source == "SCHOOL"
        assert rec.absence_report_id is not None                       # kept for audit
        html = (await _register_html(school["other_teacher"], school["tigers"], WED)).text
        assert "Parent reported &middot;" not in html

    async def test_excused_save_keeps_badge_and_no_echo(self, db, school, fakes):  # noqa: F811
        await _report(school["parent"], school["tia"], d(25), d(27))
        fakes.emails.clear()
        await _save(school["other_teacher"], school["tigers"], WED, [(school["tia"], "EXCUSED", None)])
        rec = (await _records(db, school["tia"], WED, WED))[0]
        assert rec.status == "EXCUSED" and rec.source == "PARENT_REPORTED"
        assert rec.parent_reason == "SICK"

        echoes = await _all(db, select(Notification).where(
            Notification.user_id == school["parent"].id,
            Notification.notification_type == "ATTENDANCE_EXCUSED"))
        assert echoes == []
        assert not [e for e in fakes.emails if e["template"] == "attendance_alert.html"]
        html = (await _register_html(school["other_teacher"], school["tigers"], WED)).text
        assert "Parent reported &middot; Sick" in html

    async def test_parent_sees_reported_then_teachers_status(self, db, school, fakes):  # noqa: F811
        await _report(school["parent"], school["tia"], d(25), d(26))
        page = await _call(school["parent"], "GET", f"/attendance/student/{school['tia'].id}")
        assert page.status_code == 200
        assert page.text.count('data-day-state="REPORTED"') == 2
        assert 'data-day-state="EXCUSED"' not in page.text
        await _save(school["other_teacher"], school["tigers"], WED, [(school["tia"], "PRESENT", None)])
        page = await _call(school["parent"], "GET", f"/attendance/student/{school['tia'].id}")
        assert page.text.count('data-day-state="REPORTED"') == 1
        assert 'data-day-state="PRESENT"' in page.text

    async def test_dashboard_today_reads_reported(self, db, school, fakes):  # noqa: F811
        from app.services import parent_dashboard_service as pds
        await _report(school["parent"], school["tia"], d(25), d(26))
        pd = await pds.build_parent_dashboard(
            db, school["parent"].id, school["tenant"].id, school["tia"].id)
        await db.commit()
        assert pd.today_status.state == "reported"
        assert pd.today_status.label == "Reported absent (Sick)"


# ---------------------------------------------------------------------------
# Withdraw
# ---------------------------------------------------------------------------

class TestWithdraw:
    async def test_before_register_drops_every_day(self, db, school, fakes):  # noqa: F811
        rid = (await _report(school["parent"], school["tia"], d(30), d(2, 12))).json()["data"]["report"]["id"]
        resp = await _call(school["parent"], "POST", f"/api/v1/attendance/absence-reports/{rid}/withdraw")
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["dropped"] == ["2026-11-30", "2026-12-01", "2026-12-02"] and data["kept"] == []
        assert data["report"]["status"] == "WITHDRAWN"

        staff = await _all(db, select(Notification).where(
            Notification.user_id == school["other_teacher"].id,
            Notification.notification_type == "ABSENCE_WITHDRAWN"))
        assert len(staff) == 1
        # A new report for the same days is allowed again.
        assert (await _report(school["parent"], school["tia"], d(30), d(30))).status_code == 200

    async def test_after_partial_register_keeps_registered_days(self, db, school, fakes, pinned):  # noqa: F811
        rid = (await _report(school["parent"], school["tia"], d(25), d(27))).json()["data"]["report"]["id"]
        await _save(school["other_teacher"], school["tigers"], WED, [(school["tia"], "EXCUSED", None)])
        resp = await _call(school["parent"], "POST", f"/api/v1/attendance/absence-reports/{rid}/withdraw")
        data = resp.json()["data"]
        assert data["kept"] == ["2026-11-25"] and data["dropped"] == ["2026-11-26", "2026-11-27"]
        rec = (await _records(db, school["tia"], WED, WED))[0]
        assert rec.status == "EXCUSED"                                  # the teacher's word stands
        # Thursday's register no longer shows the overlay.
        pinned["now"] = datetime(2026, 11, 26, 8, 0, tzinfo=timezone.utc)
        html = (await _register_html(school["other_teacher"], school["tigers"], d(26))).text
        assert "Parent reported &middot;" not in html

    async def test_fully_registered_cannot_withdraw(self, db, school, fakes):  # noqa: F811
        rid = (await _report(school["parent"], school["tia"], d(25), d(25))).json()["data"]["report"]["id"]
        await _save(school["other_teacher"], school["tigers"], WED, [(school["tia"], "EXCUSED", None)])
        resp = await _call(school["parent"], "POST", f"/api/v1/attendance/absence-reports/{rid}/withdraw")
        assert resp.status_code == 409

    async def test_other_parent_cannot_withdraw(self, school, fakes):  # noqa: F811
        rid = (await _report(school["parent"], school["tia"], d(30))).json()["data"]["report"]["id"]
        resp = await _call(school["other_parent"], "POST", f"/api/v1/attendance/absence-reports/{rid}/withdraw")
        assert resp.status_code == 404

    async def test_withdraw_button_only_for_unregistered(self, db, school, fakes):  # noqa: F811
        await _report(school["parent"], school["tia"], d(30), d(1, 12))
        page = await _call(school["parent"], "GET", f"/attendance/student/{school['tia'].id}")
        assert "data-withdraw-report=" in page.text


# ---------------------------------------------------------------------------
# Q-N05: teacher register notes are staff-only
# ---------------------------------------------------------------------------

class TestTeacherNotesPrivate:
    async def test_notes_hidden_from_parent_page_and_api(self, db, school, fakes):  # noqa: F811
        await _mark(db, school, school["tia"], school["tigers"], d(24), "ABSENT",
                    notes="suspect truancy, follow up")
        page = await _call(school["parent"], "GET",
                           f"/attendance/student/{school['tia'].id}?period=week")
        assert page.status_code == 200
        assert "suspect truancy" not in page.text
        api = await _call(school["parent"], "GET",
                          f"/api/v1/attendance/student/{school['tia'].id}?date_from=2026-11-20&date_to=2026-11-25")
        assert api.status_code == 200
        assert all(r["notes"] is None for r in api.json()["data"]["records"])
        staff = await _call(school["admin"], "GET",
                            f"/attendance/student/{school['tia'].id}?date_from=2026-11-20&date_to=2026-11-25")
        assert "suspect truancy" in staff.text

    async def test_notes_not_emailed_to_parents(self, school, fakes):  # noqa: F811
        await _save(school["other_teacher"], school["tigers"], WED,
                    [(school["tia"], "ABSENT", "suspect truancy, follow up")])
        alerts = [e for e in fakes.emails if e["template"] == "attendance_alert.html"]
        assert alerts, "the parent should still get the absence alert"
        assert all("suspect truancy" not in json.dumps(e["context"], default=str) for e in alerts)


# ---------------------------------------------------------------------------
# N-12: tenant-local "today"
# ---------------------------------------------------------------------------

class TestTenantLocalDate:
    def test_after_midnight_in_harare_is_the_next_day(self, pinned):
        pinned["now"] = datetime(2026, 11, 24, 22, 30, tzinfo=timezone.utc)   # 00:30 Wed in Harare
        tenant = Tenant(settings={"timezone": "Africa/Harare"})
        assert tenant_dates.tenant_today(tenant) == WED
        assert tenant_dates.tenant_today(Tenant(settings={"timezone": "UTC"})) == d(24)

    async def test_lookback_uses_the_school_date(self, school, fakes, pinned):  # noqa: F811
        # 22:30 UTC Tue = 00:30 Wed in Harare: the school's today is Wed 25,
        # so 5 school days back is Wed 18 and Tue 17 is too old (a UTC
        # "today" of Tue 24 would have allowed it).
        pinned["now"] = datetime(2026, 11, 24, 22, 30, tzinfo=timezone.utc)
        resp = await _report(school["parent"], school["tia"], d(17), d(17))
        assert resp.status_code == 422 and _err(resp)["code"] == "too_old"

    async def test_modal_today_is_the_school_date(self, school, pinned):  # noqa: F811
        pinned["now"] = datetime(2026, 11, 24, 22, 30, tzinfo=timezone.utc)
        page = await _call(school["parent"], "GET", f"/attendance/student/{school['tia'].id}")
        assert 'data-today="2026-11-25"' in page.text
        assert 'data-next="2026-11-26"' in page.text


# ---------------------------------------------------------------------------
# Office link (Q-A3) and query budget
# ---------------------------------------------------------------------------

class TestComposeTopic:
    async def test_compose_preselects_the_absence_topic(self, school):  # noqa: F811
        page = await _call(school["parent"], "GET", "/messages/compose?to=school&topic=ABSENCE")
        assert page.status_code == 200
        assert '"default_topic": "ABSENCE"' in page.text


class TestRegisterBudget:
    # Same budget as the plain register (BUDGET in test_route_speed_wp6:
    # 11 statements today, +1 headroom). The overlay is one report query,
    # run on every register load; the calendar read for "day n of m" only
    # happens when there are overlays (faked here, so not counted — it adds
    # one statement per calendar year spanned in production).
    BUDGET_WITH_OVERLAYS = 12

    async def test_register_with_overlays_within_budget(self, db, school, fakes):  # noqa: F811
        await _report(school["parent"], school["tia"], d(25), d(27))
        await _report(school["other_parent"], school["toby"], d(24), d(26))
        resp = await _register_html(school["other_teacher"], school["tigers"], WED)
        assert resp.status_code == 200
        queries = int(_QUERIES.search(resp.headers["server-timing"]).group(1))
        assert queries <= self.BUDGET_WITH_OVERLAYS, queries
        assert resp.text.count("Parent reported &middot;") == 2
