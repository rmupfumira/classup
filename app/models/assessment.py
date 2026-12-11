"""Assessment series, subject structures, subject submissions and subject
comments (docs/assessment-reporting-design.md §4.1, phase 4).

A **series** ("End of Term 3 2026") groups one class exam per class of its
grade levels. The per-class result containers are the existing ``exams`` /
``exam_subjects`` / ``exam_results`` tables — they are the reporting
backbone whether or not the school uses the exam module (§4.1a).

A **subject structure** says how a subject is assessed for one grade in one
series: its components (papers, practical, coursework …) and how they add
up. Each class exam's ``exam_subjects`` are materialised from it.

A **subject submission** is the subject teacher's hand-in of one subject of
one class exam: DRAFT → SUBMITTED → ACCEPTED, or RETURNED to the teacher.

A **subject comment** is the subject teacher's comment on one learner's
subject in one class exam.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TenantScopedModel, TimestampMixin

SERIES_KINDS = ("END_OF_TERM", "MID_TERM", "CONTINUOUS")
SERIES_STATUSES = ("DRAFT", "OPEN", "CLOSED")
COMPONENT_KINDS = ("PAPER", "PRACTICAL", "COURSEWORK", "CA")
AGGREGATIONS = ("SUM", "WEIGHTED")
SUBMISSION_STATUSES = ("DRAFT", "SUBMITTED", "ACCEPTED", "RETURNED")


class AssessmentSeries(TenantScopedModel):
    __tablename__ = "assessment_series"
    __table_args__ = (
        Index(
            "uq_assessment_series_live", "tenant_id", "academic_year", "term", "name",
            unique=True, postgresql_where=text("deleted_at IS NULL"),
        ),
        CheckConstraint("term BETWEEN 1 AND 4", name="ck_assessment_series_term"),
        CheckConstraint(
            "kind IN ('END_OF_TERM','MID_TERM','CONTINUOUS')", name="ck_assessment_series_kind",
        ),
        CheckConstraint("status IN ('DRAFT','OPEN','CLOSED')", name="ck_assessment_series_status"),
    )

    name: Mapped[str] = mapped_column(String(200), nullable=False)
    academic_year: Mapped[str] = mapped_column(String(10), nullable=False)
    term: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(
        String(20), nullable=False, default="END_OF_TERM", server_default="END_OF_TERM",
    )
    # Grade levels the series covers (ids of grade_levels of this school).
    grade_level_ids: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"),
    )
    counts_for_report: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true"),
    )
    status: Mapped[str] = mapped_column(
        String(10), nullable=False, default="DRAFT", server_default="DRAFT",
    )
    marks_open_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    submission_deadline: Mapped[date | None] = mapped_column(Date, nullable=True)
    term_ends_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )


class SubjectStructure(TenantScopedModel):
    """How one subject is assessed for one grade in one series.

    ``components`` = ``[{name, kind, possible, weight}]`` (weight relative;
    with SUM it is ignored and the possible marks decide)."""

    __tablename__ = "subject_structures"
    __table_args__ = (
        Index(
            "uq_subject_structures_live", "series_id", "grade_level_id", "subject_id",
            unique=True, postgresql_where=text("deleted_at IS NULL"),
        ),
        CheckConstraint("aggregation IN ('SUM','WEIGHTED')", name="ck_subject_structures_aggregation"),
    )

    series_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("assessment_series.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    grade_level_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("grade_levels.id", ondelete="CASCADE"), nullable=False,
    )
    subject_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("subjects.id", ondelete="CASCADE"), nullable=False,
    )
    components: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"),
    )
    aggregation: Mapped[str] = mapped_column(
        String(10), nullable=False, default="SUM", server_default="SUM",
    )


class SubjectSubmission(Base, TimestampMixin):
    __tablename__ = "subject_submissions"
    __table_args__ = (
        UniqueConstraint("exam_id", "subject_id", name="uq_subject_submissions_exam_subject"),
        CheckConstraint(
            "status IN ('DRAFT','SUBMITTED','ACCEPTED','RETURNED')",
            name="ck_subject_submissions_status",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True,
    )
    exam_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("exams.id", ondelete="CASCADE"), nullable=False, index=True,
    )
    subject_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("subjects.id", ondelete="CASCADE"), nullable=False,
    )
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="DRAFT", server_default="DRAFT")
    submitted_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decided_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    return_reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class SubjectComment(Base, TimestampMixin):
    __tablename__ = "subject_comments"
    __table_args__ = (
        UniqueConstraint(
            "exam_id", "student_id", "subject_id", name="uq_subject_comments_exam_student_subject",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True,
    )
    exam_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("exams.id", ondelete="CASCADE"), nullable=False, index=True,
    )
    student_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("students.id", ondelete="CASCADE"), nullable=False,
    )
    subject_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("subjects.id", ondelete="CASCADE"), nullable=False,
    )
    body: Mapped[str] = mapped_column(Text, nullable=False)
    author_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )


RANKING_SCOPES = ("CLASS", "GRADE")
RANKING_KINDS = ("PROVISIONAL", "FINAL")


class RankingRun(Base):
    """One computation of positions for a class or a grade of a series
    (design §5): the policy used, a hash of the inputs and every learner's
    basis / position / population, so a position can be explained and
    recomputed. Append-only; the newest run of a scope + kind is current."""
    __tablename__ = "ranking_runs"
    __table_args__ = (
        CheckConstraint("scope IN ('CLASS','GRADE')", name="ck_ranking_runs_scope"),
        CheckConstraint("kind IN ('PROVISIONAL','FINAL')", name="ck_ranking_runs_kind"),
        Index("ix_ranking_runs_series_scope", "series_id", "scope", "kind", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True,
    )
    series_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("assessment_series.id", ondelete="CASCADE"), nullable=False,
    )
    scope: Mapped[str] = mapped_column(String(10), nullable=False)
    kind: Mapped[str] = mapped_column(String(12), nullable=False)
    class_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("school_classes.id", ondelete="SET NULL"), nullable=True,
    )
    grade_level_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("grade_levels.id", ondelete="SET NULL"), nullable=True,
    )
    policy: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    inputs_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    results: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"),
        default=lambda: datetime.now(timezone.utc),
    )

