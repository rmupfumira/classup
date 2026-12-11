"""Assessment phase 3 on exams: statuses, roster check, no re-weighting,
two-paper weights, one grade-band rule everywhere."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from app.exceptions import ValidationException
from app.models import SchoolClass, Student
from app.models.academic import GradingSystem
from app.models.report import DailyReport
from app.services.exam_service import get_exam_service
from app.services.mis_service import classify_percentage
from app.services.report_pdf import _grade_for
from app.services.report_summary import grade_for as card_grade
from tests.test_services.test_exam_service import exam_seed  # noqa: F401


async def _two_paper_exam(db, test_class, exam_seed):
    svc = get_exam_service()
    exam = await svc.create_exam(db, name="T3", class_id=test_class.id, academic_year="2026",
                                 term=3, report_template_id=exam_seed["template"].id)
    await db.commit()
    p1 = next(es for es in exam.exam_subjects if es.subject_id == exam_seed["eng"].id)
    await svc.update_exam_subject(db, p1.id, total_marks=60, paper_name="Paper 1")
    p2 = await svc.add_paper(db, exam_id=exam.id, subject_id=exam_seed["eng"].id,
                             paper_name="Paper 2", total_marks=40, weight_percent=40)
    await svc.update_exam_subject(db, p1.id, weight_percent=60)
    await db.commit()
    return svc, exam, p1, p2


async def _english(db, tenant, exam_seed, student):
    report = (await db.execute(select(DailyReport).where(
        DailyReport.tenant_id == tenant.id, DailyReport.student_id == student.id,
        DailyReport.template_id == exam_seed["template"].id,
    ))).scalar_one_or_none()
    if report is None:
        return None
    return report.report_data["sections"][exam_seed["section_id"]].get(str(exam_seed["eng"].id))


async def test_weights_of_two_papers_stay_at_100(db, test_class, exam_seed):
    svc, exam, p1, p2 = await _two_paper_exam(db, test_class, exam_seed)
    await db.refresh(p2)
    assert (p1.weight_percent, p2.weight_percent) == (60, 40)
    await svc.update_exam_subject(db, p2.id, weight_percent=25)
    await db.refresh(p1)
    assert p1.weight_percent == 75


async def test_statuses_and_finalise(db, test_tenant, test_class, exam_seed):
    """English P1 /60 + P2 /40 (weights 60/40 = the reference card's sum).
    Alice 54 + 32 → 86. Bob absent from P2 → 0 counts (default policy).
    Carol has no P2 mark yet → no English mark (never re-weighted).
    Dan exempt from P2 → P1 alone."""
    svc, exam, p1, p2 = await _two_paper_exam(db, test_class, exam_seed)
    carol = Student(id=uuid.uuid4(), tenant_id=test_tenant.id, first_name="Carol", last_name="C",
                    class_id=test_class.id, is_active=True)
    dan = Student(id=uuid.uuid4(), tenant_id=test_tenant.id, first_name="Dan", last_name="D",
                  class_id=test_class.id, is_active=True)
    db.add_all([carol, dan])
    await db.commit()
    a, b = exam_seed["alice"], exam_seed["bob"]
    await svc.save_results(db, p1.id, rows=[
        {"student_id": str(a.id), "marks_obtained": 54},
        {"student_id": str(b.id), "marks_obtained": 45},
        {"student_id": str(carol.id), "marks_obtained": 50},
        {"student_id": str(dan.id), "marks_obtained": 48},
    ])
    saved = await svc.save_results(db, p2.id, rows=[
        {"student_id": str(a.id), "marks_obtained": 32},
        {"student_id": str(b.id), "status": "absent"},
        {"student_id": str(dan.id), "is_exempt": True, "marks_obtained": 10},
    ])
    await db.commit()
    by = {r.student_id: r for r in saved}
    assert by[a.id].status == "ENTERED" and by[a.id].percentage == 80
    assert by[b.id].status == "ABSENT" and by[b.id].is_absent and by[b.id].marks_obtained is None
    assert by[dan.id].status == "EXEMPT" and by[dan.id].marks_obtained is None

    await svc.finalize_exam(db, exam.id)
    await db.commit()
    assert (await _english(db, test_tenant, exam_seed, a))["marks_obtained"] == pytest.approx(86.0)
    assert (await _english(db, test_tenant, exam_seed, b))["marks_obtained"] == pytest.approx(45.0)
    assert await _english(db, test_tenant, exam_seed, carol) is None
    dan_eng = await _english(db, test_tenant, exam_seed, dan)
    assert dan_eng["marks_obtained"] == pytest.approx(80.0)
    assert any(p.get("is_exempt") for p in dan_eng["papers"])


async def test_absent_can_make_a_subject_incomplete(db, test_tenant, test_class, exam_seed):
    test_tenant.settings = {**(test_tenant.settings or {}), "academics": {"absent_counts_as": "INCOMPLETE"}}
    await db.commit()
    svc, exam, p1, p2 = await _two_paper_exam(db, test_class, exam_seed)
    b = exam_seed["bob"]
    await svc.save_results(db, p1.id, rows=[{"student_id": str(b.id), "marks_obtained": 45}])
    await svc.save_results(db, p2.id, rows=[{"student_id": str(b.id), "status": "ABSENT"}])
    await db.commit()
    await svc.finalize_exam(db, exam.id)
    await db.commit()
    assert await _english(db, test_tenant, exam_seed, b) is None


async def test_bad_rows_refused(db, test_tenant, test_class, exam_seed):
    svc, exam, p1, _ = await _two_paper_exam(db, test_class, exam_seed)
    other = SchoolClass(id=uuid.uuid4(), tenant_id=test_tenant.id, name="Other", is_active=True)
    db.add(other)
    await db.flush()
    outsider = Student(id=uuid.uuid4(), tenant_id=test_tenant.id, first_name="Out", last_name="S",
                       class_id=other.id, is_active=True)
    db.add(outsider)
    await db.commit()
    with pytest.raises(ValidationException):
        await svc.save_results(db, p1.id, rows=[{"student_id": str(outsider.id), "marks_obtained": 10}])
    alice = str(exam_seed["alice"].id)
    for bad in ({"marks_obtained": 61}, {"marks_obtained": "abc"}, {"status": "SICK"}):
        with pytest.raises(ValidationException):
            await svc.save_results(db, p1.id, rows=[{"student_id": alice, **bad}])


def test_one_band_rule_everywhere():
    scale = [{"min": 70, "max": 100, "grade": "A"}, {"min": 50, "max": 69, "grade": "B"},
             {"min": 0, "max": 49, "grade": "U"}]
    gs = GradingSystem(name="x", grades=scale)
    # 69.5 sits in the gap between B and A: every reader says B.
    assert card_grade(69.5, scale) == "B"
    assert classify_percentage(69.5, scale)["grade"] == "B"
    assert gs.get_grade_letter(69.5) == "B"
    assert _grade_for(139, 200, scale) == "B"
    # Outside the scale.
    assert classify_percentage(120, scale)["grade"] == "A"
    assert classify_percentage(-5, scale)["grade"] == "U"
    assert gs.get_grade_letter(120) == "-"

