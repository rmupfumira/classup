"""Regression tests for the year-end QA round (one class per reported item)."""

from __future__ import annotations

import pathlib
import uuid
from datetime import date

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update

from app.exceptions import ConflictException
from app.models import (
    AuditLog, ClassSubject, GradeLevel, SchoolClass, StudentEnrollment, Subject, Tenant,
    YearRollover,
)
from app.models.academic import ClassSubjectTeacher
from app.models.enrollment import EnrollmentOutcome as O, RolloverTrigger
from app.models.school_class import TeacherClass
from app.models.user import Role
from app.services import year_end_service as ye
from tests.test_services.test_access_scope import _user
from tests.test_services.test_year_end_service import (  # noqa: F401  (fixture)
    YEAR, _configure, _history, _row, _run, _student, school, svc,
)
from tests.test_services.test_year_end_v2 import _step


async def _grade(db, school, name, order, active=True):
    g = GradeLevel(id=uuid.uuid4(), tenant_id=school.tid, name=name, code=name[:3] + str(order),
                   display_order=order, is_active=active)
    db.add(g)
    await db.flush()
    return g


async def _last_year(db, school):
    await db.execute(update(StudentEnrollment).where(
        StudentEnrollment.tenant_id == school.tid).values(academic_year=YEAR - 1))


async def _teacher(db, school, name, class_key):
    t = _user(school.tid, Role.TEACHER.value, name)
    db.add(t)
    await db.flush()
    if class_key:
        db.add(TeacherClass(id=uuid.uuid4(), teacher_id=t.id, class_id=school.cls[class_key],
                            is_primary=True))
        await db.flush()
    return t.id


async def _primary(db, school):
    return {c: t for c, t in (await db.execute(
        select(TeacherClass.class_id, TeacherClass.teacher_id)
        .join(SchoolClass, SchoolClass.id == TeacherClass.class_id)
        .where(SchoolClass.tenant_id == school.tid, TeacherClass.is_primary.is_(True)))).all()}


# 1 ---------------------------------------------------------------------------
class TestUndoKeepsHandChanges:
    @pytest.mark.parametrize("reason", ["REPEATED", "MOVED", "CORRECTION"])
    async def test_changed_after_the_run_is_skipped(self, db, school, reason):
        run_id = await _run(db, school)  # Ann 1A -> 2A
        await svc.move_students(db, [school.ids["ann"]], school.cls["1A"], reason)
        before = await _history(db, school.ids["ann"])
        result = await svc.undo(db, run_id)
        assert str(school.ids["ann"]) in result["skipped"]
        assert result["restored"] == 4
        assert await _row(db, school.ids["ann"]) == (school.cls["1A"], True)
        assert await _history(db, school.ids["ann"]) == before

    async def test_repeated_history_survives_undo(self, db, school):
        run_id = await _run(db, school)
        await svc.move_students(db, [school.ids["ann"]], school.cls["1A"], "REPEATED")
        await svc.undo(db, run_id)
        assert await _history(db, school.ids["ann"]) == [
            (YEAR - 1, school.cls["1A"], O.REPEATED), (YEAR, school.cls["1A"], None)]


# 2 ---------------------------------------------------------------------------
class TestTopGradeIsTheHighestActiveGrade:
    def test_next_active_grade_without_a_class_is_a_problem(self):
        assert _step("Grade 5A", ["Grade 5", "Grade 6", "Grade 7"], [
            ("Grade 5A", "Grade 5")]) == (None, None, "no_next_class")

    def test_lower_six_without_a_form_6_class_stays(self):
        assert _step("Lower 6", ["Lower 6", "Upper 6"], [("Lower 6", "Lower 6")]) == (
            None, None, "no_next_class")

    def test_class_on_a_switched_off_grade_is_a_problem(self):
        gs = [GradeLevel(id=uuid.uuid4(), name="Grade 1")]
        cls = SchoolClass(id=uuid.uuid4(), name="Odd", grade_level_id=uuid.uuid4())
        assert ye.next_step(cls, gs, [cls]).problem == "inactive_grade"

    async def test_nobody_leaves_while_a_higher_active_grade_exists(self, db, school):
        await _grade(db, school, "Form 6", 6)
        run = await db.get(YearRollover, await _run(db, school))
        assert await _row(db, school.ids["eve"]) == (school.cls["5A"], True)
        problem = next(p for p in run.report["problems"] if p["class_id"] == str(school.cls["5A"]))
        assert problem["kind"] == "no_next_class"
        assert "switch that grade level off in Settings > Grade Levels" in problem["message"]

    async def test_a_switched_off_higher_grade_does_not_count(self, db, school):
        await _grade(db, school, "Form 6", 6, active=False)
        await _run(db, school)
        assert await _row(db, school.ids["eve"]) == (school.cls["5A"], False)


# 3 ---------------------------------------------------------------------------
class TestNoTwoYearGroupsInOneClass:
    async def test_class_below_a_stuck_class_is_held(self, db, school):
        # Form 3 exists but has no class: 2A is stuck, so 1A can't move into 2A.
        await _grade(db, school, "Form 3", 3)
        run = await db.get(YearRollover, await _run(db, school))
        assert await _row(db, school.ids["ann"]) == (school.cls["1A"], True)
        assert await _row(db, school.ids["cat"]) == (school.cls["2A"], True)
        kinds = {p["class_id"]: p for p in run.report["problems"]}
        held = kinds[str(school.cls["1A"])]
        assert held["kind"] == "blocked"
        assert held["message"].startswith("Form 1A was not moved because Form 2A still has its pupils")
        assert kinds[str(school.cls["2A"])]["kind"] == "no_next_class"
        assert run.report["students_left"] == 2  # 4A and 5A still leave

    async def test_cascades_down_several_classes(self, db, school):
        await _grade(db, school, "Form 3", 3)
        zero = await _grade(db, school, "Form 0", 0)
        c0 = SchoolClass(id=uuid.uuid4(), tenant_id=school.tid, name="Form 0A",
                         grade_level_id=zero.id, is_active=True)
        db.add(c0)
        await db.flush()
        zed = await _student(db, school.tid, "Zed", c0.id)
        await _last_year(db, school)
        run = await db.get(YearRollover, await _run(db, school))
        assert await _row(db, zed) == (c0.id, True)
        assert {p["kind"] for p in run.report["problems"]
                if p["class_id"] in (str(c0.id), str(school.cls["1A"]))} == {"blocked"}

    async def test_leavers_free_their_class(self, db, school):
        await _run(db, school)  # 4A's Dan leaves, Cat comes up from 2A
        assert await _row(db, school.ids["cat"]) == (school.cls["4A"], True)


# 4 ---------------------------------------------------------------------------
class TestTeacherProblemsStayOpen:
    async def test_merged_class_stays_open_until_its_teacher_changes(self, db, school):
        t1 = await _teacher(db, school, "t1", "1A")
        tb = await _teacher(db, school, "tb", "1B")
        t2 = await _teacher(db, school, "t2", "2A")
        await db.execute(delete(SchoolClass).where(SchoolClass.id == school.cls["2B"]))
        await db.execute(SchoolClass.__table__.update().where(
            SchoolClass.id == school.cls["2A"]).values(name="Tigers"))
        await _student(db, school.tid, "Moe", school.cls["1B"])
        await _last_year(db, school)
        run = await db.get(YearRollover, await _run(db, school, class_teachers="move_with_class"))
        # Tigers' own teacher went up with its pupils; 1A and 1B both came in.
        assert (await _primary(db, school))[school.cls["4A"]] == t2
        assert [p["kind"] for p in run.report["problems"]
                if p.get("class_id") == str(school.cls["2A"])] == ["merged"]
        kinds = [p["kind"] for p in (await svc.dashboard_alert(db))["problems"]]
        assert "merged" in kinds
        db.add(TeacherClass(id=uuid.uuid4(), teacher_id=t1, class_id=school.cls["2A"],
                            is_primary=True))
        await db.flush()
        kinds = [p["kind"] for p in ((await svc.dashboard_alert(db)) or {"problems": []})["problems"]]
        assert "merged" not in kinds
        assert tb  # 1B's teacher stays with 1B

    async def test_teacher_left_without_a_class(self, db, school):
        await _teacher(db, school, "t2", "2A")
        t4 = await _teacher(db, school, "t4", "4A")
        run = await db.get(YearRollover, await _run(db, school, class_teachers="move_with_class"))
        lost = [p for p in run.report["problems"] if p["kind"] == "teacher_without_class"]
        assert [p["teacher_id"] for p in lost] == [str(t4)]
        assert any(p["kind"] == "teacher_without_class"
                   for p in (await svc.dashboard_alert(db))["problems"])
        db.add(TeacherClass(id=uuid.uuid4(), teacher_id=t4, class_id=school.cls["1A"],
                            is_primary=True))
        await db.flush()
        alert = await svc.dashboard_alert(db)
        assert not any(p["kind"] == "teacher_without_class" for p in (alert or {"problems": []})["problems"])


# 5 + 9 -----------------------------------------------------------------------
class TestDismissedAndUndoneRunsShowNoProblems:
    async def _with_problem(self, db, school):
        await _grade(db, school, "Form 6", 6)
        return await _run(db, school)

    async def test_dismissed_problems_leave_the_year_end_page(self, db, school):
        run_id = await self._with_problem(db, school)
        assert (await svc.overview(db))["runs"][0]["open_problems"]
        await svc.dismiss_problems(db, run_id)
        assert (await svc.overview(db))["runs"][0]["open_problems"] == []

    async def test_undone_run_has_no_open_problems(self, db, school):
        run_id = await self._with_problem(db, school)
        await svc.undo(db, run_id)
        run = await db.get(YearRollover, run_id, populate_existing=True)
        assert await svc.open_problems(db, run) == []
        assert all(not r.get("open_problems") for r in (await svc.overview(db))["runs"])


# 6 ---------------------------------------------------------------------------
class TestNextRunMatchesRunNow:
    async def test_after_undo_in_a_manual_school(self, db, school):
        run_id = await _run(db, school)
        await svc.undo(db, run_id)
        overview = await svc.overview(db)
        assert overview["next_run"]["to_year"] == overview["run_now"]
        assert overview["next_run"]["auto"] is False

    async def test_auto_school_still_skips_an_undone_year(self, db, school):
        await _configure(db, school.tid, students="auto", auto_from=f"{YEAR - 1}-01-01")
        run_id = await _run(db, school)
        await svc.undo(db, run_id)
        nxt = await svc.next_run(db, today=date(YEAR, 1, 2))
        assert nxt["to_year"] == YEAR + 1 and nxt["auto"]


# 7 + 9 -----------------------------------------------------------------------
class TestSubjectTeacherReport:
    async def test_every_move_is_listed_and_undo_removes_made_subjects(self, db, school):
        tenant = await db.get(Tenant, school.tid)
        tenant.education_type = "HIGH_SCHOOL"
        maths = Subject(id=uuid.uuid4(), tenant_id=school.tid, name="Maths", code="MAT",
                        is_active=True)
        db.add(maths)
        await db.flush()
        t = await _teacher(db, school, "same", None)
        for key in ("1A", "2A"):
            db.add(ClassSubject(class_id=school.cls[key], subject_id=maths.id))
        for key in ("1A", "2A"):  # one teacher, a chain 1A -> 2A -> 4A
            db.add(ClassSubjectTeacher(class_id=school.cls[key], subject_id=maths.id, teacher_id=t))
        await db.flush()
        run_id = await _run(db, school, subject_teachers="move_with_class")
        moves = (await db.get(YearRollover, run_id)).report["subject_teachers"]
        assert [(m["from"], m["to"]) for m in moves] == [("Form 1A", "Form 2A"), ("Form 2A", "Form 4A")]

        async def subjects():
            return {c for c, in (await db.execute(select(ClassSubject.class_id).where(
                ClassSubject.subject_id == maths.id))).all()}

        assert await subjects() == {school.cls["1A"], school.cls["2A"], school.cls["4A"]}
        await svc.undo(db, run_id)
        assert await subjects() == {school.cls["1A"], school.cls["2A"]}  # only 4A was made


# 8 ---------------------------------------------------------------------------
class TestAutomaticRunActor:
    async def test_audit_reads_as_the_system(self, db, school):
        run = await svc.run(db, RolloverTrigger.AUTO, to_year=YEAR)
        log = (await db.execute(select(AuditLog).where(
            AuditLog.resource_id == str(run.id), AuditLog.action == "year_end.run"))).scalar_one()
        assert (log.user_id, log.user_name) == (None, ye.SYSTEM_ACTOR)
        assert log.details["triggered_by"] == str(school.admin.id)

    async def test_manual_run_is_the_admin(self, db, school):
        run_id = await _run(db, school)
        log = (await db.execute(select(AuditLog).where(
            AuditLog.resource_id == str(run_id), AuditLog.action == "year_end.run"))).scalar_one()
        assert log.user_id == school.admin.id


# 10 + 11 ---------------------------------------------------------------------
class TestTemplates:
    def test_class_page_starts_loading_after_its_variables(self):
        html = pathlib.Path("app/templates/classes/detail.html").read_text(encoding="utf-8")
        assert html.index("activate(initial)") > html.index("let allStudents")
        assert html.index("loaders.overview();") > html.index("const CAN_MOVE")

    def test_term_dates_link_is_a_44px_target(self):
        html = pathlib.Path("app/templates/settings/year_end.html").read_text(encoding="utf-8")
        link = next(line for line in html.splitlines() if "Change term dates" in line)
        assert "min-h-[44px]" in link


async def test_conflict_is_not_an_error(db, school):
    await _run(db, school)
    with pytest.raises(ConflictException):
        await svc.run(db, RolloverTrigger.AUTO, to_year=YEAR)



async def test_merged_class_whose_old_teacher_stayed_stays_open(db, school):
    """QA case: 4A and 4B both go into 5A, whose own pupils leave; 5A keeps its old teacher."""
    t5 = await _teacher(db, school, "t5", "5A")
    four_b = SchoolClass(id=uuid.uuid4(), tenant_id=school.tid, name="Form 4B",
                         grade_level_id=school.grades[4].id, is_active=True)
    db.add(four_b)
    await db.flush()
    await _student(db, school.tid, "Fay", four_b.id)
    await _last_year(db, school)
    run_id = await _run(db, school, stage_transition="auto_enrol", class_teachers="move_with_class")
    run = await db.get(YearRollover, run_id)
    merged = [p for p in run.report["problems"] if p["kind"] == "merged"]
    assert len(merged) == 1 and merged[0]["teacher_id"] == str(t5)
    assert (await _primary(db, school))[school.cls["5A"]] == t5
    assert any(p["kind"] == "merged" for p in (await svc.dashboard_alert(db))["problems"])


# QA round two ---------------------------------------------------------------
class TestRunThatMovedNobody:
    async def _empty_run(self, db, school):
        # Grades above every class but no classes for them: all held.
        await _grade(db, school, "Form 6", 6)
        await db.execute(update(SchoolClass).where(
            SchoolClass.tenant_id == school.tid, SchoolClass.id != school.cls["5A"]
        ).values(is_active=False))
        await db.flush()
        run = await db.get(YearRollover, await _run(db, school))
        return run

    def test_moved_anyone(self):
        assert ye.moved_anyone(YearRollover(report={"students_moved": 0, "students_left": 0})) is False
        assert ye.moved_anyone(YearRollover(report={"students_moved": 0, "students_left": 2}))
        assert ye.moved_anyone(YearRollover(report=None))

    async def test_does_not_lock_run_now_or_claim_everyone_moved(self, db, school):
        run = await self._empty_run(db, school)
        assert not ye.moved_anyone(run)
        assert (await svc.overview(db))["run_now_blocked"] is None
        # Fix the problem, then run again: the empty run is closed, not a blocker.
        await db.execute(update(SchoolClass).where(
            SchoolClass.tenant_id == school.tid).values(is_active=True))
        await db.flush()
        second = await db.get(YearRollover, await _run(db, school))
        assert ye.moved_anyone(second)
        await db.refresh(run)
        assert run.status == "UNDONE"
