"""Class and grade positions for a series (design §5, phase 5).

``run(series, kind)`` computes positions from ``assessment_results`` for
every class exam of the series (class scope) and every grade of it (grade
scope), as the school's ranking policy says, and stores one
``ranking_runs`` row per class / grade: the policy, a hash of the inputs and
each learner's basis, position and population. PROVISIONAL runs (staff
preview) use every entered mark; FINAL runs (publication) use ACCEPTED
subjects only. Nothing is recomputed silently: a card reads the run it was
published with.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import ForbiddenException, ValidationException
from app.models.assessment import AssessmentSeries, RankingRun
from app.models.exam import Exam
from app.models.school_class import SchoolClass
from app.services import assessment_access, assessment_maths as maths, assessment_policy
from app.services.assessment_results import ClassResults, class_results

KINDS = ("PROVISIONAL", "FINAL")


def _fmt(v) -> str | None:
    return None if v is None else f"{Decimal(v).normalize():f}"


def _hash(policy: dict, results: list[ClassResults]) -> str:
    rows = []
    for cr in results:
        for lr in cr.learners:
            for sid, r in sorted(lr.subjects.items(), key=lambda kv: str(kv[0])):
                rows.append([str(lr.student.id), str(sid),
                             [[_fmt(c.possible), _fmt(c.obtained), c.status] for c in r.components]])
    rows.sort()
    blob = json.dumps({"policy": policy, "rows": rows}, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


def _positions(learners, ranking: dict) -> list[dict]:
    entries = {lr.student.id: lr.entry for lr in learners}
    pos = maths.rank_learners(entries, ties=ranking.get("ties") or maths.TIES_STANDARD)
    ranked = sum(1 for p in pos.values() if p is not None)
    population = ranked if ranking.get("population") == "RANKED" else len(learners)
    return [{
        "student_id": str(lr.student.id),
        "basis": _fmt(lr.entry.basis),
        "complete": lr.entry.complete,
        "position": pos.get(lr.student.id),
        "population": population,
    } for lr in learners]


class RankingService:

    async def _can_run(self, db, user_id, role) -> None:
        if role in assessment_access.ADMIN_ROLES:
            return
        if not await assessment_access.is_head(db, user_id=user_id, role=role):
            raise ForbiddenException("Only the head or an admin can calculate positions.")

    async def _exams(self, db, series: AssessmentSeries) -> list[tuple[Exam, uuid.UUID | None]]:
        return list((await db.execute(
            select(Exam, SchoolClass.grade_level_id).join(SchoolClass, SchoolClass.id == Exam.class_id)
            .where(Exam.series_id == series.id, Exam.tenant_id == series.tenant_id, Exam.deleted_at.is_(None))
            .order_by(SchoolClass.name)
        )).all())

    async def compute(self, db: AsyncSession, series: AssessmentSeries, *, kind: str = "PROVISIONAL",
                      created_by: uuid.UUID | None = None, store: bool = True) -> dict:
        if kind not in KINDS:
            raise ValidationException([{"field": "kind", "message": "Unknown ranking kind."}])
        pol = await assessment_policy.load(db, series.tenant_id)
        ranking = pol["ranking"]
        exams = await self._exams(db, series)
        computed = [(await class_results(db, exam, policy=pol, accepted_only=kind == "FINAL"), grade)
                    for exam, grade in exams]
        snapshot = {"ranking": ranking, "total_mode": pol.get("total_mode"),
                    "subject_dp": pol.get("subject_dp"), "absent_counts_as": pol.get("absent_counts_as")}
        runs = []
        if ranking.get("class_positions"):
            for cr, grade in computed:
                runs.append(RankingRun(
                    id=uuid.uuid4(), tenant_id=series.tenant_id, series_id=series.id, scope="CLASS", kind=kind,
                    class_id=cr.exam.class_id, grade_level_id=grade, policy=snapshot,
                    inputs_hash=_hash(snapshot, [cr]), results=_positions(cr.learners, ranking),
                    created_by=created_by))
        if ranking.get("grade_positions"):
            by_grade: dict = {}
            for cr, grade in computed:
                by_grade.setdefault(grade, []).append(cr)
            for grade, crs in by_grade.items():
                learners = [lr for cr in crs for lr in cr.learners]
                runs.append(RankingRun(
                    id=uuid.uuid4(), tenant_id=series.tenant_id, series_id=series.id, scope="GRADE", kind=kind,
                    grade_level_id=grade, policy=snapshot, inputs_hash=_hash(snapshot, crs),
                    results=_positions(learners, ranking), created_by=created_by))
        if store:
            db.add_all(runs)
            await db.flush()
        return {"kind": kind, "runs": [self.run_dict(r) for r in runs]}

    async def run(self, db: AsyncSession, series: AssessmentSeries, *, kind: str, user_id, role) -> dict:
        await self._can_run(db, user_id, role)
        return await self.compute(db, series, kind=kind, created_by=user_id)

    async def latest(self, db: AsyncSession, series: AssessmentSeries, *, kind: str | None = None) -> list[RankingRun]:
        """Newest run per (scope, class / grade); FINAL beats PROVISIONAL
        when no kind is asked for."""
        stmt = select(RankingRun).where(RankingRun.series_id == series.id,
                                        RankingRun.tenant_id == series.tenant_id)
        if kind:
            stmt = stmt.where(RankingRun.kind == kind)
        rows = (await db.execute(stmt.order_by(RankingRun.created_at.desc(), RankingRun.id))).scalars().all()
        best: dict = {}
        for r in rows:
            key = (r.scope, r.class_id if r.scope == "CLASS" else r.grade_level_id)
            cur = best.get(key)
            if cur is None or (cur.kind == "PROVISIONAL" and r.kind == "FINAL"):
                best[key] = r
        return list(best.values())

    async def positions_for(self, db: AsyncSession, series: AssessmentSeries, *, class_id=None,
                            kind: str | None = None) -> dict[str, dict]:
        """student_id → {class_position, class_population, grade_position,
        grade_population, class_run_id, grade_run_id} from the latest runs."""
        out: dict[str, dict] = {}
        for r in await self.latest(db, series, kind=kind):
            if r.scope == "CLASS" and class_id is not None and r.class_id != class_id:
                continue
            p = "class" if r.scope == "CLASS" else "grade"
            for row in r.results:
                d = out.setdefault(row["student_id"], {})
                d[f"{p}_position"] = row["position"]
                d[f"{p}_population"] = row["population"]
                d[f"{p}_run_id"] = str(r.id)
                d[f"{p}_basis"] = row["basis"]
        return out

    @staticmethod
    def run_dict(r: RankingRun) -> dict:
        return {"id": str(r.id), "scope": r.scope, "kind": r.kind,
                "class_id": str(r.class_id) if r.class_id else None,
                "grade_level_id": str(r.grade_level_id) if r.grade_level_id else None,
                "inputs_hash": r.inputs_hash, "results": r.results,
                "created_at": r.created_at.isoformat() if r.created_at else None}


_service = RankingService()


def get_ranking_service() -> RankingService:
    return _service
