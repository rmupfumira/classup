"""Subject marking: "My marking", the mark sheet, subject comments and the
subject submission workflow (docs/assessment-reporting-design.md §3, §4.1,
§7 — phase 4).

One store for marks: ``exam_results`` (written through
``exam_service.save_results`` so the marking rule, roster check, statuses
and grade bands apply). A (class exam, subject) has a submission row:

    DRAFT ──submit──▶ SUBMITTED ──accept──▶ ACCEPTED
      ▲                   │                    │
      └──── RETURNED ◀────┴──────return────────┘

Marks and comments of a SUBMITTED / ACCEPTED subject are locked until it is
returned. Submitting needs every learner on the roster to have every paper
entered, absent or exempt. Returning / accepting: the class teacher of the
class, the head (or deputy), or an admin.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import ForbiddenException, NotFoundException, ValidationException
from app.models import SchoolClass, Student
from app.models.academic import ClassSubject, Subject
from app.models.assessment import AssessmentSeries, SubjectComment, SubjectSubmission
from app.models.exam import Exam, ExamResult, ExamStatus, ExamSubject
from app.models.school_class import TeacherClass
from app.services import assessment_access
from app.services import assessment_maths as maths
from app.utils.tenant_context import get_tenant_id

COMMENT_MAX = 500
LOCKED = ("SUBMITTED", "ACCEPTED")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _status_label(sub: SubjectSubmission | None, entered: int, roster: int) -> dict:
    state = sub.status if sub else "DRAFT"
    if state == "DRAFT":
        if entered == 0:
            return {"state": "NOT_STARTED", "label": "Not started"}
        if entered >= roster:
            return {"state": "READY", "label": "Ready to submit"}
        return {"state": "IN_PROGRESS", "label": f"{entered} of {roster}"}
    return {"state": state, "label": {"SUBMITTED": "Submitted", "ACCEPTED": "Accepted",
                                      "RETURNED": "Returned"}[state]}


class MarkingService:

    # -- access ---------------------------------------------------------------

    async def _exam(self, db: AsyncSession, exam_id: uuid.UUID) -> Exam:
        exam = (await db.execute(select(Exam).where(
            Exam.id == exam_id, Exam.tenant_id == get_tenant_id(), Exam.deleted_at.is_(None),
        ))).scalar_one_or_none()
        if exam is None:
            raise NotFoundException("Exam")
        return exam

    async def _can_see(self, db, user_id, role, exam: Exam, subject_id) -> bool:
        if role in assessment_access.ADMIN_ROLES:
            return True
        if await assessment_access.is_class_teacher(db, user_id=user_id, class_id=exam.class_id):
            return True
        if await assessment_access.is_head(db, user_id=user_id, role=role):
            return True
        return await assessment_access.can_mark(
            db, user_id=user_id, role=role, class_id=exam.class_id, subject_id=subject_id)

    async def _can_decide(self, db, user_id, role, exam: Exam) -> bool:
        return (role in assessment_access.ADMIN_ROLES
                or await assessment_access.is_head(db, user_id=user_id, role=role)
                or await assessment_access.is_class_teacher(db, user_id=user_id, class_id=exam.class_id))

    async def _series(self, db, exam: Exam) -> AssessmentSeries | None:
        if exam.series_id is None:
            return None
        return await db.get(AssessmentSeries, exam.series_id)

    async def _submission(self, db, exam: Exam, subject_id, *, create=False) -> SubjectSubmission | None:
        if create:
            # Two autosaves of the same subject can arrive together: create
            # idempotently, then lock the one row (serialises the writers).
            await db.execute(pg_insert(SubjectSubmission).values(
                id=uuid.uuid4(), tenant_id=exam.tenant_id, exam_id=exam.id,
                subject_id=subject_id, status="DRAFT",
            ).on_conflict_do_nothing(index_elements=["exam_id", "subject_id"]))
        sub = (await db.execute(select(SubjectSubmission).where(
            SubjectSubmission.exam_id == exam.id, SubjectSubmission.subject_id == subject_id,
            SubjectSubmission.tenant_id == exam.tenant_id,
        ).with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
        return sub

    async def _papers(self, db, exam: Exam, subject_id) -> list[ExamSubject]:
        return list((await db.execute(select(ExamSubject).where(
            ExamSubject.exam_id == exam.id, ExamSubject.subject_id == subject_id,
            ExamSubject.tenant_id == exam.tenant_id,
        ).order_by(ExamSubject.display_order))).scalars().all())

    async def _roster(self, db, exam: Exam) -> list[Student]:
        from app.services.exam_service import get_exam_service

        return list((await db.execute(select(Student).where(
            Student.tenant_id == exam.tenant_id, Student.deleted_at.is_(None),
            *await get_exam_service().roster_conditions(db, exam),
        ).order_by(Student.last_name, Student.first_name))).scalars().all())

    # -- My marking -------------------------------------------------------------

    async def my_assignments(self, db: AsyncSession, *, user_id: uuid.UUID, role: str,
                             academic_year: str | None = None, term: int | None = None) -> list[dict]:
        """Every (class exam, subject) the user marks, for one year / term
        (default: the newest year and term that has an exam)."""
        tenant_id = get_tenant_id()
        if academic_year is None or term is None:
            latest = (await db.execute(select(Exam.academic_year, Exam.term).where(
                Exam.tenant_id == tenant_id, Exam.deleted_at.is_(None),
            ).order_by(Exam.academic_year.desc(), Exam.term.desc()).limit(1))).first()
            if latest is None:
                return []
            academic_year, term = academic_year or latest[0], term or latest[1]

        stmt = (
            select(Exam, SchoolClass.name, Subject.id, Subject.name)
            .join(SchoolClass, SchoolClass.id == Exam.class_id)
            .join(ClassSubject, ClassSubject.class_id == Exam.class_id)
            .join(Subject, Subject.id == ClassSubject.subject_id)
            .where(Exam.tenant_id == tenant_id, Exam.deleted_at.is_(None),
                   Exam.academic_year == str(academic_year), Exam.term == int(term),
                   SchoolClass.deleted_at.is_(None), Subject.deleted_at.is_(None))
            .order_by(Exam.name, SchoolClass.name, Subject.display_order, Subject.name)
        )
        if role not in assessment_access.ADMIN_ROLES:
            stmt = stmt.where(await assessment_access.marking_filter(
                db, user_id, role, Exam.class_id, ClassSubject.subject_id))
        rows = (await db.execute(stmt)).all()
        if not rows:
            return []
        exam_ids = list({r[0].id for r in rows})

        papers = defaultdict(int)
        for eid, sid, n in (await db.execute(
            select(ExamSubject.exam_id, ExamSubject.subject_id, func.count())
            .where(ExamSubject.exam_id.in_(exam_ids), ExamSubject.tenant_id == tenant_id)
            .group_by(ExamSubject.exam_id, ExamSubject.subject_id)
        )).all():
            papers[(eid, sid)] = n
        # cells with a status, per (exam, subject, learner)
        done = defaultdict(lambda: defaultdict(int))
        for eid, sid, stu, n in (await db.execute(
            select(ExamSubject.exam_id, ExamSubject.subject_id, ExamResult.student_id, func.count())
            .join(ExamResult, ExamResult.exam_subject_id == ExamSubject.id)
            .where(ExamSubject.exam_id.in_(exam_ids), ExamResult.tenant_id == tenant_id,
                   ExamResult.status.is_not(None))
            .group_by(ExamSubject.exam_id, ExamSubject.subject_id, ExamResult.student_id)
        )).all():
            done[(eid, sid)][stu] = n
        subs = {(s.exam_id, s.subject_id): s for s in (await db.execute(select(SubjectSubmission).where(
            SubjectSubmission.exam_id.in_(exam_ids), SubjectSubmission.tenant_id == tenant_id,
        ))).scalars().all()}
        rosters: dict[uuid.UUID, set] = {}
        exams = {r[0].id: r[0] for r in rows}
        for eid, exam in exams.items():
            rosters[eid] = {s.id for s in await self._roster(db, exam)}

        out = []
        for exam, class_name, subject_id, subject_name in rows:
            n_papers = papers[(exam.id, subject_id)]
            roster = rosters[exam.id]
            entered = sum(1 for stu, n in done[(exam.id, subject_id)].items()
                          if stu in roster and n_papers and n >= n_papers)
            sub = subs.get((exam.id, subject_id))
            out.append({
                "exam_id": str(exam.id), "exam_name": exam.name,
                "series_id": str(exam.series_id) if exam.series_id else None,
                "class_id": str(exam.class_id), "class_name": class_name,
                "subject_id": str(subject_id), "subject_name": subject_name,
                "papers": n_papers, "learners": len(roster), "entered": entered,
                "finalised": exam.status == ExamStatus.FINALIZED,
                "status": _status_label(sub, entered, len(roster)),
                "academic_year": exam.academic_year, "term": exam.term,
            })
        return out

    # -- the sheet --------------------------------------------------------------

    async def sheet(self, db: AsyncSession, *, exam_id: uuid.UUID, subject_id: uuid.UUID,
                    user_id: uuid.UUID, role: str) -> dict:
        exam = await self._exam(db, exam_id)
        if not await self._can_see(db, user_id, role, exam, subject_id):
            raise NotFoundException("Subject")
        papers = await self._papers(db, exam, subject_id)
        if not papers:
            raise NotFoundException("Subject")
        subject = await db.get(Subject, subject_id)
        klass = await db.get(SchoolClass, exam.class_id)
        roster = await self._roster(db, exam)
        results = (await db.execute(select(ExamResult).where(
            ExamResult.exam_subject_id.in_([p.id for p in papers]),
            ExamResult.tenant_id == exam.tenant_id,
        ))).scalars().all()
        by_cell = {(r.student_id, r.exam_subject_id): r for r in results}
        comments = {c.student_id: c for c in (await db.execute(select(SubjectComment).where(
            SubjectComment.exam_id == exam.id, SubjectComment.subject_id == subject_id,
            SubjectComment.tenant_id == exam.tenant_id,
        ))).scalars().all()}
        sub = await self._submission(db, exam, subject_id)
        series = await self._series(db, exam)
        can_mark = await assessment_access.can_mark(
            db, user_id=user_id, role=role, class_id=exam.class_id, subject_id=subject_id)
        locked = (sub is not None and sub.status in LOCKED) or exam.status == ExamStatus.FINALIZED \
            or (series is not None and series.status == "CLOSED")
        ctx = await self._calc_context(db, exam, subject_id)
        learners = []
        entered = 0
        for s in roster:
            cells = []
            for p in papers:
                r = by_cell.get((s.id, p.id))
                cells.append({
                    "exam_subject_id": str(p.id),
                    "marks": float(r.marks_obtained) if r and r.marks_obtained is not None else None,
                    "status": r.status if r else None,
                })
            if all(c["status"] for c in cells):
                entered += 1
            learners.append({
                "student_id": str(s.id),
                "name": f"{s.last_name}, {s.first_name}",
                "admission_number": getattr(s, "admission_number", None),
                "cells": cells,
                "result": self._result(papers, cells, ctx),
                "comment": comments[s.id].body if s.id in comments else "",
            })
        return {
            "exam": {"id": str(exam.id), "name": exam.name, "academic_year": exam.academic_year,
                     "term": exam.term, "status": exam.status},
            "series": {"id": str(series.id), "name": series.name, "status": series.status,
                       "submission_deadline": series.submission_deadline.isoformat()
                       if series.submission_deadline else None} if series else None,
            "class": {"id": str(klass.id), "name": klass.name},
            "subject": {"id": str(subject.id), "name": subject.name},
            "papers": [{"id": str(p.id), "name": p.paper_name or "Paper", "possible": p.total_marks,
                        "weight": p.weight_percent, "kind": p.component_kind or "PAPER"} for p in papers],
            "method": ctx["method"],
            "learners": learners,
            "entered": entered,
            "submission": self._submission_dict(sub, entered, len(roster)),
            "can_edit": bool(can_mark and not locked),
            "can_decide": await self._can_decide(db, user_id, role, exam),
            "bands": ctx["bands"],
        }

    async def _calc_context(self, db, exam: Exam, subject_id) -> dict:
        from app.services.exam_service import _absent_policy, subject_methods

        bands = list(exam.grading_system.grades) if exam.grading_system and exam.grading_system.grades else []
        method = (await subject_methods(db, exam)).get(subject_id, maths.WEIGHTED)
        return {"bands": bands, "method": method,
                "absent": await _absent_policy(db, exam.tenant_id)}

    @staticmethod
    def _result(papers: list[ExamSubject], cells: list[dict], ctx: dict) -> dict:
        comps = [maths.Component(possible=p.total_marks, obtained=c["marks"], status=c["status"],
                                 weight=p.weight_percent) for p, c in zip(papers, cells)]
        try:
            r = maths.subject_result(comps, method=ctx["method"], absent_counts_as=ctx["absent"])
        except ValueError:
            return {"percentage": None, "grade": "", "complete": False}
        if not r.counts:
            return {"percentage": None, "grade": "", "complete": r.complete, "exempt": r.exempt}
        return {"percentage": float(r.rounded), "grade": maths.grade_for(r.rounded, ctx["bands"]),
                "complete": True}

    @staticmethod
    def _submission_dict(sub: SubjectSubmission | None, entered: int, roster: int) -> dict:
        return {
            **_status_label(sub, entered, roster),
            "submitted_at": sub.submitted_at.isoformat() if sub and sub.submitted_at else None,
            "return_reason": sub.return_reason if sub and sub.status == "RETURNED" else None,
        }

    # -- writes -----------------------------------------------------------------

    async def _writable(self, db, exam: Exam, subject_id, user_id, role) -> SubjectSubmission:
        await assessment_access.require_can_mark(
            db, user_id=user_id, role=role, class_id=exam.class_id, subject_id=subject_id)
        series = await self._series(db, exam)
        if series is not None and series.status == "CLOSED":
            raise ValidationException([{"field": "series", "message": "Marking for this series is closed."}])
        sub = await self._submission(db, exam, subject_id, create=True)
        if sub.status in LOCKED:
            raise ValidationException([{
                "field": "submission",
                "message": "This subject has been submitted. Ask the class teacher to return it to change marks.",
            }])
        return sub

    async def _cells(self, db, exam, by_paper) -> dict:
        """{(student_id, paper_id): "72" | "Absent" | "Exempt" | "—"} for the
        cells about to change."""
        from app.services.academics_audit import cell_value

        pairs = {(str(r["student_id"]), pid) for pid, rows in by_paper.items() for r in rows}
        found = {(str(r.student_id), str(r.exam_subject_id)): cell_value(
                    float(r.marks_obtained) if r.marks_obtained is not None else None, r.status)
                 for r in (await db.execute(select(ExamResult).where(
                     ExamResult.tenant_id == exam.tenant_id,
                     ExamResult.exam_subject_id.in_([uuid.UUID(p) for p in by_paper]),
                     ExamResult.student_id.in_([uuid.UUID(s) for s, _ in pairs]),
                 ))).scalars().all()}
        return {k: found.get(k, "—") for k in pairs}

    async def _audit_marks(self, db, exam, subject_id, papers, before: dict, after: dict) -> None:
        from app.models.academic import Subject
        from app.models.student import Student
        from app.services import academics_audit

        changed = [k for k in after if before.get(k) != after[k]]
        if not changed:
            return
        names = {str(i): f"{f} {ln}".strip() for i, f, ln in (await db.execute(select(
            Student.id, Student.first_name, Student.last_name).where(
            Student.id.in_([uuid.UUID(s) for s, _ in changed])))).all()}
        paper_names = {str(p.id): (p.paper_name or f"Paper {i + 1}") for i, p in enumerate(papers)}
        subject = await db.get(Subject, subject_id)
        multi = len(papers) > 1
        items = [{"label": names.get(s, "Learner") + (f" · {paper_names.get(p, '')}" if multi else ""),
                  "before": {"mark": before.get((s, p))}, "after": {"mark": after[(s, p)]}}
                 for s, p in sorted(changed, key=lambda k: names.get(k[0], ""))]
        students = {s for s, _ in changed}
        await academics_audit.record(
            db, "academics.marks.update", resource_type="exam", resource_id=exam.id,
            summary=f"{len(changed)} mark(s) changed after submission — {subject.name if subject else 'subject'}",
            items=items, student_id=next(iter(students)) if len(students) == 1 else None,
            extra={"subject_id": str(subject_id), "subject_name": subject.name if subject else None})

    async def save(self, db: AsyncSession, *, exam_id: uuid.UUID, subject_id: uuid.UUID,
                   user_id: uuid.UUID, role: str, cells: list[dict] | None = None,
                   comments: list[dict] | None = None) -> dict:
        """Autosave: some cells ({student_id, exam_subject_id, marks, status})
        and/or comments ({student_id, body}). Returns the touched learners'
        subject results."""
        from app.services.exam_service import get_exam_service

        exam = await self._exam(db, exam_id)
        sub = await self._writable(db, exam, subject_id, user_id, role)
        papers = await self._papers(db, exam, subject_id)
        paper_ids = {str(p.id) for p in papers}
        by_paper: dict[str, list[dict]] = defaultdict(list)
        touched: set[str] = set()
        for c in cells or []:
            pid = str(c.get("exam_subject_id") or "")
            if pid not in paper_ids:
                raise ValidationException([{"field": "exam_subject_id", "message": "Unknown paper."}])
            status = (c.get("status") or "").upper() or None
            by_paper[pid].append({
                "student_id": c.get("student_id"),
                "marks_obtained": None if status in (maths.ABSENT, maths.EXEMPT) else c.get("marks"),
                "status": status,
            })
            touched.add(str(c.get("student_id")))
        # A subject that was submitted before (returned, or reopened for an
        # amendment): every mark change is audited (design §6.3).
        audit_before = (await self._cells(db, exam, by_paper)
                        if by_paper and sub.submitted_at is not None else None)
        for pid, rows in by_paper.items():
            await get_exam_service().save_results(db, uuid.UUID(pid), rows=rows)
        if audit_before is not None:
            await self._audit_marks(db, exam, subject_id, papers, audit_before,
                                    await self._cells(db, exam, by_paper))

        if comments:
            roster = {str(s.id) for s in await self._roster(db, exam)}
            existing = {str(c.student_id): c for c in (await db.execute(select(SubjectComment).where(
                SubjectComment.exam_id == exam.id, SubjectComment.subject_id == subject_id,
                SubjectComment.tenant_id == exam.tenant_id,
            ))).scalars().all()}
            for c in comments:
                sid = str(c.get("student_id"))
                if sid not in roster:
                    raise ValidationException([{"field": f"comment:{sid}", "message": "This learner is not in the class."}])
                body = (c.get("body") or "").strip()
                if len(body) > COMMENT_MAX:
                    raise ValidationException([{"field": f"comment:{sid}",
                                                "message": f"Comments are at most {COMMENT_MAX} characters."}])
                row = existing.get(sid)
                if not body:
                    if row is not None:
                        await db.delete(row)
                    continue
                if row is None:
                    db.add(SubjectComment(id=uuid.uuid4(), tenant_id=exam.tenant_id, exam_id=exam.id,
                                          student_id=uuid.UUID(sid), subject_id=subject_id,
                                          body=body, author_id=user_id))
                else:
                    row.body, row.author_id = body, user_id
        if sub.status == "RETURNED" and (cells or comments):
            pass  # stays RETURNED until it is submitted again
        await db.flush()

        if not touched:
            return {"results": {}}
        ctx = await self._calc_context(db, exam, subject_id)
        results = (await db.execute(select(ExamResult).where(
            ExamResult.exam_subject_id.in_([p.id for p in papers]),
            ExamResult.student_id.in_([uuid.UUID(t) for t in touched]),
            ExamResult.tenant_id == exam.tenant_id,
        ))).scalars().all()
        by_cell = {(str(r.student_id), r.exam_subject_id): r for r in results}
        out = {}
        for sid in touched:
            cells_now = []
            for p in papers:
                r = by_cell.get((sid, p.id))
                cells_now.append({"marks": float(r.marks_obtained) if r and r.marks_obtained is not None else None,
                                  "status": r.status if r else None})
            out[sid] = self._result(papers, cells_now, ctx)
        return {"results": out}

    async def submit(self, db: AsyncSession, *, exam_id: uuid.UUID, subject_id: uuid.UUID,
                     user_id: uuid.UUID, role: str) -> dict:
        exam = await self._exam(db, exam_id)
        sub = await self._writable(db, exam, subject_id, user_id, role)
        papers = await self._papers(db, exam, subject_id)
        roster = await self._roster(db, exam)
        filled = defaultdict(int)
        for stu, n in (await db.execute(
            select(ExamResult.student_id, func.count())
            .where(ExamResult.exam_subject_id.in_([p.id for p in papers]),
                   ExamResult.tenant_id == exam.tenant_id, ExamResult.status.is_not(None))
            .group_by(ExamResult.student_id)
        )).all():
            filled[stu] = n
        missing = [s for s in roster if filled[s.id] < len(papers)]
        if missing or not papers:
            names = ", ".join(f"{s.first_name} {s.last_name}" for s in missing[:5])
            more = f" and {len(missing) - 5} more" if len(missing) > 5 else ""
            raise ValidationException([{
                "field": "results",
                "message": f"{len(missing)} learner(s) still need a mark, Absent or Exempt: {names}{more}.",
            }])
        from app.services import assessment_policy

        pol = await assessment_policy.load(db, exam.tenant_id)
        if pol.get("comments_required"):
            commented = set((await db.execute(select(SubjectComment.student_id).where(
                SubjectComment.exam_id == exam.id, SubjectComment.subject_id == subject_id,
                SubjectComment.tenant_id == exam.tenant_id,
            ))).scalars().all())
            no_comment = [s for s in roster if s.id not in commented]
            if no_comment:
                names = ", ".join(f"{s.first_name} {s.last_name}" for s in no_comment[:5])
                raise ValidationException([{
                    "field": "comments",
                    "message": f"{len(no_comment)} learner(s) still need a comment: {names}.",
                }])
        now = _now()
        sub.status, sub.submitted_by, sub.submitted_at = "SUBMITTED", user_id, now
        sub.return_reason = None
        if not pol.get("class_teacher_accepts"):
            # D5 default: a complete submission is accepted at once.
            sub.status, sub.decided_by, sub.decided_at = "ACCEPTED", user_id, now
        await db.flush()
        await self._notify_class_teachers(db, exam, subject_id, exclude=user_id)
        return self._submission_dict(sub, len(roster), len(roster))

    async def decide(self, db: AsyncSession, *, exam_id: uuid.UUID, subject_id: uuid.UUID,
                     user_id: uuid.UUID, role: str, action: str, reason: str | None = None) -> dict:
        exam = await self._exam(db, exam_id)
        if not await self._can_decide(db, user_id, role, exam):
            raise ForbiddenException("Only the class teacher, the head or an admin can do this.")
        sub = await self._submission(db, exam, subject_id)
        if sub is None or sub.status not in LOCKED:
            raise ValidationException([{"field": "status", "message": "This subject hasn't been submitted."}])
        if action == "accept":
            if sub.status != "SUBMITTED":
                raise ValidationException([{"field": "status", "message": "Already accepted."}])
            sub.status = "ACCEPTED"
        elif action == "return":
            reason = (reason or "").strip()
            if not reason:
                raise ValidationException([{"field": "reason", "message": "Say what needs changing."}])
            if exam.status == ExamStatus.FINALIZED:
                raise ValidationException([{"field": "status", "message": "The exam is finalised."}])
            sub.status, sub.return_reason = "RETURNED", reason[:1000]
        else:
            raise ValidationException([{"field": "action", "message": "Unknown action."}])
        sub.decided_by, sub.decided_at = user_id, _now()
        await db.flush()
        if action == "return" and sub.submitted_by:
            await self._notify(db, exam, subject_id, sub.submitted_by, returned=True, reason=sub.return_reason)
        return self._submission_dict(sub, 0, 0)

    # -- notifications ----------------------------------------------------------

    async def _notify_class_teachers(self, db, exam: Exam, subject_id, *, exclude) -> None:
        teachers = (await db.execute(select(TeacherClass.teacher_id).where(
            TeacherClass.class_id == exam.class_id))).scalars().all()
        for tid in set(teachers) - {exclude}:
            await self._notify(db, exam, subject_id, tid, returned=False)

    async def _notify(self, db, exam: Exam, subject_id, user_id, *, returned: bool, reason: str | None = None):
        from app.services.notification_service import get_notification_service

        subject = await db.get(Subject, subject_id)
        klass = await db.get(SchoolClass, exam.class_id)
        what = f"{subject.name if subject else 'Subject'} · {klass.name if klass else ''}"
        if returned:
            title, body, kind = "Marks returned to you", f"{what}: {reason or ''}"[:300], "MARKS_RETURNED"
        else:
            title, body, kind = "Marks submitted", f"{what} ({exam.name})", "MARKS_SUBMITTED"
        try:
            async with db.begin_nested():
                await get_notification_service().create_notification(
                    db, user_id=user_id, title=title, body=body, notification_type=kind,
                    reference_type="marking", reference_id=exam.id, commit=False,
                )
        except Exception:  # a notification never blocks the marking step
            import logging
            logging.getLogger(__name__).warning("marking notification failed", exc_info=True)


_service = MarkingService()


def get_marking_service() -> MarkingService:
    return _service
