"""School class model and teacher-class relationships."""

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TenantScopedModel, TimestampMixin


class SchoolClass(TenantScopedModel):
    """A class/group within a school."""

    __tablename__ = "school_classes"
    __table_args__ = (
        Index(
            "idx_classes_tenant",
            "tenant_id",
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    age_group: Mapped[str | None] = mapped_column(String(30), nullable=True)  # DEPRECATED: Use grade_level_id
    grade_level: Mapped[str | None] = mapped_column(String(50), nullable=True)  # DEPRECATED: Use grade_level_id
    grade_level_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("grade_levels.id", ondelete="SET NULL"),
        nullable=True,
    )
    capacity: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Per-class grading scale. NULL = inherit the tenant's default
    # (``grading_systems.is_default=True``). Set automatically the
    # first time subjects are mapped to the class — the service infers
    # from the most-used curriculum among those subjects. Admins can
    # change it from the class edit page at any time.
    grading_system_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("grading_systems.id", ondelete="SET NULL"),
        nullable=True,
    )
    # Combined-curriculum track hint (ZIMSEC / CAMBRIDGE / NULL).
    # Only meaningful when the tenant uses the COMBINED_ZW curriculum
    # pack (both ZIMSEC + Cambridge subjects coexist in the subject
    # catalogue). Lets a single tenant run some classes on ZIMSEC and
    # others on Cambridge. NULL = inherit from tenant default (or
    # explicitly mixed — admin picked a mix of subjects on this class).
    # Does not restrict which subjects can be assigned — just steers
    # the grading-system inferrer and the per-student override UI.
    # Added 2026-10-12 with task #158.
    curriculum_track: Mapped[str | None] = mapped_column(
        String(32), nullable=True,
    )

    # Relationships
    tenant = relationship("Tenant", back_populates="school_classes", lazy="select")  # loaded on access only; nothing reads it per page
    grade_level_rel = relationship("GradeLevel", back_populates="school_classes", lazy="selectin")
    grading_system = relationship(
        "GradingSystem",
        foreign_keys=[grading_system_id],
        lazy="selectin",
    )
    students = relationship(
        "Student",
        back_populates="school_class",
        lazy="noload",
    )
    teacher_classes = relationship(
        "TeacherClass",
        back_populates="school_class",
        cascade="all, delete-orphan",
        lazy="selectin",
    )
    attendance_records = relationship(
        "AttendanceRecord",
        back_populates="school_class",
        cascade="all, delete-orphan",
        lazy="noload",
    )
    daily_reports = relationship(
        "DailyReport",
        back_populates="school_class",
        cascade="all, delete-orphan",
        lazy="noload",
    )
    class_subjects = relationship(
        "ClassSubject",
        back_populates="school_class",
        cascade="all, delete-orphan",
        lazy="noload",
    )

    # Removed the @property student_count — it used to iterate
    # self.students, which is lazy="noload" and returned 0 outside the
    # exact loading context, silently breaking the classes list page.
    # ClassService.get_classes now attaches a plain int student_count
    # via a grouped aggregate query at list time; readers reach for it
    # the same way (cls.student_count), they just get accurate numbers.

    @property
    def is_at_capacity(self) -> bool:
        """Check if the class is at capacity."""
        if self.capacity is None:
            return False
        count = getattr(self, "student_count", None)
        if count is None:
            count = len([s for s in self.students if not s.is_deleted and s.is_active])
        return count >= self.capacity

    @property
    def primary_teacher(self) -> "TeacherClass | None":
        """Get the primary teacher for this class."""
        for tc in self.teacher_classes:
            if tc.is_primary:
                return tc
        return self.teacher_classes[0] if self.teacher_classes else None


class TeacherClass(Base, TimestampMixin):
    """Join table linking teachers to classes."""

    __tablename__ = "teacher_classes"
    __table_args__ = (
        Index("idx_teacher_classes_teacher", "teacher_id"),
        Index("idx_teacher_classes_class", "class_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    teacher_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    class_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("school_classes.id", ondelete="CASCADE"),
        nullable=False,
    )
    is_primary: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    assigned_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=text("now()"),
        nullable=False,
    )

    # Relationships
    teacher = relationship(
        "User",
        back_populates="teacher_classes",
        foreign_keys=[teacher_id],
        lazy="selectin",
    )
    school_class = relationship(
        "SchoolClass",
        back_populates="teacher_classes",
        lazy="selectin",
    )
