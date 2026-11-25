"""Year-end rollover: enrolment history, planning, applying and undoing."""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update

from app.exceptions import ConflictException, NotFoundException, ValidationException
from app.models import (
    AuditLog, BillingFeeItem, BillingInvoice, GradeLevel, SchoolClass, SchoolEvent,
    Student, StudentEnrollment, Tenant, YearRollover, YearRolloverItem,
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
from app.services.year_end_service import get_year_end_service, suggest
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

    Their enrolments are moved to last year so a rollover into this year
    can be applied today.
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
    return SimpleNamespace(tid=tid, cls=cls, ids=ids, admin=test_admin)


async def _plan(db, school, *, effective=None):
    plan = await svc.create(db, YEAR, effective or TODAY)
    # 2A has no unambiguous next class (Form 4 follows, streams aside).
    await svc.set_class(db, plan.id, school.cls["2A"], O.REPEATED, school.cls["2B"])
    await db.flush()
    return plan.id


async def _row(db, student_id):
    return (await db.execute(
        select(Student.class_id, Student.is_active).where(Student.id == student_id))).one()


async def _history(db, student_id):
    return [(e.academic_year, e.class_id, e.outcome) for e in (await db.execute(
        select(StudentEnrollment).where(StudentEnrollment.student_id == student_id)
        .order_by(StudentEnrollment.start_date, StudentEnrollment.end_date.nulls_last())
    )).scalars()]


async def _items(db, plan_id):
    return {i.student_id: i for i in (await db.execute(
        select(YearRolloverItem).where(YearRolloverItem.rollover_id == plan_id))).scalars()}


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


class TestSuggest:
    def _run(self, name, grades, classes):
        gs = [GradeLevel(id=uuid.uuid4(), name=g) for g in grades]
        by = {g.name: g.id for g in gs}
        cs = [SchoolClass(id=uuid.uuid4(), name=c, grade_level_id=by.get(g)) for c, g in classes]
        me = next(c for c in cs if c.name == name)
        outcome, target = suggest(me, gs, cs)
        return outcome, next((c.name for c in cs if c.id == target), None)

    def test_matches_the_stream(self):
        assert self._run("Form 1B", ["Form 1", "Form 2"], [
            ("Form 1B", "Form 1"), ("Form 2A", "Form 2"), ("Form 2B", "Form 2"),
        ]) == (O.PROMOTED, "Form 2B")

    def test_single_next_class_is_used(self):
        assert self._run("Lions", ["Infant", "Toddler"], [
            ("Lions", "Infant"), ("Tigers", "Toddler")]) == (O.PROMOTED, "Tigers")

    def test_ambiguous_is_left_for_the_admin(self):
        assert self._run("Form 1C", ["Form 1", "Form 2"], [
            ("Form 1C", "Form 1"), ("Form 2A", "Form 2"), ("Form 2B", "Form 2"),
        ]) == (O.PROMOTED, None)

    def test_top_class_graduates_even_if_higher_grades_are_seeded(self):
        assert self._run("Form 4A", ["Form 4", "Form 5"], [("Form 4A", "Form 4")]) == (
            O.GRADUATED, None)

    @pytest.mark.parametrize("here,after", [("Form 4", "Form 5"), ("Grade 7", "Form 1")])
    def test_public_exam_years_await_placement(self, here, after):
        assert self._run("X", [here, after], [("X", here), ("Y", after)]) == (
            O.AWAITING_PLACEMENT, None)

    def test_grade_7_to_8_is_an_ordinary_promotion(self):
        assert self._run("Grade 7", ["Grade 7", "Grade 8"], [
            ("Grade 7", "Grade 7"), ("Grade 8", "Grade 8")]) == (O.PROMOTED, "Grade 8")

    def test_class_without_grade(self):
        assert self._run("Odd", ["Form 1"], [("Odd", None)]) == (O.PROMOTED, None)


class TestPlanning:
    async def test_draft_proposes_without_touching_students(self, db, school):
        plan_id = (await svc.create(db, YEAR, TODAY)).id
        items = await _items(db, plan_id)
        assert items[school.ids["ann"]].to_class_id == school.cls["2A"]
        assert items[school.ids["dan"]].outcome == O.AWAITING_PLACEMENT
        assert items[school.ids["eve"]].outcome == O.GRADUATED
        assert await _row(db, school.ids["ann"]) == (school.cls["1A"], True)

    async def test_only_one_draft(self, db, school):
        await svc.create(db, YEAR, TODAY)
        with pytest.raises(ConflictException):
            await svc.create(db, YEAR + 1, TODAY)

    async def test_date_must_fit_the_year(self, db, school):
        with pytest.raises(ValidationException):
            await svc.create(db, YEAR + 3, TODAY)

    async def test_class_change_spares_individual_decisions(self, db, school):
        plan_id = await _plan(db, school)
        await svc.set_student(db, plan_id, school.ids["bob"], O.REPEATED, None, " maths ")
        assert await svc.set_class(
            db, plan_id, school.cls["1A"], O.PROMOTED, school.cls["2B"]) == 1
        items = await _items(db, plan_id)
        assert items[school.ids["ann"]].to_class_id == school.cls["2B"]
        bob = items[school.ids["bob"]]
        assert (bob.outcome, bob.to_class_id, bob.note) == (O.REPEATED, school.cls["1A"], "maths")

    async def test_bad_outcome_and_class_rejected(self, db, school):
        plan_id = await _plan(db, school)
        for outcome, target in (("EXPELLED", None), (O.MOVED, None), (O.PROMOTED, uuid.uuid4())):
            with pytest.raises(ValidationException):
                await svc.set_student(db, plan_id, school.ids["ann"], outcome, target, None)

    async def test_draft_follows_enrolment_changes(self, db, school):
        plan_id = await _plan(db, school)
        moved = await db.get(Student, school.ids["ann"])
        moved.class_id = school.cls["1B"]
        left = await db.get(Student, school.ids["bob"])
        left.is_active = False
        # Joined this year straight into the new year's class.
        joined = await _student(db, school.tid, "New", school.cls["1A"])
        await db.flush()
        await svc.detail(db, plan_id)
        items = await _items(db, plan_id)
        assert items[school.ids["ann"]].to_class_id == school.cls["2B"]
        assert school.ids["bob"] not in items and joined not in items

    async def test_blockers_and_warnings(self, db, school):
        plan_id = (await svc.create(db, YEAR, TODAY)).id
        await db.execute(update(SchoolClass).where(SchoolClass.id == school.cls["2A"])
                         .values(capacity=1))
        db.add(BillingInvoice(
            id=uuid.uuid4(), tenant_id=school.tid, student_id=school.ids["eve"],
            invoice_number=f"T-{uuid.uuid4().hex[:6]}", due_date=TODAY,
            subtotal=Decimal(50), total_amount=Decimal(50), amount_paid=Decimal(0),
            balance=Decimal(50), status="OVERDUE", created_by=school.admin.id))
        await db.flush()
        await svc.set_class(db, plan_id, school.cls["2A"], O.PROMOTED, None)
        data = await svc.detail(db, plan_id)
        assert "1 student(s) have no class" in data["blockers"][0]
        text = " ".join(data["warnings"])
        assert "Form 2A will have 2 students but room for 1" in text
        assert "1 leaver(s) still owe fees" in text and "without a class" in text
        eve = next(i for i in data["items"] if i["student_id"] == str(school.ids["eve"]))
        assert eve["balance"] == 50
        with pytest.raises(ValidationException):
            await svc.apply(db, plan_id)

    async def test_cannot_apply_early(self, db, school):
        plan_id = await _plan(db, school, effective=TODAY)
        await db.execute(update(YearRollover).where(YearRollover.id == plan_id)
                         .values(effective_date=TODAY + timedelta(days=1)))
        with pytest.raises(ValidationException):
            await svc.apply(db, plan_id)

    async def test_discard_leaves_students_alone(self, db, school):
        plan_id = await _plan(db, school)
        await svc.discard(db, plan_id)
        assert await _items(db, plan_id) == {}
        assert await _row(db, school.ids["ann"]) == (school.cls["1A"], True)


class TestApplyAndUndo:
    async def test_apply_moves_everyone_and_keeps_history(self, db, school):
        plan_id = await _plan(db, school)
        counts = await svc.apply(db, plan_id)
        assert counts == {O.PROMOTED: 2, O.REPEATED: 1, O.AWAITING_PLACEMENT: 1, O.GRADUATED: 1}
        c, ids = school.cls, school.ids
        assert await _row(db, ids["ann"]) == (c["2A"], True)
        assert await _row(db, ids["dan"]) == (None, True)
        assert await _row(db, ids["eve"]) == (c["5A"], False)
        assert await _history(db, ids["ann"]) == [
            (YEAR - 1, c["1A"], O.PROMOTED), (YEAR, c["2A"], None)]
        assert await _history(db, ids["eve"]) == [(YEAR - 1, c["5A"], O.GRADUATED)]
        log = (await db.execute(select(AuditLog).where(
            AuditLog.resource_id == str(plan_id)))).scalar_one()
        assert log.action == "year_end.apply"

    async def test_cannot_apply_twice_or_plan_the_same_year_again(self, db, school):
        plan_id = await _plan(db, school)
        await svc.apply(db, plan_id)
        with pytest.raises(ConflictException):
            await svc.apply(db, plan_id)
        with pytest.raises(ConflictException):
            await svc.create(db, YEAR, TODAY)

    async def test_undo_restores_everything(self, db, school):
        before = {s: await _row(db, s) for s in school.ids.values()}
        plan_id = await _plan(db, school)
        await svc.apply(db, plan_id)
        assert await svc.undo(db, plan_id) == {"restored": 5, "skipped": []}
        assert {s: await _row(db, s) for s in school.ids.values()} == before
        assert await _history(db, school.ids["ann"]) == [(YEAR - 1, school.cls["1A"], None)]
        # The same year can be planned and applied again.
        again = await _plan(db, school)
        await svc.apply(db, again)
        assert await _row(db, school.ids["ann"]) == (school.cls["2A"], True)

    async def test_undo_leaves_later_manual_changes(self, db, school):
        plan_id = await _plan(db, school)
        await svc.apply(db, plan_id)
        placed = await db.get(Student, school.ids["dan"], populate_existing=True)
        placed.class_id = school.cls["5A"]
        back = await db.get(Student, school.ids["eve"], populate_existing=True)
        back.is_active = True
        await db.flush()
        result = await svc.undo(db, plan_id)
        assert result["restored"] == 3
        assert set(result["skipped"]) == {str(school.ids["dan"]), str(school.ids["eve"])}
        assert await _row(db, school.ids["dan"]) == (school.cls["5A"], True)

    async def test_undo_expires(self, db, school):
        plan_id = await _plan(db, school)
        await svc.apply(db, plan_id)
        plan = await db.get(YearRollover, plan_id)
        plan.applied_at = plan.applied_at - timedelta(days=15)
        await db.flush()
        with pytest.raises(ConflictException):
            await svc.undo(db, plan_id)

    async def test_student_without_open_row_is_still_moved(self, db, school):
        plan_id = await _plan(db, school)
        await db.execute(delete(StudentEnrollment).where(
            StudentEnrollment.student_id == school.ids["ann"]))
        await svc.apply(db, plan_id)
        assert await _row(db, school.ids["ann"]) == (school.cls["2A"], True)
        await svc.undo(db, plan_id)
        assert await _row(db, school.ids["ann"]) == (school.cls["1A"], True)


class TestAfterRollover:
    async def test_old_exam_still_lists_the_old_class(self, db, school):
        plan_id = await _plan(db, school)
        await svc.apply(db, plan_id)

        async def roster(year):
            exam = Exam(class_id=school.cls["2A"], academic_year=str(year))
            conditions = await get_exam_service().roster_conditions(db, exam)
            return set((await db.execute(select(Student.id).where(
                Student.tenant_id == school.tid, *conditions))).scalars())

        assert await roster(YEAR - 1) == {school.ids["cat"]}
        assert await roster(YEAR) == {school.ids["ann"], school.ids["bob"]}

    async def test_old_attendance_still_lists_the_old_class(self, db, school):
        plan_id = await _plan(db, school)
        await svc.apply(db, plan_id)

        async def roster(day):
            data = await get_attendance_service().get_class_attendance_for_date(
                db, school.cls["2A"], day)
            rows = data.get("students") or data.get("records")
            return {r["student_id"] for r in rows}

        assert await roster(TODAY - timedelta(days=1)) == {str(school.ids["cat"])}
        assert await roster(TODAY) == {str(school.ids["ann"]), str(school.ids["bob"])}

    async def test_leavers_get_no_invoices(self, db, school):
        plan_id = await _plan(db, school)
        await svc.apply(db, plan_id)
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
        plan_id = await _plan(db, school)
        await svc.apply(db, plan_id)
        event = SchoolEvent(tenant_id=school.tid, scope="SCHOOL")
        assert {u.id for u in await resolve_audience(db, event)} == {both_id, none_id}


class TestIsolation:
    async def test_other_school_cannot_reach_the_plan(self, db, school):
        plan_id = await _plan(db, school)
        other = Tenant(id=uuid.uuid4(), name="Other", slug=f"o-{uuid.uuid4().hex[:8]}",
                       email=f"o-{uuid.uuid4().hex[:8]}@test.local", is_active=True)
        db.add(other)
        await db.flush()
        token = _tenant_id.set(other.id)
        try:
            assert await svc.list_rollovers(db) == []
            for call in (svc.detail, svc.apply, svc.undo, svc.discard):
                with pytest.raises(NotFoundException):
                    await call(db, plan_id)
            with pytest.raises(NotFoundException):
                await svc.history(db, school.ids["ann"])
        finally:
            _tenant_id.reset(token)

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
