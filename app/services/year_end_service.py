"""Year-end rollover: plan, check, apply and undo moving every student on.

Nothing about a student changes until ``apply``. A draft holds one item
per active student with a proposed outcome the admin can change.
"""

import logging
import re
import uuid
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import Row, case, delete, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import ConflictException, NotFoundException, ValidationException
from app.models import (
    AttendanceRecord, BillingInvoice, DailyReport, GradeLevel,
    SchoolClass, Student, Tenant, User,
)
from app.models.enrollment import (
    EnrollmentOutcome as O,
    RolloverStatus,
    StudentEnrollment,
    YearRollover,
    YearRolloverItem,
)
from app.models.academic import ClassSubject
from app.models.exam import Exam, ExamResult, ExamStatus, ExamSubject
from app.models.notification import Notification
from app.models.parent_access import ACCESS_DAYS, OWING
from app.models.school_class import TeacherClass
from app.models.student import ParentStudent
from app.models.timetable import Timetable
from app.services.academic_terms import list_terms
from app.services.audit_service import get_audit_service
from app.utils.access_scope import scope_to_viewer, teacher_class_ids
from app.utils.tenant_context import (
    get_current_user_id,
    get_current_user_role,
    get_tenant_id,
)

logger = logging.getLogger(__name__)

UNDO_DAYS = 14

# Placement after these depends on public exam results and selection.
_FORM_4 = re.compile(r"^(form|f)\s*4$", re.I)
_GRADE_7 = re.compile(r"^(grade|gr?)\s*7$", re.I)
_FORM_1 = re.compile(r"^(form|f)\s*1$", re.I)


def _norm(name: str) -> str:
    return " ".join(name.lower().split())


def _bump(name: str) -> str:
    """'Form 1A' -> 'form 2a' (first number + 1, normalised)."""
    return _norm(re.sub(r"\d+", lambda m: str(int(m.group()) + 1), name, count=1))


def suggest(
    cls, grades: list, classes: list,
) -> tuple[str, uuid.UUID | None]:
    """Default (outcome, destination class) for everyone in ``cls``."""
    index = next((i for i, g in enumerate(grades) if g.id == cls.grade_level_id), None)
    if index is None:
        return O.PROMOTED, None  # no grade: the admin has to choose
    in_use = {c.grade_level_id for c in classes}
    higher = [g for g in grades[index + 1:] if g.id in in_use]
    if not higher:
        return O.GRADUATED, None
    here, following = grades[index].name.strip(), grades[index + 1]
    if _FORM_4.match(here) or (_GRADE_7.match(here) and _FORM_1.match(following.name.strip())):
        return O.AWAITING_PLACEMENT, None
    options = [c for c in classes if c.grade_level_id == following.id]
    wanted = _bump(cls.name)
    match = [c for c in options if _norm(c.name) == wanted] or options
    return O.PROMOTED, match[0].id if len(match) == 1 else None


async def roster_ids(
    db: AsyncSession, class_id: uuid.UUID, *, year: int | None = None, on: date | None = None,
) -> list[uuid.UUID] | None:
    """Who was in a class in a year that has since been rolled over.

    Returns None when that year (or the year containing ``on``) has not
    been rolled over, meaning the current class list is still right.
    """
    tenant_id = get_tenant_id()
    query = select(YearRollover.id).where(
        YearRollover.tenant_id == tenant_id, YearRollover.status == RolloverStatus.APPLIED,
    )
    query = query.where(
        YearRollover.effective_date > on if on else YearRollover.from_year == year)
    rollover_id = (await db.execute(
        query.order_by(YearRollover.effective_date).limit(1))).scalar()
    if rollover_id is None:
        return None
    rows = await db.execute(
        select(StudentEnrollment.student_id).where(
            StudentEnrollment.tenant_id == tenant_id,
            StudentEnrollment.class_id == class_id,
            StudentEnrollment.closed_by_rollover_id == rollover_id,
        )
    )
    return list(rows.scalars().all())


class YearEndService:
    # ---------- loading ----------

    async def _get(
        self, db: AsyncSession, rollover_id: uuid.UUID, *, lock: bool = False,
    ) -> YearRollover:
        query = select(YearRollover).where(
            YearRollover.id == rollover_id, YearRollover.tenant_id == get_tenant_id(),
        )
        if lock:
            query = query.with_for_update().execution_options(populate_existing=True)
        rollover = (await db.execute(query)).scalar_one_or_none()
        if rollover is None:
            raise NotFoundException("Year-end plan")
        return rollover

    async def _get_draft(self, db: AsyncSession, rollover_id: uuid.UUID) -> YearRollover:
        rollover = await self._get(db, rollover_id, lock=True)
        if rollover.status != RolloverStatus.DRAFT:
            raise ConflictException("This year-end plan has already been applied.")
        return rollover

    async def _classes(self, db: AsyncSession) -> list[Row]:
        # Columns only: loading the entity drags in teachers and templates.
        rows = await db.execute(
            select(SchoolClass.id, SchoolClass.name, SchoolClass.grade_level_id,
                   SchoolClass.capacity).where(
                SchoolClass.tenant_id == get_tenant_id(),
                SchoolClass.deleted_at.is_(None), SchoolClass.is_active.is_(True),
            ).order_by(SchoolClass.name)
        )
        return list(rows.all())

    async def _grades(self, db: AsyncSession) -> list[Row]:
        rows = await db.execute(
            select(GradeLevel.id, GradeLevel.name).where(
                GradeLevel.tenant_id == get_tenant_id(), GradeLevel.deleted_at.is_(None),
                GradeLevel.is_active.is_(True),
            ).order_by(GradeLevel.display_order, GradeLevel.name)
        )
        return list(rows.all())

    async def _items(self, db: AsyncSession, rollover_id: uuid.UUID) -> list[YearRolloverItem]:
        rows = await db.execute(
            select(YearRolloverItem).where(
                YearRolloverItem.tenant_id == get_tenant_id(),
                YearRolloverItem.rollover_id == rollover_id,
            )
        )
        return list(rows.scalars().all())

    async def _open_rows(self, db: AsyncSession) -> dict[uuid.UUID, uuid.UUID]:
        rows = await db.execute(
            select(StudentEnrollment.student_id, StudentEnrollment.id).where(
                StudentEnrollment.tenant_id == get_tenant_id(),
                StudentEnrollment.end_date.is_(None),
            )
        )
        return {r.student_id: r.id for r in rows.all()}

    async def list_rollovers(self, db: AsyncSession) -> list[YearRollover]:
        rows = await db.execute(
            select(YearRollover).where(YearRollover.tenant_id == get_tenant_id())
            .order_by(YearRollover.created_at.desc())
        )
        return list(rows.scalars().all())

    # ---------- drafting ----------

    async def defaults(self, db: AsyncSession) -> dict:
        """Suggested year and start date for a new plan."""
        tenant_id = get_tenant_id()
        last = (await db.execute(
            select(func.max(YearRollover.to_year)).where(
                YearRollover.tenant_id == tenant_id,
                YearRollover.status == RolloverStatus.APPLIED,
            )
        )).scalar()
        today = date.today()
        # From July we are planning next year; before that, a school that
        # hasn't rolled over yet is catching up on this one.
        to_year = last + 1 if last else today.year + (1 if today.month >= 7 else 0)
        starts = [t.start for t in await list_terms(db, tenant_id)
                  if t.year == to_year and t.start]
        return {
            "to_year": to_year,
            "effective_date": min(starts) if starts else date(to_year, 1, 1),
        }

    async def create(self, db: AsyncSession, to_year: int, effective_date: date) -> YearRollover:
        tenant_id = get_tenant_id()
        # Serialise per school so two admins can't start two plans at once.
        await db.execute(select(Tenant.id).where(Tenant.id == tenant_id).with_for_update())
        for existing in await self.list_rollovers(db):
            if existing.status == RolloverStatus.DRAFT:
                raise ConflictException("There is already a year-end plan in progress.")
            if existing.status == RolloverStatus.APPLIED and existing.to_year >= to_year:
                raise ConflictException(
                    f"The move into {existing.to_year} has already been applied.")
        self._check_date(to_year, effective_date)
        rollover = YearRollover(
            id=uuid.uuid4(), tenant_id=tenant_id, from_year=to_year - 1, to_year=to_year,
            effective_date=effective_date, status=RolloverStatus.DRAFT,
            created_by=get_current_user_id(),
        )
        db.add(rollover)
        await db.flush()
        await self._sync_items(db, rollover)
        return rollover

    @staticmethod
    def _check_date(to_year: int, effective_date: date) -> None:
        if effective_date.year not in (to_year - 1, to_year):
            raise ValidationException([{
                "field": "effective_date",
                "message": f"The start date must fall in {to_year - 1} or {to_year}.",
            }])

    async def set_date(
        self, db: AsyncSession, rollover_id: uuid.UUID, effective_date: date,
    ) -> None:
        rollover = await self._get_draft(db, rollover_id)
        self._check_date(rollover.to_year, effective_date)
        rollover.effective_date = effective_date
        await db.flush()

    async def discard(self, db: AsyncSession, rollover_id: uuid.UUID) -> None:
        rollover = await self._get_draft(db, rollover_id)
        await db.delete(rollover)
        await db.flush()

    async def _sync_items(self, db: AsyncSession, rollover: YearRollover) -> None:
        """Bring the draft in line with who is actually enrolled now."""
        tenant_id = get_tenant_id()
        # Students who joined directly into the new year need no move.
        already_in = select(StudentEnrollment.student_id).where(
            StudentEnrollment.tenant_id == tenant_id,
            StudentEnrollment.end_date.is_(None),
            StudentEnrollment.academic_year >= rollover.to_year,
        )
        students = (await db.execute(
            select(Student.id, Student.class_id).where(
                Student.tenant_id == tenant_id, Student.deleted_at.is_(None),
                Student.is_active.is_(True), Student.id.not_in(already_in),
            )
        )).all()
        classes = await self._classes(db)
        grades = await self._grades(db)
        default = {c.id: suggest(c, grades, classes) for c in classes}
        items = {i.student_id: i for i in await self._items(db, rollover.id)}

        for student_id, class_id in students:
            item = items.pop(student_id, None)
            if item is not None and item.from_class_id == class_id:
                continue
            if class_id:
                outcome, to_class_id = default.get(class_id, (O.PROMOTED, None))
            else:
                outcome, to_class_id = O.AWAITING_PLACEMENT, None
            if item is None:
                item = YearRolloverItem(
                    id=uuid.uuid4(), tenant_id=tenant_id, rollover_id=rollover.id,
                    student_id=student_id,
                )
                db.add(item)
            item.from_class_id = class_id
            item.outcome, item.to_class_id = outcome, to_class_id
            item.is_override = False
            item.recommended_outcome = item.recommendation_note = item.recommended_by = None
        for stale in items.values():
            await db.delete(stale)
        await db.flush()

    async def _validated_target(
        self, db: AsyncSession, outcome: str, from_class_id: uuid.UUID | None,
        to_class_id: uuid.UUID | None,
    ) -> uuid.UUID | None:
        if outcome not in O.YEAR_END:
            raise ValidationException([{"field": "outcome", "message": "Unknown outcome."}])
        if outcome not in O.NEEDS_CLASS:
            return None
        if outcome == O.STAYED:
            return from_class_id
        if to_class_id and to_class_id not in {c.id for c in await self._classes(db)}:
            raise ValidationException([{"field": "to_class_id", "message": "Class not found."}])
        return to_class_id

    async def set_class(
        self, db: AsyncSession, rollover_id: uuid.UUID, from_class_id: uuid.UUID | None,
        outcome: str, to_class_id: uuid.UUID | None,
    ) -> int:
        """Set everyone in a class, except students decided individually."""
        rollover = await self._get_draft(db, rollover_id)
        target = await self._validated_target(db, outcome, from_class_id, to_class_id)
        changed = 0
        for item in await self._items(db, rollover.id):
            if item.from_class_id == from_class_id and not item.is_override:
                item.outcome, item.to_class_id = outcome, target
                changed += 1
        await db.flush()
        return changed

    async def set_student(
        self, db: AsyncSession, rollover_id: uuid.UUID, student_id: uuid.UUID,
        outcome: str, to_class_id: uuid.UUID | None, note: str | None,
    ) -> None:
        rollover = await self._get_draft(db, rollover_id)
        item = (await db.execute(
            select(YearRolloverItem).where(
                YearRolloverItem.tenant_id == get_tenant_id(),
                YearRolloverItem.rollover_id == rollover.id,
                YearRolloverItem.student_id == student_id,
            )
        )).scalar_one_or_none()
        if item is None:
            raise NotFoundException("Student")
        if outcome == O.REPEATED and to_class_id is None:
            to_class_id = item.from_class_id
        item.to_class_id = await self._validated_target(
            db, outcome, item.from_class_id, to_class_id)
        item.outcome = outcome
        item.note = (note or "").strip() or None
        item.is_override = True
        await db.flush()

    # ---------- review ----------

    async def _progress(self, db: AsyncSession, year: int) -> tuple[dict, dict]:
        """({student: attendance %}, {student: exam average %}) for a year."""
        tenant_id = get_tenant_id()
        rate = {sid: round(came / total * 100) for sid, came, total in (await db.execute(
            select(
                AttendanceRecord.student_id,
                func.sum(case((AttendanceRecord.status.in_(("PRESENT", "LATE")), 1), else_=0)),
                func.count(),
            ).where(
                AttendanceRecord.tenant_id == tenant_id,
                func.extract("year", AttendanceRecord.date) == year,
            ).group_by(AttendanceRecord.student_id)
        )).all()}
        marks = {sid: round(float(avg)) for sid, avg in (await db.execute(
            select(
                ExamResult.student_id,
                func.avg(ExamResult.marks_obtained * 100.0 / ExamSubject.total_marks),
            )
            .join(ExamSubject, ExamSubject.id == ExamResult.exam_subject_id)
            .join(Exam, Exam.id == ExamSubject.exam_id)
            .where(
                ExamResult.tenant_id == tenant_id, Exam.tenant_id == tenant_id,
                Exam.academic_year == str(year),
                ExamResult.marks_obtained.is_not(None), ExamSubject.total_marks > 0,
            ).group_by(ExamResult.student_id)
        )).all()}
        return rate, marks

    async def detail(self, db: AsyncSession, rollover_id: uuid.UUID) -> dict:
        rollover = await self._get(db, rollover_id, lock=True)
        if rollover.status == RolloverStatus.DRAFT:
            await self._sync_items(db, rollover)
        tenant_id = get_tenant_id()
        items = await self._items(db, rollover.id)
        classes = await self._classes(db)
        names = {i: f"{last}, {first}" for i, first, last in (await db.execute(
            select(Student.id, Student.first_name, Student.last_name).where(
                Student.tenant_id == tenant_id)
        )).all()}
        class_names = {str(i): n for i, n in (await db.execute(
            select(SchoolClass.id, SchoolClass.name).where(SchoolClass.tenant_id == tenant_id)
        )).all()}

        rate, marks = await self._progress(db, rollover.from_year)
        owing = {sid: float(total) for sid, total in (await db.execute(
            select(BillingInvoice.student_id, func.sum(BillingInvoice.balance)).where(
                BillingInvoice.tenant_id == tenant_id, BillingInvoice.deleted_at.is_(None),
                BillingInvoice.status.in_(OWING), BillingInvoice.balance > 0,
            ).group_by(BillingInvoice.student_id)
        )).all()}

        rows = [{
            "student_id": str(i.student_id),
            "name": names.get(i.student_id, "Removed student"),
            "from_class_id": str(i.from_class_id) if i.from_class_id else None,
            "to_class_id": str(i.to_class_id) if i.to_class_id else None,
            "outcome": i.outcome,
            "note": i.note,
            "is_override": i.is_override,
            "recommended": i.recommended_outcome,
            "recommendation_note": i.recommendation_note,
            "attendance": rate.get(i.student_id),
            "average": marks.get(i.student_id),
            "balance": owing.get(i.student_id, 0),
        } for i in items]
        rows.sort(key=lambda r: r["name"].lower())

        data = {
            **self.summary(rollover),
            "items": rows,
            "class_names": class_names,
            "classes": [{"id": str(c.id), "name": c.name} for c in classes],
        }
        if rollover.status == RolloverStatus.DRAFT:
            data["blockers"] = self._blockers(items, classes, names)
            data["warnings"] = await self._warnings(db, rollover, items, classes, owing)
        return data

    @staticmethod
    def summary(r: YearRollover) -> dict:
        undo_until = r.applied_at + timedelta(days=UNDO_DAYS) if r.applied_at else None
        return {
            "id": str(r.id), "from_year": r.from_year, "to_year": r.to_year,
            "effective_date": r.effective_date.isoformat(), "status": r.status,
            "applied_at": r.applied_at.isoformat() if r.applied_at else None,
            "undo_until": undo_until.isoformat() if undo_until else None,
            "can_undo": bool(
                r.status == RolloverStatus.APPLIED and undo_until
                and datetime.now(timezone.utc) <= undo_until
            ),
            "parents_notified_at": (
                r.parents_notified_at.isoformat() if r.parents_notified_at else None),
            "teachers_moved": bool(r.teacher_moves),
            "can_apply_today": r.effective_date <= date.today(),
        }

    @staticmethod
    def _blockers(items, classes, names) -> list[str]:
        if not items:
            return ["There are no students to move."]
        live = {c.id for c in classes}
        stuck = sorted(
            names.get(i.student_id, "?") for i in items
            if i.outcome in O.NEEDS_CLASS and i.to_class_id not in live
        )
        if not stuck:
            return []
        more = f" and {len(stuck) - 3} more" if len(stuck) > 3 else ""
        return [f"{len(stuck)} student(s) have no class to go to: "
                f"{'; '.join(stuck[:3])}{more}."]

    async def _warnings(self, db, rollover, items, classes, owing) -> list[str]:
        tenant_id = get_tenant_id()
        out = []
        seats: dict[uuid.UUID, int] = {}
        for i in items:
            if i.outcome in O.NEEDS_CLASS and i.to_class_id:
                seats[i.to_class_id] = seats.get(i.to_class_id, 0) + 1
        # Students who enrolled straight into the new year have no item
        # but already take a seat.
        planned = {i.student_id for i in items}
        for sid, cid in (await db.execute(
            select(Student.id, Student.class_id).where(
                Student.tenant_id == tenant_id, Student.deleted_at.is_(None),
                Student.is_active.is_(True), Student.class_id.is_not(None),
            )
        )).all():
            if sid not in planned:
                seats[cid] = seats.get(cid, 0) + 1
        for c in classes:
            if c.capacity and seats.get(c.id, 0) > c.capacity:
                out.append(f"{c.name} will have {seats[c.id]} students but room for {c.capacity}.")
        waiting = sum(i.outcome == O.AWAITING_PLACEMENT for i in items)
        if waiting:
            out.append(f"{waiting} student(s) will stay enrolled without a class "
                       "until you place them.")
        drafts = (await db.execute(
            select(func.count()).select_from(DailyReport).where(
                DailyReport.tenant_id == tenant_id, DailyReport.deleted_at.is_(None),
                DailyReport.status == "DRAFT",
                func.extract("year", DailyReport.report_date) == rollover.from_year,
            )
        )).scalar()
        if drafts:
            out.append(f"{drafts} report(s) from {rollover.from_year} are still drafts.")
        exams = (await db.execute(
            select(func.count()).select_from(Exam).where(
                Exam.tenant_id == tenant_id, Exam.academic_year == str(rollover.from_year),
                Exam.status != ExamStatus.FINALIZED,
            )
        )).scalar()
        if exams:
            out.append(f"{exams} exam(s) from {rollover.from_year} are not finalised.")
        debtors = sum(i.outcome in O.LEAVING and i.student_id in owing for i in items)
        if debtors:
            out.append(f"{debtors} leaver(s) still owe fees. Their balances stay on record.")
        return out

    # ---------- apply / undo ----------

    async def apply(self, db: AsyncSession, rollover_id: uuid.UUID) -> dict:
        tenant_id = get_tenant_id()
        rollover = await self._get_draft(db, rollover_id)
        if rollover.effective_date > date.today():
            raise ValidationException([{
                "field": "effective_date",
                "message": f"This can be applied from {rollover.effective_date:%d %B %Y}.",
            }])
        # Block class moves and deletions landing mid-apply.
        await db.execute(
            select(Student.id).where(Student.tenant_id == tenant_id).with_for_update())
        await self._sync_items(db, rollover)
        items = await self._items(db, rollover.id)
        classes = await self._classes(db)
        if self._blockers(items, classes, {}):
            raise ValidationException([{
                "field": "items",
                "message": "Some students still have no class to go to." if items
                else "There are no students to move.",
            }])

        grade_names = {i: n for i, n in (await db.execute(
            select(GradeLevel.id, GradeLevel.name).where(GradeLevel.tenant_id == tenant_id)
        )).all()}
        by_id = {c.id: c for c in classes}
        open_rows = await self._open_rows(db)

        def stint(student_id, class_id, year):
            c = by_id.get(class_id)
            return insert(StudentEnrollment).values(
                id=uuid.uuid4(), tenant_id=tenant_id, student_id=student_id,
                academic_year=year, start_date=rollover.effective_date, class_id=class_id,
                class_name=c.name if c else None,
                grade_name=grade_names.get(c.grade_level_id) if c else None,
            ).returning(StudentEnrollment.id)

        counts: dict[str, int] = {}
        for item in items:
            counts[item.outcome] = counts.get(item.outcome, 0) + 1
            prior_id = open_rows.get(item.student_id)
            if prior_id is None:  # student row written outside the ORM
                prior_id = (await db.execute(
                    stint(item.student_id, item.from_class_id, rollover.from_year))).scalar_one()
            await db.execute(
                update(StudentEnrollment).where(StudentEnrollment.id == prior_id).values(
                    end_date=rollover.effective_date, outcome=item.outcome,
                    closed_by_rollover_id=rollover.id,
                ).execution_options(synchronize_session=False))
            item.prior_enrollment_id = prior_id
            leaving = item.outcome in O.LEAVING
            if not leaving:
                item.new_enrollment_id = (await db.execute(
                    stint(item.student_id, item.to_class_id, rollover.to_year))).scalar_one()
            # Core update on purpose: it skips the Student listeners, which
            # would log this as a mid-year class change. A leaver keeps
            # class_id so their records still show the last class.
            await db.execute(
                update(Student)
                .where(Student.id == item.student_id, Student.tenant_id == tenant_id)
                .values(**({"is_active": False} if leaving else {"class_id": item.to_class_id}))
                .execution_options(synchronize_session=False))

        rollover.status = RolloverStatus.APPLIED
        rollover.applied_by = get_current_user_id()
        rollover.applied_at = datetime.now(timezone.utc)
        await db.flush()
        db.expire_all()
        await self._audit(db, "year_end.apply", rollover_id, {"counts": counts})
        return counts

    async def undo(self, db: AsyncSession, rollover_id: uuid.UUID) -> dict:
        """Put everyone back. Students changed by hand since are left alone."""
        tenant_id = get_tenant_id()
        rollover = await self._get(db, rollover_id, lock=True)
        if not self.summary(rollover)["can_undo"]:
            raise ConflictException("This can no longer be undone.")
        for other in await self.list_rollovers(db):
            if other.status == RolloverStatus.DRAFT:
                raise ConflictException("Discard the year-end plan in progress first.")
            if other.status == RolloverStatus.APPLIED and other.to_year > rollover.to_year:
                raise ConflictException("A later year has already been applied.")

        current = {s.id: s for s in (await db.execute(
            select(Student.id, Student.class_id, Student.is_active, Student.deleted_at)
            .where(Student.tenant_id == tenant_id).with_for_update()
        )).all()}
        open_rows = await self._open_rows(db)

        restored, skipped = 0, []
        for item in await self._items(db, rollover.id):
            s = current[item.student_id]
            open_id = open_rows.get(item.student_id)
            if item.outcome in O.LEAVING:
                untouched = not s.is_active and open_id is None
            else:
                untouched = (s.is_active and s.class_id == item.to_class_id
                             and open_id == item.new_enrollment_id)
            if not untouched or s.deleted_at is not None:
                skipped.append(str(item.student_id))
                continue
            if item.new_enrollment_id:
                await db.execute(
                    delete(StudentEnrollment)
                    .where(StudentEnrollment.id == item.new_enrollment_id)
                    .execution_options(synchronize_session=False))
            await db.execute(
                update(StudentEnrollment)
                .where(StudentEnrollment.id == item.prior_enrollment_id)
                .values(end_date=None, outcome=None, closed_by_rollover_id=None)
                .execution_options(synchronize_session=False))
            await db.execute(
                update(Student)
                .where(Student.id == item.student_id, Student.tenant_id == tenant_id)
                .values(class_id=item.from_class_id, is_active=True)
                .execution_options(synchronize_session=False))
            restored += 1
        await self._restore_teachers(db, rollover)
        rollover.status = RolloverStatus.UNDONE
        rollover.undone_at = datetime.now(timezone.utc)
        await db.flush()
        db.expire_all()
        result = {"restored": restored, "skipped": skipped}
        await self._audit(db, "year_end.undo", rollover_id, result)
        return result

    async def _audit(
        self, db: AsyncSession, action: str, rollover_id: uuid.UUID, details: dict,
    ) -> None:
        user_id = get_current_user_id()
        tenant = await db.get(Tenant, get_tenant_id())
        user = await db.get(User, user_id)
        await get_audit_service().log_event(
            db, action=action, user_id=user_id,
            user_email=user.email if user else None,
            user_name=f"{user.first_name} {user.last_name}".strip() if user else None,
            user_role=get_current_user_role(),
            tenant_id=get_tenant_id(), tenant_name=tenant.name if tenant else None,
            resource_type="year_rollover", resource_id=str(rollover_id), details=details,
        )
        await db.flush()

    # ---------- class teachers' suggestions ----------

    async def _draft(self, db: AsyncSession) -> YearRollover | None:
        return (await db.execute(
            select(YearRollover).where(
                YearRollover.tenant_id == get_tenant_id(),
                YearRollover.status == RolloverStatus.DRAFT)
        )).scalar_one_or_none()

    def _own_items(self, rollover_id: uuid.UUID):
        """Items for students in the current teacher's own class(es)."""
        return (
            select(YearRolloverItem)
            .join(Student, Student.id == YearRolloverItem.student_id)
            .where(
                YearRolloverItem.tenant_id == get_tenant_id(),
                YearRolloverItem.rollover_id == rollover_id,
                Student.class_id.in_(teacher_class_ids(get_current_user_id())),
                Student.is_active.is_(True), Student.deleted_at.is_(None),
            )
        )

    async def recommendations(self, db: AsyncSession) -> dict:
        rollover = await self._draft(db)
        if rollover is None:
            return {"plan": None, "students": []}
        items = list((await db.execute(self._own_items(rollover.id))).scalars().all())
        people = {i: (f"{last}, {first}", cls) for i, first, last, cls in (await db.execute(
            select(Student.id, Student.first_name, Student.last_name, SchoolClass.name)
            .join(SchoolClass, SchoolClass.id == Student.class_id)
            .where(Student.id.in_([i.student_id for i in items]))
        )).all()}
        rate, marks = await self._progress(db, rollover.from_year)
        # The admin's decision and family finances are deliberately left out.
        students = [{
            "student_id": str(i.student_id),
            "name": people[i.student_id][0],
            "class_name": people[i.student_id][1],
            "attendance": rate.get(i.student_id),
            "average": marks.get(i.student_id),
            "recommended": i.recommended_outcome,
            "note": i.recommendation_note,
        } for i in items]
        students.sort(key=lambda s: (s["class_name"], s["name"].lower()))
        return {"plan": {"from_year": rollover.from_year, "to_year": rollover.to_year},
                "students": students}

    async def recommend(
        self, db: AsyncSession, student_id: uuid.UUID, outcome: str | None, note: str | None,
    ) -> None:
        if outcome not in (None, O.PROMOTED, O.REPEATED):
            raise ValidationException([{
                "field": "outcome", "message": "You can suggest Promote or Repeat."}])
        rollover = await self._draft(db)
        item = None
        if rollover is not None:
            await self._get_draft(db, rollover.id)  # lock against apply
            item = (await db.execute(
                self._own_items(rollover.id).where(YearRolloverItem.student_id == student_id)
            )).scalar_one_or_none()
        if item is None:
            raise NotFoundException("Student")
        item.recommended_outcome = outcome
        item.recommendation_note = ((note or "").strip() or None) if outcome else None
        item.recommended_by = get_current_user_id() if outcome else None
        await db.flush()

    async def accept_recommendations(
        self, db: AsyncSession, rollover_id: uuid.UUID, student_id: uuid.UUID | None = None,
    ) -> int:
        """Use the class teachers' suggestions (all, or one student's)."""
        rollover = await self._get_draft(db, rollover_id)
        classes, grades = await self._classes(db), await self._grades(db)
        default = {c.id: suggest(c, grades, classes) for c in classes}
        used = 0
        for item in await self._items(db, rollover.id):
            if student_id is not None and item.student_id != student_id:
                continue
            if not item.recommended_outcome or item.recommended_outcome == item.outcome:
                continue
            item.outcome = item.recommended_outcome
            if item.outcome == O.REPEATED:
                item.to_class_id = item.from_class_id
            else:
                item.to_class_id = default.get(item.from_class_id, (None, None))[1]
            item.is_override = True
            used += 1
        await db.flush()
        return used

    # ---------- setting up the new year ----------

    async def setup(self, db: AsyncSession) -> list[dict]:
        """What each class still needs."""
        tenant_id = get_tenant_id()

        async def counts(query):
            return {k: n for k, n in (await db.execute(query)).all()}

        students = await counts(
            select(Student.class_id, func.count()).where(
                Student.tenant_id == tenant_id, Student.deleted_at.is_(None),
                Student.is_active.is_(True)).group_by(Student.class_id))
        subjects = await counts(
            select(ClassSubject.class_id, func.count())
            .join(SchoolClass, SchoolClass.id == ClassSubject.class_id)
            .where(SchoolClass.tenant_id == tenant_id).group_by(ClassSubject.class_id))
        timetables = await counts(
            select(Timetable.class_id, func.count()).where(
                Timetable.tenant_id == tenant_id, Timetable.deleted_at.is_(None),
                Timetable.is_active.is_(True)).group_by(Timetable.class_id))
        teachers = {cid: f"{first} {last}".strip() for cid, first, last in (await db.execute(
            select(TeacherClass.class_id, User.first_name, User.last_name)
            .join(User, User.id == TeacherClass.teacher_id)
            .where(User.tenant_id == tenant_id, User.deleted_at.is_(None))
        )).all()}
        return [{
            "id": str(c.id), "name": c.name,
            "grade_level_id": str(c.grade_level_id) if c.grade_level_id else None,
            "students": students.get(c.id, 0),
            "teacher": teachers.get(c.id),
            "subjects": subjects.get(c.id, 0),
            "timetable": c.id in timetables,
        } for c in await self._classes(db)]

    async def copy_subjects(
        self, db: AsyncSession, from_class_id: uuid.UUID, to_class_id: uuid.UUID,
    ) -> int:
        """Give a class the subjects of another. Existing ones are kept."""
        if not {from_class_id, to_class_id} <= {c.id for c in await self._classes(db)}:
            raise NotFoundException("Class")
        rows = (await db.execute(
            select(ClassSubject.class_id, ClassSubject.subject_id, ClassSubject.total_marks,
                   ClassSubject.is_compulsory, ClassSubject.display_order)
            .where(ClassSubject.class_id.in_([from_class_id, to_class_id]))
        )).all()
        have = {r.subject_id for r in rows if r.class_id == to_class_id}
        new = [r for r in rows if r.class_id == from_class_id and r.subject_id not in have]
        db.add_all([ClassSubject(
            class_id=to_class_id, subject_id=r.subject_id, total_marks=r.total_marks,
            is_compulsory=r.is_compulsory, display_order=r.display_order) for r in new])
        await db.flush()
        return len(new)

    async def _get_latest_applied(
        self, db: AsyncSession, rollover_id: uuid.UUID,
    ) -> YearRollover:
        rollover = await self._get(db, rollover_id, lock=True)
        applied = [r for r in await self.list_rollovers(db) if r.status == RolloverStatus.APPLIED]
        if not applied or max(applied, key=lambda r: r.to_year).id != rollover.id:
            raise ConflictException("Only the latest applied year can be changed.")
        return rollover

    async def _teacher_rows(self, db: AsyncSession) -> dict[uuid.UUID, uuid.UUID]:
        rows = await db.execute(
            select(TeacherClass.class_id, TeacherClass.teacher_id)
            .join(SchoolClass, SchoolClass.id == TeacherClass.class_id)
            .where(SchoolClass.tenant_id == get_tenant_id())
        )
        return {cid: tid for cid, tid in rows.all()}

    async def _set_teachers(self, db: AsyncSession, wanted: dict) -> None:
        """Replace the class teacher of each class in ``wanted`` (None clears)."""
        await db.execute(
            delete(TeacherClass).where(TeacherClass.class_id.in_(list(wanted)))
            .execution_options(synchronize_session=False))
        for class_id, teacher_id in wanted.items():
            if teacher_id:
                await db.execute(insert(TeacherClass).values(
                    id=uuid.uuid4(), teacher_id=teacher_id, class_id=class_id, is_primary=True))
        await db.flush()
        db.expire_all()

    async def move_teachers(self, db: AsyncSession, rollover_id: uuid.UUID) -> dict:
        """Class teachers follow the class most of their students went to.

        Skipped where two classes merged into one: the admin picks there.
        """
        rollover = await self._get_latest_applied(db, rollover_id)
        if rollover.teacher_moves:
            raise ConflictException("Class teachers have already been moved up.")
        flow: dict[uuid.UUID, dict[uuid.UUID, int]] = {}
        for i in await self._items(db, rollover.id):
            if i.outcome == O.PROMOTED and i.from_class_id and i.to_class_id:
                to = flow.setdefault(i.from_class_id, {})
                to[i.to_class_id] = to.get(i.to_class_id, 0) + 1
        target = {src: max(to, key=to.get) for src, to in flow.items()}
        now = await self._teacher_rows(db)
        merged = {t for t in target.values() if list(target.values()).count(t) > 1}
        moves = {src: to for src, to in target.items()
                 if src in now and to not in merged and src != to}
        # A moving teacher vacates their class unless someone moves into it.
        wanted: dict[uuid.UUID, uuid.UUID | None] = {src: None for src in moves}
        wanted.update({to: now[src] for src, to in moves.items()})
        if not wanted:
            return {"moved": 0, "without_teacher": []}
        names = {c.id: c.name for c in await self._classes(db)}
        rollover.teacher_moves = {
            str(cid): [str(now[cid]) if cid in now else None, str(tid) if tid else None]
            for cid, tid in wanted.items()}
        await db.flush()
        await self._set_teachers(db, wanted)
        await self._audit(db, "year_end.move_teachers", rollover_id, {"moved": len(moves)})
        return {
            "moved": len(moves),
            "without_teacher": sorted(names.get(c, "?") for c, t in wanted.items() if not t),
        }

    async def _restore_teachers(self, db: AsyncSession, rollover: YearRollover) -> None:
        """Undo ``move_teachers`` where nobody has changed the teacher since."""
        if not rollover.teacher_moves:
            return
        await db.flush()
        now = {str(c): str(t) for c, t in (await self._teacher_rows(db)).items()}
        back = {
            uuid.UUID(cid): uuid.UUID(before) if before else None
            for cid, (before, after) in rollover.teacher_moves.items()
            if now.get(cid) == after
        }
        rollover.teacher_moves = None
        await db.flush()
        if back:
            # A remembered teacher may have been removed since.
            alive = set((await db.execute(
                select(User.id).where(User.tenant_id == get_tenant_id(),
                                      User.deleted_at.is_(None))
            )).scalars().all())
            await self._set_teachers(db, {c: t if t in alive else None for c, t in back.items()})
            await db.refresh(rollover)

    # ---------- telling parents ----------

    async def notify_parents(self, db: AsyncSession, rollover_id: uuid.UUID) -> list[dict]:
        """In-app notice to every affected parent; returns emails to send.

        Runs once per rollover. Repeating students get the same neutral
        wording as everyone else; the school tells those families itself.
        """
        rollover = await self._get_latest_applied(db, rollover_id)
        if rollover.parents_notified_at:
            raise ConflictException("Parents have already been told.")
        tenant_id = get_tenant_id()
        tenant = await db.get(Tenant, tenant_id)
        items = {i.student_id: i for i in await self._items(db, rollover.id)}
        rows = (await db.execute(
            select(User.id, User.email, User.first_name, Student.id.label("sid"),
                   Student.first_name.label("child"), Student.is_active,
                   SchoolClass.name.label("class_name"))
            .join(ParentStudent, ParentStudent.parent_id == User.id)
            .join(Student, Student.id == ParentStudent.student_id)
            .outerjoin(SchoolClass, SchoolClass.id == Student.class_id)
            .where(
                User.tenant_id == tenant_id, User.role == "PARENT",
                User.is_active.is_(True), User.deleted_at.is_(None),
                Student.tenant_id == tenant_id, Student.deleted_at.is_(None),
                Student.id.in_(list(items)),
            ).order_by(Student.first_name)
        )).all()
        people: dict[uuid.UUID, dict] = {}
        for r in rows:
            # Say where the child is now, in case the admin has moved them since.
            if not r.is_active:
                line = (f"{r.child} has left {tenant.name}. You can still see past reports and "
                        "fees for at least 12 months.")
            elif r.class_name:
                line = f"{r.child} will be in {r.class_name} in {rollover.to_year}."
            else:
                line = f"{r.child}'s class for {rollover.to_year} will be confirmed."
            person = people.setdefault(r.id, {
                "to": r.email, "parent_name": r.first_name, "tenant_name": tenant.name,
                "year": rollover.to_year, "lines": []})
            person["lines"].append(line)
        for user_id, person in people.items():
            db.add(Notification(
                tenant_id=tenant_id, user_id=user_id, title=f"{rollover.to_year} school year",
                body=" ".join(person["lines"]), notification_type="YEAR_END",
                reference_type="year_rollover", reference_id=rollover.id))
        rollover.parents_notified_at = datetime.now(timezone.utc)
        await db.flush()
        await self._audit(
            db, "year_end.notify_parents", rollover_id, {"parents": len(people)})
        return list(people.values())

    # ---------- leavers ----------

    async def leavers(self, db: AsyncSession) -> list[dict]:
        tenant_id = get_tenant_id()
        last = (
            select(StudentEnrollment)
            .where(StudentEnrollment.tenant_id == tenant_id)
            .distinct(StudentEnrollment.student_id)
            .order_by(StudentEnrollment.student_id, StudentEnrollment.end_date.desc().nulls_first(),
                      StudentEnrollment.created_at.desc())
            .subquery()
        )
        owing = (
            select(BillingInvoice.student_id, func.sum(BillingInvoice.balance).label("owed"))
            .where(BillingInvoice.tenant_id == tenant_id, BillingInvoice.deleted_at.is_(None),
                   BillingInvoice.status.in_(OWING), BillingInvoice.balance > 0)
            .group_by(BillingInvoice.student_id).subquery()
        )
        rows = (await db.execute(
            select(Student.id, Student.first_name, Student.last_name, last.c.class_name,
                   last.c.outcome, last.c.end_date, owing.c.owed)
            .outerjoin(last, last.c.student_id == Student.id)
            .outerjoin(owing, owing.c.student_id == Student.id)
            .where(Student.tenant_id == tenant_id, Student.deleted_at.is_(None),
                   Student.is_active.is_(False))
            .order_by(last.c.end_date.desc().nulls_last(), Student.last_name, Student.first_name)
        )).all()
        return [{
            "student_id": str(r.id), "name": f"{r.last_name}, {r.first_name}",
            "class_name": r.class_name, "outcome": r.outcome,
            "left_on": r.end_date.isoformat() if r.end_date else None,
            "owed": float(r.owed or 0),
            "access_until": (
                (r.end_date + timedelta(days=ACCESS_DAYS)).isoformat() if r.end_date else None),
        } for r in rows]

    async def re_enrol(
        self, db: AsyncSession, student_id: uuid.UUID, class_id: uuid.UUID | None,
    ) -> None:
        student = (await db.execute(
            select(Student).where(
                Student.id == student_id, Student.tenant_id == get_tenant_id(),
                Student.deleted_at.is_(None), Student.is_active.is_(False))
        )).scalar_one_or_none()
        if student is None:
            raise NotFoundException("Leaver")
        if class_id and class_id not in {c.id for c in await self._classes(db)}:
            raise ValidationException([{"field": "class_id", "message": "Class not found."}])
        student.class_id = class_id
        student.is_active = True
        await db.flush()

    # ---------- history ----------

    async def history(self, db: AsyncSession, student_id: uuid.UUID) -> list[dict]:
        tenant_id = get_tenant_id()
        visible = (await db.execute(scope_to_viewer(
            select(Student.id).where(
                Student.id == student_id, Student.tenant_id == tenant_id,
                Student.deleted_at.is_(None)),
            student_col=Student.id, class_col=Student.class_id,
        ))).scalar()
        if visible is None:
            raise NotFoundException("Student")
        rows = (await db.execute(
            select(StudentEnrollment).where(
                StudentEnrollment.tenant_id == tenant_id,
                StudentEnrollment.student_id == student_id,
            ).order_by(StudentEnrollment.start_date.desc(), StudentEnrollment.created_at.desc())
        )).scalars().all()
        return [{
            "academic_year": e.academic_year, "class_name": e.class_name,
            "grade_name": e.grade_name, "start_date": e.start_date.isoformat(),
            "end_date": e.end_date.isoformat() if e.end_date else None, "outcome": e.outcome,
        } for e in rows]


_service = YearEndService()


def get_year_end_service() -> YearEndService:
    return _service


async def send_parent_emails(emails: list[dict]) -> None:
    """Best effort, after the response: one failure must not stop the rest."""
    from app.config import get_settings
    from app.services.email_service import get_email_service

    settings = get_settings()
    for person in emails:
        try:
            await get_email_service().send(
                to=person["to"],
                subject=f"{person['tenant_name']}: the {person['year']} school year",
                template_name="year_end.html",
                context={**person, "login_url": f"{settings.app_base_url}/login",
                         "app_name": settings.app_name},
                from_name=person["tenant_name"],
            )
        except Exception:
            logger.exception("year-end email failed")
