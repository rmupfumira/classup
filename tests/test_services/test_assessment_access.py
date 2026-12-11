"""Assessment phase 2: who marks what, head / deputy head, admission numbers.

docs/assessment-reporting-design.md §3; owner decisions D2 + D3 (2026-12-11).
"""

from __future__ import annotations

import uuid

import httpx
import pytest
from sqlalchemy import select

from app.exceptions import ConflictException, ForbiddenException, NotFoundException, ValidationException
from app.main import app
from app.models import ClassSubject, ClassSubjectTeacher, Student, Subject, TeacherClass, Tenant
from app.models.exam import Exam, ExamSubject
from app.models.staff_responsibility import StaffResponsibility
from app.models.user import Role
from app.schemas.student import StudentCreate, StudentUpdate
from app.services import assessment_access as access
from app.services import staff_responsibility_service as resp
from app.services.exam_service import get_exam_service
from app.services.student_service import get_student_service
from app.utils.security import create_access_token
from tests.test_services.test_access_scope import _user, as_user, world  # noqa: F401


def _client(user) -> httpx.AsyncClient:
    token = create_access_token(user.id, user.tenant_id, user.role, f"{user.first_name} {user.last_name}")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                             cookies={"access_token": token})


async def _subjects_world(db, world, tenant, *, mode_on: bool):
    """Class A: class teacher = world teacher. Maths (taught in A by the
    maths teacher), English (no subject teacher). Class B: the world
    teacher teaches Art there as a subject teacher."""
    maths_t = _user(tenant.id, Role.TEACHER.value, "maths")
    db.add(maths_t)
    subjects = {}
    for name in ("Maths", "English", "Art"):
        subjects[name] = Subject(id=uuid.uuid4(), tenant_id=tenant.id, name=name,
                                 code=f"{name[:3].upper()}-{uuid.uuid4().hex[:4]}", is_active=True)
    db.add_all(subjects.values())
    await db.flush()
    a, b = world["class_a"].id, world["class_b"].id
    db.add_all([
        ClassSubject(id=uuid.uuid4(), class_id=a, subject_id=subjects["Maths"].id),
        ClassSubject(id=uuid.uuid4(), class_id=a, subject_id=subjects["English"].id),
        ClassSubject(id=uuid.uuid4(), class_id=b, subject_id=subjects["Art"].id),
        ClassSubject(id=uuid.uuid4(), class_id=b, subject_id=subjects["Maths"].id),
        ClassSubjectTeacher(id=uuid.uuid4(), class_id=a, subject_id=subjects["Maths"].id,
                            teacher_id=maths_t.id),
        ClassSubjectTeacher(id=uuid.uuid4(), class_id=b, subject_id=subjects["Art"].id,
                            teacher_id=world["teacher"].id),
    ])
    tenant.settings = {**(tenant.settings or {}), "subject_teacher_enabled": mode_on,
                       "features": {**(tenant.settings or {}).get("features", {}),
                                    "exam_management": True}}
    await db.commit()
    return maths_t, {k: v.id for k, v in subjects.items()}


async def _can(db, user, class_id, subject_id):
    return await access.can_mark(db, user_id=user.id, role=user.role,
                                 class_id=class_id, subject_id=subject_id)


class TestWhoMarks:
    async def test_subject_teachers_off_class_teacher_marks_everything(self, db, world, test_tenant):
        maths_t, s = await _subjects_world(db, world, test_tenant, mode_on=False)
        a, b = world["class_a"].id, world["class_b"].id
        assert await _can(db, world["teacher"], a, s["Maths"]) is True
        assert await _can(db, world["teacher"], a, s["English"]) is True
        # Assignments are ignored while the setting is off.
        assert await _can(db, maths_t, a, s["Maths"]) is False
        assert await _can(db, world["teacher"], b, s["Art"]) is False

    async def test_subject_teachers_on(self, db, world, test_tenant):
        maths_t, s = await _subjects_world(db, world, test_tenant, mode_on=True)
        a, b = world["class_a"].id, world["class_b"].id
        teacher = world["teacher"]
        # The maths teacher marks Maths in A only.
        assert await _can(db, maths_t, a, s["Maths"]) is True
        assert await _can(db, maths_t, b, s["Maths"]) is False
        assert await _can(db, maths_t, a, s["English"]) is False
        # The class teacher of A: not Maths (someone teaches it), English yes.
        assert await _can(db, teacher, a, s["Maths"]) is False
        assert await _can(db, teacher, a, s["English"]) is True
        # The same person teaches Art in B (both responsibilities, kept apart).
        assert await _can(db, teacher, b, s["Art"]) is True
        assert await _can(db, teacher, b, s["Maths"]) is False
        assert set(await access.marking_assignments(db, teacher.id)) == {
            (a, s["English"]), (b, s["Art"]),
        }
        assert set(await access.marking_assignments(db, maths_t.id)) == {(a, s["Maths"])}
        # Parents never mark; admins mark everything at their own school.
        assert await _can(db, world["parent_a"], a, s["English"]) is False
        assert await _can(db, world["admin"], b, s["Maths"]) is True

    async def test_subject_goes_back_to_class_teacher_when_its_teacher_leaves(
        self, db, world, test_tenant,
    ):
        maths_t, s = await _subjects_world(db, world, test_tenant, mode_on=True)
        a = world["class_a"].id
        maths_t.is_active = False
        await db.commit()
        assert await _can(db, world["teacher"], a, s["Maths"]) is True
        assert await _can(db, maths_t, a, s["Maths"]) is True  # row kept; the login is off

    async def test_no_marking_at_another_school(self, db, world, test_tenant):
        _maths_t, s = await _subjects_world(db, world, test_tenant, mode_on=False)
        foreign = world["foreign_class"].id
        # Even a forged class-teacher row on a foreign class does not help:
        # the class is checked against the current school.
        db.add(TeacherClass(id=uuid.uuid4(), teacher_id=world["teacher"].id, class_id=foreign,
                            is_primary=True))
        await db.commit()
        assert await _can(db, world["teacher"], foreign, s["English"]) is False
        assert await _can(db, world["admin"], foreign, s["English"]) is False
        with pytest.raises(ForbiddenException):
            await access.require_can_mark(db, user_id=world["teacher"].id, role=Role.TEACHER.value,
                                          class_id=foreign, subject_id=s["English"])


class TestExamPapers:
    async def test_class_teacher_sees_but_cannot_mark_a_taught_subject(self, db, world, test_tenant):
        maths_t, s = await _subjects_world(db, world, test_tenant, mode_on=True)
        exam = Exam(id=uuid.uuid4(), tenant_id=test_tenant.id, class_id=world["class_a"].id,
                    name="End of term", academic_year="2026", term=3)
        db.add(exam)
        await db.flush()
        maths = ExamSubject(id=uuid.uuid4(), tenant_id=test_tenant.id, exam_id=exam.id,
                            subject_id=s["Maths"], paper_name="Paper 1", total_marks=60)
        english = ExamSubject(id=uuid.uuid4(), tenant_id=test_tenant.id, exam_id=exam.id,
                              subject_id=s["English"], paper_name="Paper 1", total_marks=60)
        db.add_all([maths, english])
        await db.commit()
        svc = get_exam_service()
        row = [{"student_id": str(world["child_a"].id), "marks_obtained": 54}]

        with as_user(world["teacher"]):
            exam_row = await svc.get_exam(db, exam.id)
            assert await svc.markable_paper_ids(db, exam_row) == {english.id}
            assert await svc.list_results(db, maths.id) == []          # oversight: may look
            with pytest.raises(NotFoundException):
                await svc.save_results(db, maths.id, rows=row)          # but not mark
            saved = await svc.save_results(db, english.id, rows=row)
            assert saved[0].marks_obtained == 54
        with as_user(maths_t):
            exam_row = await svc.get_exam(db, exam.id)
            assert await svc.markable_paper_ids(db, exam_row) == {maths.id}
            assert (await svc.save_results(db, maths.id, rows=row))[0].marks_obtained == 54
            with pytest.raises(NotFoundException):
                await svc.save_results(db, english.id, rows=row)


class TestHead:
    async def test_head_and_deputy(self, db, world, test_tenant):
        teacher, admin = world["teacher"], world["admin"]
        assert await access.is_head(db, user_id=admin.id, role=admin.role) is True   # D2
        assert await access.is_head(db, user_id=teacher.id, role=teacher.role) is False
        with pytest.raises(ForbiddenException):
            await access.require_head(db, user_id=teacher.id, role=teacher.role)

        row = await resp.assign(db, user_id=teacher.id, responsibility="deputy_head",
                                assigned_by=admin.id)
        await db.commit()
        assert row.responsibility == "DEPUTY_HEAD"
        assert await access.is_head(db, user_id=teacher.id, role=teacher.role) is True
        with pytest.raises(ConflictException):
            await resp.assign(db, user_id=teacher.id, responsibility="DEPUTY_HEAD", assigned_by=admin.id)
        # Also head: a second responsibility, not a duplicate.
        await resp.assign(db, user_id=teacher.id, responsibility="HEAD", assigned_by=admin.id)
        await db.commit()
        assert [r["label"] for r in map(resp.to_dict, await resp.list_live(db))] == ["Deputy head", "Head"]

        # A deactivated head is no longer head.
        teacher.is_active = False
        await db.commit()
        assert await access.is_head(db, user_id=teacher.id, role=teacher.role) is False
        teacher.is_active = True
        await db.commit()

        for r in await resp.list_live(db):
            await resp.remove(db, r.id)
        await db.commit()
        assert await access.is_head(db, user_id=teacher.id, role=teacher.role) is False
        assert (await db.execute(select(StaffResponsibility).where(
            StaffResponsibility.user_id == teacher.id))).scalars().all()  # history kept
        with pytest.raises(NotFoundException):
            await resp.remove(db, row.id)

    async def test_only_staff_of_this_school(self, db, world, test_tenant):
        with pytest.raises(ValidationException):
            await resp.assign(db, user_id=world["parent_a"].id, responsibility="HEAD", assigned_by=None)
        with pytest.raises(NotFoundException):
            await resp.assign(db, user_id=world["foreign_parent"].id, responsibility="HEAD",
                              assigned_by=None)
        with pytest.raises(ValidationException):
            await resp.assign(db, user_id=world["teacher"].id, responsibility="BURSAR", assigned_by=None)

    async def test_api_is_for_school_admins(self, db, world, test_tenant):
        teacher = world["teacher"]
        async with _client(world["admin"]) as c:
            r = await c.post("/api/v1/staff-responsibilities",
                             json={"user_id": str(teacher.id), "responsibility": "HEAD"})
            assert r.status_code == 201 and r.json()["data"]["label"] == "Head"
            rid = r.json()["data"]["id"]
            assert (await c.post("/api/v1/staff-responsibilities",
                                 json={"user_id": str(teacher.id), "responsibility": "HEAD"})).status_code == 409
            listed = (await c.get("/api/v1/staff-responsibilities")).json()["data"]
            assert [x["name"] for x in listed] == [f"{teacher.first_name} {teacher.last_name}"]
            page = await c.get("/settings/general")
            assert page.status_code == 200 and "School leadership" in page.text
            assert f"{teacher.first_name} {teacher.last_name}" in page.text
        async with _client(teacher) as c:
            assert (await c.get("/api/v1/staff-responsibilities")).status_code == 403
            assert (await c.delete(f"/api/v1/staff-responsibilities/{rid}")).status_code == 403
        async with _client(world["admin"]) as c:
            assert (await c.delete(f"/api/v1/staff-responsibilities/{rid}")).status_code == 200
            assert (await c.get("/api/v1/staff-responsibilities")).json()["data"] == []


class TestAdmissionNumber:
    async def test_unique_per_school(self, db, world, test_tenant):
        svc = get_student_service()
        with as_user(world["admin"]):
            s1, _ = await svc.create_student(db, StudentCreate(
                first_name="Mikayla", last_name="M", admission_number="  WH-0042 "))
            assert s1.admission_number == "WH-0042"
            with pytest.raises(ConflictException):
                await svc.create_student(db, StudentCreate(
                    first_name="Other", last_name="O", admission_number="wh-0042"))
            blank, _ = await svc.create_student(db, StudentCreate(
                first_name="No", last_name="Number", admission_number="  "))
            assert blank.admission_number is None
            # Saving a learner with their own number is fine; taking another's is not.
            same = await svc.update_student(db, s1.id, StudentUpdate(admission_number="WH-0042"))
            assert same.admission_number == "WH-0042"
            with pytest.raises(ConflictException):
                await svc.update_student(db, blank.id, StudentUpdate(admission_number="WH-0042"))
        # Another school may use the same number.
        db.add(Student(id=uuid.uuid4(), tenant_id=world["other_tenant"].id, first_name="F",
                       last_name="F", admission_number="WH-0042", is_active=True))
        await db.commit()

    async def test_number_of_a_removed_learner_can_be_reused(self, db, world, test_tenant):
        from datetime import datetime, timezone

        svc = get_student_service()
        with as_user(world["admin"]):
            gone, _ = await svc.create_student(db, StudentCreate(
                first_name="Gone", last_name="G", admission_number="A-1"))
            gone.deleted_at = datetime.now(timezone.utc)
            await db.flush()
            again, _ = await svc.create_student(db, StudentCreate(
                first_name="New", last_name="N", admission_number="A-1"))
            assert again.admission_number == "A-1"


async def test_tenant_model_flag_still_read():
    t = Tenant(name="x", slug="x", email="x@x", settings={"subject_teacher_enabled": True})
    assert t.subject_teacher_enabled is True
