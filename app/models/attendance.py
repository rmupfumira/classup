"""Attendance tracking model."""

import uuid
from datetime import date, datetime
from enum import Enum

from sqlalchemy import (
    Date,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin


class AttendanceStatus(str, Enum):
    """Attendance status options.

    EXEAT (added 2026-10-12 with the boarder-attendance rules) means
    the boarding student is on authorised weekend leave. Day scholars
    don't need this — they're simply not marked on weekends. Boarders
    DO need a positive signal that an absence from the house was
    sanctioned (vs an unexplained missing-from-dorm).
    """

    PRESENT = "PRESENT"
    ABSENT = "ABSENT"
    LATE = "LATE"
    EXCUSED = "EXCUSED"
    EXEAT = "EXEAT"


class AttendanceSource(str, Enum):
    """Where the attendance record came from.

    Added 2026-10-09 to distinguish teacher-marked attendance from
    parent-reported absences. The teacher's attendance view surfaces
    parent-reported rows with a visible badge so staff can override
    if the record is wrong (e.g. the child did show up after all).
    """

    SCHOOL = "SCHOOL"               # Teacher or admin marked it
    PARENT_REPORTED = "PARENT_REPORTED"  # Parent reported absence via dashboard


class AttendanceRecord(Base, TimestampMixin):
    """Daily attendance record for a student."""

    __tablename__ = "attendance_records"
    __table_args__ = (
        UniqueConstraint("student_id", "date", name="uq_attendance_student_date"),
        Index("idx_attendance_tenant_date", "tenant_id", "date"),
        Index("idx_attendance_class_date", "class_id", "date"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    student_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("students.id", ondelete="CASCADE"),
        nullable=False,
    )
    class_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("school_classes.id", ondelete="CASCADE"),
        nullable=False,
    )
    date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=AttendanceStatus.ABSENT.value,
    )
    check_in_time: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    check_out_time: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    recorded_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=False,
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Source of this record: teacher/admin at the school (SCHOOL) vs a
    # parent reporting the absence themselves (PARENT_REPORTED). Added
    # 2026-10-09 for the parent "Report an absence" quick action. Old
    # rows default to SCHOOL; the server-side default keeps existing
    # inserts valid without having to change every call site.
    source: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=AttendanceSource.SCHOOL.value,
        server_default=text("'SCHOOL'"),
    )
    # P-ATT-03: the parent's absence report this day belongs to (kept for
    # audit even when the teacher marks something else), and the parent's
    # reason code. ``notes`` stays the staff-only register note (Q-N05);
    # parents see ``parent_reason``, never ``notes``.
    absence_report_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("absence_reports.id", ondelete="SET NULL"),
        nullable=True,
    )
    parent_reason: Mapped[str | None] = mapped_column(String(20), nullable=True)

    # Attendance sync (2026-12-02): this row is the canonical attendance
    # session for the child's day; ``attendance_events`` holds every action
    # that shaped it. ``last_event_at`` is the device time of the newest
    # applied status change, so an older offline event that arrives late
    # can't overwrite a newer decision.
    check_in_event_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    check_out_event_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    last_event_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Relationships
    student = relationship("Student", back_populates="attendance_records", lazy="selectin")
    school_class = relationship("SchoolClass", back_populates="attendance_records", lazy="selectin")
    recorded_by_user = relationship("User", lazy="selectin")

    @property
    def is_present(self) -> bool:
        """Check if student was present (including late)."""
        return self.status in (AttendanceStatus.PRESENT.value, AttendanceStatus.LATE.value)

    @property
    def duration(self) -> float | None:
        """Calculate attendance duration in hours."""
        if not self.check_in_time or not self.check_out_time:
            return None
        delta = self.check_out_time - self.check_in_time
        return delta.total_seconds() / 3600


class AttendanceAction(str, Enum):
    """What an attendance event does to the child's day."""

    MARK = "MARK"            # set the register status (PRESENT / LATE / ...)
    CHECK_IN = "CHECK_IN"    # arrived (PRESENT unless a status says LATE)
    CHECK_OUT = "CHECK_OUT"  # collected / went home
    NOTE = "NOTE"            # staff-only register note


class AttendanceEventSource(str, Enum):
    """How the action was captured. Every source goes through the same
    processing service (``attendance_events_service``); only MANUAL is
    produced today, the rest are reserved for future devices."""

    MANUAL = "MANUAL"
    QR_CODE = "QR_CODE"
    RFID = "RFID"
    BIOMETRIC = "BIOMETRIC"
    FACE_RECOGNITION = "FACE_RECOGNITION"


class AttendanceEventOutcome(str, Enum):
    ACCEPTED = "ACCEPTED"    # applied: the day changed
    DUPLICATE = "DUPLICATE"  # a different event already got the day here
    CONFLICT = "CONFLICT"    # not applied: stale or impossible transition
    REJECTED = "REJECTED"    # not applied: invalid (kept for the audit trail)


class AttendanceEvent(Base):
    """One attendance action, as captured on a device. Never updated after
    it is processed: corrections are new events, so history is kept.

    ``event_id`` is the device's id for the action (stable across retries);
    together with the tenant it is the idempotency key. ``payload_hash``
    lets a retry with the same id be told apart from a reuse of the id
    with different data.
    """

    __tablename__ = "attendance_events"
    __table_args__ = (
        UniqueConstraint("tenant_id", "event_id", name="uq_attendance_events_tenant_event"),
        Index("idx_attendance_events_student_date", "student_id", "attendance_date"),
        Index("idx_attendance_events_record", "attendance_record_id"),
        Index("idx_attendance_events_tenant_received", "tenant_id", "received_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False,
    )
    event_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)

    student_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("students.id", ondelete="CASCADE"), nullable=False,
    )
    class_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("school_classes.id", ondelete="SET NULL"), nullable=True,
    )
    attendance_date: Mapped[date] = mapped_column(Date, nullable=False)
    action: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    source: Mapped[str] = mapped_column(String(20), nullable=False, default=AttendanceEventSource.MANUAL.value)

    # Who / where / when
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    device_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"),
    )
    # The row is written in the transaction that applies it, so it exists
    # only if that transaction committed; processed_at is when it was applied.
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    offline: Mapped[bool] = mapped_column(nullable=False, default=False, server_default=text("false"))

    # Result
    outcome: Mapped[str] = mapped_column(String(20), nullable=False)
    outcome_reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    attendance_record_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("attendance_records.id", ondelete="SET NULL"), nullable=True,
    )
    previous_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    is_correction: Mapped[bool] = mapped_column(nullable=False, default=False, server_default=text("false"))
