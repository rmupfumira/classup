"""Assessment phase 4: series, subject structures, materialised class exams,
"My marking", the mark sheet, subject comments and the submission workflow.

docs/assessment-reporting-design.md §4.1, §4.1a, §7.
"""

from __future__ import annotations

import uuid

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from app.exceptions import ForbiddenException, NotFoundException, ValidationException
from app.main import app
from app.models import ClassSubject, ClassSubjectTeacher, Notification, Subject
from app.models.assessment import SubjectComment, SubjectStructure
from app.models.exam import Exam, ExamSubject
from app.models.grade_level import GradeLevel
from app.models.user import Role
from app.services import assessment_maths as maths
from app.services.assessment_series_service import (
    clean_components,
    get_assessment_series_service,
    paper_weights,
)
from app.services.exam_service import get_exam_service, subject_methods
from app.services.marking_service import get_marking_service
from app.utils.security import create_access_token
from tests.test_services.test_access_scope import _user, as_user, world  # noqa: F401

series_svc = get_assessment_series_service()
marking = get_marking_service()


def _client(user) -> httpx.AsyncClient:
    token = create_access_token(user.id, user.tenant_id, user.role, user.first_name)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                             cookies={"access_token": token})


@pytest_asyncio.fixture
async def school(db, world, test_tenant):
    """Grade 4 with classes A (class teacher = world teacher) and B. Maths
    and English in both; a maths teacher teaches Maths in A (subject
    teachers on). Ann is in A, Ben in B."""
    g4 = GradeLevel(id=uuid.uuid4(), tenant_id=test_tenant.id, name="Grade 4",
                    code=f"G4-{uuid.uuid4().hex[:4]}", display_order=4, is_active=True)
    maths_t = _user(test_tenant.id, Role.TEACHER.value, "maths")
    stranger = _user(test_tenant.id, Role.TEACHER.value, "stranger")
    db.add_all([g4, maths_t, stranger])
    await db.flush()
    world["class_a"].grade_level_id = g4.id
    world["class_b"].grade_level_id = g4.id
    subj = {}
    for name in ("Maths", "English"):
        subj[name] = Subject(id=uuid.uuid4(), tenant_id=test_tenant.id, name=name,
                             code=f"{name[:3].upper()}-{uuid.uuid4().hex[:4]}", is_active=True,
                             default_total_marks=100)
    db.add_all(subj.values())
    await db.flush()
    for klass in (world["class_a"], world["class_b"]):
        for s in subj.values():
            db.add(ClassSubject(id=uuid.uuid4(), class_id=klass.id, subject_id=s.id, total_marks=100))
    db.add(ClassSubjectTeacher(id=uuid.uuid4(), class_id=world["class_a"].id,
                               subject_id=subj["Maths"].id, teacher_id=maths_t.id))
    test_tenant.settings = {**(test_tenant.settings or {}), "subject_teacher_enabled": True}
    await db.commit()
    return {**world, "g4": g4, "maths_t": maths_t, "stranger": stranger,
            "maths": subj["Maths"].id, "english": subj["English"].id}


async def _series(db, school, name="End of Term 3"):
    with as_user(school["admin"]):
        s = await series_svc.create_series(db, name=name, academic_year="2026", term=3,
                                           grade_level_ids=[school["g4"].id])
    await db.commit()
    return s


async def _exam_for(db, series, klass):
    return (await db.execute(select(Exam).where(Exam.series_id == series.id,
                                                Exam.class_id == klass.id))).scalar_one()


async def _structure(db, series, subject_id):
    return (await db.execute(select(SubjectStructure).where(
        SubjectStructure.series_id == series.id, SubjectStructure.subject_id == subject_id,
    ))).scalar_one()


def _who(user):
    return {"user_id": user.id, "role": user.role}


class TestStructureMaths:
    def test_weights_add_to_100(self):
        assert paper_weights([{"weight": 60}, {"weight": 40}]) == [60, 40]
        assert sum(paper_weights([{"weight": 1}] * 3)) == 100
        assert paper_weights([{"weight": 0}, {"weight": 0}]) == [50, 50]

    def test_clean_components(self):
        out = clean_components([{"name": "P1", "possible": 60}, {"name": "", "possible": 40}], "SUM")
        assert [c["name"] for c in out] == ["P1", "Paper 2"] and out[0]["weight"] == 60
        for bad, agg in (([], "SUM"), ([{"possible": 0}], "SUM"), ([{"name": "a", "possible": 5},
                         {"name": "A", "possible": 5}], "SUM"), ([{"possible": 5, "kind": "X"}], "SUM"),
                         ([{"possible": 5, "weight": 0}, {"possible": 5, "weight": 0}], "WEIGHTED"),
                         ([{"possible": 5}], "AVG")):
            with pytest.raises(ValidationException):
                clean_components(bad, agg)

    def test_several_papers_default_to_equal_weights(self):
        out = clean_components([{"name": "P1", "possible": 60}, {"name": "P2", "possible": 40}], "WEIGHTED")
        assert [c["weight"] for c in out] == [50.0, 50.0]
        assert paper_weights(out) == [50, 50]
        three = clean_components([{"possible": 40}, {"possible": 60}, {"possible": 100}], "WEIGHTED")
        assert sum(paper_weights(three)) == 100 and max(paper_weights(three)) - min(paper_weights(three)) <= 1

    def test_school_weights_are_kept(self):
        out = clean_components([{"possible": 60, "weight": 70}, {"possible": 40, "weight": 30}], "WEIGHTED")
        assert paper_weights(out) == [70, 30]

    def test_some_weights_missing_is_refused(self):
        with pytest.raises(ValidationException) as err:
            clean_components([{"possible": 60, "weight": 70}, {"possible": 40}], "WEIGHTED")
        assert "every paper" in err.value.errors[0]["message"]

    def test_single_paper_counts_100(self):
        assert clean_components([{"possible": 80}], "WEIGHTED")[0]["weight"] == 100.0
        assert clean_components([{"possible": 80, "weight": 0}], "WEIGHTED")[0]["weight"] == 100.0
        assert clean_components([{"possible": 80}], "SUM")[0]["weight"] == 80.0

    def test_add_up_follows_possible_marks(self):
        out = clean_components([{"possible": 60, "weight": 10}, {"possible": 40, "weight": 90}], "SUM")
        assert paper_weights(out) == [60, 40]


class TestSeries:
    async def test_create_materialises_class_exams(self, db, school):
        s = await _series(db, school)
        exams = (await db.execute(select(Exam).where(Exam.series_id == s.id))).scalars().all()
        assert {e.class_id for e in exams} == {school["class_a"].id, school["class_b"].id}
        assert all(e.name == "End of Term 3" and e.term == 3 for e in exams)
        st = await _structure(db, s, school["english"])
        assert st.components == [{"name": "Paper 1", "kind": "PAPER", "possible": 100, "weight": 100.0}]

    async def test_curriculum_papers_start_with_equal_weights(self, db, school, test_tenant):
        """ZIMSEC English has two papers: they count equally until the school sets weights."""
        eng = await db.get(Subject, school["english"])
        eng.code = "ZS-ENG-O"
        test_tenant.settings = {**(test_tenant.settings or {}), "curriculum_pack": "ZW_ZIMSEC"}
        await db.commit()
        s = await _series(db, school)
        st = await _structure(db, s, school["english"])
        assert st.aggregation == "WEIGHTED" and len(st.components) == 2
        assert [c["weight"] for c in st.components] == [50.0, 50.0]
        exam_a = await _exam_for(db, s, school["class_a"])
        papers = (await db.execute(select(ExamSubject).where(
            ExamSubject.exam_id == exam_a.id, ExamSubject.subject_id == school["english"],
        ).order_by(ExamSubject.display_order))).scalars().all()
        assert [p.weight_percent for p in papers] == [50, 50]

    async def test_structure_change_rebuilds_papers_and_locks_after_marks(self, db, school):
        s = await _series(db, school)
        st = await _structure(db, s, school["english"])
        with as_user(school["admin"]):
            await series_svc.update_structure(db, st.id, aggregation="SUM", components=[
                {"name": "Paper 1", "possible": 60}, {"name": "Paper 2", "possible": 40}])
        await db.commit()
        exam_a = await _exam_for(db, s, school["class_a"])
        papers = (await db.execute(select(ExamSubject).where(
            ExamSubject.exam_id == exam_a.id, ExamSubject.subject_id == school["english"],
        ).order_by(ExamSubject.display_order))).scalars().all()
        assert [(p.paper_name, p.total_marks, p.weight_percent) for p in papers] == [
            ("Paper 1", 60, 60), ("Paper 2", 40, 40)]
        assert (await subject_methods(db, exam_a))[school["english"]] == maths.SUM
        # A mark → the structure is locked.
        with as_user(school["teacher"]):
            await marking.save(db, exam_id=exam_a.id, subject_id=school["english"], **_who(school["teacher"]),
                               cells=[{"student_id": str(school["child_a"].id),
                                       "exam_subject_id": str(papers[0].id), "marks": 54}])
        await db.commit()
        listed = await series_svc.list_structures(db, s)
        assert next(x for x in listed if x["subject_id"] == str(school["english"]))["locked"] is True
        with as_user(school["admin"]), pytest.raises(ValidationException):
            await series_svc.update_structure(db, st.id, aggregation="SUM", components=[{"possible": 100}])

    async def test_copy_forward_and_attach_existing_exam(self, db, school):
        s1 = await _series(db, school)
        st = await _structure(db, s1, school["english"])
        with as_user(school["admin"]):
            await series_svc.update_structure(db, st.id, aggregation="WEIGHTED", components=[
                {"name": "Paper 1", "possible": 60, "weight": 50}, {"name": "Paper 2", "possible": 40, "weight": 50}])
            # A stand-alone exam with the next series' name is attached, not duplicated.
            lone = await get_exam_service().create_exam(db, name="Mid-year", class_id=school["class_a"].id,
                                                        academic_year="2026", term=3)
            await db.commit()
            s2 = await series_svc.create_series(db, name="Mid-year", academic_year="2026", term=3,
                                                grade_level_ids=[school["g4"].id])
        await db.commit()
        st2 = await _structure(db, s2, school["english"])
        assert st2.aggregation == "WEIGHTED" and [c["possible"] for c in st2.components] == [60, 40]
        await db.refresh(lone)
        assert lone.series_id == s2.id

    async def test_status_and_validation(self, db, school):
        s = await _series(db, school)
        with as_user(school["admin"]):
            with pytest.raises(ValidationException):
                await series_svc.set_status(db, s.id, "CLOSED")
            await series_svc.set_status(db, s.id, "OPEN")
            with pytest.raises(Exception):
                await series_svc.create_series(db, name="End of Term 3", academic_year="2026", term=3,
                                               grade_level_ids=[school["g4"].id])
            for bad in ({"grade_level_ids": []}, {"grade_level_ids": [uuid.uuid4()]},
                        {"academic_year": "26"}, {"term": 5}, {"name": " "}):
                args = {"name": "X", "academic_year": "2026", "term": 1,
                        "grade_level_ids": [school["g4"].id], **bad}
                with pytest.raises(ValidationException):
                    await series_svc.create_series(db, **args)


class TestMarking:
    async def test_my_marking_follows_the_marking_rule(self, db, school):
        await _series(db, school)
        mine = lambda rows: {(r["class_name"], r["subject_name"]) for r in rows}  # noqa: E731
        with as_user(school["maths_t"]):
            rows = await marking.my_assignments(db, **_who(school["maths_t"]))
        assert mine(rows) == {(school["class_a"].name, "Maths")}
        with as_user(school["teacher"]):
            rows = await marking.my_assignments(db, **_who(school["teacher"]))
        assert mine(rows) == {(school["class_a"].name, "English")}  # Maths has its own teacher
        with as_user(school["admin"]):
            rows = await marking.my_assignments(db, **_who(school["admin"]))
        assert len(mine(rows)) == 4
        assert all(r["status"]["state"] == "NOT_STARTED" for r in rows)

    async def test_sheet_access(self, db, school):
        s = await _series(db, school)
        exam_a = await _exam_for(db, s, school["class_a"])
        with as_user(school["teacher"]):  # class teacher sees Maths but can't mark it
            sheet = await marking.sheet(db, exam_id=exam_a.id, subject_id=school["maths"], **_who(school["teacher"]))
        assert sheet["can_edit"] is False and sheet["can_decide"] is True
        assert [x["name"] for x in sheet["learners"]] == ["A, Ann"]
        with as_user(school["stranger"]), pytest.raises(NotFoundException):
            await marking.sheet(db, exam_id=exam_a.id, subject_id=school["maths"], **_who(school["stranger"]))
        with as_user(school["teacher"]), pytest.raises(ForbiddenException):
            await marking.save(db, exam_id=exam_a.id, subject_id=school["maths"], **_who(school["teacher"]),
                               comments=[{"student_id": str(school["child_a"].id), "body": "x"}])

    async def test_full_workflow(self, db, school, test_tenant):
        # D5 setting: the class teacher accepts submitted subjects.
        test_tenant.settings = {**(test_tenant.settings or {}), "academics": {"class_teacher_accepts": True}}
        await db.commit()
        s = await _series(db, school)
        exam_a = await _exam_for(db, s, school["class_a"])
        st = await _structure(db, s, school["maths"])
        with as_user(school["admin"]):
            await series_svc.update_structure(db, st.id, aggregation="SUM", components=[
                {"name": "Paper 1", "possible": 60}, {"name": "Paper 2", "possible": 40}])
        await db.commit()
        mt, ann = school["maths_t"], str(school["child_a"].id)
        with as_user(mt):
            sheet = await marking.sheet(db, exam_id=exam_a.id, subject_id=school["maths"], **_who(mt))
            p1, p2 = [p["id"] for p in sheet["papers"]]
            out = await marking.save(db, exam_id=exam_a.id, subject_id=school["maths"], **_who(mt),
                                     cells=[{"student_id": ann, "exam_subject_id": p1, "marks": 57}],
                                     comments=[{"student_id": ann, "body": "Excellent work"}])
            assert out["results"][ann]["complete"] is False
            with pytest.raises(ValidationException):  # Ann still needs Paper 2
                await marking.submit(db, exam_id=exam_a.id, subject_id=school["maths"], **_who(mt))
            out = await marking.save(db, exam_id=exam_a.id, subject_id=school["maths"], **_who(mt),
                                     cells=[{"student_id": ann, "exam_subject_id": p2, "marks": 39}])
            assert out["results"][ann]["percentage"] == 96
            done = await marking.submit(db, exam_id=exam_a.id, subject_id=school["maths"], **_who(mt))
            assert done["state"] == "SUBMITTED"
            with pytest.raises(ValidationException):  # locked once submitted
                await marking.save(db, exam_id=exam_a.id, subject_id=school["maths"], **_who(mt),
                                   cells=[{"student_id": ann, "exam_subject_id": p2, "marks": 30}])
            with pytest.raises(ForbiddenException):  # a subject teacher can't return their own
                await marking.decide(db, exam_id=exam_a.id, subject_id=school["maths"], **_who(mt),
                                     action="return", reason="x")
        await db.commit()
        # The class teacher was told; the class teacher returns it.
        notes = (await db.execute(select(Notification).where(
            Notification.user_id == school["teacher"].id, Notification.notification_type == "MARKS_SUBMITTED",
        ))).scalars().all()
        assert len(notes) == 1
        with as_user(school["teacher"]):
            with pytest.raises(ValidationException):
                await marking.decide(db, exam_id=exam_a.id, subject_id=school["maths"],
                                     **_who(school["teacher"]), action="return", reason=" ")
            back = await marking.decide(db, exam_id=exam_a.id, subject_id=school["maths"],
                                        **_who(school["teacher"]), action="return", reason="Check paper 2")
        await db.commit()
        assert back["state"] == "RETURNED"
        returned = (await db.execute(select(Notification).where(
            Notification.user_id == mt.id, Notification.notification_type == "MARKS_RETURNED",
        ))).scalars().all()
        assert len(returned) == 1 and "Check paper 2" in returned[0].body
        with as_user(mt):
            sheet = await marking.sheet(db, exam_id=exam_a.id, subject_id=school["maths"], **_who(mt))
            assert sheet["submission"]["return_reason"] == "Check paper 2" and sheet["can_edit"]
            await marking.save(db, exam_id=exam_a.id, subject_id=school["maths"], **_who(mt),
                               cells=[{"student_id": ann, "exam_subject_id": p2, "status": "ABSENT"}])
            await marking.submit(db, exam_id=exam_a.id, subject_id=school["maths"], **_who(mt))
        with as_user(school["admin"]):
            ok = await marking.decide(db, exam_id=exam_a.id, subject_id=school["maths"],
                                      **_who(school["admin"]), action="accept")
        await db.commit()
        assert ok["state"] == "ACCEPTED"
        comment = (await db.execute(select(SubjectComment).where(SubjectComment.exam_id == exam_a.id))).scalar_one()
        assert comment.body == "Excellent work" and comment.author_id == mt.id
        with as_user(mt):
            rows = await marking.my_assignments(db, **_who(mt))
        assert rows[0]["status"]["state"] == "ACCEPTED" and rows[0]["entered"] == 1

    async def test_comment_rules_and_closed_series(self, db, school):
        s = await _series(db, school)
        exam_a = await _exam_for(db, s, school["class_a"])
        t = school["teacher"]
        with as_user(t):
            with pytest.raises(ValidationException):
                await marking.save(db, exam_id=exam_a.id, subject_id=school["english"], **_who(t),
                                   comments=[{"student_id": str(school["child_a"].id), "body": "x" * 501}])
            with pytest.raises(ValidationException):  # Ben is in class B
                await marking.save(db, exam_id=exam_a.id, subject_id=school["english"], **_who(t),
                                   comments=[{"student_id": str(school["child_b"].id), "body": "Good"}])
            await marking.save(db, exam_id=exam_a.id, subject_id=school["english"], **_who(t),
                               comments=[{"student_id": str(school["child_a"].id), "body": "Good"}])
            await marking.save(db, exam_id=exam_a.id, subject_id=school["english"], **_who(t),
                               comments=[{"student_id": str(school["child_a"].id), "body": ""}])
        await db.commit()
        assert (await db.execute(select(SubjectComment).where(SubjectComment.exam_id == exam_a.id))).first() is None
        with as_user(school["admin"]):
            await series_svc.set_status(db, s.id, "OPEN")
            await series_svc.set_status(db, s.id, "CLOSED")
        await db.commit()
        with as_user(t), pytest.raises(ValidationException):
            await marking.save(db, exam_id=exam_a.id, subject_id=school["english"], **_who(t),
                               comments=[{"student_id": str(school["child_a"].id), "body": "Late"}])


class TestApi:
    async def test_series_api_admin_only_and_marking_api(self, db, school):
        async with _client(school["admin"]) as c:
            r = await c.post("/api/v1/assessment-series", json={
                "name": "End of Term 1", "academic_year": "2026", "term": 1,
                "grade_level_ids": [str(school["g4"].id)]})
            assert r.status_code == 201, r.text
            data = r.json()["data"]
            assert len(data["structures"]) == 2
            sid = data["id"]
            st = data["structures"][0]["id"]
            r = await c.put(f"/api/v1/assessment-series/structures/{st}", json={
                "aggregation": "SUM", "components": [{"name": "P1", "possible": 50}, {"name": "P2", "possible": 50}]})
            assert r.status_code == 200, r.text
            assert (await c.post(f"/api/v1/assessment-series/{sid}/status", json={"status": "open"})).status_code == 200
            assert (await c.get("/api/v1/assessment-series")).json()["data"][0]["status"] == "OPEN"
        async with _client(school["teacher"]) as c:
            assert (await c.get("/api/v1/assessment-series")).status_code == 403
            rows = (await c.get("/api/v1/marking/my-assignments?academic_year=2026&term=1")).json()["data"]
            assert {r["subject_name"] for r in rows} == {"English"}
            row = rows[0]
            r = await c.get(f"/api/v1/marking/{row['exam_id']}/{row['subject_id']}")
            assert r.status_code == 200 and r.json()["data"]["can_edit"] is True
            paper = r.json()["data"]["papers"][0]["id"]
            r = await c.put(f"/api/v1/marking/{row['exam_id']}/{row['subject_id']}", json={
                "cells": [{"student_id": str(school["child_a"].id), "exam_subject_id": paper, "status": "EXEMPT"}]})
            assert r.status_code == 200, r.text
        async with _client(school["maths_t"]) as c:
            r = await c.put(f"/api/v1/marking/{row['exam_id']}/{row['subject_id']}", json={
                "cells": [{"student_id": str(school["child_a"].id), "exam_subject_id": paper, "marks": 5}]})
            assert r.status_code == 403


class TestPages:
    async def test_pages_render(self, db, school, test_tenant):
        # Billing on: the navbar calls the global term() — a context
        # variable named "term" used to shadow it (500 on /marking).
        test_tenant.settings = {**(test_tenant.settings or {}),
                                "features": {**(test_tenant.settings or {}).get("features", {}), "billing": True}}
        await db.commit()
        s = await _series(db, school)
        exam_a = await _exam_for(db, s, school["class_a"])
        async with _client(school["admin"]) as c:
            for path in ("/assessment/series", f"/assessment/series/{s.id}", "/marking",
                         "/marking?academic_year=2026&term=3", f"/marking/{exam_a.id}/{school['english']}"):
                r = await c.get(path)
                assert r.status_code == 200, (path, r.status_code)
            assert "End of Term 3" in (await c.get("/assessment/series")).text
        async with _client(school["teacher"]) as c:
            r = await c.get("/marking")
            assert r.status_code == 200 and "English" in r.text and "Maths" not in r.text
            assert (await c.get("/assessment/series")).status_code == 302
            # A sheet the teacher can't see goes back to the list.
            r = await c.get(f"/marking/{exam_a.id}/{uuid.uuid4()}")
            assert r.status_code == 302 and r.headers["location"] == "/marking"
        async with _client(school["parent_a"]) as c:
            assert (await c.get("/marking")).status_code == 302

    async def test_submission_row_created_once(self, db, school):
        """Two autosaves of one subject together must not both insert the
        submission row (unique violation seen in the browser)."""
        s = await _series(db, school)
        exam_a = await _exam_for(db, s, school["class_a"])
        a = await marking._submission(db, exam_a, school["english"], create=True)
        b = await marking._submission(db, exam_a, school["english"], create=True)
        assert a.id == b.id


class TestAcceptancePolicy:
    async def test_default_accepts_on_submit_and_comments_rule(self, db, school, test_tenant):
        test_tenant.settings = {**(test_tenant.settings or {}), "academics": {"comments_required": True}}
        await db.commit()
        s = await _series(db, school)
        exam_a = await _exam_for(db, s, school["class_a"])
        mt, ann = school["maths_t"], str(school["child_a"].id)
        with as_user(mt):
            sheet = await marking.sheet(db, exam_id=exam_a.id, subject_id=school["maths"], **_who(mt))
            cells = [{"student_id": ann, "exam_subject_id": p["id"], "marks": 10} for p in sheet["papers"]]
            await marking.save(db, exam_id=exam_a.id, subject_id=school["maths"], **_who(mt), cells=cells)
            with pytest.raises(ValidationException) as err:
                await marking.submit(db, exam_id=exam_a.id, subject_id=school["maths"], **_who(mt))
            assert err.value.errors[0]["field"] == "comments" and "comment" in err.value.errors[0]["message"]
            await marking.save(db, exam_id=exam_a.id, subject_id=school["maths"], **_who(mt),
                               comments=[{"student_id": ann, "body": "Keep going"}])
            done = await marking.submit(db, exam_id=exam_a.id, subject_id=school["maths"], **_who(mt))
        assert done["state"] == "ACCEPTED"
