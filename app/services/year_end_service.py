"""Year-end rollover: plan, check, apply and undo moving every student on.

Nothing about a student changes until ``apply``. A draft holds one item
per active student with a proposed outcome the admin can change.
"""

import re
import uuid
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import case, delete, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import ConflictException, NotFoundException, ValidationException
from app.models import (
    AttendanceRecord, BillingInvoice, DailyReport, GradeLevel, InvoiceStatus,
    SchoolClass, Student, Tenant, User,
)
from app.models.enrollment import (
    EnrollmentOutcome as O,
    RolloverStatus,
    StudentEnrollment,
    YearRollover,
    YearRolloverItem,
)
from app.models.exam import Exam, ExamResult, ExamStatus, ExamSubject
from app.services.academic_terms import list_terms
from app.services.audit_service import get_audit_service
from app.utils.access_scope import scope_to_viewer
from app.utils.tenant_context import (
    get_current_user_id,
    get_current_user_role,
    get_tenant_id,
)

UNDO_DAYS = 14
OWING = (InvoiceStatus.SENT.value, InvoiceStatus.PARTIALLY_PAID.value, InvoiceStatus.OVERDUE.value)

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
    cls: SchoolClass, grades: list[GradeLevel], classes: list[SchoolClass],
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

    async def _classes(self, db: AsyncSession) -> list[SchoolClass]:
        rows = await db.execute(
            select(SchoolClass).where(
                SchoolClass.tenant_id == get_tenant_id(),
                SchoolClass.deleted_at.is_(None), SchoolClass.is_active.is_(True),
            ).order_by(SchoolClass.name)
        )
        return list(rows.scalars().all())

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
        grades = list((await db.execute(
            select(GradeLevel).where(
                GradeLevel.tenant_id == tenant_id, GradeLevel.deleted_at.is_(None),
                GradeLevel.is_active.is_(True),
            ).order_by(GradeLevel.display_order, GradeLevel.name)
        )).scalars().all())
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

        rate = {sid: round(came / total * 100) for sid, came, total in (await db.execute(
            select(
                AttendanceRecord.student_id,
                func.sum(case((AttendanceRecord.status.in_(("PRESENT", "LATE")), 1), else_=0)),
                func.count(),
            ).where(
                AttendanceRecord.tenant_id == tenant_id,
                func.extract("year", AttendanceRecord.date) == rollover.from_year,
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
                Exam.academic_year == str(rollover.from_year),
                ExamResult.marks_obtained.is_not(None), ExamSubject.total_marks > 0,
            ).group_by(ExamResult.student_id)
        )).all()}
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
