"""Year end: enrolment history, moving everyone up, and undoing it."""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update

from app.exceptions import ConflictException, NotFoundException
from app.models import (
    AuditLog, BillingFeeItem, GradeLevel, SchoolClass, SchoolEvent,
    Student, StudentEnrollment, Tenant, YearRollover,
)
from app.models.enrollment import EnrollmentOutcome as O
from app.models.exam import Exam
from app.models.school_class import TeacherClass
from app.models.student import ParentStudent
from app.models.user import Role
from app.schemas.billing import GenerateInvoicesRequest
from app.services.attendance_service import get_attendance_service
from app.services.billing_service import get_billing_service
from app.services.event_service import resolve_audience
from app.services.exam_service import get_exam_service
from app.services.year_end_service import DEFAULTS, get_year_end_service
from app.utils.tenant_context import _tenant_id
from tests.test_services.test_access_scope import _user, as_user

svc = get_year_end_service()
TODAY = date.today()
YEAR = TODAY.year


async def _student(db, tenant_id, name, class_id):
    s = Student(id=uuid.uuid4(), tenant_id=tenant_id, first_name=name, last_name="Z",
                class_id=class_id, is_active=True)
    db.add(s)
    await db.flush()
    return s.id


@pytest_asyncio.fixture
async def school(db, test_tenant, test_admin):
    """Form 1 (A, B), Form 2 (A, B), Form 4 (A), Form 5 (A); students in 1A/2A/4A/5A.

    Their enrolments are moved to last year so a move into this year can
    run today. With the default settings 1A -> 2A, 2A -> 4A (same stream,
    no Form 3), and 4A (end of a stage) and 5A (top grade) leave.
    """
    tid = test_tenant.id
    grades = {n: GradeLevel(id=uuid.uuid4(), tenant_id=tid, name=f"Form {n}", code=f"F{n}",
                            display_order=n, is_active=True) for n in (1, 2, 4, 5)}
    db.add_all(grades.values())
    await db.flush()
    cls = {}
    for n, stream in ((1, "A"), (1, "B"), (2, "A"), (2, "B"), (4, "A"), (5, "A")):
        c = SchoolClass(id=uuid.uuid4(), tenant_id=tid, name=f"Form {n}{stream}",
                        grade_level_id=grades[n].id, is_active=True)
        db.add(c)
        cls[f"{n}{stream}"] = c.id
    await db.flush()
    ids = {
        "ann": await _student(db, tid, "Ann", cls["1A"]),
        "bob": await _student(db, tid, "Bob", cls["1A"]),
        "cat": await _student(db, tid, "Cat", cls["2A"]),
        "dan": await _student(db, tid, "Dan", cls["4A"]),
        "eve": await _student(db, tid, "Eve", cls["5A"]),
    }
    await db.execute(update(StudentEnrollment).where(StudentEnrollment.tenant_id == tid).values(
        academic_year=YEAR - 1, start_date=date(YEAR - 1, 1, 10)))
    await db.commit()
    return SimpleNamespace(tid=tid, cls=cls, ids=ids, admin=test_admin, grades=grades)


async def _configure(db, tenant_id, **cfg):
    tenant = await db.get(Tenant, tenant_id)
    tenant.settings = {**(tenant.settings or {}), "year_end": {**DEFAULTS, **cfg}}
    await db.flush()


async def _run(db, school, **cfg):
    """Move everyone into this year (with the given settings); returns the run id."""
    if cfg:
        await _configure(db, school.tid, **cfg)
    return (await svc.run(db, to_year=YEAR)).id


async def _row(db, student_id):
    return (await db.execute(
        select(Student.class_id, Student.is_active).where(Student.id == student_id))).one()


async def _history(db, student_id):
    return [(e.academic_year, e.class_id, e.outcome) for e in (await db.execute(
        select(StudentEnrollment).where(StudentEnrollment.student_id == student_id)
        .order_by(StudentEnrollment.start_date, StudentEnrollment.end_date.nulls_last())
    )).scalars()]


class TestHistoryTracking:
    async def test_new_student_gets_an_open_row_with_names(self, db, school):
        sid = await _student(db, school.tid, "New", school.cls["1A"])
        row = (await db.execute(select(StudentEnrollment).where(
            StudentEnrollment.student_id == sid))).scalar_one()
        assert (row.class_name, row.grade_name) == ("Form 1A", "Form 1")
        assert row.end_date is None and row.academic_year == YEAR

    async def test_mid_year_move_closes_and_reopens(self, db, school):
        s = await db.get(Student, school.ids["ann"])
        s.class_id = school.cls["1B"]
        await db.flush()
        assert await _history(db, s.id) == [
            (YEAR - 1, school.cls["1A"], O.MOVED), (YEAR - 1, school.cls["1B"], None)]

    async def test_same_day_correction_is_not_a_move(self, db, school):
        sid = await _student(db, school.tid, "Oops", school.cls["1A"])
        s = await db.get(Student, sid)
        s.class_id = school.cls["1B"]
        await db.flush()
        assert await _history(db, sid) == [(YEAR, school.cls["1B"], None)]

    async def test_deactivate_and_reactivate(self, db, school):
        s = await db.get(Student, school.ids["ann"])
        s.is_active = False
        await db.flush()
        s.is_active = True
        await db.flush()
        assert [h[2] for h in await _history(db, s.id)] == [O.WITHDRAWN, None]

    async def test_unrelated_edit_changes_nothing(self, db, school):
        s = await db.get(Student, school.ids["ann"])
        s.notes = "hello"
        await db.flush()
        assert len(await _history(db, s.id)) == 1


class TestRun:
    async def test_moves_everyone_up_and_keeps_history(self, db, school):
        run = await db.get(YearRollover, await _run(db, school))
        c, ids = school.cls, school.ids
        assert (run.status, run.trigger, run.from_year, run.to_year) == (
            "APPLIED", "MANUAL", YEAR - 1, YEAR)
        assert await _row(db, ids["ann"]) == (c["2A"], True)
        assert await _row(db, ids["cat"]) == (c["4A"], True)
        assert await _row(db, ids["dan"]) == (c["4A"], False)  # end of stage: leaves
        assert await _row(db, ids["eve"]) == (c["5A"], False)  # top grade: leaves
        assert await _history(db, ids["ann"]) == [
            (YEAR - 1, c["1A"], O.PROMOTED), (YEAR, c["2A"], None)]
        assert await _history(db, ids["eve"]) == [(YEAR - 1, c["5A"], O.GRADUATED)]
        report = run.report
        assert (report["students_moved"], report["students_left"]) == (3, 2)
        assert {"from": "Form 1A", "to": "Form 2A", "outcome": O.PROMOTED, "count": 2} in report["classes"]
        assert report["leavers"] == ["Dan Z", "Eve Z"] and report["problems"] == []
        log = (await db.execute(select(AuditLog).where(
            AuditLog.resource_id == str(run.id)))).scalar_one()
        assert log.action == "year_end.run"

    async def test_cannot_run_the_same_year_twice(self, db, school):
        await _run(db, school)
        with pytest.raises(ConflictException):
            await svc.run(db, to_year=YEAR)
        # Nor the next year within half a year of the last move-up.
        with pytest.raises(ConflictException):
            await svc.run(db, to_year=YEAR + 1)

    async def test_undo_restores_everything_and_it_can_run_again(self, db, school):
        before = {s: await _row(db, s) for s in school.ids.values()}
        run_id = await _run(db, school)
        assert await svc.undo(db, run_id) == {"restored": 5, "skipped": []}
        assert {s: await _row(db, s) for s in school.ids.values()} == before
        assert await _history(db, school.ids["ann"]) == [(YEAR - 1, school.cls["1A"], None)]
        await svc.run(db, to_year=YEAR)  # by hand, after an undo
        assert await _row(db, school.ids["ann"]) == (school.cls["2A"], True)

    async def test_undo_leaves_later_manual_changes(self, db, school):
        run_id = await _run(db, school)
        moved = await db.get(Student, school.ids["ann"], populate_existing=True)
        moved.class_id = school.cls["5A"]
        back = await db.get(Student, school.ids["eve"], populate_existing=True)
        back.is_active = True
        await db.flush()
        result = await svc.undo(db, run_id)
        assert result["restored"] == 3
        assert set(result["skipped"]) == {str(school.ids["ann"]), str(school.ids["eve"])}
        assert await _row(db, school.ids["ann"]) == (school.cls["5A"], True)

    async def test_undo_expires(self, db, school):
        run = await db.get(YearRollover, await _run(db, school))
        run.applied_at = run.applied_at - timedelta(days=15)
        await db.flush()
        with pytest.raises(ConflictException):
            await svc.undo(db, run.id)

    async def test_student_without_open_row_is_still_moved(self, db, school):
        await db.execute(delete(StudentEnrollment).where(
            StudentEnrollment.student_id == school.ids["ann"]))
        run_id = await _run(db, school)
        assert await _row(db, school.ids["ann"]) == (school.cls["2A"], True)
        await svc.undo(db, run_id)
        assert await _row(db, school.ids["ann"]) == (school.cls["1A"], True)

    async def test_joined_into_the_new_year_is_not_moved(self, db, school):
        joined = await _student(db, school.tid, "New", school.cls["1A"])  # opened in YEAR
        await _run(db, school)
        assert await _row(db, joined) == (school.cls["1A"], True)


class TestAfterRollover:
    async def test_old_exam_still_lists_the_old_class(self, db, school):
        await _run(db, school)

        async def roster(year):
            exam = Exam(class_id=school.cls["2A"], academic_year=str(year))
            conditions = await get_exam_service().roster_conditions(db, exam)
            return set((await db.execute(select(Student.id).where(
                Student.tenant_id == school.tid, *conditions))).scalars())

        assert await roster(YEAR - 1) == {school.ids["cat"]}
        assert await roster(YEAR) == {school.ids["ann"], school.ids["bob"]}

    async def test_old_attendance_still_lists_the_old_class(self, db, school):
        await _run(db, school)

        async def roster(day):
            data = await get_attendance_service().get_class_attendance_for_date(
                db, school.cls["2A"], day)
            rows = data.get("students") or data.get("records")
            return {r["student_id"] for r in rows}

        assert await roster(TODAY - timedelta(days=1)) == {str(school.ids["cat"])}
        assert await roster(TODAY) == {str(school.ids["ann"]), str(school.ids["bob"])}

    async def test_leavers_get_no_invoices(self, db, school):
        await _run(db, school)
        fee = BillingFeeItem(id=uuid.uuid4(), tenant_id=school.tid, name="Tuition",
                             amount=Decimal(10), frequency="MONTHLY", applies_to="ALL",
                             is_active=True)
        db.add(fee)
        await db.flush()
        invoices = await get_billing_service().generate_invoices(db, GenerateInvoicesRequest(
            class_id=school.cls["5A"], student_ids=[school.ids["eve"], school.ids["ann"]],
            fee_item_ids=[fee.id], due_date=TODAY))
        assert [i.student_id for i in invoices] == [school.ids["ann"]]

    async def test_school_event_skips_parents_of_leavers_only(self, db, school):
        left, both, none = (_user(school.tid, Role.PARENT.value, n) for n in ("pl", "pb", "pn"))
        db.add_all([left, both, none])
        await db.flush()
        for parent, child in ((left, "eve"), (both, "eve"), (both, "ann")):
            db.add(ParentStudent(id=uuid.uuid4(), parent_id=parent.id,
                                 student_id=school.ids[child], relationship_type="PARENT",
                                 is_primary=False))
        await db.flush()
        left_id, both_id, none_id = left.id, both.id, none.id
        await _run(db, school)
        event = SchoolEvent(tenant_id=school.tid, scope="SCHOOL")
        assert {u.id for u in await resolve_audience(db, event)} == {both_id, none_id}


class TestIsolation:
    async def test_other_school_cannot_reach_the_run(self, db, school):
        run_id = await _run(db, school)
        other = Tenant(id=uuid.uuid4(), name="Other", slug=f"o-{uuid.uuid4().hex[:8]}",
                       email=f"o-{uuid.uuid4().hex[:8]}@test.local", is_active=True)
        db.add(other)
        await db.flush()
        token = _tenant_id.set(other.id)
        try:
            assert await svc.list_rollovers(db) == []
            for call in (svc.undo, svc.dismiss_problems, svc.notify_parents):
                with pytest.raises(NotFoundException):
                    await call(db, run_id)
            with pytest.raises(NotFoundException):
                await svc.history(db, school.ids["ann"])
        finally:
            _tenant_id.reset(token)

    async def test_running_another_school_leaves_this_one_alone(self, db, school):
        other = Tenant(id=uuid.uuid4(), name="Other", slug=f"o-{uuid.uuid4().hex[:8]}",
                       email=f"o-{uuid.uuid4().hex[:8]}@test.local", is_active=True)
        db.add(other)
        await db.flush()
        token = _tenant_id.set(other.id)
        try:
            run = await svc.run(db, to_year=YEAR)
            assert run.report["students_moved"] == 0
        finally:
            _tenant_id.reset(token)
        assert await _row(db, school.ids["ann"]) == (school.cls["1A"], True)
        assert await svc.list_rollovers(db) == []

    async def test_history_follows_access_rules(self, db, school):
        teacher = _user(school.tid, Role.TEACHER.value, "t")
        parent = _user(school.tid, Role.PARENT.value, "p")
        db.add_all([teacher, parent])
        await db.flush()
        db.add_all([
            TeacherClass(id=uuid.uuid4(), teacher_id=teacher.id, class_id=school.cls["1A"],
                         is_primary=True),
            ParentStudent(id=uuid.uuid4(), parent_id=parent.id, student_id=school.ids["cat"],
                          relationship_type="PARENT", is_primary=True),
        ])
        await db.flush()
        for user, yes, no in ((teacher, "ann", "cat"), (parent, "cat", "ann")):
            with as_user(user):
                assert len(await svc.history(db, school.ids[yes])) == 1
                with pytest.raises(NotFoundException):
                    await svc.history(db, school.ids[no])
