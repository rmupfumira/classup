"""Yearly enrolment history and the year-end rollover.

``StudentEnrollment`` records which class a student sat in, in which
academic year, and how that stint ended. ``Student.class_id`` stays the
fast "current class" pointer; the listeners at the bottom keep the open
enrolment row in step with it whenever a student is saved through the
ORM, so every entry point (form, import, API) is covered.

``YearRollover`` / ``YearRolloverItem`` record one year-end run (automatic
or "Run now") and the students it moved. Items remember the previous
state, which is what makes undo possible. A DRAFT status only exists
inside a run (older rows may be left over from the per-student planner).
"""

import uuid
from datetime import date, datetime

from sqlalchemy import (
    Boolean, Date, DateTime, ForeignKey, Index, Integer, String, Text,
    UniqueConstraint, event, insert, inspect, select, text, update,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin
from app.models.grade_level import GradeLevel
from app.models.school_class import SchoolClass
from app.models.student import Student


class EnrollmentOutcome:
    """How an enrolment row ended. NULL = still open."""

    PROMOTED = "PROMOTED"
    REPEATED = "REPEATED"
    STAYED = "STAYED"  # same class, not a repeat (e.g. just joined)
    AWAITING_PLACEMENT = "AWAITING_PLACEMENT"
    GRADUATED = "GRADUATED"
    TRANSFERRED = "TRANSFERRED"
    WITHDRAWN = "WITHDRAWN"
    MOVED = "MOVED"  # changed class mid-year; never a year-end outcome
    # Finished a school stage (Grade 7, Form 4) and carried straight into
    # the school's own first class of the next stage.
    AUTO_ENROLLED = "AUTO_ENROLLED"

    NEEDS_CLASS = frozenset({PROMOTED, REPEATED, STAYED, AUTO_ENROLLED})
    LEAVING = frozenset({GRADUATED, TRANSFERRED, WITHDRAWN})
    YEAR_END = NEEDS_CLASS | LEAVING | {AWAITING_PLACEMENT}
    # Moving up into the next grade (class teachers follow these).
    MOVING_UP = frozenset({PROMOTED, AUTO_ENROLLED})


class ClassChangeReason:
    """Why an admin changed a student's class by hand (student page)."""

    MOVED = "MOVED"  # changed class; history shows "Moved class"
    PROMOTED = "PROMOTED"  # moving up a year by hand
    REPEATED = "REPEATED"  # repeating the year
    TRANSFERRED_IN = "TRANSFERRED_IN"  # first class after joining from another school
    CORRECTION = "CORRECTION"  # fixing a mistake: not a real move

    ALL = frozenset({MOVED, PROMOTED, REPEATED, TRANSFERRED_IN, CORRECTION})


class RolloverTrigger:
    AUTO = "AUTO"
    MANUAL = "MANUAL"


class RolloverStatus:
    DRAFT = "DRAFT"
    APPLIED = "APPLIED"
    UNDONE = "UNDONE"


def _pk():
    return mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)


def _fk(target: str, ondelete: str, nullable: bool = True):
    return mapped_column(
        UUID(as_uuid=True), ForeignKey(target, ondelete=ondelete), nullable=nullable,
    )


class YearRollover(Base, TimestampMixin):
    __tablename__ = "year_rollovers"
    __table_args__ = (
        Index("uq_year_rollovers_draft", "tenant_id", unique=True,
              postgresql_where=text("status = 'DRAFT'")),
        Index("uq_year_rollovers_applied", "tenant_id", "to_year", unique=True,
              postgresql_where=text("status = 'APPLIED'")),
    )

    id: Mapped[uuid.UUID] = _pk()
    tenant_id: Mapped[uuid.UUID] = _fk("tenants.id", "CASCADE", nullable=False)
    from_year: Mapped[int] = mapped_column(Integer, nullable=False)
    to_year: Mapped[int] = mapped_column(Integer, nullable=False)
    effective_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(
        String(10), nullable=False, default=RolloverStatus.DRAFT,
    )
    created_by: Mapped[uuid.UUID | None] = _fk("users.id", "SET NULL")
    applied_by: Mapped[uuid.UUID | None] = _fk("users.id", "SET NULL")
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    undone_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    parents_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # {class_id: [teacher before, teacher after]}; lets undo put them back.
    teacher_moves: Mapped[dict | None] = mapped_column(JSONB)
    # AUTO (daily job on the new year's first day) or MANUAL ("Run now").
    trigger: Mapped[str] = mapped_column(
        String(10), nullable=False, default=RolloverTrigger.MANUAL,
        server_default=RolloverTrigger.MANUAL,
    )
    # What the run did: classes moved, leavers, teacher moves, problems.
    report: Mapped[dict | None] = mapped_column(JSONB)
    # {"added": [[class, subject, teacher]], "removed": [...]}; for undo.
    subject_teacher_moves: Mapped[dict | None] = mapped_column(JSONB)
    problems_dismissed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class StudentEnrollment(Base, TimestampMixin):
    __tablename__ = "student_enrollments"
    __table_args__ = (
        Index("uq_student_enrollments_open", "student_id", unique=True,
              postgresql_where=text("end_date IS NULL")),
        Index("idx_student_enrollments_class_year", "tenant_id", "class_id", "academic_year"),
        Index("idx_student_enrollments_student", "student_id"),
    )

    id: Mapped[uuid.UUID] = _pk()
    tenant_id: Mapped[uuid.UUID] = _fk("tenants.id", "CASCADE", nullable=False)
    student_id: Mapped[uuid.UUID] = _fk("students.id", "CASCADE", nullable=False)
    academic_year: Mapped[int] = mapped_column(Integer, nullable=False)
    class_id: Mapped[uuid.UUID | None] = _fk("school_classes.id", "SET NULL")
    # Snapshots: history must survive a class being renamed or removed.
    class_name: Mapped[str | None] = mapped_column(String(100))
    grade_name: Mapped[str | None] = mapped_column(String(100))
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date | None] = mapped_column(Date)
    outcome: Mapped[str | None] = mapped_column(String(20))
    # Set when the row was CLOSED by a rollover, i.e. the student saw the
    # year out in this class.
    closed_by_rollover_id: Mapped[uuid.UUID | None] = _fk("year_rollovers.id", "SET NULL")


class YearRolloverItem(Base, TimestampMixin):
    __tablename__ = "year_rollover_items"
    __table_args__ = (
        UniqueConstraint("rollover_id", "student_id", name="uq_year_rollover_items_student"),
    )

    id: Mapped[uuid.UUID] = _pk()
    tenant_id: Mapped[uuid.UUID] = _fk("tenants.id", "CASCADE", nullable=False)
    rollover_id: Mapped[uuid.UUID] = _fk("year_rollovers.id", "CASCADE", nullable=False)
    student_id: Mapped[uuid.UUID] = _fk("students.id", "CASCADE", nullable=False)
    from_class_id: Mapped[uuid.UUID | None] = _fk("school_classes.id", "SET NULL")
    to_class_id: Mapped[uuid.UUID | None] = _fk("school_classes.id", "SET NULL")
    outcome: Mapped[str] = mapped_column(String(20), nullable=False)
    note: Mapped[str | None] = mapped_column(Text)
    # True once set for this student specifically; class-wide changes
    # then leave the row alone.
    is_override: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # The class teacher's suggestion. The admin still decides.
    recommended_outcome: Mapped[str | None] = mapped_column(String(20))
    recommendation_note: Mapped[str | None] = mapped_column(Text)
    recommended_by: Mapped[uuid.UUID | None] = _fk("users.id", "SET NULL")
    prior_enrollment_id: Mapped[uuid.UUID | None] = _fk("student_enrollments.id", "SET NULL")
    new_enrollment_id: Mapped[uuid.UUID | None] = _fk("student_enrollments.id", "SET NULL")


# --- keep the open enrolment in step with Student -------------------------


def _open_row(connection, student_id):
    return connection.execute(
        select(StudentEnrollment.id, StudentEnrollment.class_id,
               StudentEnrollment.start_date, StudentEnrollment.academic_year)
        .where(StudentEnrollment.student_id == student_id,
               StudentEnrollment.end_date.is_(None))
    ).first()


def _class_snapshot(connection, class_id) -> dict:
    row = None
    if class_id is not None:
        row = connection.execute(
            select(SchoolClass.name, GradeLevel.name.label("grade"))
            .outerjoin(GradeLevel, GradeLevel.id == SchoolClass.grade_level_id)
            .where(SchoolClass.id == class_id)
        ).first()
    return {
        "class_id": class_id,
        "class_name": row[0] if row else None,
        "grade_name": row[1] if row else None,
    }


def _open(connection, student, year: int) -> None:
    connection.execute(insert(StudentEnrollment.__table__).values(
        id=uuid.uuid4(), tenant_id=student.tenant_id, student_id=student.id,
        academic_year=year, start_date=date.today(),
        **_class_snapshot(connection, student.class_id),
    ))


def _change(connection, row_id, **values) -> None:
    table = StudentEnrollment.__table__
    connection.execute(update(table).where(table.c.id == row_id).values(**values))


@event.listens_for(Student, "after_insert")
def _student_inserted(mapper, connection, student) -> None:
    if student.is_active and student.deleted_at is None:
        _open(connection, student, date.today().year)


def _run_item(connection, row):
    """The year-end item that opened this enrolment row, if a run did."""
    return connection.execute(
        select(YearRolloverItem.id, YearRolloverItem.prior_enrollment_id)
        .join(YearRollover, YearRollover.id == YearRolloverItem.rollover_id)
        .where(YearRolloverItem.new_enrollment_id == row.id,
               YearRollover.status == RolloverStatus.APPLIED)
    ).first()


def _mark_hand_change(connection, item) -> None:
    """Undo must leave a student alone once anyone has changed them by hand."""
    items = YearRolloverItem.__table__
    connection.execute(update(items).where(items.c.id == item.id).values(is_override=True))


def _repeat_after_rollover(connection, row, student, item) -> None:
    """A student just moved up by a run turns out to be repeating.

    Last year's row ends as REPEATED and this year's row points at the
    class they repeat in. The run's item is marked as changed by hand, so
    undo skips the student and this history survives.
    """
    if item.prior_enrollment_id:
        _change(connection, item.prior_enrollment_id, outcome=EnrollmentOutcome.REPEATED)
    _change(connection, row.id, **_class_snapshot(connection, student.class_id))


@event.listens_for(Student, "after_update")
def _student_updated(mapper, connection, student) -> None:
    # Set by the student page / bulk move (see ClassChangeReason); one use.
    reason = student.__dict__.pop("_class_change_reason", None)
    attrs = inspect(student).attrs
    if not any(attrs[a].history.has_changes() for a in ("class_id", "is_active", "deleted_at")):
        return
    row = _open_row(connection, student.id)
    today = date.today()
    item = _run_item(connection, row) if row is not None else None
    if item is not None:
        _mark_hand_change(connection, item)
    if not student.is_active or student.deleted_at is not None:
        if row:
            _change(connection, row.id, end_date=today, outcome=EnrollmentOutcome.WITHDRAWN)
    elif row is None:
        _open(connection, student, today.year)
    elif row.class_id != student.class_id:
        R = ClassChangeReason
        if reason == R.REPEATED and item is not None:
            _repeat_after_rollover(connection, row, student, item)
            return
        if reason in (R.PROMOTED, R.REPEATED):
            # Decided by hand: the old year ends and the next one starts.
            _change(connection, row.id, end_date=today, outcome=reason)
            _open(connection, student, row.academic_year + 1)
        elif reason in (R.CORRECTION, R.TRANSFERRED_IN) or row.start_date == today:
            # A correction, or the first real class after joining: not a stint.
            _change(connection, row.id, **_class_snapshot(connection, student.class_id))
        else:
            _change(connection, row.id, end_date=today, outcome=EnrollmentOutcome.MOVED)
            _open(connection, student, row.academic_year)
