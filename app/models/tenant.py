"""Tenant model for multi-tenancy support."""

import uuid
from datetime import datetime
from enum import Enum

from sqlalchemy import Boolean, DateTime, Index, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.ext.mutable import MutableDict
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, SoftDeleteMixin


class EducationType(str, Enum):
    """Type of educational institution."""

    DAYCARE = "DAYCARE"
    PRIMARY_SCHOOL = "PRIMARY_SCHOOL"
    HIGH_SCHOOL = "HIGH_SCHOOL"
    K12 = "K12"
    COMBINED = "COMBINED"


class SchoolType(str, Enum):
    """How a school handles residence — drives weekend-attendance
    rules and the DAY_SCHOLARS / BOARDERS fee scopes.

    - DAY: standard day school; attendance Mon-Fri only.
    - BOARDING: full-boarding; attendance 7 days a week, EXEAT
      status permitted for sanctioned weekend leave.
    - WEEKLY_BOARDING: boarders depart Friday afternoon and return
      Sunday evening; attendance Mon-Fri + Sun treated like a
      full-boarder, Sat skipped.
    - MIXED: a mix of day scholars and boarders in the same school.
      Every student MUST carry a Student.residence designation so
      the per-student rule can apply.
    """

    DAY = "DAY"
    BOARDING = "BOARDING"
    WEEKLY_BOARDING = "WEEKLY_BOARDING"
    MIXED = "MIXED"


class Tenant(Base, TimestampMixin, SoftDeleteMixin):
    """Multi-tenant organization (school, daycare, etc.)."""

    __tablename__ = "tenants"
    __table_args__ = (
        Index("idx_tenants_slug", "slug", postgresql_where=text("deleted_at IS NULL")),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    slug: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    phone: Mapped[str | None] = mapped_column(String(50), nullable=True)
    address: Mapped[str | None] = mapped_column(Text, nullable=True)
    logo_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    education_type: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        default=EducationType.DAYCARE.value,
    )
    settings: Mapped[dict] = mapped_column(
        MutableDict.as_mutable(JSONB),
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    onboarding_completed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )

    # Relationships
    # ``passive_deletes="all"`` on every tenant child relationship —
    # ``passive_deletes=True`` alone is not enough: when children are
    # eagerly loaded (``lazy="selectin"``), SA still iterates the
    # loaded collection and emits UPDATE child SET tenant_id = NULL
    # before the parent DELETE, which collides with NOT NULL on
    # grade_levels. The "all" form tells SA to never touch children
    # at the ORM level — the DB's ON DELETE CASCADE handles them in
    # one shot during the parent DELETE. This is the correct pattern
    # for every tenant-scoped relationship.
    #
    # These collections are lazy="select" (load on access only). Nothing
    # reads them, and as "selectin" every Tenant load (which most model
    # loads reach through their own ``tenant`` relationship) pulled in the
    # whole school: every user, student, class, subject, grade level and
    # their eager relationships — ~100+ extra queries per page.
    users = relationship(
        "User", back_populates="tenant", lazy="select", passive_deletes="all",
    )
    students = relationship(
        "Student", back_populates="tenant", lazy="select", passive_deletes="all",
    )
    school_classes = relationship(
        "SchoolClass", back_populates="tenant", lazy="select", passive_deletes="all",
    )
    subjects = relationship(
        "Subject", back_populates="tenant", lazy="select", passive_deletes="all",
    )
    grading_systems = relationship(
        "GradingSystem", back_populates="tenant", lazy="select", passive_deletes="all",
    )
    grade_levels = relationship(
        "GradeLevel", back_populates="tenant", lazy="select", passive_deletes="all",
    )

    def get_setting(self, key: str, default: any = None) -> any:
        """Get a setting value by dot-notation key."""
        keys = key.split(".")
        value = self.settings
        for k in keys:
            if isinstance(value, dict):
                value = value.get(k)
            else:
                return default
            if value is None:
                return default
        return value

    def set_setting(self, key: str, value: any) -> None:
        """Set a setting value by dot-notation key."""
        keys = key.split(".")
        settings = self.settings.copy()
        current = settings
        for k in keys[:-1]:
            if k not in current:
                current[k] = {}
            current = current[k]
        current[keys[-1]] = value
        self.settings = settings

    @property
    def terminology(self) -> dict:
        """Get tenant-specific terminology."""
        return self.settings.get("terminology", {})

    @property
    def features(self) -> dict:
        """Get enabled features for this tenant."""
        return self.settings.get("features", {})

    @property
    def branding(self) -> dict:
        """Get branding settings."""
        return self.settings.get("branding", {})

    @property
    def primary_color(self) -> str:
        """Get the primary brand color."""
        return self.branding.get("primary_color", "#1B3A6B")

    @property
    def timezone(self) -> str:
        """Get the tenant's timezone."""
        return self.settings.get("timezone", "Africa/Harare")

    @property
    def school_type(self) -> str:
        """DAY / BOARDING / WEEKLY_BOARDING / MIXED.

        Default is DAY — the pre-2026-10-12 behaviour (no attendance
        on weekends, every student implicitly a day scholar). Admins
        change this in Settings → School Info once the boarding
        features matter.
        """
        return self.settings.get("school_type", SchoolType.DAY.value)

    @property
    def subject_teacher_enabled(self) -> bool:
        """Secondary-school subject-specialist mode.

        - False (default): one general class teacher handles every
          subject for their class. Grading, parent messaging,
          report comments all live with the primary class teacher.
        - True: subjects within a class can carry their own
          specialist teacher (``class_subject_teachers`` table).
          Grading + subject-scoped messaging are gated by that
          assignment. Attendance stays with the general class
          teacher regardless.
        """
        return bool(self.settings.get("subject_teacher_enabled", False))

    @property
    def language(self) -> str:
        """Get the tenant's default language."""
        return self.settings.get("language", "en")


def get_default_tenant_settings(
    education_type: EducationType,
    *,
    platform_defaults: dict | None = None,
    country_code: str | None = None,
) -> dict:
    """Get default settings for a new tenant.

    ``platform_defaults`` (optional) lets the super admin's
    Platform Settings page (timezone, language, currency, etc.)
    seed sensible values for new tenants. When omitted, falls back
    to the hard-coded USD / Africa/Harare / en defaults so
    existing callers and tests are unaffected.

    ``country_code`` (ISO-3166 alpha-2) picks the right local
    terminology ("Headmaster" vs "Principal", "Form" vs "Grade"
    for secondary) and the right ``terms_per_year`` (3 in ZW,
    4 in ZA). An unknown country falls back to the generic
    terminology map keyed by education_type.
    """
    pd = platform_defaults or {}
    cc = (country_code or pd.get("default_country") or "").upper()
    base_features = {
        "attendance_tracking": True,
        "messaging": True,
        "photo_sharing": True,
        "document_sharing": True,
        "parent_communication": True,
    }

    daycare_features = {
        **base_features,
        "daily_reports": True,
        "nap_tracking": True,
        "bathroom_tracking": True,
        "fluid_tracking": True,
        "meal_tracking": True,
        "diaper_tracking": True,
        "homework_tracking": False,
        "grade_tracking": False,
        "behavior_tracking": False,
        "timetable_management": False,
        "subject_management": False,
        "exam_management": False,
        "disciplinary_records": False,
        "whatsapp_enabled": False,
        "whatsapp_ai_enabled": False,
        "billing": True,
    }

    school_features = {
        **base_features,
        "daily_reports": False,
        "nap_tracking": False,
        "bathroom_tracking": False,
        "fluid_tracking": False,
        "meal_tracking": False,
        "diaper_tracking": False,
        "homework_tracking": True,
        "grade_tracking": True,
        "behavior_tracking": True,
        "timetable_management": True,
        "subject_management": True,
        "exam_management": True,
        "disciplinary_records": True,
        "whatsapp_enabled": False,
        "whatsapp_ai_enabled": False,
        "billing": True,
    }

    features_map = {
        EducationType.DAYCARE: daycare_features,
        EducationType.PRIMARY_SCHOOL: school_features,
        EducationType.HIGH_SCHOOL: school_features,
        EducationType.K12: {**daycare_features, **school_features, "daily_reports": True},
        EducationType.COMBINED: {**daycare_features, **school_features, "daily_reports": True},
    }

    # Base terminology per education type. Country overrides below
    # tweak the words that actually differ by jurisdiction (e.g. ZA
    # uses "Learner" per DBE; ZW uses "Student" + "Form" for secondary;
    # the local word for principal is "Headmaster/Headmistress" in ZW
    # and "Principal" in ZA).
    terminology_map = {
        EducationType.DAYCARE: {
            "student": "child", "students": "children",
            "teacher": "educator", "teachers": "educators",
            "class": "class", "classes": "classes",
            "parent": "parent", "parents": "parents",
            "principal": "Principal", "principals": "Principals",
        },
        EducationType.PRIMARY_SCHOOL: {
            "student": "learner", "students": "learners",
            "teacher": "teacher", "teachers": "teachers",
            "class": "class", "classes": "classes",
            "parent": "parent", "parents": "parents",
            "principal": "Principal", "principals": "Principals",
        },
        EducationType.HIGH_SCHOOL: {
            "student": "learner", "students": "learners",
            "teacher": "teacher", "teachers": "teachers",
            "class": "class", "classes": "classes",
            "parent": "parent", "parents": "parents",
            "principal": "Principal", "principals": "Principals",
        },
    }

    # Country overrides — only the keys that differ from the base.
    # Admin can still change any of these in Settings → Terminology.
    country_terminology_overrides: dict[str, dict[str, str]] = {
        "ZW": {
            # Zimbabwe uses "Student" (not "Learner") and
            # "Headmaster/Headmistress" (not "Principal"). Secondary
            # classes are "Forms"; primary stays "Grades" / "classes".
            "student": "student", "students": "students",
            "principal": "Headmaster/Headmistress",
            "principals": "Heads",
        },
        "ZA": {
            # South Africa — DBE wording. "Learner" is already the
            # default; "Educator" is the formal word for teacher but
            # most parents say "Teacher", so keep "teacher" default.
            "student": "learner", "students": "learners",
            "principal": "Principal", "principals": "Principals",
        },
    }

    grade_levels_map = {
        EducationType.DAYCARE: ["INFANT", "TODDLER", "PRESCHOOL"],
        EducationType.PRIMARY_SCHOOL: ["GRADE_R", "GRADE_1", "GRADE_2", "GRADE_3",
                                        "GRADE_4", "GRADE_5", "GRADE_6", "GRADE_7"],
        EducationType.HIGH_SCHOOL: ["GRADE_8", "GRADE_9", "GRADE_10", "GRADE_11", "GRADE_12"],
        EducationType.K12: ["INFANT", "TODDLER", "PRESCHOOL", "GRADE_R", "GRADE_1",
                           "GRADE_2", "GRADE_3", "GRADE_4", "GRADE_5", "GRADE_6",
                           "GRADE_7", "GRADE_8", "GRADE_9", "GRADE_10", "GRADE_11", "GRADE_12"],
        EducationType.COMBINED: ["INFANT", "TODDLER", "PRESCHOOL", "GRADE_R", "GRADE_1",
                                 "GRADE_2", "GRADE_3", "GRADE_4", "GRADE_5", "GRADE_6", "GRADE_7"],
    }

    # Merge country-specific terminology on top of the base — base
    # keys the country doesn't override are preserved.
    base_terminology = terminology_map.get(
        education_type, terminology_map[EducationType.DAYCARE],
    )
    terminology = {
        **base_terminology,
        **country_terminology_overrides.get(cc, {}),
    }

    # terms_per_year — ZW schools run 3 terms per calendar year
    # (approx Jan-Apr, May-Aug, Sep-Dec); ZA runs 4 (Jan-Mar,
    # Apr-Jun, Jul-Sep, Oct-Dec). Default to 3 anywhere else since
    # that matches the broader African / anglophone pattern.
    terms_per_year = 3
    if cc == "ZA":
        terms_per_year = 4

    return {
        "education_type": education_type.value,
        "enabled_grade_levels": grade_levels_map.get(education_type, []),
        "features": features_map.get(education_type, daycare_features),
        "terminology": terminology,
        "terms_per_year": terms_per_year,
        # DAY is the safe default — attendance stays Mon-Fri like it
        # always has. Boarding schools flip this in Settings → School
        # Info; MIXED schools also need to set Student.residence on
        # every student (either at enrolment or via a bulk patch).
        "school_type": SchoolType.DAY.value,
        # Subject-specialist teacher mode (secondary-school pattern).
        # Off by default — primary schools and daycares use the one
        # general class teacher model unchanged. Admins flip it on in
        # Settings → Academics; the admin UI for assigning subject
        # teachers only appears when this is True.
        "subject_teacher_enabled": False,
        "report_config": {
            "default_report_type": "DAILY_ACTIVITY" if education_type == EducationType.DAYCARE else "PROGRESS_REPORT",
            "enabled_sections": ["meals", "nap", "fluids", "bathroom", "activities", "notes"]
                               if education_type == EducationType.DAYCARE
                               else ["academics", "behavior", "attendance", "notes"],
        },
        "whatsapp": {
            "enabled": False,
            "phone_number_id": None,
            "send_attendance_alerts": True,
            "send_report_notifications": True,
            "send_announcements": True,
        },
        "branding": {
            "primary_color": "#1B3A6B",
            "secondary_color": "#C9962A",
        },
        "timezone": pd.get("default_timezone", "Africa/Harare"),
        "language": pd.get("default_language", "en"),
        "billing_currency": pd.get("default_currency", "USD"),
        "country": cc or pd.get("default_country", "ZA"),
        "billing_banking_details": "",
        "billing_payment_instructions": "",
    }
