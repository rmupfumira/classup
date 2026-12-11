"""Assessment series + subject structures (docs/assessment-reporting-design.md
§4.1 / §4.1a, phase 4).

Creating a series creates (or attaches) one class exam per live class of its
grade levels and materialises each exam's papers from the series' subject
structures. Works whether or not the school uses the exam module: the exam
tables are the per-class result containers either way.

Structures are seeded per (grade, subject) from, in order: the same grade +
subject in the school's previous series (copy forward), the school's
curriculum pack paper templates, one component out of the class subject's
total. A structure can change until the first mark is entered for that
subject in any class of that grade in the series.
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import ConflictException, NotFoundException, ValidationException
from app.models import SchoolClass, Tenant
from app.models.academic import ClassSubject, Subject
from app.models.assessment import (
    AGGREGATIONS,
    COMPONENT_KINDS,
    SERIES_KINDS,
    AssessmentSeries,
    SubjectStructure,
)
from app.models.exam import Exam, ExamResult, ExamStatus, ExamSubject
from app.models.grade_level import GradeLevel
from app.utils.tenant_context import get_current_user_id_or_none, get_tenant_id

MAX_COMPONENTS = 6


# ---------------------------------------------------------------------------
# Serialisation
# ---------------------------------------------------------------------------

def series_dict(s: AssessmentSeries, **extra) -> dict:
    return {
        "id": str(s.id),
        "name": s.name,
        "academic_year": s.academic_year,
        "term": s.term,
        "kind": s.kind,
        "grade_level_ids": list(s.grade_level_ids or []),
        "counts_for_report": s.counts_for_report,
        "status": s.status,
        "marks_open_on": s.marks_open_on.isoformat() if s.marks_open_on else None,
        "submission_deadline": s.submission_deadline.isoformat() if s.submission_deadline else None,
        "term_ends_on": s.term_ends_on.isoformat() if s.term_ends_on else None,
        **extra,
    }


def structure_dict(st: SubjectStructure, subject_name: str = "", grade_name: str = "",
                   locked: bool = False) -> dict:
    return {
        "id": str(st.id),
        "grade_level_id": str(st.grade_level_id),
        "grade_name": grade_name,
        "subject_id": str(st.subject_id),
        "subject_name": subject_name,
        "aggregation": st.aggregation,
        "components": list(st.components or []),
        "possible": sum(int(c.get("possible") or 0) for c in (st.components or [])),
        "locked": locked,
    }


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def clean_components(components: list[dict] | None, aggregation: str) -> list[dict]:
    """Validated ``[{name, kind, possible, weight}]``. Weights are relative
    (normalised to 100 when papers are made); with SUM they follow the
    possible marks.

    Every paper has a weight. WEIGHTED with no weights given = equal
    weights (the default until the school sets its own); some weights
    given but not all is refused. A single paper always counts 100."""
    if aggregation not in AGGREGATIONS:
        raise ValidationException([{"field": "aggregation", "message": "Choose add up or weighted."}])
    comps = list(components or [])
    if not comps:
        raise ValidationException([{"field": "components", "message": "Add at least one paper or component."}])
    if len(comps) > MAX_COMPONENTS:
        raise ValidationException([{"field": "components", "message": f"At most {MAX_COMPONENTS} components."}])
    out: list[dict] = []
    names: set[str] = set()
    for i, c in enumerate(comps):
        name = str(c.get("name") or "").strip()[:100] or f"Paper {i + 1}"
        if name.lower() in names:
            raise ValidationException([{"field": f"components.{i}.name", "message": "Names must differ."}])
        names.add(name.lower())
        kind = str(c.get("kind") or "PAPER").upper()
        if kind not in COMPONENT_KINDS:
            raise ValidationException([{"field": f"components.{i}.kind", "message": "Unknown component type."}])
        try:
            possible = int(c.get("possible"))
        except (TypeError, ValueError):
            possible = 0
        if possible < 1 or possible > 1000:
            raise ValidationException([{
                "field": f"components.{i}.possible", "message": "Out of must be between 1 and 1000.",
            }])
        weight = c.get("weight")
        try:
            weight = Decimal(str(weight)) if weight not in (None, "") else None
        except Exception:
            raise ValidationException([{"field": f"components.{i}.weight", "message": "Weight must be a number."}])
        if weight is not None and weight < 0:
            raise ValidationException([{"field": f"components.{i}.weight", "message": "Weight can't be negative."}])
        if aggregation == "SUM":
            weight = Decimal(possible)
        out.append({"name": name, "kind": kind, "possible": possible, "weight": weight})
    if len(out) == 1:
        out[0]["weight"] = Decimal(out[0]["possible"]) if aggregation == "SUM" else Decimal(100)
    elif aggregation == "WEIGHTED":
        given = [c["weight"] is not None for c in out]
        if not any(given):
            for c in out:            # equal weights until the school sets its own
                c["weight"] = Decimal(100) / len(out)
        elif not all(given):
            raise ValidationException([{
                "field": "components",
                "message": "Give every paper a weight, or leave them all empty for equal weights.",
            }])
    for c in out:
        c["weight"] = round(float(c["weight"]), 4)
    if aggregation == "WEIGHTED" and sum(c["weight"] for c in out) <= 0:
        raise ValidationException([{"field": "components", "message": "At least one component must count."}])
    return out


def paper_weights(components: list[dict]) -> list[int]:
    """Integer weight_percent per paper adding up to exactly 100 (largest
    remainder), from relative weights."""
    total = sum(Decimal(str(c.get("weight") or 0)) for c in components)
    if total <= 0:
        return [round(100 / len(components))] * len(components)
    raw = [Decimal(str(c.get("weight") or 0)) * 100 / total for c in components]
    floors = [int(r) for r in raw]
    rest = 100 - sum(floors)
    order = sorted(range(len(raw)), key=lambda i: raw[i] - floors[i], reverse=True)
    for i in order[:rest]:
        floors[i] += 1
    return floors


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

class AssessmentSeriesService:

    async def list_series(self, db: AsyncSession, academic_year: str | None = None) -> list[AssessmentSeries]:
        stmt = select(AssessmentSeries).where(
            AssessmentSeries.tenant_id == get_tenant_id(),
            AssessmentSeries.deleted_at.is_(None),
        )
        if academic_year:
            stmt = stmt.where(AssessmentSeries.academic_year == academic_year)
        stmt = stmt.order_by(AssessmentSeries.academic_year.desc(), AssessmentSeries.term.desc(),
                             AssessmentSeries.created_at.desc())
        return list((await db.execute(stmt)).scalars().all())

    async def get_series(self, db: AsyncSession, series_id: uuid.UUID) -> AssessmentSeries:
        s = (await db.execute(select(AssessmentSeries).where(
            AssessmentSeries.id == series_id,
            AssessmentSeries.tenant_id == get_tenant_id(),
            AssessmentSeries.deleted_at.is_(None),
        ))).scalar_one_or_none()
        if s is None:
            raise NotFoundException("Assessment series")
        return s

    async def _grade_levels(self, db: AsyncSession, ids: list) -> list[GradeLevel]:
        try:
            wanted = {uuid.UUID(str(i)) for i in ids or []}
        except ValueError:
            raise ValidationException([{"field": "grade_level_ids", "message": "Unknown grade."}])
        if not wanted:
            raise ValidationException([{"field": "grade_level_ids", "message": "Choose at least one grade."}])
        rows = (await db.execute(select(GradeLevel).where(
            GradeLevel.tenant_id == get_tenant_id(),
            GradeLevel.id.in_(wanted),
            GradeLevel.deleted_at.is_(None),
        ).order_by(GradeLevel.display_order))).scalars().all()
        if len(rows) != len(wanted):
            raise ValidationException([{"field": "grade_level_ids", "message": "Unknown grade."}])
        return list(rows)

    async def create_series(
        self, db: AsyncSession, *, name: str, academic_year: str, term: int,
        grade_level_ids: list, kind: str = "END_OF_TERM", counts_for_report: bool = True,
        marks_open_on: date | None = None, submission_deadline: date | None = None,
        term_ends_on: date | None = None,
    ) -> AssessmentSeries:
        tenant_id = get_tenant_id()
        name = (name or "").strip()
        if not name:
            raise ValidationException([{"field": "name", "message": "Name is required."}])
        academic_year = str(academic_year or "").strip()
        if not academic_year.isdigit() or len(academic_year) != 4:
            raise ValidationException([{"field": "academic_year", "message": "Year like 2026."}])
        if term not in (1, 2, 3, 4):
            raise ValidationException([{"field": "term", "message": "Term must be 1-4."}])
        if kind not in SERIES_KINDS:
            raise ValidationException([{"field": "kind", "message": "Unknown series type."}])
        grades = await self._grade_levels(db, grade_level_ids)
        dup = (await db.execute(select(AssessmentSeries.id).where(
            AssessmentSeries.tenant_id == tenant_id,
            AssessmentSeries.academic_year == academic_year,
            AssessmentSeries.term == term,
            AssessmentSeries.name == name,
            AssessmentSeries.deleted_at.is_(None),
        ))).first()
        if dup:
            raise ConflictException(f"There is already a series called '{name}' in term {term} {academic_year}.")

        series = AssessmentSeries(
            id=uuid.uuid4(), tenant_id=tenant_id, name=name, academic_year=academic_year,
            term=term, kind=kind, grade_level_ids=[str(g.id) for g in grades],
            counts_for_report=bool(counts_for_report), status="DRAFT",
            marks_open_on=marks_open_on, submission_deadline=submission_deadline,
            term_ends_on=term_ends_on, created_by=get_current_user_id_or_none(),
        )
        db.add(series)
        await db.flush()
        await self._seed_structures(db, series, grades)
        await self.materialise(db, series)
        return series

    # -- structures ----------------------------------------------------------

    async def _classes(self, db: AsyncSession, series: AssessmentSeries) -> list[SchoolClass]:
        ids = [uuid.UUID(g) for g in series.grade_level_ids or []]
        return list((await db.execute(select(SchoolClass).where(
            SchoolClass.tenant_id == series.tenant_id,
            SchoolClass.grade_level_id.in_(ids),
            SchoolClass.deleted_at.is_(None),
            SchoolClass.is_active.is_(True),
        ).order_by(SchoolClass.name))).scalars().all())

    async def _seed_structures(self, db: AsyncSession, series: AssessmentSeries,
                               grades: list[GradeLevel]) -> None:
        from app.utils.exam_paper_templates import papers_for

        tenant = await db.get(Tenant, series.tenant_id)
        pack = ((tenant.settings or {}).get("curriculum_pack")) if tenant else None
        classes = await self._classes(db, series)
        class_ids = [c.id for c in classes]
        grade_of = {c.id: c.grade_level_id for c in classes}
        rows = (await db.execute(
            select(ClassSubject, Subject)
            .join(Subject, Subject.id == ClassSubject.subject_id)
            .where(ClassSubject.class_id.in_(class_ids), Subject.tenant_id == series.tenant_id,
                   Subject.deleted_at.is_(None))
        )).all() if class_ids else []
        # (grade, subject) → (class subject total, subject)
        pairs: dict[tuple[uuid.UUID, uuid.UUID], tuple[int, Subject]] = {}
        for cs, subj in rows:
            key = (grade_of[cs.class_id], subj.id)
            pairs.setdefault(key, (cs.effective_total_marks or 100, subj))

        previous = await self._previous_structures(db, series)
        for (grade_id, subject_id), (total, subj) in pairs.items():
            prev = previous.get((grade_id, subject_id))
            if prev is not None:
                components, aggregation = list(prev.components or []), prev.aggregation
            else:
                specs = papers_for(pack, subj.code) if pack else []
                if specs:
                    # Several papers: equal weights until the school sets its own.
                    components = [{"name": p.name, "kind": "PAPER", "possible": int(p.total_marks)}
                                  for p in specs]
                    aggregation = "WEIGHTED"
                else:
                    components = [{"name": "Paper 1", "kind": "PAPER", "possible": int(total),
                                   "weight": float(total)}]
                    aggregation = "SUM"
            db.add(SubjectStructure(
                id=uuid.uuid4(), tenant_id=series.tenant_id, series_id=series.id,
                grade_level_id=grade_id, subject_id=subject_id,
                components=clean_components(components, aggregation), aggregation=aggregation,
            ))
        await db.flush()

    async def _previous_structures(self, db: AsyncSession, series: AssessmentSeries) -> dict:
        """The newest earlier series' structures, by (grade, subject)."""
        rows = (await db.execute(
            select(SubjectStructure)
            .join(AssessmentSeries, AssessmentSeries.id == SubjectStructure.series_id)
            .where(
                AssessmentSeries.tenant_id == series.tenant_id,
                AssessmentSeries.id != series.id,
                AssessmentSeries.deleted_at.is_(None),
                SubjectStructure.deleted_at.is_(None),
            )
            .order_by(AssessmentSeries.academic_year.desc(), AssessmentSeries.term.desc(),
                      AssessmentSeries.created_at.desc())
        )).scalars().all()
        out: dict = {}
        for st in rows:
            out.setdefault((st.grade_level_id, st.subject_id), st)
        return out

    async def list_structures(self, db: AsyncSession, series: AssessmentSeries) -> list[dict]:
        rows = (await db.execute(
            select(SubjectStructure, Subject.name, GradeLevel.name)
            .join(Subject, Subject.id == SubjectStructure.subject_id)
            .join(GradeLevel, GradeLevel.id == SubjectStructure.grade_level_id)
            .where(SubjectStructure.series_id == series.id,
                   SubjectStructure.tenant_id == series.tenant_id,
                   SubjectStructure.deleted_at.is_(None))
            .order_by(GradeLevel.display_order, Subject.display_order, Subject.name)
        )).all()
        marked = await self._marked_pairs(db, series)
        return [structure_dict(st, sname, gname, (st.grade_level_id, st.subject_id) in marked)
                for st, sname, gname in rows]

    async def _marked_pairs(self, db: AsyncSession, series: AssessmentSeries) -> set:
        """(grade, subject) pairs that already have a mark in this series."""
        rows = (await db.execute(
            select(SchoolClass.grade_level_id, ExamSubject.subject_id)
            .join(Exam, Exam.id == ExamSubject.exam_id)
            .join(SchoolClass, SchoolClass.id == Exam.class_id)
            .join(ExamResult, ExamResult.exam_subject_id == ExamSubject.id)
            .where(Exam.series_id == series.id, Exam.tenant_id == series.tenant_id,
                   Exam.deleted_at.is_(None), ExamResult.status.is_not(None))
            .distinct()
        )).all()
        return {(r[0], r[1]) for r in rows}

    async def update_structure(self, db: AsyncSession, structure_id: uuid.UUID, *,
                               components: list[dict], aggregation: str) -> SubjectStructure:
        tenant_id = get_tenant_id()
        st = (await db.execute(select(SubjectStructure).where(
            SubjectStructure.id == structure_id, SubjectStructure.tenant_id == tenant_id,
            SubjectStructure.deleted_at.is_(None),
        ))).scalar_one_or_none()
        if st is None:
            raise NotFoundException("Subject structure")
        series = await self.get_series(db, st.series_id)
        if series.status == "CLOSED":
            raise ValidationException([{"field": "series", "message": "This series is closed."}])
        if (st.grade_level_id, st.subject_id) in await self._marked_pairs(db, series):
            raise ValidationException([{
                "field": "components",
                "message": "Marks have been entered for this subject, so its papers can't change.",
            }])
        st.components = clean_components(components, aggregation)
        st.aggregation = aggregation
        await db.flush()
        await self.materialise(db, series, only=(st.grade_level_id, st.subject_id))
        return st

    # -- class exams ---------------------------------------------------------

    async def materialise(self, db: AsyncSession, series: AssessmentSeries,
                          only: tuple[uuid.UUID, uuid.UUID] | None = None) -> dict:
        """One class exam per live class of the series' grades (an existing
        exam with the same class / year / term / name is attached, not
        duplicated), papers from the structures. A subject that has marks
        keeps its papers."""
        from app.services.exam_service import get_exam_service

        structures = (await db.execute(select(SubjectStructure).where(
            SubjectStructure.series_id == series.id, SubjectStructure.tenant_id == series.tenant_id,
            SubjectStructure.deleted_at.is_(None),
        ))).scalars().all()
        by_pair = {(s.grade_level_id, s.subject_id): s for s in structures}
        created = attached = 0
        for klass in await self._classes(db, series):
            exam = (await db.execute(select(Exam).where(
                Exam.tenant_id == series.tenant_id, Exam.class_id == klass.id,
                Exam.academic_year == series.academic_year, Exam.term == series.term,
                Exam.name == series.name, Exam.deleted_at.is_(None),
            ))).scalar_one_or_none()
            if exam is None:
                if only is not None:
                    continue
                exam = await get_exam_service().create_exam(
                    db, name=series.name, class_id=klass.id,
                    academic_year=series.academic_year, term=series.term,
                )
                created += 1
            elif exam.series_id != series.id:
                attached += 1
            exam.series_id = series.id
            if exam.status == ExamStatus.FINALIZED:
                continue
            await self._materialise_exam(db, exam, klass, by_pair, only)
        await db.flush()
        return {"created": created, "attached": attached}

    async def _materialise_exam(self, db, exam: Exam, klass: SchoolClass, by_pair: dict, only) -> None:
        papers = (await db.execute(select(ExamSubject).where(
            ExamSubject.exam_id == exam.id, ExamSubject.tenant_id == exam.tenant_id,
        ))).scalars().all()
        marked_subjects = set((await db.execute(
            select(ExamSubject.subject_id)
            .join(ExamResult, ExamResult.exam_subject_id == ExamSubject.id)
            .where(ExamSubject.exam_id == exam.id, ExamResult.tenant_id == exam.tenant_id)
        )).scalars().all())
        class_subjects = {cs.subject_id: cs for cs in (await db.execute(select(ClassSubject).where(
            ClassSubject.class_id == klass.id))).scalars().all()}
        by_subject: dict[uuid.UUID, list[ExamSubject]] = {}
        for p in papers:
            by_subject.setdefault(p.subject_id, []).append(p)
        for order, (subject_id, cs) in enumerate(class_subjects.items()):
            if only is not None and (klass.grade_level_id, subject_id) != only:
                continue
            st = by_pair.get((klass.grade_level_id, subject_id))
            if st is None or subject_id in marked_subjects:
                continue
            comps = list(st.components or [])
            existing = sorted(by_subject.get(subject_id, []), key=lambda p: p.display_order)
            weights = paper_weights(comps)
            for i, comp in enumerate(comps):
                paper = existing[i] if i < len(existing) else None
                if paper is None:
                    paper = ExamSubject(id=uuid.uuid4(), tenant_id=exam.tenant_id, exam_id=exam.id,
                                        subject_id=subject_id, class_subject_id=cs.id)
                    db.add(paper)
                paper.paper_name = comp["name"]
                paper.component_kind = comp.get("kind") or "PAPER"
                paper.total_marks = int(comp["possible"])
                paper.weight_percent = weights[i]
                paper.display_order = order * 10 + i
            for extra in existing[len(comps):]:
                await db.delete(extra)

    async def set_status(self, db: AsyncSession, series_id: uuid.UUID, status: str) -> AssessmentSeries:
        series = await self.get_series(db, series_id)
        allowed = {"DRAFT": {"OPEN"}, "OPEN": {"CLOSED", "DRAFT"}, "CLOSED": {"OPEN"}}
        if status not in allowed.get(series.status, set()):
            raise ValidationException([{"field": "status", "message": f"Can't go from {series.status} to {status}."}])
        series.status = status
        if status == "OPEN":
            await self.materialise(db, series)  # picks up classes added since
        await db.flush()
        return series

    async def update_series(self, db: AsyncSession, series_id: uuid.UUID, **fields) -> AssessmentSeries:
        series = await self.get_series(db, series_id)
        if "name" in fields and fields["name"] is not None:
            name = fields["name"].strip()
            if not name:
                raise ValidationException([{"field": "name", "message": "Name is required."}])
            if name != series.name:
                # Class exams carry the series name; rename them with it.
                exams = (await db.execute(select(Exam).where(
                    Exam.series_id == series.id, Exam.tenant_id == series.tenant_id))).scalars().all()
                for e in exams:
                    e.name = name
                series.name = name
        for key in ("marks_open_on", "submission_deadline", "term_ends_on"):
            if key in fields:
                setattr(series, key, fields[key])
        if fields.get("counts_for_report") is not None:
            series.counts_for_report = bool(fields["counts_for_report"])
        await db.flush()
        return series


_service = AssessmentSeriesService()


def get_assessment_series_service() -> AssessmentSeriesService:
    return _service
