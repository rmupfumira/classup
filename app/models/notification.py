"""Notification model for in-app notifications.

The in-app inbox is the record of truth: every parent-facing event
writes a row here regardless of the parent's email / WhatsApp
preferences (those govern external channels only).
"""

import uuid
from datetime import datetime
from enum import Enum

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, String, Text, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin


class NotificationType(str, Enum):
    """Types of notifications."""

    # Attendance — one type per status so the badge rule can tell a
    # routine "present" (quiet) from an absence (counted).
    ATTENDANCE_MARKED = "ATTENDANCE_MARKED"  # PRESENT
    ATTENDANCE_LATE = "ATTENDANCE_LATE"
    ATTENDANCE_ABSENT = "ATTENDANCE_ABSENT"
    ATTENDANCE_EXCUSED = "ATTENDANCE_EXCUSED"
    ATTENDANCE_CHECKED_OUT = "ATTENDANCE_CHECKED_OUT"
    ABSENCE_REPORTED = "ABSENCE_REPORTED"  # staff: a parent filed a report
    ABSENCE_WITHDRAWN = "ABSENCE_WITHDRAWN"  # staff: the parent withdrew it
    ABSENCE_REPORT_RECEIPT = "ABSENCE_REPORT_RECEIPT"  # parent's own receipt (quiet)

    # Reports
    REPORT_FINALIZED = "REPORT_FINALIZED"
    REPORT_READY = "REPORT_READY"

    # Files
    PHOTO_SHARED = "PHOTO_SHARED"
    DOCUMENT_SHARED = "DOCUMENT_SHARED"

    # User management
    INVITATION_SENT = "INVITATION_SENT"
    TEACHER_ADDED = "TEACHER_ADDED"
    STUDENT_ADDED = "STUDENT_ADDED"
    CLASS_CREATED = "CLASS_CREATED"
    CHILD_LINKED = "CHILD_LINKED"
    # Fires when an invited parent completes signup. Lets school admins
    # see activation at a glance so they know outreach is converting.
    NEW_PARENT_SIGNED_UP = "NEW_PARENT_SIGNED_UP"

    # Messages
    MESSAGE_RECEIVED = "MESSAGE_RECEIVED"

    # Announcements (INFO / IMPORTANT vs URGENT / EMERGENCY)
    ANNOUNCEMENT = "ANNOUNCEMENT"
    ANNOUNCEMENT_URGENT = "ANNOUNCEMENT_URGENT"

    # Events
    EVENT_INVITED = "EVENT_INVITED"
    EVENT_UPDATED = "EVENT_UPDATED"
    EVENT_RSVP_CONFIRMED = "EVENT_RSVP_CONFIRMED"
    EVENT_REMINDER = "EVENT_REMINDER"
    EVENT_CANCELLED = "EVENT_CANCELLED"

    # School calendar
    TERM_OPENING = "TERM_OPENING"  # "school opens tomorrow" (parents)

    # Billing
    INVOICE_SENT = "INVOICE_SENT"
    INVOICE_OVERDUE = "INVOICE_OVERDUE"
    INVOICE_REMINDER = "INVOICE_REMINDER"  # friendly reminder before / on the due date
    PAYMENT_RECEIVED = "PAYMENT_RECEIVED"
    PAYMENT_PLAN_REMINDER = "PAYMENT_PLAN_REMINDER"  # payment arrangement instalment
    PAYMENT_PLAN_AGREED = "PAYMENT_PLAN_AGREED"  # arrangement set up (instalment dates)
    PAYMENT_PLAN_ENDED = "PAYMENT_PLAN_ENDED"  # cancelled, or broken by a missed instalment

    # System
    SETTINGS_CHANGED = "SETTINGS_CHANGED"
    IMPORT_COMPLETED = "IMPORT_COMPLETED"
    WHATSAPP_MESSAGE = "WHATSAPP_MESSAGE"
    # Calendar automations (staff): a reminder an automation sends, and
    # "an automation could not run" for school admins.
    STAFF_REMINDER = "STAFF_REMINDER"
    AUTOMATION_FAILED = "AUTOMATION_FAILED"


# Quiet rows show in the inbox but never raise the unread badge (owner
# ruling Q-C2). For parents only absences / lateness, reports, fees,
# events, messages and urgent announcements count. Staff-facing types
# are not quiet, so staff badges behave as before.
QUIET_TYPES: frozenset[str] = frozenset({
    NotificationType.ATTENDANCE_MARKED.value,
    NotificationType.ATTENDANCE_CHECKED_OUT.value,
    NotificationType.PHOTO_SHARED.value,
    NotificationType.DOCUMENT_SHARED.value,
    NotificationType.ANNOUNCEMENT.value,
    NotificationType.CHILD_LINKED.value,
    # The parent's own RSVP echoed back.
    NotificationType.EVENT_RSVP_CONFIRMED.value,
    # The parent's own action echoed back — a record, not news.
    NotificationType.ABSENCE_REPORT_RECEIPT.value,
})

# Attendance status -> notification type of the parent's row.
ATTENDANCE_TYPE_BY_STATUS: dict[str, str] = {
    "PRESENT": NotificationType.ATTENDANCE_MARKED.value,
    "LATE": NotificationType.ATTENDANCE_LATE.value,
    "ABSENT": NotificationType.ATTENDANCE_ABSENT.value,
    "EXCUSED": NotificationType.ATTENDANCE_EXCUSED.value,
}

# Category drives the row icon and the ?category= filter.
_CATEGORY_PREFIXES: tuple[tuple[str, str], ...] = (
    ("ATTENDANCE_", "attendance"),
    ("ABSENCE_", "attendance"),
    ("REPORT_", "report"),
    ("INVOICE_", "fees"),
    ("PAYMENT_", "fees"),
    ("EVENT_", "event"),
    ("MESSAGE_", "message"),
    ("ANNOUNCEMENT", "announcement"),
    ("TERM_", "announcement"),
    ("PHOTO_", "photo"),
    ("DOCUMENT_", "document"),
)
CATEGORIES: tuple[str, ...] = (
    "attendance", "report", "fees", "event", "message",
    "announcement", "photo", "document", "other",
)


def category_for(notification_type: str | None) -> str:
    """Inbox category of a notification type ("other" when unknown)."""
    t = (notification_type or "").upper()
    for prefix, category in _CATEGORY_PREFIXES:
        if t.startswith(prefix):
            return category
    return "other"


def types_for_category(category: str) -> list[str]:
    """Every known notification type in ``category``."""
    return [t.value for t in NotificationType if category_for(t.value) == category]


def is_quiet_type(notification_type: str | None) -> bool:
    """True when rows of this type never count toward the badge."""
    return (notification_type or "") in QUIET_TYPES


class Notification(Base, TimestampMixin):
    """In-app notification for a user."""

    __tablename__ = "notifications"
    __table_args__ = (
        Index(
            "idx_notifications_user_unread",
            "user_id",
            "is_read",
            postgresql_where=text("is_read = false"),
        ),
        # Inbox list + unread count: tenant + user, newest first.
        Index(
            "idx_notifications_inbox",
            "tenant_id",
            "user_id",
            "is_read",
            "created_at",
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
        nullable=True,  # NULL for super admin notifications
        index=True,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    # The child the row is about (parents filter by it). NULL = school-wide.
    student_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("students.id", ondelete="SET NULL"),
        nullable=True,
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    notification_type: Mapped[str] = mapped_column(String(50), nullable=False)
    reference_type: Mapped[str | None] = mapped_column(String(50), nullable=True)
    reference_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        nullable=True,
    )
    is_read: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    read_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    # Set by the notifications_archive job after 12 months (owner ruling
    # Q-C3). Archived rows leave the inbox and the counts but are kept.
    archived_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    # Relationships
    user = relationship("User", lazy="selectin")

    def mark_read(self) -> None:
        """Mark the notification as read."""
        self.is_read = True
        self.read_at = datetime.utcnow()

    @property
    def category(self) -> str:
        return category_for(self.notification_type)

    @property
    def is_quiet(self) -> bool:
        return is_quiet_type(self.notification_type)

    @property
    def reference_url(self) -> str | None:
        """Internal path of the referenced entity (always relative).

        Built only from ``reference_type`` and the row's own UUID, so an
        unknown or tampered type yields None, never an outside URL.
        """
        if not self.reference_type or not self.reference_id:
            return None

        rid = self.reference_id
        url_map = {
            "report": f"/reports/{rid}",
            "report_card": f"/report-cards/{rid}",
            # reference_id is the assessment series: the head's approval page.
            "report_approval": f"/report-approval/{rid}",
            # reference_id is the student: that child's attendance page.
            "attendance": f"/attendance/student/{rid}",
            "student": f"/students/{rid}",
            "class": f"/classes/{rid}",
            "invitation": f"/invitations/{rid}",
            "announcement": f"/announcements/{rid}",
            "photo_share": "/photos",
            "document_share": "/documents",
            "message": "/messages",
            "message_thread": f"/messages/thread/{rid}",
            "invoice": f"/billing/invoices/{rid}",
            # reference_id is the student: that child's fees statement.
            "fee_statement": f"/billing/statement?child_id={rid}",
            "event": f"/events/{rid}",
            # reference_id is the reminder's own id: the calendar page.
            "school_calendar": "/school-calendar",
            # Calendar automations: what ran (admins) / the reports to finish.
            "automation_run": "/settings/automations/activity",
            "reports_list": "/reports",
            "knowledge_article": f"/settings/knowledge/{rid}",
            "knowledge_document": f"/settings/knowledge/{rid}",
        }

        return url_map.get(self.reference_type)
