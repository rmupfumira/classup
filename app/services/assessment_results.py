"""Computed results of one class exam of a series (design §4.2, §5, §6.1).

Reads the single mark store (``exam_results``) and the school policy and
returns, per learner on the exam's roster: each subject's
``SubjectResult`` (via ``assessment_maths``), the grand total, the outcome
and what the learner is ranked on. Never writes. Report cards (phase 6) and
ranking runs (phase 5) both read it, so a card's numbers and its position
always come from the same calculation.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.academic import ClassSubject, GradingSystem, Subject
from app.models.assessment import SubjectComment, SubjectSubmission
from app.models.exam import Exam, ExamResult, ExamSubject
from app.models.student import Student
from app.services import assessment_maths as maths
from app.services import assessment_policy


@dataclass
class SubjectInfo:
    id: uuid.UUID
    name: str
    compulsory: bool
    method: str
    papers: list[ExamSubject]
    submission: str             # DRAFT | SUBMITTED | ACCEPTED | RETURNED
    display_order: int = 0


@dataclass
class LearnerResult:
    student: Student
    subjects: dict[uuid.UUID, maths.SubjectResult]
    total: maths.GrandTotal
    outcome: str
    entry: maths.RankingEntry
    comments: dict[uuid.UUID, SubjectComment] = field(default_factory=dict)


@dataclass
class ClassResults:
    exam: Exam
    policy: dict
    bands: list
    subjects: list[SubjectInfo]
    learners: list[LearnerResult]

    def learner(self, student_id) -> LearnerResult | None:
        return next((lr for lr in self.learners if lr.student.id == student_id), None)


async def bands_for(db: AsyncSession, exam: Exam) -> list:
    """The exam's grading system, else the school's default one."""
    if exam.grading_system is not None and exam.grading_system.grades:
        return list(exam.grading_system.grades)
    gs = (await db.execute(select(GradingSystem).where(
        GradingSystem.tenant_id == exam.tenant_id, GradingSystem.deleted_at.is_(None),
        GradingSystem.is_active.is_(True),
    ).order_by(GradingSystem.is_default.desc(), GradingSystem.created_at))).scalars().first()
    return list(gs.grades or []) if gs else []


def _component(paper: ExamSubject, r: ExamResult | None, *, hidden: bool) -> maths.Component:
    if r is None or hidden:
        return maths.Component(possible=paper.total_marks, weight=paper.weight_percent,
                               name=paper.paper_name or "")
    status = r.status or (maths.ABSENT if r.is_absent else None)
    return maths.Component(possible=paper.total_marks, obtained=r.marks_obtained, status=status,
                           weight=paper.weight_percent, name=paper.paper_name or "")


async def class_results(db: AsyncSession, exam: Exam, *, policy: dict | None = None,
                        accepted_only: bool = False, student_ids: set | None = None) -> ClassResults:
    """``accepted_only``: a subject not ACCEPTED counts as not yet marked
    (final positions and published cards read accepted results only)."""
    from app.services.exam_service import get_exam_service, subject_methods

    tid = exam.tenant_id
    pol = policy or await assessment_policy.load(db, tid)
    bands = await bands_for(db, exam)
    dp = int(pol.get("subject_dp") or 0)
    absent = pol.get("absent_counts_as") or maths.ABSENT_ZERO

    papers = list((await db.execute(select(ExamSubject).where(
        ExamSubject.exam_id == exam.id, ExamSubject.tenant_id == tid,
    ).order_by(ExamSubject.display_order))).scalars().all())
    by_subject: dict[uuid.UUID, list[ExamSubject]] = {}
    for p in papers:
        by_subject.setdefault(p.subject_id, []).append(p)

    meta = {sid: (name, comp, order) for sid, name, comp, order in (await db.execute(
        select(Subject.id, Subject.name, ClassSubject.is_compulsory, ClassSubject.display_order)
        .join(ClassSubject, (ClassSubject.subject_id == Subject.id) & (ClassSubject.class_id == exam.class_id),
              isouter=True)
        .where(Subject.id.in_(list(by_subject)), Subject.tenant_id == tid)
    )).all()}
    subs = {sid: status for sid, status in (await db.execute(
        select(SubjectSubmission.subject_id, SubjectSubmission.status).where(
            SubjectSubmission.exam_id == exam.id, SubjectSubmission.tenant_id == tid)
    )).all()}
    methods = await subject_methods(db, exam)
    subjects = sorted((
        SubjectInfo(id=sid, name=meta.get(sid, ("Subject", True, 0))[0],
                    compulsory=meta.get(sid, (None, True, 0))[1] is not False,
                    method=methods.get(sid, maths.WEIGHTED), papers=ps,
                    submission=subs.get(sid, "DRAFT"),
                    display_order=meta.get(sid, (None, None, 0))[2] or 0)
        for sid, ps in by_subject.items()
    ), key=lambda s: (s.display_order, s.name.lower()))

    stmt = select(Student).where(Student.tenant_id == tid, Student.deleted_at.is_(None),
                                 *await get_exam_service().roster_conditions(db, exam))
    if student_ids is not None:
        stmt = stmt.where(Student.id.in_(list(student_ids)))
    roster = list((await db.execute(stmt.order_by(Student.last_name, Student.first_name))).scalars().all())

    results = {(r.student_id, r.exam_subject_id): r for r in (await db.execute(
        select(ExamResult).where(ExamResult.tenant_id == tid,
                                 ExamResult.exam_subject_id.in_([p.id for p in papers]))
    )).scalars().all()} if papers else {}
    comments: dict[uuid.UUID, dict] = {}
    for c in (await db.execute(select(SubjectComment).where(
            SubjectComment.exam_id == exam.id, SubjectComment.tenant_id == tid))).scalars().all():
        comments.setdefault(c.student_id, {})[c.subject_id] = c

    rank_policy = assessment_policy.ranking_policy(pol)
    rule = assessment_policy.outcome_rule(pol)
    learners = []
    for stu in roster:
        per: dict[uuid.UUID, maths.SubjectResult] = {}
        for s in subjects:
            hidden = accepted_only and s.submission != "ACCEPTED"
            comps = [_component(p, results.get((stu.id, p.id)), hidden=hidden) for p in s.papers]
            try:
                per[s.id] = maths.subject_result(comps, method=s.method, absent_counts_as=absent, dp=dp)
            except ValueError:  # an impossible stored mark: treat as not marked
                per[s.id] = maths.subject_result(
                    [maths.Component(possible=p.total_marks) for p in s.papers], method=s.method, dp=dp)
        total = maths.grand_total(per.values(), mode=pol.get("total_mode") or maths.SUM_OF_PERCENTAGES,
                                  grades=bands, dp=dp)
        keyed = {str(k): v for k, v in per.items()}
        learners.append(LearnerResult(
            student=stu, subjects=per, total=total, outcome=maths.outcome(total, keyed, rule),
            entry=maths.ranking_entry(
                [maths.LearnerSubject(s.id, per[s.id], s.compulsory) for s in subjects],
                rank_policy, grades=bands),
            comments=comments.get(stu.id, {}),
        ))
    return ClassResults(exam=exam, policy=pol, bands=bands, subjects=subjects, learners=learners)


def subject_cell(r: maths.SubjectResult, bands: list) -> dict[str, Any]:
    """A subject result as plain JSON (cards, previews)."""
    if r.exempt:
        return {"state": "EXEMPT", "percentage": None, "grade": "", "units": None}
    if not r.counts:
        return {"state": "INCOMPLETE", "percentage": None, "grade": "", "units": None}
    units = maths.units_for(r.rounded, bands)
    return {"state": "DONE", "percentage": float(r.rounded), "grade": maths.grade_for(r.rounded, bands),
            "units": float(units) if units is not None else None}
