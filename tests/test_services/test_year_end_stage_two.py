"""Year end stage two: suggestions, setup, parent notice, leavers, access."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select, update

from app.exceptions import ConflictException, ForbiddenException, NotFoundException, ValidationException
from app.models import (
    AttendanceRecord, BillingInvoice, ClassSubject, DailyReport, ReportTemplate,
    StudentEnrollment, Subject,
)
from app.models.document_share import DocumentShare
from app.models.enrollment import EnrollmentOutcome as O
from app.models.notification import Notification
from app.models.photo_share import PhotoShare
from app.models.school_class import TeacherClass
from app.models.student import ParentStudent
from app.models.user import Role
from app.schemas.student import StudentParentEditable
from app.services import year_end_service as ye
from app.services.attendance_service import get_attendance_service
from app.services.document_service import get_document_service
from app.services.photo_service import get_photo_service
from app.services.report_service import get_report_service
from app.services.student_service import get_student_service
from tests.test_services.test_access_scope import _user, as_user
from tests.test_services.test_year_end_service import (  # noqa: F401  (fixture)
    TODAY, YEAR, _items, _plan, _row, _student, school, svc,
)


@pytest_asyncio.fixture
async def people(db, school):  # noqa: F811
    """Class teachers of 1A, 2A and 5A; parents of Ann (1A), Cat (2A), Eve (5A)."""
    out = {}
    for name, cls in (("t1", "1A"), ("t2", "2A"), ("t5", "5A")):
        t = _user(school.tid, Role.TEACHER.value, name)
        db.add(t)
        await db.flush()
        db.add(TeacherClass(id=uuid.uuid4(), teacher_id=t.id, class_id=school.cls[cls],
                            is_primary=True,
                            assigned_at=datetime.now(timezone.utc) - timedelta(days=200)))
        out[name] = t
    for name, child in (("pa", "ann"), ("pc", "cat"), ("pe", "eve")):
        p = _user(school.tid, Role.PARENT.value, name)
        db.add(p)
        await db.flush()
        db.add(ParentStudent(id=uuid.uuid4(), parent_id=p.id, student_id=school.ids[child],
                             relationship_type="PARENT", is_primary=True))
        out[name] = p
    await db.commit()
    for u in out.values():
        db.expunge(u)  # the service expires the session; keep these readable
    return out


async def _teachers(db):
    return {c: t for c, t in (await db.execute(
        select(TeacherClass.class_id, TeacherClass.teacher_id))).all()}


class TestSuggestions:
    async def test_teacher_sees_and_suggests_own_class_only(self, db, school, people):  # noqa: F811
        plan = await _plan(db, school)
        with as_user(people["t1"]):
            data = await svc.recommendations(db)
            assert {s["name"] for s in data["students"]} == {"Z, Ann", "Z, Bob"}
            assert not {"outcome", "balance"} & set(data["students"][0])
            await svc.recommend(db, school.ids["ann"], O.REPEATED, " needs maths ")
            with pytest.raises(NotFoundException):
                await svc.recommend(db, school.ids["cat"], O.REPEATED, None)
            with pytest.raises(ValidationException):
                await svc.recommend(db, school.ids["ann"], O.GRADUATED, None)
        item = (await _items(db, plan))[school.ids["ann"]]
        assert (item.recommended_outcome, item.recommendation_note) == (O.REPEATED, "needs maths")
        assert item.outcome == O.PROMOTED  # a suggestion decides nothing

    async def test_accept_one_then_all(self, db, school, people):  # noqa: F811
        plan = await _plan(db, school)
        with as_user(people["t1"]):
            await svc.recommend(db, school.ids["ann"], O.REPEATED, None)
            await svc.recommend(db, school.ids["bob"], O.REPEATED, None)
        assert await svc.accept_recommendations(db, plan, school.ids["ann"]) == 1
        assert await svc.accept_recommendations(db, plan) == 1
        bob = (await _items(db, plan))[school.ids["bob"]]
        assert (bob.outcome, bob.to_class_id, bob.is_override) == (O.REPEATED, school.cls["1A"], True)
        # Back to promote picks the normal next class again.
        with as_user(people["t1"]):
            await svc.recommend(db, school.ids["bob"], O.PROMOTED, None)
        await svc.accept_recommendations(db, plan)
        assert (await _items(db, plan))[school.ids["bob"]].to_class_id == school.cls["2A"]

    async def test_withdrawing_a_suggestion(self, db, school, people):  # noqa: F811
        plan = await _plan(db, school)
        with as_user(people["t1"]):
            await svc.recommend(db, school.ids["ann"], O.REPEATED, "x")
            await svc.recommend(db, school.ids["ann"], None, "x")
        item = (await _items(db, plan))[school.ids["ann"]]
        assert item.recommended_outcome is item.recommendation_note is item.recommended_by is None

    async def test_nothing_to_suggest_without_a_plan(self, db, school, people):  # noqa: F811
        with as_user(people["t1"]):
            assert await svc.recommendations(db) == {"plan": None, "students": []}
            with pytest.raises(NotFoundException):
                await svc.recommend(db, school.ids["ann"], O.REPEATED, None)


class TestSetup:
    async def test_checklist_and_copy_subjects(self, db, school, people):  # noqa: F811
        subject = Subject(id=uuid.uuid4(), tenant_id=school.tid, name="Maths", code="MAT",
                          is_active=True)
        db.add(subject)
        await db.flush()
        db.add(ClassSubject(class_id=school.cls["1A"], subject_id=subject.id, total_marks=50))
        await db.flush()
        rows = {r["name"]: r for r in await svc.setup(db)}
        assert rows["Form 1A"]["students"] == 2 and rows["Form 1A"]["subjects"] == 1
        assert rows["Form 1A"]["teacher"] and rows["Form 1B"]["teacher"] is None
        assert await svc.copy_subjects(db, school.cls["1A"], school.cls["1B"]) == 1
        assert await svc.copy_subjects(db, school.cls["1A"], school.cls["1B"]) == 0
        with pytest.raises(NotFoundException):
            await svc.copy_subjects(db, uuid.uuid4(), school.cls["1B"])

    async def test_teachers_move_up_and_undo_puts_them_back(self, db, school, people):  # noqa: F811
        plan = await _plan(db, school)
        await svc.apply(db, plan)
        result = await svc.move_teachers(db, plan)
        assert result == {"moved": 1, "without_teacher": ["Form 1A"]}
        now = await _teachers(db)
        assert now[school.cls["2A"]] == people["t1"].id and school.cls["1A"] not in now
        assert now[school.cls["5A"]] == people["t5"].id
        with pytest.raises(ConflictException):
            await svc.move_teachers(db, plan)
        await svc.undo(db, plan)
        now = await _teachers(db)
        assert now[school.cls["1A"]] == people["t1"].id
        assert now[school.cls["2A"]] == people["t2"].id

    async def test_undo_keeps_a_teacher_chosen_since(self, db, school, people):  # noqa: F811
        plan = await _plan(db, school)
        await svc.apply(db, plan)
        await svc.move_teachers(db, plan)
        await db.execute(update(TeacherClass).where(TeacherClass.class_id == school.cls["2A"])
                         .values(teacher_id=people["t5"].id))
        await svc.undo(db, plan)
        assert (await _teachers(db))[school.cls["2A"]] == people["t5"].id

    async def test_merged_classes_are_left_alone(self, db, school, people):  # noqa: F811
        await _student(db, school.tid, "Moe", school.cls["1B"])
        await db.execute(update(StudentEnrollment).where(
            StudentEnrollment.tenant_id == school.tid).values(academic_year=YEAR - 1))
        plan = await _plan(db, school)
        await svc.set_class(db, plan, school.cls["1B"], O.PROMOTED, school.cls["2A"])
        await svc.apply(db, plan)
        assert (await svc.move_teachers(db, plan))["moved"] == 0

    async def test_only_an_applied_plan(self, db, school, people):  # noqa: F811
        plan = await _plan(db, school)
        for call in (svc.move_teachers, svc.notify_parents):
            with pytest.raises(ConflictException):
                await call(db, plan)


class TestTellingParents:
    async def test_once_with_neutral_wording(self, db, school, people):  # noqa: F811
        plan = await _plan(db, school)  # Cat repeats into 2B
        await svc.apply(db, plan)
        emails = {e["to"]: e["lines"][0] for e in await svc.notify_parents(db, plan)}
        assert emails[people["pa"].email] == f"Ann will be in Form 2A in {YEAR}."
        assert emails[people["pc"].email] == f"Cat will be in Form 2B in {YEAR}."
        assert "Eve has left" in emails[people["pe"].email]
        notes = (await db.execute(select(Notification.user_id).where(
            Notification.tenant_id == school.tid))).scalars().all()
        assert set(notes) == {people[p].id for p in ("pa", "pc", "pe")}
        with pytest.raises(ConflictException):
            await svc.notify_parents(db, plan)

    async def test_one_bad_email_does_not_stop_the_rest(self, monkeypatch):
        sent = []

        class Fake:
            async def send(self, *, to, **kw):
                if to == "bad":
                    raise RuntimeError
                sent.append((to, kw["template_name"]))

        monkeypatch.setattr("app.services.email_service.get_email_service", lambda: Fake())
        base = {"parent_name": "P", "tenant_name": "S", "year": YEAR, "lines": ["x"]}
        await ye.send_parent_emails([{**base, "to": "bad"}, {**base, "to": "ok"}])
        assert sent == [("ok", "year_end.html")]

    def test_email_template_renders_and_escapes(self):
        from app.services.email_service import get_email_service
        env = get_email_service()
        from jinja2 import Environment, FileSystemLoader
        html = Environment(loader=FileSystemLoader("app/templates/emails"), autoescape=True
                           ).get_template("year_end.html").render(
            parent_name="P", tenant_name="S", year=YEAR, lines=["<b>Ann</b> moves"],
            login_url="https://x", app_name="ClassUp")
        assert env and "&lt;b&gt;Ann" in html and str(YEAR) in html


class TestLeavers:
    async def test_list_and_re_enrol(self, db, school, people):  # noqa: F811
        plan = await _plan(db, school)
        await svc.apply(db, plan)
        rows = await svc.leavers(db)
        assert [(r["name"], r["class_name"], r["outcome"]) for r in rows] == [
            ("Z, Eve", "Form 5A", O.GRADUATED)]
        await svc.re_enrol(db, school.ids["eve"], school.cls["4A"])
        assert await _row(db, school.ids["eve"]) == (school.cls["4A"], True)
        assert await svc.leavers(db) == []
        with pytest.raises(NotFoundException):
            await svc.re_enrol(db, school.ids["ann"], None)

    async def test_re_enrol_rejects_foreign_class(self, db, school, people):  # noqa: F811
        plan = await _plan(db, school)
        await svc.apply(db, plan)
        with pytest.raises(ValidationException):
            await svc.re_enrol(db, school.ids["eve"], uuid.uuid4())

    async def _leave(self, db, school, days):  # noqa: F811
        plan = await _plan(db, school)
        await svc.apply(db, plan)
        await db.execute(update(StudentEnrollment).where(
            StudentEnrollment.student_id == school.ids["eve"],
        ).values(end_date=TODAY - timedelta(days=days)))

    async def _sees(self, db, school, parent):  # noqa: F811
        """Through a join, a subquery, and directly."""
        with as_user(parent):
            joined = bool(await get_student_service().get_my_children(db, parent.id))
            try:
                await svc.history(db, school.ids["eve"])
                nested = True
            except NotFoundException:
                nested = False
            direct = bool((await db.execute(select(ParentStudent).where(
                ParentStudent.parent_id == parent.id))).scalars().all())
        assert joined == nested == direct
        return joined

    async def test_access_lasts_a_year(self, db, school, people):  # noqa: F811
        await self._leave(db, school, 364)
        assert await self._sees(db, school, people["pe"])
        await db.execute(update(StudentEnrollment).where(
            StudentEnrollment.student_id == school.ids["eve"],
        ).values(end_date=TODAY - timedelta(days=366)))
        assert not await self._sees(db, school, people["pe"])
        # Staff still see the link; other families are unaffected.
        assert (await db.execute(select(ParentStudent.id).where(
            ParentStudent.parent_id == people["pe"].id))).scalar()
        with as_user(people["pa"]):
            assert await get_student_service().get_my_children(db, people["pa"].id)

    async def test_debt_keeps_access_until_paid(self, db, school, people):  # noqa: F811
        await self._leave(db, school, 500)
        inv = BillingInvoice(
            id=uuid.uuid4(), tenant_id=school.tid, student_id=school.ids["eve"],
            invoice_number=f"T-{uuid.uuid4().hex[:6]}", due_date=TODAY, subtotal=Decimal(5),
            total_amount=Decimal(5), amount_paid=Decimal(0), balance=Decimal(5),
            status="OVERDUE", created_by=school.admin.id)
        db.add(inv)
        await db.flush()
        assert await self._sees(db, school, people["pe"])
        inv.balance, inv.status = Decimal(0), "PAID"
        await db.flush()
        assert not await self._sees(db, school, people["pe"])

    async def test_re_enrolling_restores_access(self, db, school, people):  # noqa: F811
        await self._leave(db, school, 500)
        assert not await self._sees(db, school, people["pe"])
        await svc.re_enrol(db, school.ids["eve"], school.cls["5A"])
        assert await self._sees(db, school, people["pe"])

    async def test_inactive_without_history_keeps_access(self, db, school, people):  # noqa: F811
        await self._leave(db, school, 500)
        from sqlalchemy import delete
        await db.execute(delete(StudentEnrollment).where(
            StudentEnrollment.student_id == school.ids["eve"]))
        with as_user(people["pe"]):
            assert await get_student_service().get_my_children(db, people["pe"].id)

    async def test_read_only(self, db, school, people):  # noqa: F811
        await self._leave(db, school, 10)
        day = TODAY + timedelta(days=(7 - TODAY.weekday()) if TODAY.weekday() >= 5 else 0)
        with as_user(people["pe"]):
            with pytest.raises(ForbiddenException):
                await get_attendance_service().report_absence_by_parent(
                    db, school.ids["eve"], day, "ill")
            with pytest.raises(ForbiddenException):
                await get_student_service().update_student_parent_editable(
                    db, school.ids["eve"], people["pe"].id, StudentParentEditable(allergies="x"))


class TestClassSharingAcrossYears:
    async def test_photos_and_documents_follow_the_child(self, db, school, people):  # noqa: F811
        last_year = datetime.now(timezone.utc) - timedelta(days=3)
        shares = {}
        for label, cls, when in (("old1", "1A", last_year), ("old2", "2A", last_year),
                                 ("new2", "2A", datetime.now(timezone.utc))):
            p = PhotoShare(id=uuid.uuid4(), tenant_id=school.tid, class_id=school.cls[cls],
                           shared_by=school.admin.id, created_at=when)
            d = DocumentShare(id=uuid.uuid4(), tenant_id=school.tid, class_id=school.cls[cls],
                              scope="CLASS", title=label, shared_by=school.admin.id,
                              created_at=when)
            db.add_all([p, d])
            shares[p.id] = shares[d.id] = label
        plan = await _plan(db, school)
        await svc.apply(db, plan)
        for who, expected in (("pa", {"old1", "new2"}), ("pc", {"old2"})):
            uid = people[who].id
            with as_user(people[who]):
                for service in (get_photo_service(), get_document_service()):
                    seen = await service._get_parent_visible_share_ids(db, uid, school.tid)
                    assert {shares[i] for i in seen} == expected

    async def test_raw_student_without_history_uses_current_class(self, db, school, people):  # noqa: F811
        from sqlalchemy import delete
        await db.execute(delete(StudentEnrollment).where(
            StudentEnrollment.student_id == school.ids["ann"]))
        p = PhotoShare(id=uuid.uuid4(), tenant_id=school.tid, class_id=school.cls["1A"],
                       shared_by=school.admin.id)
        db.add(p)
        await db.flush()
        with as_user(people["pa"]):
            assert await get_photo_service()._get_parent_visible_share_ids(
                db, people["pa"].id, school.tid) == {p.id}


class TestNewTeacherHistory:
    async def test_sees_past_reports_and_attendance_of_current_students(self, db, school, people):  # noqa: F811
        tpl = ReportTemplate(id=uuid.uuid4(), tenant_id=school.tid, name="T",
                             report_type="REPORT_CARD", frequency="TERMLY", sections=[],
                             is_active=True)
        db.add(tpl)
        await db.flush()
        day = TODAY - timedelta(days=5)

        def report(child, cls, status, offset=0):
            r = DailyReport(id=uuid.uuid4(), tenant_id=school.tid,
                            student_id=school.ids[child], class_id=school.cls[cls],
                            template_id=tpl.id, report_date=day - timedelta(days=offset),
                            report_data={}, status=status, created_by=school.admin.id)
            db.add(r)
            return r.id

        ann_final = report("ann", "1A", "FINALIZED")
        ann_draft = report("ann", "1A", "DRAFT", 1)
        cat_final = report("cat", "2A", "FINALIZED")
        db.add(AttendanceRecord(
            id=uuid.uuid4(), tenant_id=school.tid, student_id=school.ids["ann"],
            class_id=school.cls["1A"], date=day, status="PRESENT", recorded_by=school.admin.id))
        await db.flush()
        plan = await _plan(db, school)
        await svc.apply(db, plan)

        new = _user(school.tid, Role.TEACHER.value, "new")
        db.add(new)
        await db.flush()
        db.add(TeacherClass(id=uuid.uuid4(), teacher_id=new.id, class_id=school.cls["2A"],
                            is_primary=True))
        await db.flush()
        with as_user(new):
            svc_r = get_report_service()
            assert await svc_r.get_report(db, ann_final)
            for hidden in (ann_draft, cat_final):  # other class's draft; last year's group
                try:
                    assert await svc_r.get_report(db, hidden) is None
                except NotFoundException:
                    pass
            records, total, _ = await get_attendance_service().get_student_attendance_history(
                db, school.ids["ann"], date_from=day)
            assert total == 1
            with pytest.raises(NotFoundException):
                await get_attendance_service().get_student_attendance_history(
                    db, school.ids["cat"], date_from=day)
        # The teacher who had 2A last year keeps the reports from then.
        with as_user(people["t2"]):
            assert await get_report_service().get_report(db, cat_final)
