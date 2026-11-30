"""Parent-reported absences (P-ATT-03).

One row per report: a child will be (or was) away from ``start_date`` to
``end_date``. Nothing is written to the register for days the school
hasn't marked yet (lazy materialisation, owner ruling Q-A5): the report
overlays the teacher's register for those days, with Excused
pre-selected, and the teacher's save is the decision (Q-A1).

``note`` is the parent's free text. It is health data when the reason is
medical, so only the class teachers, the office/admins and the parent who
wrote it see it; a co-parent sees the reason code only.
"""

import uuid
from datetime import date, datetime
from enum import Enum

from sqlalchemy import Date, DateTime, ForeignKey, Index, String, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin


class AbsenceReason(str, Enum):
    SICK = "SICK"
    MEDICAL = "MEDICAL"
    FAMILY = "FAMILY"
    TRAVEL = "TRAVEL"
    OTHER = "OTHER"


ABSENCE_REASON_LABELS: dict[str, str] = {
    AbsenceReason.SICK.value: "Sick",
    AbsenceReason.MEDICAL.value: "Medical appointment",
    AbsenceReason.FAMILY.value: "Family matter",
    AbsenceReason.TRAVEL.value: "Travelling",
    AbsenceReason.OTHER.value: "Other",
}


def reason_label(code: str | None) -> str:
    """Human label of a reason code ("Other" when unknown)."""
    return ABSENCE_REASON_LABELS.get((code or "").upper(), "Other")


class AbsenceReportStatus(str, Enum):
    ACTIVE = "ACTIVE"
    WITHDRAWN = "WITHDRAWN"


class AbsenceReport(Base, TimestampMixin):
    """A parent's report that their child is away for a range of days."""

    __tablename__ = "absence_reports"
    __table_args__ = (
        Index("idx_absence_reports_tenant_student_start", "tenant_id", "student_id", "start_date"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False,
    )
    student_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("students.id", ondelete="CASCADE"), nullable=False,
    )
    reported_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    reason_code: Mapped[str] = mapped_column(String(20), nullable=False, default=AbsenceReason.OTHER.value)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=AbsenceReportStatus.ACTIVE.value,
    )
    withdrawn_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    @property
    def reason_label(self) -> str:
        return reason_label(self.reason_code)

    @property
    def is_active(self) -> bool:
        return self.status == AbsenceReportStatus.ACTIVE.value and self.deleted_at is None
