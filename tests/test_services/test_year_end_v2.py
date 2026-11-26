"""Year end v2: settings, move-up mapping, stages, subject teachers,
problems, the automatic daily run, and class changes with a reason."""

from __future__ import annotations

import uuid
from datetime import date

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update

from app.database import async_session_factory
from app.exceptions import ConflictException, NotFoundException, ValidationException
from app.models import (
    AuditLog, ClassSubject, GradeLevel, SchoolClass, Student, StudentEnrollment, Subject,
    Tenant, User,
    YearRollover, YearRolloverItem,
)
from app.models.academic import ClassSubjectTeacher
from app.models.enrollment import EnrollmentOutcome as O, RolloverTrigger
from app.models.notification import Notification
from app.models.user import Role
from app.services import year_end_service as ye
from app.utils.security import hash_password
from app.utils.tenant_context import _tenant_id
from tests.test_services.test_access_scope import _user
from tests.test_services.test_year_end_service import (  # noqa: F401  (fixture)
    YEAR, _configure, _history, _row, _run, _student, school, svc,
)


# ---------- mapping ----------


def _step(name, grades, classes, stage=ye.ENROL_FRESH):
    gs = [GradeLevel(id=uuid.uuid4(), name=g) for g in grades]
    by = {g.name: g.id for g in gs}
    cs = [SchoolClass(id=uuid.uuid4(), name=c, grade_level_id=by.get(g)) for c, g in classes]
    me = next(c for c in cs if c.name == name)
    step = ye.next_step(me, gs, cs, stage)
    return step.outcome, next((c.name for c in cs if c.id == step.to_class_id), None), step.problem


class TestNextStep:
    def test_matches_the_stream(self):
        assert _step("Form 1B", ["Form 1", "Form 2"], [
            ("Form 1B", "Form 1"), ("Form 2A", "Form 2"), ("Form 2B", "Form 2"),
        ]) == (O.PROMOTED, "Form 2B", None)

    def test_single_next_class_is_used(self):
        assert _step("Lions", ["Infant", "Toddler"], [
            ("Lions", "Infant"), ("Tigers", "Toddler")]) == (O.PROMOTED, "Tigers", None)

    def test_several_streams_without_a_match_is_a_problem(self):
        assert _step("Form 1C", ["Form 1", "Form 2"], [
            ("Form 1C", "Form 1"), ("Form 2A", "Form 2"), ("Form 2B", "Form 2"),
        ]) == (None, None, "ambiguous")

    def test_top_grade_leaves_even_if_higher_grades_are_seeded(self):
        assert _step("Form 4A", ["Form 4", "Form 5"], [("Form 4A", "Form 4")]) == (
            O.GRADUATED, None, None)

    def test_next_grade_without_a_class_is_a_problem(self):
        assert _step("Form 1A", ["Form 1", "Form 2", "Form 3"], [
            ("Form 1A", "Form 1"), ("Form 3A", "Form 3")]) == (None, None, "no_next_class")

    def test_class_without_grade_is_a_problem(self):
        assert _step("Odd", ["Form 1"], [("Odd", None)]) == (None, None, "no_grade")

    @pytest.mark.parametrize("here,after", [("Form 4", "Form 5"), ("Grade 7", "Form 1")])
    def test_end_of_stage_leaves_when_enrolling_fresh(self, here, after):
        assert _step("X", [here, after], [("X", here), ("Y", after)]) == (O.GRADUATED, None, None)

    def test_end_of_stage_carries_on_when_auto_enrolling(self):
        assert _step("Grade 7B", ["Grade 7", "Form 1"], [
            ("Grade 7B", "Grade 7"), ("Form 1A", "Form 1"), ("Form 1B", "Form 1"),
        ], ye.AUTO_ENROL) == (O.AUTO_ENROLLED, "Form 1B", None)

    def test_grade_7_to_8_is_an_ordinary_move(self):
        assert _step("Grade 7", ["Grade 7", "Grade 8"], [
            ("Grade 7", "Grade 7"), ("Grade 8", "Grade 8")]) == (O.PROMOTED, "Grade 8", None)


# ---------- settings ----------


class TestSettings:
    async def test_defaults_are_safe(self, db, test_tenant, test_admin):
        cfg = await svc.get_settings(db)
        assert {k: cfg[k] for k in ye.SETTINGS} == {
            "students": "manual", "class_teachers": "stay", "subject_teachers": "stay",
            "stage_transition": "enrol_fresh"}
        assert cfg["has_subject_teachers"] is False

    async def test_save_validates_and_remembers_when_auto_started(self, db, test_tenant, test_admin):
        saved = await svc.save_settings(db, {"students": "auto", "class_teachers": "move_with_class"})
        assert saved["students"] == "auto" and saved["auto_from"] == date.today().isoformat()
        # Subject teachers only exist in high schools.
        assert (await svc.save_settings(db, {"subject_teachers": "move_with_class"}))[
            "subject_teachers"] == "stay"
        with pytest.raises(ValidationException):
            await svc.save_settings(db, {"students": "sometimes"})
        assert (await svc.save_settings(db, {"students": "manual"}))["auto_from"] is None
        assert (await db.execute(select(AuditLog).where(
            AuditLog.action == "year_end.settings", AuditLog.tenant_id == test_tenant.id)
        )).scalars().first()

    async def test_old_manual_value_reads_as_stay(self, db, test_tenant, test_admin):
        test_tenant.settings = {**test_tenant.settings, "year_end": {
            "students": "manual", "class_teachers": "manual", "subject_teachers": "manual"}}
        await db.flush()
        assert (await svc.get_settings(db))["class_teachers"] == "stay"
        assert (await svc.save_settings(db, {"class_teachers": "manual"}))["class_teachers"] == "stay"
        assert test_tenant.settings["year_end"]["class_teachers"] == "stay"

    async def test_high_school_can_move_subject_teachers(self, db, test_tenant, test_admin):
        test_tenant.education_type = "HIGH_SCHOOL"
        saved = await svc.save_settings(db, {"subject_teachers": "move_with_class"})
        assert saved["subject_teachers"] == "move_with_class" and saved["has_subject_teachers"]

    async def test_next_run_uses_the_first_term(self, db, test_tenant, test_admin):
        from app.services.academic_terms import AcademicTerm
        test_tenant.settings = {**test_tenant.settings, "academic_terms": [AcademicTerm(
            id="t1", number=1, year=YEAR + 1, label="T1", start=date(YEAR + 1, 1, 14),
            end=date(YEAR + 1, 4, 1)).to_dict()]}
        await db.flush()
        nxt = await svc.next_run(db, today=date(YEAR, 9, 1))
        assert (nxt["to_year"], nxt["date"], nxt["auto"]) == (YEAR + 1, date(YEAR + 1, 1, 14), False)


# ---------- runs with problems, stages, subject teachers ----------


class TestRunVariants:
    async def test_auto_enrol_carries_the_stage_on(self, db, school):
        await _run(db, school, stage_transition="auto_enrol")
        assert await _row(db, school.ids["dan"]) == (school.cls["5A"], True)
        assert (await _history(db, school.ids["dan"]))[0][2] == O.AUTO_ENROLLED
        assert await _row(db, school.ids["eve"]) == (school.cls["5A"], False)

    async def test_problem_classes_are_left_and_reported(self, db, school):
        odd = SchoolClass(id=uuid.uuid4(), tenant_id=school.tid, name="Odd", is_active=True)
        third = SchoolClass(id=uuid.uuid4(), tenant_id=school.tid, name="Form 1C",
                            grade_level_id=school.grades[1].id, is_active=True)
        db.add_all([odd, third])
        await db.flush()
        oz = await _student(db, school.tid, "Oz", odd.id)
        cy = await _student(db, school.tid, "Cy", third.id)
        await db.execute(update(StudentEnrollment).where(StudentEnrollment.student_id.in_([oz, cy]))
                         .values(academic_year=YEAR - 1))
        run = await db.get(YearRollover, await _run(db, school))
        kinds = {p["kind"]: p["message"] for p in run.report["problems"]}
        assert kinds.keys() == {"no_grade", "ambiguous"}
        assert "Form 2A or Form 2B" in kinds["ambiguous"]
        assert await _row(db, oz) == (odd.id, True) and await _row(db, cy) == (third.id, True)

        alert = await svc.dashboard_alert(db)
        assert alert["id"] == str(run.id) and len(alert["problems"]) == 2
        # Moving Cy up by hand clears that problem.
        assert await svc.move_students(db, [cy], school.cls["2B"], "PROMOTED") == 1
        assert [p["kind"] for p in (await svc.dashboard_alert(db))["problems"]] == ["no_grade"]
        assert await _history(db, cy) == [
            (YEAR - 1, third.id, O.PROMOTED), (YEAR, school.cls["2B"], None)]
        await svc.dismiss_problems(db, run.id)
        assert await svc.dashboard_alert(db) is None

    async def test_admins_are_told(self, db, school):
        run = await db.get(YearRollover, await _run(db, school))
        emails = await svc.notify_admins(db, run)
        assert [e["to"] for e in emails] == [school.admin.email]
        assert ("3 students moved up, 2 left the school and teachers stayed with their class"
                in emails[0]["body"])
        note = (await db.execute(select(Notification).where(
            Notification.tenant_id == school.tid, Notification.user_id == school.admin.id)
        )).scalar_one()
        assert note.notification_type == "YEAR_END" and note.reference_id == run.id


@pytest_asyncio.fixture
async def subjects(db, school):
    """Maths taught by A in 1A, B in 2A, C in 4A; high school."""
    tenant = await db.get(Tenant, school.tid)
    tenant.education_type = "HIGH_SCHOOL"
    maths = Subject(id=uuid.uuid4(), tenant_id=school.tid, name="Maths", code="MAT", is_active=True)
    db.add(maths)
    teachers = {n: _user(school.tid, Role.TEACHER.value, n) for n in ("a", "b", "c")}
    db.add_all(teachers.values())
    await db.flush()
    for cls, t in (("1A", "a"), ("2A", "b"), ("4A", "c")):
        if cls != "2A":  # 2A has lost Maths from its subject list
            db.add(ClassSubject(class_id=school.cls[cls], subject_id=maths.id, total_marks=80))
        db.add(ClassSubjectTeacher(class_id=school.cls[cls], subject_id=maths.id,
                                   teacher_id=teachers[t].id))
    await db.commit()
    return maths.id, {n: t.id for n, t in teachers.items()}


async def _subject_rows(db, school):
    names = {v: k for k, v in school.cls.items()}
    return {(names[c], t) for c, t in (await db.execute(
        select(ClassSubjectTeacher.class_id, ClassSubjectTeacher.teacher_id)
        .where(ClassSubjectTeacher.class_id.in_(list(school.cls.values())))
    )).all()}


class TestSubjectTeachers:
    async def test_move_with_class_and_undo(self, db, school, subjects):
        maths, t = subjects
        run_id = await _run(db, school, subject_teachers="move_with_class")
        assert await _subject_rows(db, school) == {
            ("2A", t["a"]), ("4A", t["b"]), ("4A", t["c"])}
        # 2A had lost Maths: it is set up again, like 1A's.
        made = (await db.execute(select(ClassSubject.total_marks).where(
            ClassSubject.class_id == school.cls["2A"], ClassSubject.subject_id == maths))).scalar()
        assert made == 80
        report = (await db.get(YearRollover, run_id)).report
        conflict = [p for p in report["problems"] if p["kind"] == "subject_conflict"]
        assert len(conflict) == 1 and "Maths in Form 4A now has 2 teachers" in conflict[0]["message"]
        assert len(report["subject_teachers"]) == 2
        await svc.undo(db, run_id)
        assert await _subject_rows(db, school) == {
            ("1A", t["a"]), ("2A", t["b"]), ("4A", t["c"])}

    @pytest.mark.parametrize("value", ["stay", "manual"])  # "manual" = old name
    async def test_stay_leaves_them(self, db, school, subjects, value):
        _, t = subjects
        await _run(db, school, subject_teachers=value)
        assert await _subject_rows(db, school) == {
            ("1A", t["a"]), ("2A", t["b"]), ("4A", t["c"])}

    async def test_ignored_outside_high_schools(self, db, school, subjects):
        _, t = subjects
        tenant = await db.get(Tenant, school.tid)
        tenant.education_type = "PRIMARY_SCHOOL"
        await _run(db, school, subject_teachers="move_with_class")
        assert ("1A", t["a"]) in await _subject_rows(db, school)

    async def test_merged_classes_keep_their_teachers(self, db, school, subjects):
        _, t = subjects
        # 1A and 1B both go to the only Form 2 class.
        await db.execute(delete(SchoolClass).where(SchoolClass.id == school.cls["2B"]))
        await db.execute(
            SchoolClass.__table__.update().where(SchoolClass.id == school.cls["2A"])
            .values(name="Tigers"))
        await _student(db, school.tid, "Moe", school.cls["1B"])
        await db.execute(update(StudentEnrollment).where(
            StudentEnrollment.tenant_id == school.tid).values(academic_year=YEAR - 1))
        run_id = await _run(db, school, subject_teachers="move_with_class",
                            class_teachers="move_with_class")
        rows = await _subject_rows(db, school)
        assert ("1A", t["a"]) in rows
        kinds = {p["kind"] for p in (await db.get(YearRollover, run_id)).report["problems"]}
        assert {"merged", "merged_subjects"} <= kinds


# ---------- class changes by hand ----------


class TestClassChangeReasons:
    async def test_repeating_after_a_run_is_a_hand_change(self, db, school):
        run_id = await _run(db, school)
        await svc.move_students(db, [school.ids["ann"]], school.cls["1A"], "REPEATED")
        assert await _history(db, school.ids["ann"]) == [
            (YEAR - 1, school.cls["1A"], O.REPEATED), (YEAR, school.cls["1A"], None)]
        item = (await db.execute(select(YearRolloverItem).where(
            YearRolloverItem.rollover_id == run_id,
            YearRolloverItem.student_id == school.ids["ann"]))).scalar_one()
        # The run's record is kept but marked as changed by hand...
        assert (item.outcome, item.to_class_id, item.is_override) == (
            O.PROMOTED, school.cls["2A"], True)
        # ...so undo leaves her, and her Repeated history, alone.
        result = await svc.undo(db, run_id)
        assert str(school.ids["ann"]) in result["skipped"]
        assert await _history(db, school.ids["ann"]) == [
            (YEAR - 1, school.cls["1A"], O.REPEATED), (YEAR, school.cls["1A"], None)]

    async def test_repeating_without_a_run_starts_the_year_again(self, db, school):
        await svc.move_students(db, [school.ids["cat"]], school.cls["1A"], "REPEATED")
        assert await _history(db, school.ids["cat"]) == [
            (YEAR - 1, school.cls["2A"], O.REPEATED), (YEAR, school.cls["1A"], None)]

    async def test_correction_and_transfer_in_are_not_moves(self, db, school):
        for reason, who in (("CORRECTION", "ann"), ("TRANSFERRED_IN", "bob")):
            await svc.move_students(db, [school.ids[who]], school.cls["1B"], reason)
            assert await _history(db, school.ids[who]) == [(YEAR - 1, school.cls["1B"], None)]

    async def test_plain_change_is_a_move(self, db, school):
        await svc.move_students(db, [school.ids["ann"]], school.cls["1B"], "MOVED")
        assert [h[2] for h in await _history(db, school.ids["ann"])] == [O.MOVED, None]

    async def test_bad_input(self, db, school):
        with pytest.raises(ValidationException):
            await svc.move_students(db, [school.ids["ann"]], school.cls["1B"], "EXPELLED")
        with pytest.raises(ValidationException):
            await svc.move_students(db, [school.ids["ann"]], uuid.uuid4(), "MOVED")
        with pytest.raises(NotFoundException):
            await svc.move_students(db, [uuid.uuid4()], school.cls["1B"], "MOVED")


# ---------- the automatic daily run ----------


@pytest_asyncio.fixture
async def second_school(db):
    """Another school with one class move (Grade 1 -> Grade 2), committed."""
    tid = uuid.uuid4()
    db.add(Tenant(id=tid, name="Second", slug=f"s-{tid.hex[:8]}", email=f"s-{tid.hex[:8]}@t.local",
                  education_type="PRIMARY_SCHOOL", settings={}, is_active=True))
    await db.flush()
    db.add(User(id=uuid.uuid4(), tenant_id=tid, email=f"a-{tid.hex[:8]}@t.local",
                password_hash=hash_password("x"), first_name="Sec", last_name="Admin",
                role=Role.SCHOOL_ADMIN.value, is_active=True, language="en"))
    g = [GradeLevel(id=uuid.uuid4(), tenant_id=tid, name=f"Grade {n}", code=f"G{n}",
                    display_order=n, is_active=True) for n in (1, 2)]
    db.add_all(g)
    await db.flush()
    c1 = SchoolClass(id=uuid.uuid4(), tenant_id=tid, name="Grade 1", grade_level_id=g[0].id, is_active=True)
    c2 = SchoolClass(id=uuid.uuid4(), tenant_id=tid, name="Grade 2", grade_level_id=g[1].id, is_active=True)
    db.add_all([c1, c2])
    await db.flush()
    sid = await _student(db, tid, "Sam", c1.id)
    await db.execute(update(StudentEnrollment).where(StudentEnrollment.tenant_id == tid)
                     .values(academic_year=YEAR - 1, start_date=date(YEAR - 1, 1, 10)))
    await db.commit()
    try:
        yield tid, sid, c1.id, c2.id
    finally:
        await db.rollback()
        await db.execute(delete(AuditLog).where(AuditLog.tenant_id == tid))
        await db.execute(delete(Tenant).where(Tenant.id == tid))
        await db.commit()


AUTO = {"students": "auto", "auto_from": f"{YEAR - 1}-12-01"}
JAN = date(YEAR, 1, 5)


async def _set_auto(db, tid, **extra):
    token = _tenant_id.set(tid)
    try:
        await _configure(db, tid, **{**AUTO, **extra})
    finally:
        _tenant_id.reset(token)
    await db.commit()


async def _class_of(student_id):
    async with async_session_factory() as fresh:
        return (await fresh.execute(
            select(Student.class_id, Student.is_active).where(Student.id == student_id))).one()


class TestAutomaticRun:
    async def test_runs_once_when_the_year_has_started(self, db, school, second_school):
        tid, sid, c1, c2 = second_school
        await _set_auto(db, tid)
        only = {tid, school.tid}  # school stays manual
        assert await ye.run_due_year_ends(today=date(YEAR - 1, 12, 20), only=only) == {}
        assert await ye.run_due_year_ends(today=JAN, only=only) == {tid: "ran"}
        assert await _class_of(sid) == (c2, True)
        assert await _class_of(school.ids["ann"]) == (school.cls["1A"], True)
        # Idempotent: the next day finds nothing to do.
        assert await ye.run_due_year_ends(today=date(YEAR, 1, 6), only=only) == {}
        async with async_session_factory() as fresh:
            runs = (await fresh.execute(select(YearRollover).where(
                YearRollover.tenant_id == tid))).scalars().all()
            assert [(r.trigger, r.to_year, r.effective_date, r.applied_by) for r in runs] == [
                (RolloverTrigger.AUTO, YEAR, date(YEAR, 1, 1), None)]
            notes = (await fresh.execute(select(Notification.title).where(
                Notification.tenant_id == tid))).scalars().all()
            assert notes == [f"Everyone moved up into {YEAR}"]

    async def test_auto_turned_on_after_the_year_started_waits(self, db, second_school):
        tid, sid, c1, _ = second_school
        await _set_auto(db, tid, auto_from=f"{YEAR}-02-01")
        assert await ye.run_due_year_ends(today=date(YEAR, 2, 5), only={tid}) == {}
        assert await _class_of(sid) == (c1, True)

    async def test_undone_run_is_not_repeated(self, db, second_school):
        tid, sid, c1, _ = second_school
        await _set_auto(db, tid)
        await ye.run_due_year_ends(today=JAN, only={tid})
        token = _tenant_id.set(tid)
        try:
            async with async_session_factory() as fresh:
                run_id = (await fresh.execute(select(YearRollover.id).where(
                    YearRollover.tenant_id == tid))).scalar_one()
                assert (await svc.undo(fresh, run_id))["restored"] == 1
                await fresh.commit()
        finally:
            _tenant_id.reset(token)
        assert await _class_of(sid) == (c1, True)
        assert await ye.run_due_year_ends(today=date(YEAR, 1, 6), only={tid}) == {}

    async def test_one_failing_school_does_not_stop_the_others(
        self, db, school, second_school, monkeypatch,
    ):
        tid, sid, _, c2 = second_school
        await _set_auto(db, tid)
        await _set_auto(db, school.tid)
        real_run = ye.YearEndService.run

        async def flaky(self, db, *args, **kwargs):
            if ye.get_tenant_id() == school.tid:
                raise RuntimeError("boom")
            return await real_run(self, db, *args, **kwargs)

        monkeypatch.setattr(ye.YearEndService, "run", flaky)
        results = await ye.run_due_year_ends(today=JAN, only={tid, school.tid})
        assert results == {school.tid: "failed", tid: "ran"}
        assert await _class_of(sid) == (c2, True)
        assert await _class_of(school.ids["ann"]) == (school.cls["1A"], True)

    async def test_manual_run_rejected_when_auto_already_ran(self, db, second_school):
        tid, *_ = second_school
        await _set_auto(db, tid)
        await ye.run_due_year_ends(today=JAN, only={tid})
        token = _tenant_id.set(tid)
        try:
            async with async_session_factory() as fresh:
                with pytest.raises(ConflictException):
                    await svc.run(fresh, to_year=YEAR)
        finally:
            _tenant_id.reset(token)
