"""User model with role-based access control."""

import uuid
from datetime import datetime
from enum import Enum

from sqlalchemy import (
    Boolean,
    Computed,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, SoftDeleteMixin


class Role(str, Enum):
    """User roles with hierarchical permissions."""

    SUPER_ADMIN = "SUPER_ADMIN"  # Platform-wide admin (no tenant_id)
    SCHOOL_ADMIN = "SCHOOL_ADMIN"  # Tenant admin
    TEACHER = "TEACHER"  # Class-level access
    PARENT = "PARENT"  # Read-only access to own children


class User(Base, TimestampMixin, SoftDeleteMixin):
    """User account with role-based access."""

    __tablename__ = "users"
    __table_args__ = (
        # Email unique per tenant (NULL tenant_id for super admins handled separately)
        Index(
            "idx_users_email_tenant",
            "email",
            "tenant_id",
            unique=True,
            postgresql_where=text("deleted_at IS NULL AND tenant_id IS NOT NULL"),
        ),
        Index(
            "idx_users_email_super",
            "email",
            unique=True,
            postgresql_where=text("deleted_at IS NULL AND tenant_id IS NULL"),
        ),
        Index(
            "idx_users_tenant_role",
            "tenant_id",
            "role",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        # Exact WhatsApp sender lookup (F-05): digits of whatsapp_phone.
        Index(
            "idx_users_whatsapp_phone_digits",
            "whatsapp_phone_digits",
            postgresql_where=text("whatsapp_phone_digits IS NOT NULL AND deleted_at IS NULL"),
        ),
        # Target of composite (tenant_id, user_id) foreign keys, e.g.
        # whatsapp_conversations: a row can't point at another school's user.
        UniqueConstraint("tenant_id", "id", name="uq_users_tenant_id"),
        # Rows of the same person at several schools (school switcher,
        # shared password / two-factor).
        Index(
            "idx_users_person_id",
            "person_id",
            postgresql_where=text("person_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=True,  # NULL for SUPER_ADMIN
        index=True,
    )
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    first_name: Mapped[str] = mapped_column(String(100), nullable=False)
    last_name: Mapped[str] = mapped_column(String(100), nullable=False)
    phone: Mapped[str | None] = mapped_column(String(50), nullable=True)
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    avatar_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    language: Mapped[str] = mapped_column(String(5), nullable=False, default="en")
    whatsapp_phone: Mapped[str | None] = mapped_column(String(50), nullable=True)
    # Digits of whatsapp_phone, kept by Postgres (generated column). The
    # WhatsApp bot matches the sender on this exactly — no prefix swaps.
    whatsapp_phone_digits: Mapped[str | None] = mapped_column(
        String(50),
        Computed("NULLIF(regexp_replace(whatsapp_phone, '[^0-9]', '', 'g'), '')", persisted=True),
        nullable=True,
    )
    whatsapp_opted_in: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Proof the parent holds ``whatsapp_phone`` (F-02): set when they send
    # "LINK CLASSUP <code>" from it. Cleared whenever the number changes
    # (admin edit, profile edit, Meta number-change event). The bot's data
    # replies, PDFs, photos and Contact the school need it (and treat a
    # verification older than 12 months as missing) — see
    # app/services/whatsapp_verification.py.
    whatsapp_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    # Consent record: when and how the number was given to us.
    # PARENT_VERIFIED | ADMIN_ENTERED | LEGACY (see ConsentSource).
    whatsapp_consent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    whatsapp_consent_source: Mapped[str | None] = mapped_column(String(20), nullable=True)
    whatsapp_consent_version: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # Per-channel email opt-out. Default True (email is the baseline
    # channel). A parent can turn this off from Profile; the Principal
    # AI review flagged notifications sent through disabled channels
    # as a parent-notifier gap, and the 2026-10-09 redesign adds a
    # matching email gate so disabling here really stops sends. Admins
    # and super admins keep email on by default — the toggle only
    # surfaces on the parent profile page.
    email_opted_in: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true"),
    )
    # Granular per-event × per-channel opt-outs. Empty dict = everything
    # on (the default). Shape: {event_slug: {"email": bool, "whatsapp":
    # bool}}. A missing event or channel counts as "on" — new users
    # get every notification until they opt out explicitly. The master
    # email_opted_in / whatsapp_opted_in toggles above override any
    # per-event setting.
    notification_prefs: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"),
    )
    # Two-factor auth (TOTP). Opt-in per user. Default off so existing
    # users keep working. When enabled, login returns an mfa_required
    # response and the client must submit a 6-digit token (or a backup
    # code) via /auth/login/mfa to complete sign-in.
    totp_secret: Mapped[str | None] = mapped_column(String(64), nullable=True)
    totp_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false"),
    )
    # One-use bcrypt-hashed backup codes. Removed as they're consumed.
    totp_backup_codes: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"),
    )
    last_login_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # One person, several schools: the per-school rows of the same person
    # share this id. Set ONLY by the verified join flow (valid session for
    # the invited email, or the existing ClassUp password) — never by email
    # equality alone. Password, reset and two-factor changes apply to every
    # linked row; the avatar menu offers "Switch school" between them.
    # See app/services/school_join_service.py.
    person_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # A row created by joining a second school: that school's dashboard asks
    # how it may reach the parent (consent is per school) until answered.
    contact_choice_pending: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false"),
    )
    # Session generation (F-09). Embedded in access / refresh tokens as
    # ``tv``; bumping it (password change or reset, deactivation, role
    # change, delete, "sign out everywhere", refresh-token reuse) makes
    # every token issued before the bump invalid. Bumped automatically by
    # the ORM hook in ``app/services/token_version.py``.
    token_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0"),
    )

    # Relationships
    tenant = relationship("Tenant", back_populates="users", lazy="select")  # loaded on access only; nothing reads it per page
    parent_students = relationship(
        "ParentStudent",
        back_populates="parent",
        foreign_keys="ParentStudent.parent_id",
        lazy="noload",
    )
    teacher_classes = relationship(
        "TeacherClass",
        back_populates="teacher",
        foreign_keys="TeacherClass.teacher_id",
        lazy="noload",
    )

    @property
    def full_name(self) -> str:
        """Get the user's full name."""
        return f"{self.first_name} {self.last_name}"

    @property
    def is_super_admin(self) -> bool:
        """Check if user is a super admin."""
        return self.role == Role.SUPER_ADMIN.value

    @property
    def is_school_admin(self) -> bool:
        """Check if user is a school admin."""
        return self.role == Role.SCHOOL_ADMIN.value

    @property
    def is_teacher(self) -> bool:
        """Check if user is a teacher."""
        return self.role == Role.TEACHER.value

    @property
    def is_parent(self) -> bool:
        """Check if user is a parent."""
        return self.role == Role.PARENT.value

    @property
    def is_staff(self) -> bool:
        """Check if user is staff (admin or teacher)."""
        return self.role in (Role.SUPER_ADMIN.value, Role.SCHOOL_ADMIN.value, Role.TEACHER.value)

    def has_role(self, *roles: Role | str) -> bool:
        """Check if user has any of the given roles."""
        role_values = [r.value if isinstance(r, Role) else r for r in roles]
        return self.role in role_values

    def can_access_student(self, student_id: uuid.UUID) -> bool:
        """Check if user can access a specific student."""
        if self.is_super_admin or self.is_school_admin:
            return True
        if self.is_teacher:
            # Teachers can access students in their classes
            # This should be checked via service layer with DB query
            return True
        if self.is_parent:
            # Parents can only access their own children
            return any(ps.student_id == student_id for ps in self.parent_students)
        return False
