"""Parent portal iteration 2 "quick wins" (docs/parent-ux-assessment-v2.md).

N-02  no teacher on the child's class → dashboard tile "Contact the school"
      (tel/mailto) and compose disables Send + shows the office inline.
N-03  "Needs your attention" card when the term attendance rate < 90%
      (Q-N03), same rate as the attendance page, per-child scoped.
N-04  "Report an absence" on the parent attendance page (shared modal).
N-07  term-label rule (calendar term → 6-week grace → school terms →
      "Term n" for TERMLY) in the list title and on the report card.
N-08  "In school N of M days · K late" wording.
N-10  events empty state promises WhatsApp only when it's on; skeleton.
Compose shows the teacher's role.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import date, timedelta

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.main import app
from app.models import AttendanceRecord
from app.services import attendance_service as att_svc
from app.services import parent_dashboard_service as pds
from app.services.academic_terms import AcademicTerm
from app.services.calendar_service import Calendar, Term
from app.services.report_terms import END_OF_TERM_GRACE, resolve_term_labels
from app.utils.attendance_wording import in_school_text
from app.utils.security import create_access_token
from app.web._parent_context import SELECTED_CHILD_COOKIE

# The WP6 fixture school: parent Pam with Leo (Lions, teacher Tess) and
# Tia (Tigers, teacher Tom); another family with Lara + Toby.
from tests.test_api.test_route_speed_wp6 import school  # noqa: F401  (fixture)


async def _html(school, role: str, path: str, *, child=None) -> httpx.Response:  # noqa: F811
    user = {"admin": school["admin"], "teacher": school["teacher"], "parent": school["parent"]}[role]
    token = create_access_token(user.id, user.tenant_id, user.role, f"{user.first_name} {user.last_name}")
    cookies = {"access_token": token}
    if child is not None:
        cookies[SELECTED_CHILD_COOKIE] = str(child.id)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", cookies=cookies,
    ) as client:
        return await client.get(path)


def _fixed_term(monkeypatch, start: date, end: date):
    """Pin "this term" for both the dashboard and the attendance page."""
    async def fake(_db, _tenant, _today):
        return start, end, "Term 3 (this term)"
    monkeypatch.setattr(pds, "term_range", fake)
    monkeypatch.setattr(att_svc, "term_range", fake)


async def _dashboard(db, school):
    """Build the dashboard on the test session, then end its transaction:
    the WP6 fixture's teardown rollback would otherwise expire its rows."""
    pd = await pds.build_parent_dashboard(db, school["parent"].id, school["tenant"].id)
    await db.commit()
    return pd


async def _mark(db, school, student, cls, statuses):
    """One record per day going back from yesterday (today is already
    marked for Leo/Lara by the fixture)."""
    for i, status in enumerate(statuses, start=1):
        db.add(AttendanceRecord(
            id=uuid.uuid4(), tenant_id=school["tenant"].id, student_id=student.id,
            class_id=cls.id, date=date.today() - timedelta(days=i), status=status,
            recorded_by=school["teacher"].id,
        ))
    await db.commit()


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

class TestWording:
    def test_in_school_text(self):
        assert in_school_text(2, 2, 1) == "In school 2 of 2 days · 1 late"
        assert in_school_text(21, 30) == "In school 21 of 30 days"
        assert in_school_text(1, 1) == "In school 1 of 1 day"

    def test_rate_counts_late_as_in_school(self):
        assert att_svc.attendance_rate(7, 2, 10) == 90.0
        assert att_svc.attendance_rate(0, 0, 0) == 0
        assert att_svc.attendance_rate(2, 0, 3) == 66.7


def _cal(year: int) -> Calendar:
    return Calendar(country_code="ZW", year=year, terms=(
        Term(1, "Term 1", date(year, 1, 13), date(year, 4, 2)),
        Term(2, "Term 2", date(year, 5, 5), date(year, 8, 7)),
        Term(3, "Term 3", date(year, 9, 8), date(year, 12, 4)),
    ), holidays=())


def _row(d: date, *, rtype="REPORT_CARD", freq="TERMLY", sid="s1", tid="t1"):
    return {"id": uuid.uuid4(), "report_date": d, "report_type": rtype,
            "template_frequency": freq, "student_id": sid, "template_id": tid}


class TestTermLabelRule:
    def test_inside_a_term(self):
        r = _row(date(2026, 6, 1))
        label = resolve_term_labels([r], {2026: _cal(2026)})[r["id"]]
        assert (str(label), label.title, label.is_term) == ("Term 2 2026", "Term 2 · 2026", True)

    def test_within_six_weeks_after_term_end_is_that_term(self):
        r = _row(date(2026, 8, 15))  # Term 2 ended 7 Aug
        assert str(resolve_term_labels([r], {2026: _cal(2026)})[r["id"]]) == "Term 2 2026"
        two_terms = Calendar("ZW", 2026, _cal(2026).terms[:2], ())
        edge = _row(date(2026, 8, 7) + END_OF_TERM_GRACE, freq=None)
        past = _row(date(2026, 8, 8) + END_OF_TERM_GRACE, freq=None)
        out = resolve_term_labels([edge, past], {2026: two_terms})
        assert str(out[edge["id"]]) == "Term 2 2026"
        assert str(out[past["id"]]) == "September 2026"

    def test_past_grace_non_termly_falls_back_to_month(self):
        cal = Calendar("ZW", 2026, (Term(1, "Term 1", date(2026, 1, 13), date(2026, 4, 2)),), ())
        r = _row(date(2026, 6, 30), freq=None)  # 12+ weeks after Term 1
        label = resolve_term_labels([r], {2026: cal})[r["id"]]
        assert (str(label), label.is_term) == ("June 2026", False)

    def test_school_terms_when_no_calendar(self):
        terms = [AcademicTerm.from_dict({"id": "t2", "number": 2, "year": 2025, "label": "Term 2 2025",
                                         "start": "2025-05-06", "end": "2025-08-08"})]
        r = _row(date(2025, 9, 1), freq=None)  # within 6 weeks after
        label = resolve_term_labels([r], {2025: None}, terms)[r["id"]]
        assert (label.name, label.year, label.source) == ("Term 2", 2025, "school")

    def test_termly_ordinal_by_order_within_year_per_child(self):
        a, b, c = _row(date(2025, 4, 1)), _row(date(2025, 8, 1)), _row(date(2025, 12, 1))
        other_child = _row(date(2025, 12, 1), sid="s2")
        out = resolve_term_labels([c, a, other_child, b], {2025: None})
        assert [str(out[x["id"]]) for x in (a, b, c)] == ["Term 1 2025", "Term 2 2025", "Term 3 2025"]
        assert str(out[other_child["id"]]) == "Term 1 2025"
        assert out[a["id"]].source == "ordinal"

    def test_daily_reports_get_no_label(self):
        r = _row(date(2026, 6, 1), rtype="DAILY_ACTIVITY", freq="DAILY")
        assert resolve_term_labels([r], {2026: _cal(2026)}) == {}


# ---------------------------------------------------------------------------
# N-03 attendance concern card
# ---------------------------------------------------------------------------

class TestAttendanceConcern:
    async def test_below_90_shows_card_only_for_that_child(self, db: AsyncSession, school, monkeypatch):
        _fixed_term(monkeypatch, date.today() - timedelta(days=30), date.today())
        # Leo: today PRESENT (fixture) + 7 present, 1 late, 1 absent → 9/10 = 90%.
        await _mark(db, school, school["leo"], school["lions"],
                    ["PRESENT"] * 7 + ["LATE", "ABSENT"])
        # Tia: 7 present, 3 absent → 70%.
        await _mark(db, school, school["tia"], school["tigers"], ["PRESENT"] * 7 + ["ABSENT"] * 3)
        # Other family's Lara: today ABSENT (fixture) → 0%, never Pam's concern.

        pd = await _dashboard(db, school)
        cards = [i for i in pd.needs_attention if i.kind == "attendance_concern"]
        assert [c.title for c in cards] == ["Tia has missed 3 days this term (70%)"]
        assert cards[0].primary_label == "See attendance"
        assert cards[0].primary_url == f"/attendance/student/{school['tia'].id}?period=term"
        assert cards[0].urgency == "info"
        assert "Lara" not in " ".join(i.title for i in pd.needs_attention)

        html = (await _html(school, "parent", "/dashboard")).text
        assert "Tia has missed 3 days this term (70%)" in html
        assert "Leo has missed" not in html

    async def test_same_rate_as_attendance_page(self, db: AsyncSession, school, monkeypatch):
        _fixed_term(monkeypatch, date.today() - timedelta(days=30), date.today())
        await _mark(db, school, school["tia"], school["tigers"], ["PRESENT"] * 7 + ["ABSENT"] * 3)
        html = (await _html(school, "parent", f"/attendance/student/{school['tia'].id}?period=term")).text
        assert "In school 7 of 10 days" in html
        assert "70.0%" in html

    async def test_90_or_more_shows_nothing(self, db: AsyncSession, school, monkeypatch):
        _fixed_term(monkeypatch, date.today() - timedelta(days=30), date.today())
        await _mark(db, school, school["tia"], school["tigers"], ["PRESENT"] * 9 + ["ABSENT"])
        pd = await _dashboard(db, school)
        assert [i for i in pd.needs_attention if i.kind == "attendance_concern"] == []

    async def test_days_outside_the_term_do_not_count(self, db: AsyncSession, school, monkeypatch):
        _fixed_term(monkeypatch, date.today() - timedelta(days=2), date.today())
        await _mark(db, school, school["tia"], school["tigers"], ["PRESENT", "PRESENT"] + ["ABSENT"] * 5)
        pd = await _dashboard(db, school)
        assert [i for i in pd.needs_attention if i.kind == "attendance_concern"] == []


# ---------------------------------------------------------------------------
# N-02 + compose role
# ---------------------------------------------------------------------------

class TestContactTheSchool:
    async def _no_teacher_for_tia(self, db, school):
        school["other_teacher"].is_active = False  # Tom teaches only Tigers
        school["tenant"].phone = "+263 77 123 4567"
        school["tenant"].email = "office@wp6.test"
        await db.commit()

    async def _office_inbox_off(self, db, school):
        """N-02's call/email fallback is what parents see when the school
        has switched the office inbox (Contact the school) off."""
        tenant = school["tenant"]
        tenant.settings = {**(tenant.settings or {}), "contact_school": {"enabled": False}}
        await db.commit()

    async def test_dashboard_tile_message_when_teacher(self, school):
        html = (await _html(school, "parent", "/dashboard", child=school["leo"])).text
        assert f"/messages/compose?student_id={school['leo'].id}" in html
        assert "Message the teacher" in html
        assert "Talk to the teacher" in html

    async def test_dashboard_tile_message_school_without_teacher(self, db: AsyncSession, school):
        """P-DASH-06 acceptance 6: no class teacher → "Message the school"."""
        await self._no_teacher_for_tia(db, school)
        html = (await _html(school, "parent", "/dashboard", child=school["tia"])).text
        assert "Talk to the teacher" not in html
        assert "Message the school" in html
        assert f"/messages/compose?student_id={school['tia'].id}&amp;to=school" in html

    async def test_dashboard_tile_contact_school_without_teacher(self, db: AsyncSession, school):
        await self._no_teacher_for_tia(db, school)
        await self._office_inbox_off(db, school)
        html = (await _html(school, "parent", "/dashboard", child=school["tia"])).text
        assert "Talk to the teacher" not in html
        assert 'href="tel:+263 77 123 4567"' in html
        assert "Contact the school" in html
        assert f"/messages/compose?student_id={school['tia'].id}" not in html

    async def test_compose_without_teacher_offers_school_office(self, db: AsyncSession, school):
        await self._no_teacher_for_tia(db, school)
        html = (await _html(school, "parent", f"/messages/compose?student_id={school['tia'].id}")).text
        assert 'id="to-school"' in html and 'id="topic-block"' in html
        assert "data-disable-when-no-recipient>Send" not in html

    async def test_compose_without_teacher_disables_send_and_shows_office(self, db: AsyncSession, school):
        await self._no_teacher_for_tia(db, school)
        await self._office_inbox_off(db, school)
        html = (await _html(school, "parent", f"/messages/compose?student_id={school['tia'].id}")).text
        assert 'id="to-school"' not in html
        assert "data-disable-when-no-recipient>Send" in html
        assert 'href="tel:+263 77 123 4567"' in html
        assert 'href="mailto:office@wp6.test"' in html
        data = json.loads(re.search(r"const recipientData = (\[.*?\]);", html, re.S).group(1))
        tia = next(d for d in data if d["student_id"] == str(school["tia"].id))
        assert tia["recipients"] == []

    async def test_compose_shows_teacher_role(self, school):
        html = (await _html(school, "parent", f"/messages/compose?student_id={school['leo'].id}")).text
        data = json.loads(re.search(r"const recipientData = (\[.*?\]);", html, re.S).group(1))
        leo = next(d for d in data if d["student_id"] == str(school["leo"].id))
        assert [r["label"] for r in leo["recipients"]] == ["Tess Lions · Lions WP6 class teacher"]

    async def test_staff_compose_unchanged(self, school):
        html = (await _html(school, "teacher", "/messages/compose")).text
        assert "data-disable-when-no-recipient>Send" not in html
        assert "Manage students" in html


# ---------------------------------------------------------------------------
# N-04, N-08, N-09 on pages
# ---------------------------------------------------------------------------

class TestAttendancePage:
    async def test_parent_has_report_absence_button_and_modal(self, school):
        html = (await _html(school, "parent", f"/attendance/student/{school['leo'].id}")).text
        assert 'id="report-absence-btn"' in html
        assert 'id="absence-modal"' in html
        assert "function reportAbsence" in html

    async def test_staff_page_has_no_absence_button(self, school):
        html = (await _html(school, "admin", f"/attendance/student/{school['leo'].id}")).text
        assert 'id="report-absence-btn"' not in html
        assert 'id="absence-modal"' not in html

    async def test_dashboard_keeps_absence_modal_and_week_wording(self, school):
        html = (await _html(school, "parent", "/dashboard", child=school["leo"])).text
        assert 'id="absence-modal"' in html
        assert "In school 1 of 1 day" in html
        assert "Present 1 of" not in html
        assert "not marked" not in html  # N-09 wording is "no register"
        assert 'id="day-dots-legend"' in html


# ---------------------------------------------------------------------------
# N-07 term in list title + card; N-10 events
# ---------------------------------------------------------------------------

class TestReportTerms:
    async def test_list_title_leads_with_term(self, school):
        html = (await _html(school, "parent", f"/reports?child_id={school['leo'].id}")).text
        assert re.search(r"Term [^<·]+ · \d{4}", html), "term title missing"
        assert "WP6 Term Report" in html

    async def test_report_card_info_grid_shows_term(self, db: AsyncSession, school):
        from sqlalchemy import select

        from app.models import DailyReport
        rep = (await db.execute(select(DailyReport.id).where(
            DailyReport.student_id == school["leo"].id))).scalar_one()
        await db.commit()  # end the read transaction (see _dashboard)
        html = (await _html(school, "parent", f"/reports/{rep}")).text
        assert re.search(r'tracking-wider">Term</p>\s*<p[^>]*>Term ', html), "card has no term"


class TestEventsPage:
    async def test_parent_empty_state_without_whatsapp(self, db: AsyncSession, school):
        html = (await _html(school, "parent", "/events")).text
        assert "notified by email when the school schedules one" in html
        assert "email and WhatsApp when" not in html
        assert "Loading events…" not in html and "animate-pulse" in html

    async def test_parent_empty_state_with_whatsapp(self, db: AsyncSession, school):
        t = school["tenant"]
        t.settings = {**t.settings, "features": {**t.settings.get("features", {}), "whatsapp_enabled": True}}
        await db.commit()
        html = (await _html(school, "parent", "/events")).text
        assert "notified by email and WhatsApp when" in html


class TestQueryBudget:
    async def test_concern_check_does_not_grow_per_child(self, db: AsyncSession, school):
        from app.models import ParentStudent
        from tests.test_api.test_route_speed_wp6 import _get, _student

        _, before = await _get(school, "parent", "/dashboard")
        tid = school["tenant"].id
        extra = [_student(tid, f"Sib{i}", "Parentkid", school["lions"].id) for i in range(3)]
        db.add_all(extra)
        await db.flush()
        for s in extra:
            db.add(ParentStudent(id=uuid.uuid4(), parent_id=school["parent"].id, student_id=s.id,
                                 relationship_type="PARENT", is_primary=False))
            db.add(AttendanceRecord(id=uuid.uuid4(), tenant_id=tid, student_id=s.id,
                                    class_id=school["lions"].id, date=date.today(), status="ABSENT",
                                    recorded_by=school["teacher"].id))
        await db.commit()
        resp, after = await _get(school, "parent", "/dashboard")
        assert "Sib0 has missed" in resp.text  # the new children are flagged...
        assert after <= before, f"{before} -> {after} queries with 3 more children"  # ...in one query
