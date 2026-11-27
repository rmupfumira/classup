"""WP7 (detail pages) — query budgets and unchanged content.

Detail pages loaded their objects with the models' ``lazy="selectin"``
graphs: one Student pulled its class -> grade level / grading system /
teachers and its parents, and the class detail page ran one
class_subject_teachers query per subject. On the demo school the teacher
class page ran 64 statements, student / report pages ~30.

For each route this file pins a query budget (warm request, Server-Timing),
that the count does not grow with more students / subjects (no N+1), and
the content + role scoping each role sees.

Reuses the WP6 ``school`` fixture (Lions: teacher Tess, Tigers: teacher Tom,
parent Pam with Leo in Lions and Tia in Tigers, another family).
"""

from __future__ import annotations

import uuid
from datetime import date

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AttendanceRecord, DailyReport, ParentStudent
from app.models.academic import ClassSubject, ClassSubjectTeacher, Subject
from app.models.exam import Exam, ExamSubject
from app.models.user import Role
from tests.test_api.test_route_speed_wp6 import _get, _student, _user, school  # noqa: F401

# Budgets: today's warm count on the fixture school + 2. Before WP7 the
# demo school ran 64 (teacher class), ~30 (student / report pages).
BUDGET = {
    ("admin", "class"): 9,
    ("teacher", "class"): 12,
    ("admin", "student"): 17,
    ("teacher", "student"): 19,
    ("parent", "student"): 25,
    ("admin", "student_edit"): 8,
    ("teacher", "student_edit"): 11,
    ("admin", "report"): 15,
    ("teacher", "report"): 17,
    ("parent", "report"): 16,
    ("admin", "report_edit"): 13,
    ("teacher", "report_edit"): 16,
    ("admin", "attendance_history"): 13,
    ("teacher", "attendance_history"): 13,
    ("admin", "exams"): 12,
    ("teacher", "exams"): 12,
    ("admin", "api_class_students"): 5,
    ("teacher", "api_class_students"): 5,
    ("admin", "api_attendance"): 7,
    ("teacher", "api_attendance"): 7,
}


@pytest_asyncio.fixture
async def wp7(db: AsyncSession, school):  # noqa: F811
    """WP6 school + exams turned on, three subjects on Lions (one with a
    subject teacher), an exam and the ids of Lions' reports."""
    tenant = school["tenant"]
    tenant.settings = {
        **(tenant.settings or {}),
        "features": {**((tenant.settings or {}).get("features") or {}),
                     "exam_management": True},
    }
    lions = school["lions"]
    subjects = [
        Subject(id=uuid.uuid4(), tenant_id=tenant.id, name=f"WP7 Subject {i}",
                code=f"W7S{i}", default_total_marks=100, is_active=True)
        for i in range(3)
    ]
    db.add_all(subjects)
    await db.flush()
    db.add_all([
        ClassSubject(id=uuid.uuid4(), class_id=lions.id, subject_id=s.id, display_order=i)
        for i, s in enumerate(subjects)
    ])
    db.add(ClassSubjectTeacher(id=uuid.uuid4(), class_id=lions.id, subject_id=subjects[0].id,
                               teacher_id=school["teacher"].id))
    exam = Exam(id=uuid.uuid4(), tenant_id=tenant.id, class_id=lions.id,
                name="WP7 Midterm", academic_year=str(date.today().year), term=1)
    db.add(exam)
    await db.flush()
    db.add(ExamSubject(id=uuid.uuid4(), tenant_id=tenant.id, exam_id=exam.id,
                       subject_id=subjects[0].id, total_marks=100))
    reports = {
        r.student_id: r.id for r in (await db.execute(
            select(DailyReport).where(DailyReport.tenant_id == tenant.id)
        )).scalars().all()
    }
    # Commit last so no transaction is left open (the WP6 teardown's
    # rollback would otherwise expire its objects).
    await db.commit()
    return {**school, "subjects": subjects, "exam": exam,
            "leo_report": reports[school["leo"].id],
            "lara_report": reports[school["lara"].id],
            "toby_report": reports[school["toby"].id]}


def _path(d, role: str, key: str) -> str:
    lions = d["lions"].id
    # Teachers / admins edit Lara's DRAFT report; the parent views Leo's.
    report = d["leo_report"] if role == "parent" else d["lara_report"]
    return {
        "class": f"/classes/{lions}",
        "student": f"/students/{d['leo'].id}",
        "student_edit": f"/students/{d['leo'].id}/edit",
        "report": f"/reports/{report}",
        "report_edit": f"/reports/{d['lara_report']}/edit",
        "attendance_history": "/attendance/history",
        "exams": "/exams",
        "api_class_students": f"/api/v1/classes/{lions}/students",
        "api_attendance": "/api/v1/attendance",
    }[key]


class TestQueryBudgets:
    @pytest.mark.parametrize("role,key", sorted(BUDGET))
    async def test_route_within_budget(self, wp7, role: str, key: str):
        path = _path(wp7, role, key)
        resp, queries = await _get(wp7, role, path)
        assert resp.status_code == 200, (role, path, resp.status_code)
        assert queries <= BUDGET[(role, key)], (
            f"{role} {path}: {queries} queries > budget {BUDGET[(role, key)]}"
        )

    @pytest.mark.parametrize("role,key", [
        ("admin", "class"), ("teacher", "class"), ("admin", "student"),
        ("teacher", "student"), ("parent", "student"), ("admin", "report"),
        ("teacher", "report_edit"), ("admin", "attendance_history"),
        ("teacher", "attendance_history"), ("admin", "exams"),
        ("teacher", "api_class_students"), ("admin", "api_attendance"),
    ])
    async def test_queries_do_not_grow(self, db: AsyncSession, wp7, role: str, key: str):
        path = _path(wp7, role, key)
        _, before = await _get(wp7, role, path)
        tid, lions = wp7["tenant"].id, wp7["lions"]
        extra = [_student(tid, f"Extra{i}", "Pupil", lions.id) for i in range(5)]
        more_subjects = [
            Subject(id=uuid.uuid4(), tenant_id=tid, name=f"WP7 Extra {i}",
                    code=f"W7X{i}", default_total_marks=100, is_active=True)
            for i in range(4)
        ]
        extra_teacher = _user(tid, "Xena", "Extra", Role.TEACHER.value)
        db.add_all([*extra, *more_subjects, extra_teacher])
        await db.flush()
        for s in extra:
            db.add(AttendanceRecord(id=uuid.uuid4(), tenant_id=tid, student_id=s.id,
                                    class_id=lions.id, date=date.today(), status="PRESENT",
                                    recorded_by=wp7["teacher"].id))
            db.add(ParentStudent(id=uuid.uuid4(), parent_id=wp7["other_parent"].id,
                                 student_id=s.id, relationship_type="PARENT", is_primary=False))
        for i, sub in enumerate(more_subjects):
            db.add(ClassSubject(id=uuid.uuid4(), class_id=lions.id, subject_id=sub.id,
                                display_order=10 + i))
            db.add(ClassSubjectTeacher(id=uuid.uuid4(), class_id=lions.id, subject_id=sub.id,
                                       teacher_id=extra_teacher.id))
        # Leo gets a second parent link (parents list on his page).
        db.add(ParentStudent(id=uuid.uuid4(), parent_id=wp7["other_parent"].id,
                             student_id=wp7["leo"].id, relationship_type="GUARDIAN",
                             is_primary=False))
        await db.commit()
        _, after = await _get(wp7, role, path)
        assert after <= before, f"{role} {path}: {before} -> {after} queries with more rows"


class TestClassDetail:
    async def test_admin_sees_class_and_teacher(self, wp7):
        resp, _ = await _get(wp7, "admin", _path(wp7, "admin", "class"), warm=False)
        assert resp.status_code == 200
        html = resp.text
        assert "Lions WP6" in html
        assert "Tess Lions" in html
        assert '<span id="hdr-student-count">2</span>' in html  # Leo + Lara

    async def test_teacher_opens_own_class(self, wp7):
        resp, _ = await _get(wp7, "teacher", f"/classes/{wp7['lions'].id}", warm=False)
        assert resp.status_code == 200 and "Lions WP6" in resp.text

    async def test_teacher_cannot_open_other_teachers_class(self, wp7):
        resp, _ = await _get(wp7, "teacher", f"/classes/{wp7['tigers'].id}", warm=False)
        assert resp.status_code == 404
        assert "Toby" not in resp.text

    async def test_teacher_cannot_list_other_class_students(self, wp7):
        resp, _ = await _get(wp7, "teacher", f"/api/v1/classes/{wp7['tigers'].id}/students",
                             warm=False)
        assert resp.status_code == 404

    async def test_api_class_students(self, wp7):
        resp, _ = await _get(wp7, "teacher", _path(wp7, "teacher", "api_class_students"),
                             warm=False)
        names = sorted(s["first_name"] for s in resp.json()["data"])
        assert names == ["Lara", "Leo"]


class TestStudentDetail:
    async def test_staff_see_class_parents_and_subjects(self, wp7):
        for role in ("admin", "teacher"):
            resp, _ = await _get(wp7, role, _path(wp7, role, "student"), warm=False)
            assert resp.status_code == 200, role
            html = resp.text
            assert "Leo" in html and "Parentkid" in html
            assert "Lions WP6" in html
            assert "Pam" in html and wp7["parent"].email in html
            assert "WP7 Subject 0" in html and "WP7 Subject 2" in html

    async def test_teacher_cannot_open_other_class_student(self, wp7):
        resp, _ = await _get(wp7, "teacher", f"/students/{wp7['toby'].id}", warm=False)
        assert resp.status_code == 404

    async def test_parent_sees_own_child_only(self, wp7):
        resp, _ = await _get(wp7, "parent", f"/students/{wp7['leo'].id}", warm=False)
        assert resp.status_code == 200
        assert "Leo" in resp.text and "Lions WP6" in resp.text
        other, _ = await _get(wp7, "parent", f"/students/{wp7['lara'].id}", warm=False)
        assert other.status_code in (403, 404)

    async def test_edit_form_lists_classes(self, wp7):
        resp, _ = await _get(wp7, "admin", _path(wp7, "admin", "student_edit"), warm=False)
        assert resp.status_code == 200
        html = resp.text
        assert "Lions WP6" in html and "Tigers WP6" in html
        assert 'value="Leo"' in html


class TestReportDetail:
    async def test_staff_view_and_edit(self, wp7):
        for role in ("admin", "teacher"):
            for key in ("report", "report_edit"):
                resp, _ = await _get(wp7, role, _path(wp7, role, key), warm=False)
                assert resp.status_code == 200, (role, key)
                assert "Lara" in resp.text and "WP6 Term Report" in resp.text, (role, key)

    async def test_teacher_cannot_open_other_class_report(self, wp7):
        resp, _ = await _get(wp7, "teacher", f"/reports/{wp7['toby_report']}", warm=False)
        assert resp.status_code == 302 and resp.headers["location"] == "/reports"

    async def test_parent_sees_own_child_report_only(self, wp7):
        resp, _ = await _get(wp7, "parent", f"/reports/{wp7['leo_report']}", warm=False)
        assert resp.status_code == 200 and "Leo" in resp.text
        other, _ = await _get(wp7, "parent", f"/reports/{wp7['toby_report']}", warm=False)
        assert other.status_code == 302


class TestAttendanceHistory:
    async def test_teacher_sees_own_class_records(self, wp7):
        html = (await _get(wp7, "teacher", "/attendance/history", warm=False))[0].text
        assert "Leo" in html and "Lara" in html and "Lions WP6" in html
        assert "Tigers WP6" not in html

    async def test_admin_filter_lists_all_classes(self, wp7):
        html = (await _get(wp7, "admin", "/attendance/history", warm=False))[0].text
        assert "Lions WP6" in html and "Tigers WP6" in html and "Leo" in html

    async def test_api_names(self, wp7):
        resp, _ = await _get(wp7, "admin", "/api/v1/attendance", warm=False)
        rows = resp.json()["data"]
        assert {r["student_name"] for r in rows} == {"Leo Parentkid", "Lara Lionsonly"}
        assert {r["class_name"] for r in rows} == {"Lions WP6"}
        assert {r["recorded_by_name"] for r in rows} == {"Tess Lions"}


class TestExams:
    async def test_exam_list(self, wp7):
        for role in ("admin", "teacher"):
            resp, _ = await _get(wp7, role, "/exams", warm=False)
            assert resp.status_code == 200, role
            assert "WP7 Midterm" in resp.text and "Lions WP6" in resp.text, role
            assert "1 paper" in resp.text, role
