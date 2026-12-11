"""Term report cards (docs/assessment-reporting-design.md §6, phase 6).

- **Composition** (``compose``): one dict with everything a card prints —
  learner, class, series, subjects (components, %, grade, units, subject
  comment + author), totals, outcome, positions, attendance, extras, class
  teacher remark, head comment, approval, fees (parents only). Computed live
  from ``assessment_results`` until publication; frozen into
  ``published_snapshot`` (+ ``report_card_versions``) when published.
- **Class teacher** (``board``, ``save_remark``, ``submit_to_head``): the
  subject × status board, remarks and extras, submission when every subject
  is ACCEPTED and the remark is written (or a head / admin exception).
- **Head** (``progress``, ``approve``, ``return_card``, ``set_head_comment``,
  ``add_exception``, ``publish``): approval and publication. Publication
  runs FINAL positions, freezes the card, notifies parents.

Who may do what is checked here: class teacher of the class, head
(``assessment_access.is_head``) or admin. Teachers never see fees.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select

from app.exceptions import ForbiddenException, NotFoundException, ValidationException
from app.models.assessment import AssessmentSeries
from app.models.exam import Exam
from app.models.grade_level import GradeLevel
from app.models.report_card import ReportCard, ReportCardVersion
from app.models.school_class import SchoolClass
from app.models.student import Student
from app.models.tenant import Tenant
from app.models.user import User
from app.services import academics_audit, assessment_access, assessment_policy
from app.services import assessment_maths as maths
from app.services.assessment_results import ClassResults, class_results, subject_cell

logger = logging.getLogger(__name__)

REMARK_MAX = 1000
EDITABLE = ("IN_PROGRESS", "RETURNED")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _num(v):
    if v is None:
        return None
    d = Decimal(v)
    return int(d) if d == d.to_integral_value() else float(d)


def _err(field, message):
    raise ValidationException([{"field": field, "message": message}])


STATUS_WORDS = {
    "IN_PROGRESS": "In progress", "CLASS_SUBMITTED": "With the head", "RETURNED": "Returned",
    "APPROVED": "Approved", "PUBLISHED": "Published",
}


def _paper_rows(components, method: str = maths.WEIGHTED) -> list[dict]:
    """Each paper for the card's drill-down: mark, its own %, and the share
    of the subject it counts for — the weights `assessment_maths` uses."""
    comps = list(components or [])
    shares = maths.weight_shares(comps, method)
    rows = []
    for i, (c, share) in enumerate(zip(comps, shares)):
        pct = maths.percent(maths.dec(c.obtained), maths.dec(c.possible)) if c.status == maths.ENTERED else None
        rows.append({"name": c.name or f"Paper {i + 1}", "possible": _num(c.possible), "obtained": _num(c.obtained),
                     "status": c.status,
                     "percentage": _num(maths.round_half_up(pct, 1)) if pct is not None else None,
                     "weight": _num(maths.round_half_up(share, 1)) if share is not None else None})
    return rows


class ReportCardService:

    # -- access -----------------------------------------------------------------

    async def _is_head(self, db, user_id, role) -> bool:
        return role in assessment_access.ADMIN_ROLES or await assessment_access.is_head(
            db, user_id=user_id, role=role)

    async def _can_class(self, db, user_id, role, class_id) -> bool:
        return await self._is_head(db, user_id, role) or await assessment_access.is_class_teacher(
            db, user_id=user_id, class_id=class_id)

    async def require_class(self, db, user_id, role, class_id) -> None:
        if not await self._can_class(db, user_id, role, class_id):
            raise ForbiddenException("Only the class teacher, the head or an admin can do this.")

    async def require_head(self, db, user_id, role) -> None:
        if not await self._is_head(db, user_id, role):
            raise ForbiddenException("Only the head or an admin can do this.")

    # -- loading ----------------------------------------------------------------

    async def series(self, db, series_id) -> AssessmentSeries:
        from app.services.assessment_series_service import get_assessment_series_service
        return await get_assessment_series_service().get_series(db, series_id)

    async def class_exam(self, db, series: AssessmentSeries, class_id) -> Exam:
        exam = (await db.execute(select(Exam).where(
            Exam.series_id == series.id, Exam.class_id == class_id, Exam.tenant_id == series.tenant_id,
            Exam.deleted_at.is_(None),
        ))).scalar_one_or_none()
        if exam is None:
            raise NotFoundException("Class report")
        return exam

    async def ensure_cards(self, db, series: AssessmentSeries, exam: Exam, cr: ClassResults) -> dict:
        """One card per roster learner (created lazily, idempotent)."""
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        have = {c.student_id: c for c in (await db.execute(select(ReportCard).where(
            ReportCard.exam_id == exam.id, ReportCard.tenant_id == exam.tenant_id))).scalars().all()}
        missing = [lr.student.id for lr in cr.learners if lr.student.id not in have]
        if missing:
            await db.execute(pg_insert(ReportCard).values([{
                "id": uuid.uuid4(), "tenant_id": exam.tenant_id, "series_id": series.id, "exam_id": exam.id,
                "class_id": exam.class_id, "student_id": sid, "status": "IN_PROGRESS",
                "extras": {}, "exceptions": [], "version": 0,
            } for sid in missing]).on_conflict_do_nothing(index_elements=["series_id", "student_id"]))
            have = {c.student_id: c for c in (await db.execute(select(ReportCard).where(
                ReportCard.exam_id == exam.id, ReportCard.tenant_id == exam.tenant_id))).scalars().all()}
        return have

    async def get_card(self, db, card_id, *, lock=False) -> ReportCard:
        from app.utils.tenant_context import get_tenant_id
        stmt = select(ReportCard).where(ReportCard.id == card_id, ReportCard.tenant_id == get_tenant_id())
        if lock:
            stmt = stmt.with_for_update()
        card = (await db.execute(stmt)).scalar_one_or_none()
        if card is None:
            raise NotFoundException("Report card")
        return card

    async def _names(self, db, ids) -> dict:
        ids = [i for i in ids if i]
        if not ids:
            return {}
        return {u.id: f"{u.first_name} {u.last_name}".strip() for u in (await db.execute(
            select(User).where(User.id.in_(ids)))).scalars().all()}

    # -- readiness --------------------------------------------------------------

    @staticmethod
    def _excepted(card: ReportCard, subject_id=None) -> bool:
        """An exception without a subject covers the whole card (whatever is
        still missing); one with a subject covers that subject only."""
        key = str(subject_id) if subject_id else None
        return any((e.get("subject_id") or None) in (None, key) for e in (card.exceptions or []))

    def problems(self, card: ReportCard, cr: ClassResults) -> list[dict]:
        out = []
        for s in cr.subjects:
            if s.submission != "ACCEPTED" and not self._excepted(card, s.id):
                out.append({"code": "SUBJECT", "subject_id": str(s.id),
                            "message": f"{s.name} not {'submitted' if s.submission in ('DRAFT', 'RETURNED') else 'accepted'}"})
        if not (card.class_remark or "").strip() and not self._excepted(card, None):
            out.append({"code": "REMARK", "message": "Class teacher remark missing"})
        return out

    # -- composition ------------------------------------------------------------

    async def compose(self, db, card: ReportCard, cr: ClassResults, *, positions: dict | None = None,
                      series: AssessmentSeries | None = None, fees: dict | None = None,
                      attendance: dict | None = None) -> dict:
        series = series or await db.get(AssessmentSeries, card.series_id)
        pol = cr.policy
        layout = pol["report"]
        lr = cr.learner(card.student_id)
        stu = lr.student if lr else await db.get(Student, card.student_id)
        klass = await db.get(SchoolClass, card.class_id)
        grade = await db.get(GradeLevel, klass.grade_level_id) if klass and klass.grade_level_id else None
        tenant = await db.get(Tenant, card.tenant_id)
        authors = {c.author_id for c in (lr.comments.values() if lr else [])}
        names = await self._names(db, authors | {card.class_remark_by, card.head_comment_by, card.approved_by})
        subjects = []
        for s in cr.subjects:
            r = lr.subjects.get(s.id) if lr else None
            comment = lr.comments.get(s.id) if lr else None
            cell = subject_cell(r, cr.bands) if r is not None else {"state": "INCOMPLETE", "percentage": None,
                                                                     "grade": "", "units": None}
            if cell["state"] == "INCOMPLETE" and self._excepted(card, s.id):
                cell["state"] = "NOT_ASSESSED"
            subjects.append({
                "id": str(s.id), "name": s.name, **cell,
                "components": _paper_rows(r.components if r else [], s.method),
                "comment": comment.body if comment else None,
                "comment_by": names.get(comment.author_id) if comment else None,
            })
        t = lr.total if lr else None
        pos = self.positions_block(pol, positions, card.student_id)
        # A Units scale (grades 1-9): the grade IS the unit, so the card
        # labels that column "Units" and totals the units under it, with
        # no second Units column.
        units_scale = maths.is_units_scale(cr.bands)
        layout = {**layout, "show_units": bool(layout.get("show_units")) and not units_scale}
        return {
            "school": {"name": tenant.name if tenant else "", "logo_path": tenant.logo_path if tenant else None},
            "series": {"id": str(series.id), "name": series.name, "academic_year": series.academic_year,
                       "term": series.term,
                       "term_ends_on": series.term_ends_on.isoformat() if series.term_ends_on else None},
            "learner": {"id": str(card.student_id), "first_name": stu.first_name if stu else "",
                        "last_name": stu.last_name if stu else "",
                        "admission_number": getattr(stu, "admission_number", None)},
            "class": {"id": str(card.class_id), "name": klass.name if klass else ""},
            "grade": grade.name if grade else None,
            "subjects": subjects,
            "totals": {
                "obtained": _num(t.obtained) if t else None, "possible": _num(t.possible) if t else None,
                "percentage": _num(t.percentage) if t else None,
                "units": _num(t.units) if t and (layout.get("show_units") or units_scale) else None,
                "subjects_counted": t.subjects_counted if t else 0,
                "subjects_incomplete": t.subjects_incomplete if t else 0,
                "total_mode": pol.get("total_mode"),
            },
            "outcome": lr.outcome if lr else "",
            "positions": pos,
            "attendance": attendance if layout.get("show_attendance") else None,
            "extras": [{"label": k, "value": (card.extras or {}).get(k, "")} for k in layout.get("extras") or []],
            "class_remark": {"text": card.class_remark, "by": names.get(card.class_remark_by),
                             "at": card.class_remark_at.isoformat() if card.class_remark_at else None},
            "head_comment": {"text": card.head_comment, "by": names.get(card.head_comment_by),
                             "at": card.head_comment_at.isoformat() if card.head_comment_at else None},
            "approved": {"by": names.get(card.approved_by),
                         "at": card.approved_at.isoformat() if card.approved_at else None},
            "fees": fees,
            "layout": {**{k: layout.get(k) for k in ("show_positions", "show_units", "show_attendance",
                                                     "show_fees_owing", "show_next_term_fees")},
                       "units_scale": units_scale},
        }

    @staticmethod
    def positions_block(pol: dict, positions: dict | None, student_id) -> dict | None:
        """What a card prints for positions (None when the school doesn't
        print them)."""
        rank, layout = pol["ranking"], pol["report"]
        if not (layout.get("show_positions") and (rank.get("class_positions") or rank.get("grade_positions"))):
            return None
        p = (positions or {}).get(str(student_id), {})
        pos = {}
        if rank.get("class_positions") and p.get("class_position") is not None:
            pos["class"] = {"position": p["class_position"], "population": p["class_population"]}
        if rank.get("grade_positions") and p.get("grade_position") is not None:
            pos["grade"] = {"position": p["grade_position"], "population": p["grade_population"]}
        return pos

    @staticmethod
    def for_viewer(snapshot: dict, *, parent: bool) -> dict:
        """Teachers never see fees; parents see positions only if the school
        lets them."""
        out = dict(snapshot)
        if not parent:
            out["fees"] = None
        return out

    async def live(self, db, card: ReportCard) -> dict:
        """The card as it would print now (staff preview)."""
        from app.services.ranking_service import get_ranking_service
        series = await db.get(AssessmentSeries, card.series_id)
        exam = await db.get(Exam, card.exam_id)
        cr = await class_results(db, exam, student_ids={card.student_id})
        positions = await get_ranking_service().positions_for(db, series, class_id=card.class_id)
        attendance = await self.attendance(db, card, series)
        return await self.compose(db, card, cr, positions=positions, series=series, attendance=attendance)

    # -- attendance / fees hooks -------------------------------------------------

    async def attendance(self, db, card: ReportCard, series: AssessmentSeries) -> dict | None:
        from app.services.report_card_sources import term_attendance
        try:
            return await term_attendance(db, card.tenant_id, card.student_id, series)
        except Exception:  # attendance never blocks a card
            logger.warning("report card attendance failed", exc_info=True)
            return None

    async def fees(self, db, card: ReportCard, series: AssessmentSeries, pol: dict) -> dict | None:
        layout = pol["report"]
        if not (layout.get("show_fees_owing") or layout.get("show_next_term_fees")):
            return None
        from app.services.report_card_sources import fees_for_card
        try:
            return await fees_for_card(db, card.tenant_id, card.student_id, series,
                                       owing=bool(layout.get("show_fees_owing")),
                                       next_term=bool(layout.get("show_next_term_fees")))
        except Exception:  # fees never block publication
            logger.warning("report card fees failed", exc_info=True)
            return None

    # -- class teacher ----------------------------------------------------------

    async def board(self, db, series: AssessmentSeries, class_id, *, user_id, role) -> dict:
        from app.services.ranking_service import get_ranking_service

        await self.require_class(db, user_id, role, class_id)
        exam = await self.class_exam(db, series, class_id)
        cr = await class_results(db, exam)
        cards = await self.ensure_cards(db, series, exam, cr)
        positions = await get_ranking_service().positions_for(db, series, class_id=class_id)
        klass = await db.get(SchoolClass, class_id)
        subjects = []
        for s in cr.subjects:
            done = sum(1 for lr in cr.learners if lr.subjects[s.id].complete)
            subjects.append({"id": str(s.id), "name": s.name, "state": s.submission,
                             "marked": done, "roster": len(cr.learners)})
        learners = []
        for lr in cr.learners:
            card = cards[lr.student.id]
            p = positions.get(str(lr.student.id), {})
            learners.append({
                "card_id": str(card.id), "student_id": str(lr.student.id),
                "name": f"{lr.student.last_name}, {lr.student.first_name}",
                "status": card.status, "status_label": STATUS_WORDS[card.status],
                "percentage": _num(lr.total.percentage), "outcome": lr.outcome,
                "position": p.get("class_position"), "population": p.get("class_population"),
                "has_remark": bool((card.class_remark or "").strip()),
                "class_remark": card.class_remark or "", "extras": dict(card.extras or {}),
                "problems": self.problems(card, cr) if card.status in EDITABLE else [],
                "return_reason": card.return_reason if card.status == "RETURNED" else None,
                "amendment_reason": card.amendment_reason, "version": card.version,
            })
        ready = sum(1 for x in learners if x["status"] in EDITABLE and not x["problems"])
        return {"series": {"id": str(series.id), "name": series.name, "term": series.term,
                           "academic_year": series.academic_year, "status": series.status},
                "class": {"id": str(class_id), "name": klass.name if klass else ""},
                "exam_id": str(exam.id), "subjects": subjects, "learners": learners, "ready": ready,
                "extras": cr.policy["report"].get("extras") or []}

    async def save_remark(self, db, card_id, *, user_id, role, remark: str | None = None,
                          extras: dict | None = None) -> ReportCard:
        card = await self.get_card(db, card_id, lock=True)
        await self.require_class(db, user_id, role, card.class_id)
        if card.status not in EDITABLE:
            _err("status", "This report is with the head — ask them to return it to change it.")
        if remark is not None:
            remark = remark.strip()
            if len(remark) > REMARK_MAX:
                _err("class_remark", f"At most {REMARK_MAX} characters.")
            card.class_remark = remark or None
            card.class_remark_by, card.class_remark_at = user_id, _now()
        if extras is not None:
            pol = await assessment_policy.load(db, card.tenant_id)
            allowed = pol["report"].get("extras") or []
            card.extras = {k: str(v).strip()[:200] for k, v in extras.items() if k in allowed}
        if card.status == "RETURNED":
            card.status = "IN_PROGRESS"
        await db.flush()
        return card

    async def submit_to_head(self, db, series: AssessmentSeries, class_id, *, user_id, role,
                             card_ids: list | None = None) -> dict:
        await self.require_class(db, user_id, role, class_id)
        exam = await self.class_exam(db, series, class_id)
        cr = await class_results(db, exam)
        cards = await self.ensure_cards(db, series, exam, cr)
        wanted = {uuid.UUID(str(c)) for c in card_ids} if card_ids else None
        submitted, blocked = 0, []
        for card in cards.values():
            if wanted is not None and card.id not in wanted:
                continue
            if card.status not in EDITABLE:
                continue
            probs = self.problems(card, cr)
            if probs:
                blocked.append({"card_id": str(card.id), "problems": probs})
                continue
            card.status, card.submitted_by, card.submitted_at = "CLASS_SUBMITTED", user_id, _now()
            card.return_reason = None
            submitted += 1
        if wanted is not None and blocked and not submitted:
            _err("cards", "; ".join(p["message"] for p in blocked[0]["problems"]))
        await db.flush()
        if submitted:
            await self._notify_heads(db, series, class_id, submitted, exclude=user_id)
        return {"submitted": submitted, "blocked": blocked}

    # -- head -------------------------------------------------------------------

    async def progress(self, db, series: AssessmentSeries, *, user_id, role) -> list[dict]:
        await self.require_head(db, user_id, role)
        rows = (await db.execute(
            select(Exam, SchoolClass, GradeLevel.name)
            .join(SchoolClass, SchoolClass.id == Exam.class_id)
            .join(GradeLevel, GradeLevel.id == SchoolClass.grade_level_id, isouter=True)
            .where(Exam.series_id == series.id, Exam.tenant_id == series.tenant_id, Exam.deleted_at.is_(None))
            .order_by(GradeLevel.display_order, SchoolClass.name)
        )).all()
        out = []
        for exam, klass, grade_name in rows:
            cr = await class_results(db, exam)
            cards = await self.ensure_cards(db, series, exam, cr)
            counts = {k: 0 for k in STATUS_WORDS}
            for c in cards.values():
                counts[c.status] += 1
            ready = sum(1 for c in cards.values() if c.status in EDITABLE and not self.problems(c, cr))
            missing_marks = sum(1 for s in cr.subjects for lr in cr.learners
                                if not lr.subjects[s.id].complete)
            out.append({
                "ready": ready, "missing_marks": missing_marks,
                "amending": sum(1 for c in cards.values() if c.amendment_reason),
                "class_id": str(klass.id), "class_name": klass.name, "grade": grade_name or "",
                "subjects": len(cr.subjects),
                "subjects_accepted": sum(1 for s in cr.subjects if s.submission == "ACCEPTED"),
                "learners": len(cr.learners), "counts": counts,
            })
        return out

    async def head_cards(self, db, series: AssessmentSeries, class_id, *, user_id, role) -> dict:
        await self.require_head(db, user_id, role)
        exam = await self.class_exam(db, series, class_id)
        cr = await class_results(db, exam)
        cards = await self.ensure_cards(db, series, exam, cr)
        klass = await db.get(SchoolClass, class_id)
        rows = []
        for lr in cr.learners:
            c = cards[lr.student.id]
            rows.append({"card_id": str(c.id), "name": f"{lr.student.last_name}, {lr.student.first_name}",
                         "status": c.status, "status_label": STATUS_WORDS[c.status],
                         "percentage": _num(lr.total.percentage), "outcome": lr.outcome,
                         "class_remark": c.class_remark, "head_comment": c.head_comment,
                         "version": c.version, "amendment_reason": c.amendment_reason,
                         "problems": self.problems(c, cr) if c.status in EDITABLE else []})
        return {"series": {"id": str(series.id), "name": series.name}, "class": {"id": str(class_id),
                "name": klass.name if klass else ""}, "cards": rows,
                "subjects": [{"id": str(s.id), "name": s.name, "state": s.submission} for s in cr.subjects]}

    async def _cards(self, db, card_ids, *, lock=True) -> list[ReportCard]:
        from app.utils.tenant_context import get_tenant_id
        ids = [uuid.UUID(str(c)) for c in card_ids]
        if not ids:
            _err("card_ids", "Choose at least one learner.")
        stmt = select(ReportCard).where(ReportCard.id.in_(ids), ReportCard.tenant_id == get_tenant_id())
        if lock:
            stmt = stmt.with_for_update()
        return list((await db.execute(stmt)).scalars().all())

    async def approve(self, db, card_ids, *, user_id, role) -> int:
        await self.require_head(db, user_id, role)
        n = 0
        for c in await self._cards(db, card_ids):
            if c.status == "CLASS_SUBMITTED":
                c.status, c.approved_by, c.approved_at = "APPROVED", user_id, _now()
                n += 1
        await db.flush()
        return n

    async def return_card(self, db, card_id, *, user_id, role, reason: str) -> ReportCard:
        await self.require_head(db, user_id, role)
        reason = (reason or "").strip()
        if not reason:
            _err("reason", "Say what needs changing.")
        card = await self.get_card(db, card_id, lock=True)
        if card.status not in ("CLASS_SUBMITTED", "APPROVED"):
            _err("status", "Only a report with the head can be returned.")
        card.status, card.return_reason = "RETURNED", reason[:1000]
        card.approved_by = card.approved_at = None
        await db.flush()
        await self._notify_class_teachers(db, card, reason)
        return card

    async def set_head_comment(self, db, card_ids, *, user_id, role, comment: str) -> int:
        await self.require_head(db, user_id, role)
        comment = (comment or "").strip()
        if len(comment) > REMARK_MAX:
            _err("head_comment", f"At most {REMARK_MAX} characters.")
        n = 0
        for c in await self._cards(db, card_ids):
            if c.status == "PUBLISHED":
                continue
            c.head_comment = comment or None
            c.head_comment_by, c.head_comment_at = user_id, _now()
            n += 1
        await db.flush()
        return n

    async def add_exception(self, db, card_id, *, user_id, role, reason: str, subject_id=None) -> ReportCard:
        await self.require_head(db, user_id, role)
        reason = (reason or "").strip()
        if not reason:
            _err("reason", "Give a reason for the exception.")
        card = await self.get_card(db, card_id, lock=True)
        if card.status not in EDITABLE:
            _err("status", "Exceptions are for reports still with the class teacher.")
        ex = [e for e in (card.exceptions or []) if (e.get("subject_id") or None) != (str(subject_id) if subject_id else None)]
        ex.append({"subject_id": str(subject_id) if subject_id else None, "reason": reason[:500],
                   "by": str(user_id), "at": _now().isoformat()})
        card.exceptions = ex
        await db.flush()
        return card

    async def publish(self, db, series: AssessmentSeries, *, user_id, role, class_id=None,
                      card_ids: list | None = None) -> dict:
        """Freeze every APPROVED card in scope: FINAL positions, snapshot,
        version 1 (or n+1), parents notified."""
        from app.services.ranking_service import get_ranking_service

        await self.require_head(db, user_id, role)
        stmt = select(ReportCard).where(ReportCard.series_id == series.id, ReportCard.tenant_id == series.tenant_id,
                                        ReportCard.status == "APPROVED")
        if class_id is not None:
            stmt = stmt.where(ReportCard.class_id == class_id)
        if card_ids:
            stmt = stmt.where(ReportCard.id.in_([uuid.UUID(str(c)) for c in card_ids]))
        cards = list((await db.execute(stmt.with_for_update())).scalars().all())
        if not cards:
            _err("cards", "No approved reports to publish.")
        pol = await assessment_policy.load(db, series.tenant_id)
        ranking = get_ranking_service()
        if pol["ranking"].get("class_positions") or pol["ranking"].get("grade_positions"):
            await ranking.compute(db, series, kind="FINAL", created_by=user_id)
        positions = await ranking.positions_for(db, series, kind="FINAL")
        by_exam: dict = {}
        for c in cards:
            by_exam.setdefault(c.exam_id, []).append(c)
        published = []
        for exam_id, group in by_exam.items():
            exam = await db.get(Exam, exam_id)
            cr = await class_results(db, exam, policy=pol, accepted_only=True)
            for card in group:
                snap = await self.compose(
                    db, card, cr, positions=positions, series=series,
                    attendance=await self.attendance(db, card, series),
                    fees=await self.fees(db, card, series, pol))
                republished = (card.version or 0) >= 1
                card.version = (card.version or 0) + 1
                snap["version"] = card.version
                snap["published_at"] = _now().isoformat()
                if republished:
                    snap["amendment"] = card.amendment_reason
                card.published_snapshot = snap
                card.status, card.published_by, card.published_at = "PUBLISHED", user_id, _now()
                db.add(ReportCardVersion(id=uuid.uuid4(), tenant_id=card.tenant_id, report_card_id=card.id,
                                         version=card.version, snapshot=snap, created_by=user_id,
                                         reason=(card.amendment_reason or "Amended") if republished else "Published"))
                card.amendment_reason = card.amended_by = card.amended_at = None
                published.append(card)
        await db.flush()
        # §6.3: an amendment may move other learners' positions — every
        # other published card whose printed position changed gets a new
        # version (positions only; everything else stays as published).
        moved = []
        if any(c.version > 1 for c in published):
            done = {c.id for c in published}
            others = (await db.execute(select(ReportCard).where(
                ReportCard.series_id == series.id, ReportCard.tenant_id == series.tenant_id,
                ReportCard.status == "PUBLISHED", ReportCard.id.notin_(done),
            ).with_for_update())).scalars().all()
            for card in others:
                snap = dict(card.published_snapshot or {})
                new_pos = self.positions_block(pol, positions, card.student_id)
                if (snap.get("positions") or None) == (new_pos or None):
                    continue
                card.version += 1
                snap.update({"positions": new_pos, "version": card.version, "published_at": _now().isoformat(),
                             "amendment": "Positions updated after another report was amended"})
                card.published_snapshot = snap
                card.published_by, card.published_at = user_id, _now()
                db.add(ReportCardVersion(id=uuid.uuid4(), tenant_id=card.tenant_id, report_card_id=card.id,
                                         version=card.version, snapshot=snap, created_by=user_id,
                                         reason="Positions updated after an amendment"))
                moved.append(card)
            await db.flush()
        for card in published + moved:
            await self._notify_parents(db, card, series)
        await academics_audit.record(
            db, "academics.report_cards.publish", resource_type="assessment_series", resource_id=series.id,
            summary=f"Published {len(published)} report(s) — {series.name}"
                    + (f"; {len(moved)} other report(s) updated for new positions" if moved else ""),
            items=[{"label": str(c.student_id), "after": {"version": c.version}} for c in published + moved])
        return {"published": len(published), "repositioned": len(moved),
                "cards": [(str(c.id), c.version) for c in published + moved]}

    # -- amendments (phase 7, design §6.3) ----------------------------------------

    async def amend(self, db, card_ids, *, user_id, role, reason: str, subject_id=None) -> dict:
        """Reopen published cards for a correction. With a subject, that
        subject goes back to its teacher (marks editable again, every change
        audited); without, the class teacher / head edit remarks and
        comments. Parents keep the published version until republication."""
        from app.models.assessment import SubjectSubmission

        await self.require_head(db, user_id, role)
        reason = (reason or "").strip()
        if not reason:
            _err("reason", "Say why the report is being amended.")
        cards = await self._cards(db, card_ids)
        if not cards or any(c.status != "PUBLISHED" for c in cards):
            _err("cards", "Only published reports can be amended.")
        exams = set()
        for c in cards:
            c.status = "IN_PROGRESS"
            c.approved_by = c.approved_at = c.submitted_by = c.submitted_at = None
            c.amendment_reason, c.amended_by, c.amended_at = reason[:1000], user_id, _now()
            exams.add(c.exam_id)
        reopened = 0
        if subject_id is not None:
            subject_id = uuid.UUID(str(subject_id))
            for exam_id in exams:
                sub = (await db.execute(select(SubjectSubmission).where(
                    SubjectSubmission.exam_id == exam_id, SubjectSubmission.subject_id == subject_id,
                    SubjectSubmission.tenant_id == cards[0].tenant_id,
                ).with_for_update())).scalar_one_or_none()
                if sub is None:
                    _err("subject_id", "That subject is not on these reports.")
                if sub.status != "RETURNED":
                    sub.status, sub.return_reason = "RETURNED", f"Amendment: {reason}"[:1000]
                    sub.decided_by, sub.decided_at = user_id, _now()
                    reopened += 1
        await db.flush()
        for c in cards:
            await self._notify_class_teachers(db, c, f"Amendment: {reason}", title="Report reopened for an amendment")
        await academics_audit.record(
            db, "academics.report_cards.amend", resource_type="report_card",
            resource_id=cards[0].id if len(cards) == 1 else None,
            summary=f"Reopened {len(cards)} published report(s) for an amendment: {reason}"[:500],
            student_id=cards[0].student_id if len(cards) == 1 else None,
            extra={"subject_id": str(subject_id) if subject_id else None, "cards": [str(c.id) for c in cards]})
        return {"amended": len(cards), "subjects_reopened": reopened}

    async def versions(self, db, card_id, *, user_id, role) -> list[dict]:
        card = await self.get_card(db, card_id)
        if role == "PARENT" or not await self._can_class(db, user_id, role, card.class_id):
            raise NotFoundException("Report card")
        rows = (await db.execute(select(ReportCardVersion).where(
            ReportCardVersion.report_card_id == card.id).order_by(ReportCardVersion.version))).scalars().all()
        names = await self._names(db, {r.created_by for r in rows})
        return [{"version": r.version, "reason": r.reason, "by": names.get(r.created_by),
                 "at": r.created_at.isoformat() if r.created_at else None} for r in rows]

    # -- reads for parents ------------------------------------------------------

    async def parent_term_cards(self, db, parent_id, student_id) -> list[dict]:
        """A parent's published term reports for one child (list rows)."""
        from app.models.student import ParentStudent
        from app.utils.tenant_context import get_tenant_id
        rows = (await db.execute(
            select(ReportCard, AssessmentSeries)
            .join(AssessmentSeries, AssessmentSeries.id == ReportCard.series_id)
            .join(ParentStudent, ParentStudent.student_id == ReportCard.student_id)
            .where(ParentStudent.parent_id == parent_id, ReportCard.student_id == student_id,
                   ReportCard.tenant_id == get_tenant_id(), ReportCard.version >= 1)
            .order_by(ReportCard.published_at.desc())
        )).all()
        return [{"card_id": str(c.id), "title": f"Term {s.term} · {s.academic_year}", "series_name": s.name,
                 "published_at": c.published_at, "version": c.version,
                 "percentage": ((c.published_snapshot or {}).get("totals") or {}).get("percentage")}
                for c, s in rows]

    async def can_view(self, db, card: ReportCard, *, user_id, role) -> bool:
        if role == "PARENT":
            if (card.version or 0) < 1:      # never published
                return False
            from app.models.student import ParentStudent
            return (await db.execute(select(ParentStudent.id).where(
                ParentStudent.parent_id == user_id, ParentStudent.student_id == card.student_id,
            ))).first() is not None
        return await self._can_class(db, user_id, role, card.class_id)

    async def view(self, db, card_id, *, user_id, role, version: int | None = None) -> dict:
        card = await self.get_card(db, card_id)
        if not await self.can_view(db, card, user_id=user_id, role=role):
            raise NotFoundException("Report card")
        parent = role == "PARENT"
        if card.status == "PUBLISHED" or version or parent:
            snap = card.published_snapshot
            if version and version != card.version:
                row = (await db.execute(select(ReportCardVersion).where(
                    ReportCardVersion.report_card_id == card.id, ReportCardVersion.version == version,
                ))).scalar_one_or_none()
                if row is None or parent:
                    raise NotFoundException("Report card version")
                snap = row.snapshot
            out = self.for_viewer(snap, parent=parent)
            if parent:
                pol = await assessment_policy.load(db, card.tenant_id)
                if not pol["ranking"].get("show_to_parents"):
                    out["positions"] = None
        else:
            out = self.for_viewer(await self.live(db, card), parent=False)
        live = card.status != "PUBLISHED" and not version and not parent
        extra = {"amendment_reason": card.amendment_reason} if not parent else {}
        return {**out, **extra, "card_id": str(card.id), "status": "PUBLISHED" if parent else card.status,
                "status_label": STATUS_WORDS["PUBLISHED" if parent else card.status],
                "version": (out.get("version") or card.version) if not live else card.version, "is_live": live}

    # -- notifications ----------------------------------------------------------

    async def _notify(self, db, user_ids, *, title, body, kind, reference_id, student_id=None,
                      reference_type="report_card"):
        from app.services.notification_service import get_notification_service
        for uid in set(user_ids):
            try:
                async with db.begin_nested():
                    await get_notification_service().create_notification(
                        db, user_id=uid, title=title, body=body, notification_type=kind,
                        reference_type=reference_type, reference_id=reference_id, commit=False,
                        **({"student_id": student_id} if student_id else {}))
            except Exception:  # never blocks the workflow
                logger.warning("report card notification failed", exc_info=True)

    async def _notify_heads(self, db, series, class_id, n, *, exclude):
        from app.models.staff_responsibility import StaffResponsibility
        heads = set((await db.execute(select(StaffResponsibility.user_id).join(
            User, User.id == StaffResponsibility.user_id).where(
            StaffResponsibility.tenant_id == series.tenant_id, StaffResponsibility.deleted_at.is_(None),
            User.is_active.is_(True), User.deleted_at.is_(None),
        ))).scalars().all())
        if not heads:
            heads = set((await db.execute(select(User.id).where(
                User.tenant_id == series.tenant_id, User.role == "SCHOOL_ADMIN", User.is_active.is_(True),
                User.deleted_at.is_(None)))).scalars().all())
        klass = await db.get(SchoolClass, class_id)
        await self._notify(db, heads - {exclude}, title="Reports ready for approval",
                           body=f"{klass.name if klass else 'A class'}: {n} report(s) — {series.name}",
                           kind="REPORTS_SUBMITTED", reference_id=series.id,
                           reference_type="report_approval")

    async def _notify_class_teachers(self, db, card, reason, title="Report returned to you"):
        from app.models.school_class import TeacherClass
        teachers = (await db.execute(select(TeacherClass.teacher_id).where(
            TeacherClass.class_id == card.class_id))).scalars().all()
        stu = await db.get(Student, card.student_id)
        await self._notify(db, teachers, title=title,
                           body=f"{stu.first_name if stu else ''} {stu.last_name if stu else ''}: {reason}"[:300],
                           kind="REPORT_RETURNED", reference_id=card.id)

    async def _notify_parents(self, db, card, series):
        from app.services.report_card_sources import notify_parents_published
        try:
            await notify_parents_published(db, card, series)
        except Exception:  # publication stands even if a message fails
            logger.warning("report card parent notice failed", exc_info=True)


_service = ReportCardService()


def get_report_card_service() -> ReportCardService:
    return _service
