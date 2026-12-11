"""Assessment phase 8: real-world scenarios end to end (design §10, phase 8).

1. The reference card (Washington Hill Junior School, Grade 4, Term 3 2026):
   six subjects of two papers each, entered on the mark sheet, submitted,
   remarked, approved, published — the card prints 86 · 81 · 96 · 94 · 96 ·
   88, 541 / 600, 6 units, Pass.
2. A Form 3 of three classes with subject teachers: ties, an absence, an
   exemption, class and grade positions, a head who is a teacher, and an
   amendment that moves other learners' grade positions.
"""

from __future__ import annotations

import uuid

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.exceptions import ForbiddenException
from app.models.academic import ClassSubject, ClassSubjectTeacher, GradingSystem, Subject
from app.models.exam import Exam
from app.models.grade_level import GradeLevel
from app.models.notification import Notification
from app.models.report_card import ReportCard
from app.models.school_class import SchoolClass, TeacherClass
from app.models.student import ParentStudent, Student
from app.models.assessment import SubjectStructure
from app.models.user import Role
from app.services import report_card_pdf
from app.services import staff_responsibility_service as resp
from app.services.assessment_series_service import get_assessment_series_service
from app.services.marking_service import get_marking_service
from app.services.report_card_service import get_report_card_service
from tests.test_services.test_access_scope import _user, as_user

series_svc = get_assessment_series_service()
marking = get_marking_service()
cards = get_report_card_service()

ZW = [{"min": 80, "max": 100, "grade": "A", "points": 1}, {"min": 70, "max": 79, "grade": "B", "points": 2},
      {"min": 60, "max": 69, "grade": "C", "points": 3}, {"min": 50, "max": 59, "grade": "D", "points": 4},
      {"min": 0, "max": 49, "grade": "U", "points": 9}]


def _who(u):
    return {"user_id": u.id, "role": u.role}


async def _subjects(db, tenant, names):
    out = {}
    for i, name in enumerate(names):
        s = Subject(id=uuid.uuid4(), tenant_id=tenant.id, name=name, code=f"S{i}-{uuid.uuid4().hex[:4]}",
                    is_active=True, default_total_marks=100, display_order=i)
        db.add(s)
        out[name] = s
    await db.flush()
    return out


async def _class(db, tenant, grade, name, teacher, subjects):
    c = SchoolClass(id=uuid.uuid4(), tenant_id=tenant.id, name=name, grade_level_id=grade.id, is_active=True)
    db.add(c)
    await db.flush()
    db.add(TeacherClass(id=uuid.uuid4(), teacher_id=teacher.id, class_id=c.id, is_primary=True))
    for i, s in enumerate(subjects.values()):
        db.add(ClassSubject(id=uuid.uuid4(), class_id=c.id, subject_id=s.id, total_marks=100, display_order=i))
    await db.flush()
    return c


async def _student(db, tenant, klass, first, last):
    s = Student(id=uuid.uuid4(), tenant_id=tenant.id, first_name=first, last_name=last, class_id=klass.id,
                is_active=True)
    db.add(s)
    await db.flush()
    return s


async def _structure(db, series, subject_id, papers):
    st = (await db.execute(select(SubjectStructure).where(
        SubjectStructure.series_id == series.id, SubjectStructure.subject_id == subject_id))).scalar_one()
    await series_svc.update_structure(db, st.id, aggregation="SUM",
                                      components=[{"name": f"Paper {i + 1}", "possible": p}
                                                  for i, p in enumerate(papers)])


async def _enter(db, user, exam, subject_id, marks: dict):
    """marks: {student: [paper1, paper2, ...]} — numbers, "A" or "E"."""
    with as_user(user):
        sheet = await marking.sheet(db, exam_id=exam.id, subject_id=subject_id, **_who(user))
        paper_ids = [p["id"] for p in sheet["papers"]]
        cells = []
        for stu, values in marks.items():
            for pid, v in zip(paper_ids, values):
                cell = {"student_id": str(stu.id), "exam_subject_id": pid}
                cell.update({"status": "ABSENT"} if v == "A" else {"status": "EXEMPT"} if v == "E" else {"marks": v})
                cells.append(cell)
        await marking.save(db, exam_id=exam.id, subject_id=subject_id, **_who(user), cells=cells)
        await marking.submit(db, exam_id=exam.id, subject_id=subject_id, **_who(user))
    await db.commit()


async def _card_of(db, series, student) -> ReportCard:
    card = (await db.execute(select(ReportCard).where(ReportCard.series_id == series.id,
                                                      ReportCard.student_id == student.id))).scalar_one()
    await db.refresh(card)
    return card


async def _remark_submit(db, teacher, series, klass, remark="A good term."):
    with as_user(teacher):
        board = await cards.board(db, series, klass.id, **_who(teacher))
        for row in board["learners"]:
            await cards.save_remark(db, row["card_id"], remark=remark, **_who(teacher))
        out = await cards.submit_to_head(db, series, klass.id, **_who(teacher))
    await db.commit()
    return out


# ---------------------------------------------------------------------------
# 1. The reference card
# ---------------------------------------------------------------------------

REFERENCE = {
    "English": [54, 32], "Indigenous Language": [27, 54], "Maths": [57, 39],
    "Agriculture, Science & Technology": [46, 48], "Social Science": [48, 48],
    "Physical Education & Arts": [41, 47],
}
POSSIBLE = {"English": [60, 40], "Indigenous Language": [40, 60], "Maths": [60, 40],
            "Agriculture, Science & Technology": [50, 50], "Social Science": [50, 50],
            "Physical Education & Arts": [50, 50]}


@pytest_asyncio.fixture
async def reference(db, test_tenant, test_admin):
    test_tenant.name = "Washington Hill Junior School"
    test_tenant.settings = {**(test_tenant.settings or {}), "country": "ZW",
                            "academics": {"outcome": {"min_overall_pct": 50}}}
    g4 = GradeLevel(id=uuid.uuid4(), tenant_id=test_tenant.id, name="Grade 4", code=f"G4-{uuid.uuid4().hex[:4]}",
                    display_order=4, is_active=True)
    teacher = _user(test_tenant.id, Role.TEACHER.value, "gold")
    parent = _user(test_tenant.id, Role.PARENT.value, "masuku")
    db.add_all([g4, teacher, parent,
                GradingSystem(id=uuid.uuid4(), tenant_id=test_tenant.id, name="ZIMSEC junior", is_default=True,
                              is_active=True, grades=ZW)])
    await db.flush()
    subjects = await _subjects(db, test_tenant, list(REFERENCE))
    klass = await _class(db, test_tenant, g4, "4 Gold", teacher, subjects)
    rudo = await _student(db, test_tenant, klass, "Rudo", "Masuku")
    rudo.admission_number = "WH-1042"
    tari = await _student(db, test_tenant, klass, "Tari", "Moyo")
    db.add(ParentStudent(id=uuid.uuid4(), parent_id=parent.id, student_id=rudo.id, relationship_type="PARENT",
                         is_primary=True))
    await db.commit()
    with as_user(test_admin):
        series = await series_svc.create_series(db, name="End of Term 3", academic_year="2026", term=3,
                                                grade_level_ids=[g4.id])
        for name, papers in POSSIBLE.items():
            await _structure(db, series, subjects[name].id, papers)
    await db.commit()
    exam = (await db.execute(select(Exam).where(Exam.series_id == series.id))).scalar_one()
    return {"series": series, "exam": exam, "subjects": subjects, "teacher": teacher, "parent": parent,
            "admin": test_admin, "rudo": rudo, "tari": tari, "klass": klass}


class TestReferenceCard:
    async def test_end_to_end(self, db, reference):
        r = reference
        for name, marks in REFERENCE.items():
            await _enter(db, r["teacher"], r["exam"], r["subjects"][name].id,
                         {r["rudo"]: marks, r["tari"]: [p // 2 for p in POSSIBLE[name]]})
        out = await _remark_submit(db, r["teacher"], r["series"], r["klass"], remark="Rudo is a diligent learner.")
        assert out["submitted"] == 2 and out["blocked"] == []
        rudo_card = await _card_of(db, r["series"], r["rudo"])
        with as_user(r["admin"]):
            await cards.approve(db, [rudo_card.id, (await _card_of(db, r["series"], r["tari"])).id], **_who(r["admin"]))
            await cards.set_head_comment(db, [rudo_card.id], comment="Excellent. Keep it up.", **_who(r["admin"]))
            published = await cards.publish(db, r["series"], **_who(r["admin"]))
        await db.commit()
        assert published["published"] == 2

        snap = (await _card_of(db, r["series"], r["rudo"])).published_snapshot
        assert snap["school"]["name"] == "Washington Hill Junior School"
        assert snap["learner"]["admission_number"] == "WH-1042"
        assert [s["name"] for s in snap["subjects"]] == list(REFERENCE)
        assert [s["percentage"] for s in snap["subjects"]] == [86, 81, 96, 94, 96, 88]
        assert {s["grade"] for s in snap["subjects"]} == {"A"} and {s["units"] for s in snap["subjects"]} == {1}
        assert [c["obtained"] for c in snap["subjects"][0]["components"]] == [54, 32]
        t = snap["totals"]
        assert (t["obtained"], t["possible"], t["units"]) == (541, 600, 6)     # not the 547 hand-written
        assert t["percentage"] == pytest.approx(90.2, abs=0.05)
        assert snap["outcome"] == "Pass"
        assert snap["positions"]["class"] == {"position": 1, "population": 2}  # D1: ZW class positions on
        assert snap["positions"].get("grade") is None
        assert snap["class_remark"]["text"] == "Rudo is a diligent learner."
        assert snap["head_comment"]["text"] == "Excellent. Keep it up."
        assert snap["approved"]["by"]

        tari = (await _card_of(db, r["series"], r["tari"])).published_snapshot
        assert tari["totals"]["percentage"] == 50 and tari["outcome"] == "Pass"

        pdf = report_card_pdf._render_fpdf(snap, True, None)
        assert pdf[:4] == b"%PDF"
        html = report_card_pdf._jinja().get_template("report_cards/pdf.html").render(
            **report_card_pdf.view_context(snap, include_fees=True), logo_uri=None)
        for text in ("Rudo Masuku", "541", "600", "Position in class", "Excellent. Keep it up."):
            assert text in html
        note = (await db.execute(select(Notification).where(Notification.user_id == r["parent"].id))).scalars().one()
        assert note.title == "New report: Rudo Masuku"


# ---------------------------------------------------------------------------
# 2. Form 3: three classes, subject teachers, ties, absence, exemption
# ---------------------------------------------------------------------------

FORM3 = {   # class → [(first name, maths, english, science)]
    "3A": [("Lwazi", 80, 70, 60), ("Mazvi", 70, 80, 60), ("Nyasha", 60, "A", 60)],
    "3B": [("Ope", 90, 90, "E"), ("Panashe", 50, 50, 50), ("Ruva", 55, 45, 50)],
    "3C": [("Sipho", 65, 65, 65), ("Tendai", 40, 40, 40), ("Vimbai", 30, 30, 30)],
}


@pytest_asyncio.fixture
async def form3(db, test_tenant, test_admin):
    test_tenant.settings = {**(test_tenant.settings or {}), "subject_teacher_enabled": True,
                            "academics": {"ranking": {"class_positions": True, "grade_positions": True}}}
    f3 = GradeLevel(id=uuid.uuid4(), tenant_id=test_tenant.id, name="Form 3", code=f"F3-{uuid.uuid4().hex[:4]}",
                    display_order=10, is_active=True)
    db.add(f3)
    staff = {n: _user(test_tenant.id, Role.TEACHER.value, n) for n in
             ("ct3a", "ct3b", "ct3c", "maths", "english", "science", "head")}
    parent = _user(test_tenant.id, Role.PARENT.value, "nyashaparent")
    db.add_all([*staff.values(), parent,
                GradingSystem(id=uuid.uuid4(), tenant_id=test_tenant.id, name="Default", is_default=True,
                              is_active=True, grades=ZW)])
    await db.flush()
    subjects = await _subjects(db, test_tenant, ["Maths", "English", "Science"])
    classes, learners = {}, {}
    for code in FORM3:
        klass = await _class(db, test_tenant, f3, code, staff[f"ct{code.lower()}"], subjects)
        classes[code] = klass
        for name in subjects:
            db.add(ClassSubjectTeacher(id=uuid.uuid4(), class_id=klass.id, subject_id=subjects[name].id,
                                       teacher_id=staff[name.lower()].id))
        for first, *_ in FORM3[code]:
            learners[first] = await _student(db, test_tenant, klass, first, code)
    db.add(ParentStudent(id=uuid.uuid4(), parent_id=parent.id, student_id=learners["Nyasha"].id,
                         relationship_type="PARENT", is_primary=True))
    await db.commit()
    with as_user(test_admin):
        await resp.assign(db, user_id=staff["head"].id, responsibility="HEAD", assigned_by=test_admin.id)
        series = await series_svc.create_series(db, name="End of Term 2", academic_year="2026", term=2,
                                                grade_level_ids=[f3.id])
    await db.commit()
    exams = {code: (await db.execute(select(Exam).where(Exam.series_id == series.id,
                                                       Exam.class_id == k.id))).scalar_one()
             for code, k in classes.items()}
    return {"series": series, "exams": exams, "classes": classes, "learners": learners, "staff": staff,
            "subjects": subjects, "parent": parent, "admin": test_admin}


async def _positions(db, f, which):
    out = {}
    for first, stu in f["learners"].items():
        snap = (await _card_of(db, f["series"], stu)).published_snapshot
        out[first] = (snap["positions"] or {}).get(which, {}).get("position")
    return out


class TestFormThree:
    async def test_subject_teachers_ties_absence_exemption_and_amendment(self, db, form3):
        f, staff = form3, form3["staff"]
        # Class teachers don't mark subjects that have a subject teacher (D3).
        with as_user(staff["ct3a"]), pytest.raises(ForbiddenException):
            await marking.save(db, exam_id=f["exams"]["3A"].id, subject_id=f["subjects"]["Maths"].id,
                               **_who(staff["ct3a"]), cells=[])
        for idx, name in enumerate(("Maths", "English", "Science"), start=1):
            for code, rows in FORM3.items():
                await _enter(db, staff[name.lower()], f["exams"][code], f["subjects"][name].id,
                             {f["learners"][r[0]]: [r[idx]] for r in rows})
        for code in FORM3:
            out = await _remark_submit(db, staff[f"ct{code.lower()}"], f["series"], f["classes"][code])
            assert out["submitted"] == 3
        head = staff["head"]
        with as_user(head):
            ids = [(await _card_of(db, f["series"], s)).id for s in f["learners"].values()]
            assert await cards.approve(db, ids, **_who(head)) == 9
            assert (await cards.publish(db, f["series"], **_who(head)))["published"] == 9
        await db.commit()

        assert await _positions(db, f, "class") == {
            "Lwazi": 1, "Mazvi": 1, "Nyasha": 3, "Ope": 1, "Panashe": 2, "Ruva": 2,
            "Sipho": 1, "Tendai": 2, "Vimbai": 3}
        before = await _positions(db, f, "grade")
        assert before == {"Ope": 1, "Lwazi": 2, "Mazvi": 2, "Sipho": 4, "Panashe": 5, "Ruva": 5,
                          "Nyasha": 7, "Tendai": 7, "Vimbai": 9}
        ope = (await _card_of(db, f["series"], f["learners"]["Ope"])).published_snapshot
        science = next(s for s in ope["subjects"] if s["name"] == "Science")
        assert science["state"] == "EXEMPT" and ope["totals"]["subjects_counted"] == 2
        assert ope["totals"]["percentage"] == 90 and ope["positions"]["grade"]["population"] == 9
        nyasha = (await _card_of(db, f["series"], f["learners"]["Nyasha"])).published_snapshot
        english = next(s for s in nyasha["subjects"] if s["name"] == "English")
        assert english["components"][0]["status"] == "ABSENT" and english["percentage"] == 0
        assert nyasha["totals"]["percentage"] == 40

        # Amendment: Nyasha sat English after all (50). The head reopens it.
        nyasha_card = await _card_of(db, f["series"], f["learners"]["Nyasha"])
        with as_user(head):
            await cards.amend(db, [nyasha_card.id], reason="English script found: 50",
                              subject_id=f["subjects"]["English"].id, **_who(head))
        await db.commit()
        await _enter(db, staff["english"], f["exams"]["3A"], f["subjects"]["English"].id,
                     {f["learners"][r[0]]: [50 if r[0] == "Nyasha" else r[2]] for r in FORM3["3A"]})
        with as_user(staff["ct3a"]):
            await cards.submit_to_head(db, f["series"], f["classes"]["3A"].id, card_ids=[nyasha_card.id],
                                       **_who(staff["ct3a"]))
        with as_user(head):
            await cards.approve(db, [nyasha_card.id], **_who(head))
            out = await cards.publish(db, f["series"], card_ids=[nyasha_card.id], **_who(head))
        await db.commit()

        after = await _positions(db, f, "grade")
        assert after == {"Ope": 1, "Lwazi": 2, "Mazvi": 2, "Sipho": 4, "Nyasha": 5, "Panashe": 6, "Ruva": 6,
                         "Tendai": 8, "Vimbai": 9}
        moved = {n for n in after if after[n] != before[n]} - {"Nyasha"}
        assert moved == {"Panashe", "Ruva", "Tendai"} and out["repositioned"] == len(moved)
        for first, stu in f["learners"].items():
            card = await _card_of(db, f["series"], stu)
            assert card.version == (2 if first in moved | {"Nyasha"} else 1), first
        nyasha = (await _card_of(db, f["series"], f["learners"]["Nyasha"])).published_snapshot
        assert nyasha["totals"]["percentage"] == pytest.approx(56.7, abs=0.05) and nyasha["version"] == 2
        titles = [n.title for n in (await db.execute(select(Notification).where(
            Notification.user_id == f["parent"].id).order_by(Notification.created_at))).scalars().all()]
        assert titles == ["New report: Nyasha 3A", "Updated report: Nyasha 3A"]
