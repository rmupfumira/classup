"""Term report cards (docs/assessment-reporting-design.md §6, phase 6).

One ``report_cards`` row per learner × assessment series. Results are never
typed here: they are computed from ``exam_results`` (``assessment_results``)
until publication, when the whole card is frozen into
``published_snapshot`` and a ``report_card_versions`` row (version 1;
amendments add versions, phase 7).

Card lifecycle: IN_PROGRESS → CLASS_SUBMITTED → APPROVED → PUBLISHED, or
RETURNED (head → class teacher, with a note) → IN_PROGRESS on the next save.
An amendment (phase 7) sends a PUBLISHED card back to IN_PROGRESS with
``version`` ≥ 1: parents keep the last published snapshot until it is
published again as version n+1.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin

CARD_STATUSES = ("IN_PROGRESS", "CLASS_SUBMITTED", "RETURNED", "APPROVED", "PUBLISHED")


def _user_fk(nullable=True):
    return mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=nullable)


class ReportCard(Base, TimestampMixin):
    __tablename__ = "report_cards"
    __table_args__ = (
        UniqueConstraint("series_id", "student_id", name="uq_report_cards_series_student"),
        CheckConstraint(
            "status IN ('IN_PROGRESS','CLASS_SUBMITTED','RETURNED','APPROVED','PUBLISHED')",
            name="ck_report_cards_status",
        ),
        Index("ix_report_cards_exam_status", "exam_id", "status"),
        Index("ix_report_cards_student", "tenant_id", "student_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True,
    )
    series_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("assessment_series.id", ondelete="CASCADE"), nullable=False,
    )
    exam_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("exams.id", ondelete="CASCADE"), nullable=False,
    )
    class_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("school_classes.id", ondelete="CASCADE"), nullable=False,
    )
    student_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("students.id", ondelete="CASCADE"), nullable=False,
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="IN_PROGRESS",
                                        server_default="IN_PROGRESS")
    class_remark: Mapped[str | None] = mapped_column(Text, nullable=True)
    class_remark_by: Mapped[uuid.UUID | None] = _user_fk()
    class_remark_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    head_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    head_comment_by: Mapped[uuid.UUID | None] = _user_fk()
    head_comment_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    extras: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))
    exceptions: Mapped[list] = mapped_column(JSONB, nullable=False, default=list,
                                             server_default=text("'[]'::jsonb"))
    return_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    submitted_by: Mapped[uuid.UUID | None] = _user_fk()
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approved_by: Mapped[uuid.UUID | None] = _user_fk()
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    published_by: Mapped[uuid.UUID | None] = _user_fk()
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    published_snapshot: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    # Phase 7: an open amendment of a published card (cleared on republication).
    amendment_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    amended_by: Mapped[uuid.UUID | None] = _user_fk()
    amended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ReportCardVersion(Base):
    """A frozen copy of a published card; never changed."""
    __tablename__ = "report_card_versions"
    __table_args__ = (
        UniqueConstraint("report_card_id", "version", name="uq_report_card_versions_card_version"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True,
    )
    report_card_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("report_cards.id", ondelete="CASCADE"), nullable=False, index=True,
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[uuid.UUID | None] = _user_fk()
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"),
        default=lambda: datetime.now(timezone.utc),
    )
