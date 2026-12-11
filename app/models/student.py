"""Student model and related entities."""

import uuid
from datetime import date
from enum import Enum

from sqlalchemy import (
    Boolean,
    Date,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TenantScopedModel, TimestampMixin


class Gender(str, Enum):
    """Gender options."""

    MALE = "MALE"
    FEMALE = "FEMALE"
    OTHER = "OTHER"


class Residence(str, Enum):
    """Where a student lives during the school term.

    Drives weekend-attendance rules (day scholars aren't marked on
    Sat/Sun; boarders are) and boarder-only fee items (boarding
    levy, meal plan, laundry). Only required when the tenant's
    school_type is MIXED — a pure day school leaves this NULL
    (every student is implicitly DAY), a pure boarding school
    leaves it NULL (every student is FULL_BOARDER), etc.
    """

    DAY = "DAY"
    FULL_BOARDER = "FULL_BOARDER"
    WEEKLY_BOARDER = "WEEKLY_BOARDER"


# DEPRECATED: Use GradeLevel model instead
class AgeGroup(str, Enum):
    """Age groups for daycare/early childhood.

    DEPRECATED: This enum is deprecated. Use the GradeLevel model instead.
    Grade levels are now managed as tenant-scoped entities and inherited from class.
    """

    INFANT = "INFANT"
    TODDLER = "TODDLER"
    PRESCHOOL = "PRESCHOOL"
    KINDERGARTEN = "KINDERGARTEN"
    GRADE_R = "GRADE_R"
    GRADE_1 = "GRADE_1"
    GRADE_2 = "GRADE_2"
    GRADE_3 = "GRADE_3"
    GRADE_4 = "GRADE_4"
    GRADE_5 = "GRADE_5"
    GRADE_6 = "GRADE_6"
    GRADE_7 = "GRADE_7"
    GRADE_8 = "GRADE_8"
    GRADE_9 = "GRADE_9"
    GRADE_10 = "GRADE_10"
    GRADE_11 = "GRADE_11"
    GRADE_12 = "GRADE_12"


class Student(TenantScopedModel):
    """Student entity with comprehensive profile data."""

    __tablename__ = "students"
    __table_args__ = (
        Index(
            "uq_students_admission_number", "tenant_id", "admission_number", unique=True,
            postgresql_where=text("deleted_at IS NULL AND admission_number IS NOT NULL"),
        ),
        Index(
            "idx_students_tenant_class",
            "tenant_id",
            "class_id",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index(
            "idx_students_tenant_age",
            "tenant_id",
            "age_group",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        # Target of composite (tenant_id, student_id) foreign keys, e.g.
        # whatsapp_conversations.active_child_id.
        UniqueConstraint("tenant_id", "id", name="uq_students_tenant_id"),
    )

    first_name: Mapped[str] = mapped_column(String(100), nullable=False)
    last_name: Mapped[str] = mapped_column(String(100), nullable=False)
    date_of_birth: Mapped[date | None] = mapped_column(Date, nullable=True)
    gender: Mapped[str | None] = mapped_column(String(10), nullable=True)
    # DEPRECATED: Use grade level from class instead
    age_group: Mapped[str | None] = mapped_column(String(30), nullable=True)
    # DEPRECATED: Use grade level from class instead
    grade_level: Mapped[str | None] = mapped_column(String(50), nullable=True)
    class_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("school_classes.id", ondelete="SET NULL"),
        nullable=True,
    )
    photo_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    medical_info: Mapped[str | None] = mapped_column(Text, nullable=True)
    allergies: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Optional government / national identifier. Free-form so the field
    # can hold any country's ID shape (Zimbabwe 7-11 digits + letter + 2
    # digits, SA 13-digit, etc.). Not required at creation and not
    # validated — the admin can leave it blank or paste what they have
    # (owner directive 2026-10-06: capture but don't block).
    national_id: Mapped[str | None] = mapped_column(String(50), nullable=True)

    # The school's own admission / learner number, printed on term reports.
    # Optional; unique per school among live learners (2026-12-11,
    # docs/assessment-reporting-design.md §6.1).
    admission_number: Mapped[str | None] = mapped_column(String(50), nullable=True)

    # Residence status (DAY / FULL_BOARDER / WEEKLY_BOARDER). Nullable
    # — only required when the tenant's school_type is MIXED. For a
    # DAY or BOARDING tenant we leave this NULL and derive the
    # effective residence from the tenant default (see
    # `effective_residence` below). Added 2026-10-12 with the
    # boarder-attendance rules.
    residence: Mapped[str | None] = mapped_column(String(20), nullable=True)

    # Medical aid / insurance. Stored as a JSONB blob so we can grow the
    # shape (name, number, package, currency, …) without column churn.
    # Parents can also fill this in from their own profile — it is NOT
    # tenant-visible by default beyond admins and the parent themselves.
    # Expected shape:
    #   {
    #     "has_medical_aid": bool,
    #     "name": str,
    #     "number": str,
    #     "currency": str (ISO 4217),
    #     "package": str,
    #   }
    # Null means "no information captured yet" (distinct from has_medical_aid=False).
    medical_aid: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    emergency_contacts: Mapped[list] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    enrollment_date: Mapped[date] = mapped_column(
        Date,
        nullable=False,
        default=date.today,
    )
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    # Relationships
    tenant = relationship("Tenant", back_populates="students", lazy="select")  # loaded on access only; nothing reads it per page
    school_class = relationship("SchoolClass", back_populates="students", lazy="selectin")
    parent_students = relationship(
        "ParentStudent",
        back_populates="student",
        cascade="all, delete-orphan",
        lazy="selectin",
    )
    attendance_records = relationship(
        "AttendanceRecord",
        back_populates="student",
        cascade="all, delete-orphan",
        lazy="noload",
    )
    daily_reports = relationship(
        "DailyReport",
        back_populates="student",
        cascade="all, delete-orphan",
        lazy="noload",
    )

    @property
    def full_name(self) -> str:
        """Get the student's full name."""
        return f"{self.first_name} {self.last_name}"

    @property
    def age(self) -> int | None:
        """Calculate the student's age in years."""
        if not self.date_of_birth:
            return None
        today = date.today()
        age = today.year - self.date_of_birth.year
        if (today.month, today.day) < (self.date_of_birth.month, self.date_of_birth.day):
            age -= 1
        return age

    @property
    def primary_parent(self) -> "ParentStudent | None":
        """Get the primary parent relationship."""
        for ps in self.parent_students:
            if ps.is_primary:
                return ps
        return self.parent_students[0] if self.parent_students else None

    @property
    def effective_grade_level_id(self) -> uuid.UUID | None:
        """Get the grade level ID from the student's class.

        Students inherit their grade level from the class they are assigned to.
        Returns None if the student has no class or the class has no grade level.
        """
        if self.school_class and self.school_class.grade_level_id:
            return self.school_class.grade_level_id
        return None

    @property
    def effective_grade_level(self) -> "GradeLevel | None":
        """Get the grade level object from the student's class.

        Students inherit their grade level from the class they are assigned to.
        Returns None if the student has no class or the class has no grade level.
        """
        if self.school_class and hasattr(self.school_class, 'grade_level_rel'):
            return self.school_class.grade_level_rel
        return None

    @property
    def effective_grade_level_name(self) -> str | None:
        """Get the grade level name from the student's class."""
        grade_level = self.effective_grade_level
        return grade_level.name if grade_level else None

    @property
    def is_deleted(self) -> bool:
        """Check if the student is soft deleted."""
        return self.deleted_at is not None

    def effective_residence(self, school_type: str | None) -> str:
        """Resolve the student's residence given the tenant's school_type.

        - MIXED → use the student's own ``residence`` (admin must set it
          per student; defaults to DAY if the field is NULL, matching
          the pre-2026-10 default).
        - DAY → every student is a day scholar regardless of column.
        - BOARDING → every student is a full boarder.
        - WEEKLY_BOARDING → every student is a weekly boarder.
        - Unknown / NULL school_type → fall back to the student's own
          residence or DAY. This matches the behaviour for the many
          tenants that don't need the boarding features at all.
        """
        st = (school_type or "").upper()
        if st == "DAY":
            return Residence.DAY.value
        if st == "BOARDING":
            return Residence.FULL_BOARDER.value
        if st == "WEEKLY_BOARDING":
            return Residence.WEEKLY_BOARDER.value
        if st == "MIXED":
            return (self.residence or Residence.DAY.value).upper()
        # No school_type configured → honour whatever the student row
        # says (likely NULL → DAY).
        return (self.residence or Residence.DAY.value).upper()


class ParentStudent(Base, TimestampMixin):
    """Join table linking parents to students with relationship metadata."""

    __tablename__ = "parent_students"
    __table_args__ = (
        Index("idx_parent_students_parent", "parent_id"),
        Index("idx_parent_students_student", "student_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    parent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    student_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("students.id", ondelete="CASCADE"),
        nullable=False,
    )
    relationship_type: Mapped[str] = mapped_column(
        "relationship",  # Keep DB column name as 'relationship'
        String(30),
        nullable=False,
        default="PARENT",
    )
    is_primary: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    # Relationships
    parent = relationship(
        "User",
        back_populates="parent_students",
        foreign_keys=[parent_id],
        lazy="selectin",
    )
    student = relationship(
        "Student",
        back_populates="parent_students",
        lazy="selectin",
    )
