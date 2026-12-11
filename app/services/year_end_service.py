"""Year end: move every class up a year, by itself or at the press of a button.

Each class's students go to the matching class one grade higher (Form 1A
-> Form 2A); the top grade leaves the school. What happens to class
teachers, subject teachers and pupils finishing a stage (Grade 7, Form 4)
is set per school in ``tenant.settings["year_end"]`` (see ``SETTINGS``).

A run is stored as a ``YearRollover`` with one item per student moved,
so it can be undone for ``UNDO_DAYS``. Classes the system can't place
(no next class, several possible streams, no grade level) are left
alone and reported as problems for the admin to sort out by hand.
"""

import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import Row, delete, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import ConflictException, NotFoundException, ValidationException
from app.models import BillingInvoice, GradeLevel, SchoolClass, Student, Tenant, User
from app.models.academic import ClassSubject, ClassSubjectTeacher, Subject
from app.models.enrollment import (
    ClassChangeReason,
    EnrollmentOutcome as O,
    RolloverStatus,
    RolloverTrigger,
    StudentEnrollment,
    YearRollover,
    YearRolloverItem,
)
from app.models.notification import Notification
from app.models.parent_access import ACCESS_DAYS, OWING
from app.models.school_class import TeacherClass
from app.models.student import ParentStudent
from app.models.timetable import Timetable
from app.services.audit_service import get_audit_service
from app.utils.access_scope import scope_to_viewer
from app.utils.tenant_context import (
    get_current_user_id_or_none,
    get_current_user_role,
    get_tenant_id,
)

logger = logging.getLogger(__name__)

UNDO_DAYS = 14
MIN_DAYS_BETWEEN_RUNS = 180


def moved_anyone(rollover) -> bool:
    """False for a run where every class was held (nobody moved or left)."""
    report = rollover.report
    if not report:
        return True  # runs from before reports existed did move people
    return bool(report.get("students_moved") or report.get("students_left"))
SYSTEM_ACTOR = "Automatic year end"  # audit "who" for runs nobody pressed

# Placement after these depends on public exam results and selection.
_FORM_4 = re.compile(r"^(form|f)\s*4$", re.I)
_GRADE_7 = re.compile(r"^(grade|gr?)\s*7$", re.I)
_FORM_1 = re.compile(r"^(form|f)\s*1$", re.I)

# ---------- settings ----------

AUTO, MANUAL = "auto", "manual"
# Teachers: STAY keeps every class / subject assignment as it is (they get
# the students coming up from the grade below); MOVE_WITH_CLASS sends them
# up with their students. Either way an admin can reassign anyone by hand.
STAY, MOVE_WITH_CLASS = "stay", "move_with_class"
AUTO_ENROL, ENROL_FRESH = "auto_enrol", "enrol_fresh"

SETTINGS = {
    "students": (MANUAL, AUTO),
    "class_teachers": (STAY, MOVE_WITH_CLASS),
    "subject_teachers": (STAY, MOVE_WITH_CLASS),
    "stage_transition": (ENROL_FRESH, AUTO_ENROL),
}
# First choice of each is the default: nothing happens by itself until
# an admin opts in, and teachers stay with their class.
DEFAULTS = {key: choices[0] for key, choices in SETTINGS.items()}
# Older saved values that mean the same as a current one.
_ALIASES = {"class_teachers": {MANUAL: STAY}, "subject_teachers": {MANUAL: STAY}}


def _value(key: str, value):
    return _ALIASES.get(key, {}).get(value, value)
# Only these schools have subject teachers worth moving.
SUBJECT_TEACHER_TYPES = frozenset({"HIGH_SCHOOL", "K12", "COMBINED"})


def has_subject_teachers(tenant: Tenant) -> bool:
    return (tenant.education_type or "") in SUBJECT_TEACHER_TYPES


def read_settings(tenant: Tenant) -> dict:
    """The school's year-end settings, with defaults filled in."""
    stored = (tenant.settings or {}).get("year_end") or {}
    out = {}
    for k in SETTINGS:
        value = _value(k, stored.get(k))
        out[k] = value if value in SETTINGS[k] else DEFAULTS[k]
    if not has_subject_teachers(tenant):
        out["subject_teachers"] = STAY
    out["auto_from"] = stored.get("auto_from") if out["students"] == AUTO else None
    return out


# ---------- matching classes ----------


def _norm(name: str) -> str:
    return " ".join(name.lower().split())


def _bump(name: str) -> str:
    """'Form 1A' -> 'form 2a' (first number + 1, normalised)."""
    return _norm(re.sub(r"\d+", lambda m: str(int(m.group()) + 1), name, count=1))


def _stream(name: str) -> str | None:
    """'Grade 7A' -> 'a': what follows the first number, if anything."""
    m = re.search(r"\d+\s*(.*)$", name)
    return _norm(m.group(1)) or None if m else None


@dataclass
class Step:
    """Where everyone in one class goes. ``problem`` set = left alone."""

    outcome: str | None = None
    to_class_id: uuid.UUID | None = None
    problem: str | None = None
    next_grade: str | None = None
    options: list[str] = field(default_factory=list)


def next_step(cls, grades: list, classes: list, stage_transition: str = ENROL_FRESH) -> Step:
    """Where a class moves up to.

    ``grades`` are the school's ACTIVE grade levels in order and
    ``classes`` all live classes. Only the highest active grade leaves the
    school; any other class with no class to go to is a problem and stays.
    """
    if cls.grade_level_id is None:
        return Step(problem="no_grade")
    index = next((i for i, g in enumerate(grades) if g.id == cls.grade_level_id), None)
    if index is None:
        return Step(problem="inactive_grade")
    if index == len(grades) - 1:
        return Step(O.GRADUATED)  # top grade: leaves the school
    here, following = grades[index].name.strip(), grades[index + 1]
    stage_end = bool(_FORM_4.match(here) or (
        _GRADE_7.match(here) and _FORM_1.match(following.name.strip())))
    if stage_end and stage_transition != AUTO_ENROL:
        return Step(O.GRADUATED)  # next stage is filled by new enrolments
    outcome = O.AUTO_ENROLLED if stage_end else O.PROMOTED
    options = [c for c in classes if c.grade_level_id == following.id]
    if not options:
        return Step(problem="no_next_class", next_grade=following.name)
    match = [c for c in options if _norm(c.name) == _bump(cls.name)]
    stream = _stream(cls.name)
    if not match and stream:
        match = [c for c in options if _stream(c.name) == stream]
    if not match and len(options) == 1:
        match = options
    if len(match) == 1:
        return Step(outcome, match[0].id)
    return Step(problem="ambiguous", options=sorted(c.name for c in (match or options)))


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


# Rows a run or undo changes with core statements, behind the session's back.
_CHANGED_BY_CORE = (Student, StudentEnrollment, YearRolloverItem, TeacherClass,
                    ClassSubject, ClassSubjectTeacher)


def _expire_changed(db: AsyncSession) -> None:
    """Expire only the rows changed with core statements.

    Not ``expire_all``: that would also expire the caller's user, tenant
    and run, and any later attribute read in async code would fail.
    """
    for obj in list(db.identity_map.values()):
        if isinstance(obj, _CHANGED_BY_CORE):
            db.expire(obj)


def _names(people) -> str:
    return ", ".join(sorted(people))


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
            raise NotFoundException("Year-end run")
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

    async def _class_names(self, db: AsyncSession) -> dict[uuid.UUID, str]:
        return {i: n for i, n in (await db.execute(
            select(SchoolClass.id, SchoolClass.name).where(
                SchoolClass.tenant_id == get_tenant_id())
        )).all()}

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

    async def _user_names(self, db: AsyncSession) -> dict[uuid.UUID, str]:
        return {i: f"{first} {last}".strip() for i, first, last in (await db.execute(
            select(User.id, User.first_name, User.last_name).where(
                User.tenant_id == get_tenant_id())
        )).all()}

    async def list_rollovers(self, db: AsyncSession) -> list[YearRollover]:
        rows = await db.execute(
            select(YearRollover).where(YearRollover.tenant_id == get_tenant_id())
            .order_by(YearRollover.created_at.desc())
        )
        return list(rows.scalars().all())

    # ---------- settings and timing ----------

    async def _tenant(self, db: AsyncSession) -> Tenant:
        tenant = await db.get(Tenant, get_tenant_id())
        if tenant is None:
            raise NotFoundException("School")
        return tenant

    async def year_start(self, db: AsyncSession, year: int) -> date:
        """First day of an academic year: the earliest term start in the
        school's calendar (its own terms win; country calendar otherwise),
        else 1 January."""
        from app.services import academic_calendar

        tenant = await db.get(Tenant, get_tenant_id())
        cal = await academic_calendar.year_calendar(db, tenant, year)
        starts = [t.start for t in (cal.terms if cal else ())]
        return min(starts) if starts else date(year, 1, 1)

    async def _today(self, db: AsyncSession) -> date:
        """Today in the school's timezone."""
        from app.utils.tenant_dates import tenant_today

        return tenant_today(await db.get(Tenant, get_tenant_id()))

    async def defaults(self, db: AsyncSession, today: date | None = None) -> dict:
        """The year a "Run now" would move everyone into, and when it starts."""
        last = (await db.execute(
            select(func.max(YearRollover.to_year)).where(
                YearRollover.tenant_id == get_tenant_id(),
                YearRollover.status == RolloverStatus.APPLIED,
            )
        )).scalar()
        today = today or await self._today(db)
        # From July we are planning next year; before that, a school that
        # hasn't rolled over yet is catching up on this one.
        to_year = last + 1 if last else today.year + (1 if today.month >= 7 else 0)
        return {"to_year": to_year, "effective_date": await self.year_start(db, to_year)}

    async def get_settings(self, db: AsyncSession) -> dict:
        tenant = await self._tenant(db)
        return {**read_settings(tenant), "has_subject_teachers": has_subject_teachers(tenant)}

    async def save_settings(self, db: AsyncSession, values: dict) -> dict:
        tenant = await self._tenant(db)
        current = read_settings(tenant)
        new = dict(current)
        for key, value in values.items():
            if value is None:
                continue
            value = _value(key, value)
            if key not in SETTINGS or value not in SETTINGS[key]:
                raise ValidationException([{"field": key, "message": "Unknown choice."}])
            new[key] = value
        if not has_subject_teachers(tenant):
            new["subject_teachers"] = STAY
        # Turning auto on only counts from today: a year that has already
        # started is never rolled over by itself.
        if new["students"] == AUTO:
            new["auto_from"] = current["auto_from"] or (await self._today(db)).isoformat()
        else:
            new["auto_from"] = None
        tenant.settings = {**(tenant.settings or {}), "year_end": new}
        await db.flush()
        await self._audit(db, "year_end.settings", tenant.id, new, resource_type="tenant")
        return await self.get_settings(db)

    async def next_run(self, db: AsyncSession, today: date | None = None) -> dict:
        """The next year the automatic run would move everyone into, and when.

        A year that has been run before (even if undone) never runs again
        by itself; neither does a year that started before auto was on.
        """
        tenant = await self._tenant(db)
        cfg = read_settings(tenant)
        today = today or await self._today(db)
        planned = await self.defaults(db, today)
        to_year, start = planned["to_year"], planned["effective_date"]
        if cfg["students"] != AUTO:
            # Nothing runs by itself: the next year is the one "Run now" moves into.
            return {"to_year": to_year, "date": start, "auto": False}
        done = {r.to_year for r in await self.list_rollovers(db)
                if r.status in (RolloverStatus.APPLIED, RolloverStatus.UNDONE)}
        auto_from = date.fromisoformat(cfg["auto_from"]) if cfg["auto_from"] else None
        for _ in range(5):  # bounded: at most a few years ahead
            if to_year not in done and not (auto_from and start < auto_from):
                break
            to_year += 1
            start = await self.year_start(db, to_year)
        return {"to_year": to_year, "date": start, "auto": cfg["students"] == AUTO}

    async def due(self, db: AsyncSession, today: date | None = None) -> dict | None:
        """The automatic run to do now, if any."""
        today = today or await self._today(db)
        nxt = await self.next_run(db, today)
        if not nxt["auto"] or nxt["date"] > today:
            return None
        return nxt

    # ---------- the run ----------

    async def run(
        self, db: AsyncSession, trigger: str = RolloverTrigger.MANUAL, *,
        to_year: int | None = None, effective_date: date | None = None,
    ) -> YearRollover:
        """Move everyone up a year, in the caller's transaction."""
        tenant_id = get_tenant_id()
        # Serialise per school: two runs (job + button) must not overlap.
        tenant = (await db.execute(
            select(Tenant).where(Tenant.id == tenant_id).with_for_update()
        )).scalar_one()
        cfg = read_settings(tenant)
        from app.utils.tenant_dates import tenant_today
        today = tenant_today(tenant)
        if to_year is None:
            to_year = (await self.defaults(db, today))["to_year"]
        if effective_date is None:
            effective_date = today
        for existing in await self.list_rollovers(db):
            if existing.status == RolloverStatus.DRAFT:
                await db.delete(existing)  # left over from the old per-student planner
            elif existing.status == RolloverStatus.APPLIED and not moved_anyone(existing):
                # Every class was held, so nothing happened: close it off
                # (nothing to restore) instead of locking Run now.
                existing.status = RolloverStatus.UNDONE
                existing.undone_at = datetime.now(timezone.utc)
            elif existing.status == RolloverStatus.APPLIED and (
                existing.to_year >= to_year
                # A second move-up within half a year is a slip, not a new year.
                or existing.effective_date > today - timedelta(days=MIN_DAYS_BETWEEN_RUNS)
            ):
                raise ConflictException(
                    f"Everyone already moved up into {existing.to_year} "
                    f"on {existing.effective_date:%d %B %Y}.")
            elif (trigger == RolloverTrigger.AUTO and existing.status == RolloverStatus.UNDONE
                  and existing.to_year == to_year):
                raise ConflictException(f"The move into {to_year} was undone; it won't run again by itself.")
        await db.flush()
        if effective_date.year not in (to_year - 1, to_year) or effective_date > today:
            raise ValidationException([{
                "field": "effective_date",
                "message": f"The start date must fall in {to_year - 1} or {to_year} and not be in the future.",
            }])
        rollover = YearRollover(
            id=uuid.uuid4(), tenant_id=tenant_id, from_year=to_year - 1, to_year=to_year,
            effective_date=effective_date, status=RolloverStatus.DRAFT, trigger=trigger,
            created_by=get_current_user_id_or_none() if trigger == RolloverTrigger.MANUAL else None,
        )
        db.add(rollover)
        await db.flush()

        problems = await self._plan(db, rollover, cfg["stage_transition"])
        counts = await self._apply(db, rollover)
        class_teachers = (await self._move_class_teachers(db, rollover)
                          if cfg["class_teachers"] == MOVE_WITH_CLASS else None)
        subject_teachers = (await self._move_subject_teachers(db, rollover)
                            if cfg["subject_teachers"] == MOVE_WITH_CLASS else None)
        for part in (class_teachers, subject_teachers):
            if part:
                problems += part["problems"]
        rollover.report = await self._report(
            db, rollover, cfg, problems, class_teachers, subject_teachers)
        rollover.status = RolloverStatus.APPLIED
        rollover.applied_by = rollover.created_by
        rollover.applied_at = datetime.now(timezone.utc)
        await db.flush()
        _expire_changed(db)
        details = {"trigger": trigger, "to_year": to_year, "counts": counts,
                   "problems": len(problems)}
        auto = trigger == RolloverTrigger.AUTO
        if auto and get_current_user_id_or_none():
            # The system ran it; say whose page load happened to start it.
            details["triggered_by"] = str(get_current_user_id_or_none())
        await self._audit(db, "year_end.run", rollover.id, details, system=auto)
        return rollover

    async def _plan(self, db: AsyncSession, rollover: YearRollover, stage: str) -> list[dict]:
        """One item per student who moves; returns the classes left alone."""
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
                Student.is_active.is_(True), Student.class_id.is_not(None),
                Student.id.not_in(already_in),
            )
        )).all()
        classes = await self._classes(db)
        names = {c.id: c.name for c in classes}
        grades = await self._grades(db)
        steps = {c.id: next_step(c, grades, classes, stage) for c in classes}
        per_class: dict[uuid.UUID, list[uuid.UUID]] = {}
        for student_id, class_id in students:
            if class_id in steps:  # inactive or removed class: leave them be
                per_class.setdefault(class_id, []).append(student_id)

        # Plan the whole school before moving anyone: a class whose own
        # pupils stay can't take the class below it, or it would hold two
        # year groups. That holds the class below too, and so on down.
        held = {cid: steps[cid].problem for cid in per_class if steps[cid].problem}
        blocked_by: dict[uuid.UUID, uuid.UUID] = {}
        changed = True
        while changed:
            changed = False
            for cid in per_class:
                step = steps[cid]
                if cid not in held and step.outcome in O.MOVING_UP and step.to_class_id in held:
                    held[cid] = "blocked"
                    blocked_by[cid] = step.to_class_id
                    changed = True

        for cid, pupils in per_class.items():
            if cid in held:
                continue
            step = steps[cid]
            for student_id in pupils:
                db.add(YearRolloverItem(
                    id=uuid.uuid4(), tenant_id=tenant_id, rollover_id=rollover.id,
                    student_id=student_id, from_class_id=cid,
                    to_class_id=None if step.outcome in O.LEAVING else step.to_class_id,
                    outcome=step.outcome,
                ))
        await db.flush()

        problems = []
        for c in classes:
            if c.id not in held:
                continue
            n = len(per_class[c.id])
            step = steps[c.id]
            who = f"{n} student{'s' if n != 1 else ''}"
            nxt = step.next_grade
            message = {
                "no_grade": f"{c.name} has no grade level, so its {who} were not moved. "
                            "Give the class a grade level, then move them.",
                "inactive_grade": f"{c.name}'s grade level is switched off, so its {who} were "
                                  "not moved. Switch the grade level back on in Settings > "
                                  "Grade Levels or move the class to another grade.",
                "no_next_class": f"There is no {nxt} class for {c.name}'s {who} to move into, "
                                 f"so they were not moved. Create a {nxt} class, or if you "
                                 f"don't offer {nxt}, switch that grade level off in Settings > "
                                 f"Grade Levels so {c.name} becomes the top grade.",
                "ambiguous": f"{c.name}'s {who} could go to {' or '.join(step.options)}, so "
                             "they were not moved. Move them from the class page.",
                "blocked": f"{c.name} was not moved because "
                           f"{names.get(blocked_by.get(c.id), '?')} still has its pupils. "
                           f"Sort that class out first, then move {c.name}'s {who}.",
            }[held[c.id]]
            problems.append({"kind": held[c.id], "class_id": str(c.id), "message": message})
        return problems

    async def _apply(self, db: AsyncSession, rollover: YearRollover) -> dict[str, int]:
        tenant_id = get_tenant_id()
        # Block class moves and deletions landing mid-run.
        await db.execute(
            select(Student.id).where(Student.tenant_id == tenant_id).with_for_update())
        items = await self._items(db, rollover.id)
        classes = await self._classes(db)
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
        await db.flush()
        return counts

    async def _report(self, db, rollover, cfg, problems, class_teachers, subject_teachers) -> dict:
        items = await self._items(db, rollover.id)
        names = await self._class_names(db)
        flows: dict[tuple, int] = {}
        for i in items:
            key = (i.from_class_id, i.to_class_id, i.outcome)
            flows[key] = flows.get(key, 0) + 1
        leavers = [f"{first} {last}".strip() for first, last in (await db.execute(
            select(Student.first_name, Student.last_name).where(
                Student.tenant_id == get_tenant_id(),
                Student.id.in_([i.student_id for i in items if i.outcome in O.LEAVING]))
            .order_by(Student.last_name, Student.first_name)
        )).all()]
        return {
            "students_moved": sum(i.outcome in O.NEEDS_CLASS for i in items),
            "students_left": sum(i.outcome in O.LEAVING for i in items),
            "classes": sorted(({
                "from": names.get(src, "?"), "to": names.get(dst) if dst else None,
                "outcome": outcome, "count": n,
            } for (src, dst, outcome), n in flows.items()), key=lambda r: r["from"]),
            "leavers": leavers,
            "class_teachers": (class_teachers or {}).get("moves", []),
            "subject_teachers": (subject_teachers or {}).get("moves", []),
            "settings": {k: cfg[k] for k in SETTINGS},
            "problems": problems,
        }

    # ---------- teachers ----------

    def _flows(self, items) -> tuple[dict, set]:
        """({from class: to class}, destinations two classes merged into)."""
        flow: dict[uuid.UUID, dict[uuid.UUID, int]] = {}
        for i in items:
            if i.outcome in O.MOVING_UP and i.from_class_id and i.to_class_id:
                to = flow.setdefault(i.from_class_id, {})
                to[i.to_class_id] = to.get(i.to_class_id, 0) + 1
        target = {src: max(to, key=to.get) for src, to in flow.items()}
        merged = {t for t in target.values() if list(target.values()).count(t) > 1}
        return target, merged

    async def _teacher_rows(self, db: AsyncSession) -> dict[uuid.UUID, uuid.UUID]:
        """{class: its class teacher}."""
        rows = await db.execute(
            select(TeacherClass.class_id, TeacherClass.teacher_id)
            .join(SchoolClass, SchoolClass.id == TeacherClass.class_id)
            .where(SchoolClass.tenant_id == get_tenant_id(), TeacherClass.is_primary.is_(True))
            .order_by(TeacherClass.assigned_at)
        )
        return {cid: tid for cid, tid in rows.all()}

    async def _set_teachers(self, db: AsyncSession, wanted: dict) -> None:
        """Replace the class teacher of each class in ``wanted`` (None clears)."""
        for class_id, teacher_id in wanted.items():
            gone = TeacherClass.is_primary.is_(True)
            if teacher_id:  # they may already help in that class
                gone = gone | (TeacherClass.teacher_id == teacher_id)
            await db.execute(
                delete(TeacherClass).where(TeacherClass.class_id == class_id, gone)
                .execution_options(synchronize_session=False))
        for class_id, teacher_id in wanted.items():
            if teacher_id:
                await db.execute(insert(TeacherClass).values(
                    id=uuid.uuid4(), teacher_id=teacher_id, class_id=class_id, is_primary=True))
        await db.flush()

    async def _move_class_teachers(self, db: AsyncSession, rollover: YearRollover) -> dict:
        """Class teachers follow their class. Where classes merged the admin picks."""
        target, merged = self._flows(await self._items(db, rollover.id))
        now = await self._teacher_rows(db)
        names = await self._class_names(db)
        moves = {src: to for src, to in target.items()
                 if src in now and to not in merged and src != to}
        # A moving teacher vacates their class unless someone moves into it.
        wanted: dict[uuid.UUID, uuid.UUID | None] = {src: None for src in moves}
        wanted.update({to: now[src] for src, to in moves.items()})
        if wanted:
            rollover.teacher_moves = {
                str(cid): [str(now[cid]) if cid in now else None, str(tid) if tid else None]
                for cid, tid in wanted.items()}
            await db.flush()
            await self._set_teachers(db, wanted)
        after = await self._teacher_rows(db)
        people = await self._user_names(db)
        # A problem about a class's teacher stays open until that class's
        # teacher is changed (``teacher_id`` is who has it after the run).
        problems = [{
            "kind": "merged", "class_id": str(dst),
            "teacher_id": str(after[dst]) if dst in after else None,
            "message": f"Two classes moved into {names.get(dst, '?')}, so their class "
                       "teachers were not moved. Choose its class teacher.",
        } for dst in sorted(merged, key=lambda c: names.get(c, ""))]
        # Classes left without a class teacher, e.g. the first year.
        for cid in sorted((c for c, t in wanted.items() if not t and c not in merged),
                          key=lambda c: names.get(c, "")):
            problems.append({"kind": "no_class_teacher", "class_id": str(cid), "teacher_id": None,
                             "message": f"{names.get(cid, '?')} has no class teacher now."})
        # Teachers whose class went to someone else and who got none back,
        # e.g. the teacher of the top class when the class below moves in.
        for tid in sorted(set(now.values()) - set(after.values()), key=lambda t: people.get(t, "")):
            problems.append({
                "kind": "teacher_without_class", "teacher_id": str(tid),
                "message": f"{people.get(tid, '?')} is no longer a class teacher of any class. "
                           "Give them a class, or dismiss this if that is right.",
            })
        return {
            "moves": [{"teacher": people.get(now[src], "?"), "from": names.get(src, "?"),
                       "to": names.get(to, "?")} for src, to in moves.items()],
            "problems": problems,
        }

    async def _restore_teachers(self, db: AsyncSession, rollover: YearRollover) -> None:
        """Undo the class-teacher moves where nobody has changed the teacher since."""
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
            alive = await self._alive_users(db)  # a remembered teacher may have gone
            await self._set_teachers(db, {c: t if t in alive else None for c, t in back.items()})

    async def _alive_users(self, db: AsyncSession) -> set[uuid.UUID]:
        return set((await db.execute(
            select(User.id).where(User.tenant_id == get_tenant_id(), User.deleted_at.is_(None))
        )).scalars().all())

    async def _subject_rows(self, db: AsyncSession) -> set[tuple]:
        rows = await db.execute(
            select(ClassSubjectTeacher.class_id, ClassSubjectTeacher.subject_id,
                   ClassSubjectTeacher.teacher_id)
            .join(SchoolClass, SchoolClass.id == ClassSubjectTeacher.class_id)
            .where(SchoolClass.tenant_id == get_tenant_id())
        )
        return {tuple(r) for r in rows.all()}

    async def _move_subject_teachers(self, db: AsyncSession, rollover: YearRollover) -> dict:
        """Each subject teacher teaches the same subject in the class their class went to."""
        target, merged = self._flows(await self._items(db, rollover.id))
        moves = {src: to for src, to in target.items() if to not in merged and src != to}
        current = await self._subject_rows(db)
        kept = {r for r in current if r[0] not in moves}
        moved = {(moves[c], s, t) for c, s, t in current if c in moves}
        # Every teacher who goes up with a class, even onto a row they
        # already had (one teacher with Maths in both 6A and 7A).
        followed = sorted((c, moves[c], s, t) for c, s, t in current if c in moves)
        new = kept | moved
        added, removed = new - current, current - new
        names = await self._class_names(db)
        problems = [{
            "kind": "merged_subjects", "class_id": str(dst),
            "message": f"Two classes moved into {names.get(dst, '?')}, so their subject "
                       "teachers were not moved.",
        } for dst in sorted(merged, key=lambda c: names.get(c, ""))
            if any(target.get(c) == dst for c, _, _ in current)]

        # The destination needs the subject before anyone can teach it there.
        have = {(c, s) for c, s in (await db.execute(
            select(ClassSubject.class_id, ClassSubject.subject_id)
            .where(ClassSubject.class_id.in_(list(set(moves.values())) or [uuid.uuid4()]))
        )).all()}
        source = {(r.class_id, r.subject_id): r for r in (await db.execute(
            select(ClassSubject).where(ClassSubject.class_id.in_(list(moves) or [uuid.uuid4()])))
        ).scalars().all()}
        reverse = {to: src for src, to in moves.items()}
        created = sorted({(c, s) for c, s, _ in added} - have)
        for c, s in created:
            like = source.get((reverse.get(c), s))
            db.add(ClassSubject(
                class_id=c, subject_id=s, total_marks=like.total_marks if like else None,
                is_compulsory=like.is_compulsory if like else True,
                display_order=like.display_order if like else 0))
        await db.flush()
        for c, s, t in removed:
            await db.execute(delete(ClassSubjectTeacher).where(
                ClassSubjectTeacher.class_id == c, ClassSubjectTeacher.subject_id == s,
                ClassSubjectTeacher.teacher_id == t).execution_options(synchronize_session=False))
        for c, s, t in added:
            await db.execute(insert(ClassSubjectTeacher).values(
                id=uuid.uuid4(), class_id=c, subject_id=s, teacher_id=t,
                assigned_at=datetime.now(timezone.utc),
                created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc)))
        rollover.subject_teacher_moves = {
            "added": [[str(x) for x in r] for r in sorted(added)],
            "removed": [[str(x) for x in r] for r in sorted(removed)],
            # Undo removes these again (only these: the run made them).
            "class_subjects": [[str(c), str(s)] for c, s in created],
        }
        await db.flush()

        subjects = {i: n for i, n in (await db.execute(
            select(Subject.id, Subject.name).where(Subject.tenant_id == get_tenant_id())
        )).all()}
        people = await self._user_names(db)
        teaching: dict[tuple, set] = {}
        for c, s, t in new:
            teaching.setdefault((c, s), set()).add(t)
        for (c, s), teachers in sorted(teaching.items(), key=lambda kv: (names.get(kv[0][0], ""), subjects.get(kv[0][1], ""))):
            if len(teachers) > 1 and any((c, s, t) in added for t in teachers):
                problems.append({
                    "kind": "subject_conflict", "class_id": str(c), "subject_id": str(s),
                    "message": f"{subjects.get(s, '?')} in {names.get(c, '?')} now has "
                               f"{len(teachers)} teachers: {_names(people.get(t, '?') for t in teachers)}.",
                })
        return {
            "moves": sorted(({
                "teacher": people.get(t, "?"), "subject": subjects.get(s, "?"),
                "from": names.get(src, "?"), "to": names.get(dst, "?"),
            } for src, dst, s, t in followed),
                key=lambda m: (m["teacher"], m["subject"], m["from"])),
            "problems": problems,
        }

    async def _restore_subject_teachers(self, db: AsyncSession, rollover: YearRollover) -> None:
        """Undo subject-teacher moves; assignments changed since are left alone."""
        moves = rollover.subject_teacher_moves
        if not moves:
            return
        now = await self._subject_rows(db)
        to_key = lambda r: tuple(uuid.UUID(x) for x in r)  # noqa: E731
        for c, s, t in map(to_key, moves.get("added", [])):
            await db.execute(delete(ClassSubjectTeacher).where(
                ClassSubjectTeacher.class_id == c, ClassSubjectTeacher.subject_id == s,
                ClassSubjectTeacher.teacher_id == t).execution_options(synchronize_session=False))
        alive = await self._alive_users(db)
        classes = await self._class_names(db)
        for c, s, t in map(to_key, moves.get("removed", [])):
            if (c, s, t) not in now and t in alive and c in classes:
                await db.execute(insert(ClassSubjectTeacher).values(
                    id=uuid.uuid4(), class_id=c, subject_id=s, teacher_id=t,
                    assigned_at=datetime.now(timezone.utc),
                    created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc)))
        # Subjects the run added to a class go again, unless someone has
        # since given that subject a teacher there.
        taught = {(c, s) for c, s, _ in await self._subject_rows(db)}
        for c, s in (tuple(uuid.UUID(x) for x in r) for r in moves.get("class_subjects", [])):
            if (c, s) not in taught:
                await db.execute(delete(ClassSubject).where(
                    ClassSubject.class_id == c, ClassSubject.subject_id == s,
                ).execution_options(synchronize_session=False))
        rollover.subject_teacher_moves = None
        await db.flush()

    # ---------- undo ----------

    async def undo(self, db: AsyncSession, rollover_id: uuid.UUID) -> dict:
        """Put everyone back. Students changed by hand since are left alone."""
        tenant_id = get_tenant_id()
        rollover = await self._get(db, rollover_id, lock=True)
        if not self.summary(rollover)["can_undo"]:
            raise ConflictException("This can no longer be undone.")
        for other in await self.list_rollovers(db):
            if other.status == RolloverStatus.APPLIED and other.to_year > rollover.to_year:
                raise ConflictException("A later year has already been moved into.")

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
            # is_override: changed by hand after the run (any class change).
            if item.is_override or not untouched or s.deleted_at is not None:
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
        await self._restore_subject_teachers(db, rollover)
        rollover.status = RolloverStatus.UNDONE
        rollover.undone_at = datetime.now(timezone.utc)
        await db.flush()
        _expire_changed(db)
        result = {"restored": restored, "skipped": skipped}
        await self._audit(db, "year_end.undo", rollover_id, result)
        return result

    async def _audit(
        self, db: AsyncSession, action: str, resource_id, details: dict,
        resource_type: str = "year_rollover", system: bool = False,
    ) -> None:
        """Audit as the current user, or as the system for an automatic run."""
        user_id = None if system else get_current_user_id_or_none()
        tenant = await db.get(Tenant, get_tenant_id())
        user = await db.get(User, user_id) if user_id else None
        await get_audit_service().log_event(
            db, action=action, user_id=user_id,
            user_email=user.email if user else None,
            user_name=(f"{user.first_name} {user.last_name}".strip() if user
                       else SYSTEM_ACTOR if system else None),
            user_role=get_current_user_role() if user else None,
            tenant_id=get_tenant_id(), tenant_name=tenant.name if tenant else None,
            resource_type=resource_type, resource_id=str(resource_id), details=details,
        )
        await db.flush()

    # ---------- what the admin sees ----------

    @staticmethod
    def summary(r: YearRollover) -> dict:
        undo_until = r.applied_at + timedelta(days=UNDO_DAYS) if r.applied_at else None
        return {
            "id": str(r.id), "from_year": r.from_year, "to_year": r.to_year,
            "effective_date": r.effective_date.isoformat(), "status": r.status,
            "trigger": r.trigger,
            "applied_at": r.applied_at.isoformat() if r.applied_at else None,
            "undone_at": r.undone_at.isoformat() if r.undone_at else None,
            "undo_until": undo_until.isoformat() if undo_until else None,
            "can_undo": bool(
                r.status == RolloverStatus.APPLIED and undo_until
                and datetime.now(timezone.utc) <= undo_until
            ),
            "parents_notified_at": (
                r.parents_notified_at.isoformat() if r.parents_notified_at else None),
            "report": r.report,
        }

    async def overview(self, db: AsyncSession) -> dict:
        """Everything the Year End page shows."""
        runs = [r for r in await self.list_rollovers(db) if r.status != RolloverStatus.DRAFT]
        latest = max((r for r in runs if r.status == RolloverStatus.APPLIED),
                     key=lambda r: r.to_year, default=None)
        out = []
        for r in runs:
            data = self.summary(r)
            data["is_latest"] = latest is not None and r.id == latest.id
            if data["is_latest"]:
                data["open_problems"] = await self.open_problems(db, r)
            out.append(data)
        nxt = await self.next_run(db)
        blocked = None
        if (latest and moved_anyone(latest)
                and latest.effective_date > date.today() - timedelta(days=MIN_DAYS_BETWEEN_RUNS)):
            blocked = (f"Everyone moved up into {latest.to_year} on "
                       f"{latest.effective_date:%d %B %Y}.")
        return {
            "settings": await self.get_settings(db),
            "next_run": {**nxt, "date": nxt["date"].isoformat()},
            "run_now": (await self.defaults(db))["to_year"],
            "run_now_blocked": blocked,
            "runs": out,
        }

    async def open_problems(self, db: AsyncSession, rollover: YearRollover) -> list[dict]:
        """The run's problems that still need the admin, in order.

        None once the admin has dismissed them or the run was undone.
        """
        problems = (rollover.report or {}).get("problems") or []
        if (not problems or rollover.problems_dismissed_at is not None
                or rollover.status != RolloverStatus.APPLIED):
            return []
        tenant_id = get_tenant_id()
        waiting = {c for c, in (await db.execute(
            select(Student.class_id).where(
                Student.tenant_id == tenant_id, Student.deleted_at.is_(None),
                Student.is_active.is_(True), Student.class_id.is_not(None),
                ~select(StudentEnrollment.id).where(
                    StudentEnrollment.student_id == Student.id,
                    StudentEnrollment.end_date.is_(None),
                    StudentEnrollment.academic_year >= rollover.to_year,
                ).exists(),
            ).distinct()
        )).all()}
        class_teacher = await self._teacher_rows(db)
        has_a_class = set(class_teacher.values())
        taught: dict[tuple, int] = {}
        for c, s, _ in await self._subject_rows(db):
            taught[(c, s)] = taught.get((c, s), 0) + 1

        def still_open(p: dict) -> bool:
            cid = uuid.UUID(p["class_id"]) if p.get("class_id") else None
            if p["kind"] in ("no_grade", "inactive_grade", "no_next_class", "ambiguous",
                             "blocked"):
                return cid in waiting
            if p["kind"] in ("no_class_teacher", "merged"):
                # Open until this class's teacher is changed after the run.
                now = class_teacher.get(cid)
                return (str(now) if now else None) == p.get("teacher_id")
            if p["kind"] == "teacher_without_class":
                return uuid.UUID(p["teacher_id"]) not in has_a_class
            if p["kind"] == "subject_conflict":
                return taught.get((cid, uuid.UUID(p["subject_id"])), 0) > 1
            return True

        return [p for p in problems if still_open(p)]

    async def dashboard_alert(self, db: AsyncSession) -> dict | None:
        """Problems from the latest run, for the admin dashboard card."""
        latest = (await db.execute(
            select(YearRollover).where(
                YearRollover.tenant_id == get_tenant_id(),
                YearRollover.status == RolloverStatus.APPLIED,
            ).order_by(YearRollover.to_year.desc()).limit(1)
        )).scalar_one_or_none()
        if latest is None or latest.problems_dismissed_at is not None:
            return None
        problems = await self.open_problems(db, latest)
        if not problems:
            return None
        return {"id": str(latest.id), "to_year": latest.to_year, "problems": problems}

    async def dismiss_problems(self, db: AsyncSession, rollover_id: uuid.UUID) -> None:
        rollover = await self._get(db, rollover_id, lock=True)
        rollover.problems_dismissed_at = datetime.now(timezone.utc)
        await db.flush()

    # ---------- telling people ----------

    async def notify_admins(self, db: AsyncSession, rollover: YearRollover) -> list[dict]:
        """In-app notice to every school admin; returns the emails to send."""
        tenant_id = get_tenant_id()
        tenant = await db.get(Tenant, tenant_id)
        report = rollover.report or {}
        moved_teachers = len(report.get("class_teachers") or []) + len(
            {m["teacher"] for m in report.get("subject_teachers") or []})
        problems = report.get("problems") or []
        how = "automatically" if rollover.trigger == RolloverTrigger.AUTO else "by an admin"
        title = (f"Everyone moved up into {rollover.to_year}" if moved_anyone(rollover)
                 else f"Year end into {rollover.to_year}: no class could be moved")
        cfg = report.get("settings") or {}
        teachers_stayed = all(
            _value(k, cfg.get(k, STAY)) == STAY for k in ("class_teachers", "subject_teachers"))
        teachers = ("teachers stayed with their class" if teachers_stayed
                    else f"{moved_teachers} teacher(s) moved up with their students")
        body = (f"The year end ran {how}: {report.get('students_moved', 0)} students moved up, "
                f"{report.get('students_left', 0)} left the school and {teachers}.")
        if problems:
            body += (f" {len(problems)} problem(s) need you: "
                     + " ".join(p["message"] for p in problems[:3]))
            if len(problems) > 3:
                body += f" And {len(problems) - 3} more."
        admins = (await db.execute(
            select(User.id, User.email, User.first_name).where(
                User.tenant_id == tenant_id, User.role == "SCHOOL_ADMIN",
                User.is_active.is_(True), User.deleted_at.is_(None))
        )).all()
        for a in admins:
            db.add(Notification(
                tenant_id=tenant_id, user_id=a.id, title=title, body=body,
                notification_type="YEAR_END", reference_type="year_rollover",
                reference_id=rollover.id))
        await db.flush()
        return [{"to": a.email, "admin_name": a.first_name, "title": title, "body": body,
                 "tenant_name": tenant.name} for a in admins if a.email]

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

    async def _get_latest_applied(
        self, db: AsyncSession, rollover_id: uuid.UUID,
    ) -> YearRollover:
        rollover = await self._get(db, rollover_id, lock=True)
        applied = [r for r in await self.list_rollovers(db) if r.status == RolloverStatus.APPLIED]
        if not applied or max(applied, key=lambda r: r.to_year).id != rollover.id:
            raise ConflictException("Only the latest year end can be changed.")
        return rollover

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
            .where(User.tenant_id == tenant_id, User.deleted_at.is_(None),
                   TeacherClass.is_primary.is_(True))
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

    # ---------- moving students by hand ----------

    async def move_students(
        self, db: AsyncSession, student_ids: list[uuid.UUID], class_id: uuid.UUID,
        reason: str = ClassChangeReason.MOVED,
    ) -> int:
        """Put the given students in ``class_id``; history records ``reason``."""
        if reason not in ClassChangeReason.ALL:
            raise ValidationException([{"field": "reason", "message": "Unknown reason."}])
        if class_id not in {c.id for c in await self._classes(db)}:
            raise ValidationException([{"field": "class_id", "message": "Class not found."}])
        students = (await db.execute(
            select(Student).where(
                Student.tenant_id == get_tenant_id(), Student.id.in_(student_ids),
                Student.deleted_at.is_(None), Student.is_active.is_(True))
        )).scalars().all()
        if len(students) != len(set(student_ids)):
            raise NotFoundException("Student")
        moved = 0
        for s in students:
            if s.class_id == class_id:
                continue
            s._class_change_reason = reason  # read by the enrolment listener
            s.class_id = class_id
            moved += 1
        await db.flush()
        if moved:
            await self._audit(db, "students.bulk_move", class_id,
                              {"students": moved, "reason": reason}, resource_type="school_class")
        return moved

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


# ---------- after the transaction ----------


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


async def send_admin_emails(emails: list[dict]) -> None:
    """Best effort: the run summary to each school admin."""
    from app.config import get_settings
    from app.services.email_service import get_email_service

    settings = get_settings()
    for e in emails:
        try:
            await get_email_service().send_admin_notification(
                to=e["to"], admin_name=e["admin_name"], notification_type="YEAR_END",
                title=e["title"], body=e["body"], tenant_name=e["tenant_name"],
                action_url=f"{settings.app_base_url}/year-end",
            )
        except Exception:
            logger.exception("year-end admin email failed")


async def run_due_year_ends(
    today: date | None = None, only: set[uuid.UUID] | None = None, session_factory=None,
) -> dict[uuid.UUID, str]:
    """Daily job: move up every school on "auto" whose new year has started.

    One transaction per school; a failure is logged and the next school
    still runs. Returns {tenant_id: "ran" | "failed"} for schools touched.
    """
    from app.database import async_session_factory
    from app.utils.rls import rls_bypass
    from app.utils.tenant_context import _current_user_id, _current_user_role, _tenant_id

    factory = session_factory or async_session_factory
    # today=None: each school uses its own date (its timezone).
    query = select(Tenant.id).where(
        Tenant.is_active.is_(True), Tenant.deleted_at.is_(None),
        Tenant.settings["year_end"]["students"].astext == AUTO,
    )
    if only is not None:
        query = query.where(Tenant.id.in_(list(only)))
    with rls_bypass("jobs: list schools for year end"):
        async with factory() as db:
            tenant_ids = list((await db.execute(query)).scalars().all())

    results: dict[uuid.UUID, str] = {}
    for tenant_id in tenant_ids:
        tokens = (_tenant_id.set(tenant_id), _current_user_id.set(None),
                  _current_user_role.set(None))
        try:
            emails = await _run_one(factory, today)
            if emails is None:
                continue
            results[tenant_id] = "ran"
            await send_admin_emails(emails)
        except Exception:
            logger.exception("Automatic year end failed for tenant %s", tenant_id)
            results[tenant_id] = "failed"
        finally:
            _tenant_id.reset(tokens[0])
            _current_user_id.reset(tokens[1])
            _current_user_role.reset(tokens[2])
    return results


async def _run_one(factory, today: date | None) -> list[dict] | None:
    svc = get_year_end_service()
    async with factory() as db:
        try:
            due = await svc.due(db, today)
            if due is None:
                return None
            rollover = await svc.run(
                db, RolloverTrigger.AUTO, to_year=due["to_year"], effective_date=due["date"])
            emails = await svc.notify_admins(db, rollover)
            await db.commit()
            return emails
        except Exception:
            await db.rollback()
            raise


async def auto_is_on(db: AsyncSession) -> bool:
    """Whether this school moves up by itself (one query at most: the tenant)."""
    tenant = await db.get(Tenant, get_tenant_id())
    return tenant is not None and read_settings(tenant)["students"] == AUTO


async def run_if_due(db: AsyncSession) -> list[dict] | None:
    """Same as the daily job, for the current school, on its admin's request.

    A safety net for deployments without the worker: the admin dashboard
    calls this, so an "auto" school still moves up on its first visit.
    """
    svc = get_year_end_service()
    due = await svc.due(db)
    if due is None:
        return None
    rollover = await svc.run(
        db, RolloverTrigger.AUTO, to_year=due["to_year"], effective_date=due["date"])
    return await svc.notify_admins(db, rollover)
