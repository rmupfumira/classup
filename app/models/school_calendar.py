"""School calendar items, automations and automation runs.

Design: docs/school-calendar-automation-design.md.

* ``calendar_items`` — dates a school keeps itself, beside its terms:
  holidays and closures, exam / assessment weeks, registration periods,
  fee deadlines, meetings and other milestones. Calendar FACTS.
* ``automations`` — what a school wants to happen around a milestone
  ("14 days before each term ends, create next term's invoices").
  Trigger = lifecycle event + offset in days + local time of day.
* ``automation_runs`` — one durable row per (automation, occurrence):
  the plan, the claim, the result. ``UNIQUE(automation_id,
  occurrence_key)`` is what makes an automation run at most once per
  milestone, whatever the worker does.

All three are tenant-scoped with row-level security.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from enum import Enum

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

from app.models.base import BaseModel, TenantScopedModel


class CalendarItemKind(str, Enum):
    HOLIDAY = "HOLIDAY"                      # school closed (break, closure, extra holiday)
    EXAM_PERIOD = "EXAM_PERIOD"
    ASSESSMENT_PERIOD = "ASSESSMENT_PERIOD"
    REGISTRATION = "REGISTRATION"            # registration / enrolment window
    FEE_DEADLINE = "FEE_DEADLINE"
    MEETING = "MEETING"                      # parent meetings, staff days
    EVENT = "EVENT"                          # sports day, concert, outing
    OTHER = "OTHER"


ITEM_KINDS = [k.value for k in CalendarItemKind]


class CalendarItem(TenantScopedModel):
    """One dated item on a school's calendar (inclusive dates)."""

    __tablename__ = "calendar_items"
    __table_args__ = (
        Index("ix_calendar_items_tenant_start", "tenant_id", "start_date",
              postgresql_where=text("deleted_at IS NULL")),
        CheckConstraint("end_date >= start_date", name="ck_calendar_items_dates"),
    )

    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    title: Mapped[str] = mapped_column(String(160), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    # A holiday / closure: no school on these weekdays (attendance,
    # absence reports and the parent calendar treat them as days off).
    closes_school: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    visible_to_parents: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    # {} = whole school; {"grade_level_ids": [...], "class_ids": [...]}.
    # Left open for a campus key (owner decision 2026-12-11, campuses on hold).
    scope: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )

    def __repr__(self) -> str:
        return f"<CalendarItem {self.kind} {self.start_date}..{self.end_date}>"


class AutomationStatus(str, Enum):
    DRAFT = "DRAFT"
    ACTIVE = "ACTIVE"
    PAUSED = "PAUSED"
    ARCHIVED = "ARCHIVED"


class Automation(TenantScopedModel):
    """A school's rule: when <event> (+/- offset days, at local time),
    if <conditions>, do <action> for <scope / audience>."""

    __tablename__ = "automations"
    __table_args__ = (
        Index("ix_automations_tenant_status", "tenant_id", "status",
              postgresql_where=text("deleted_at IS NULL")),
        CheckConstraint("status IN ('DRAFT','ACTIVE','PAUSED','ARCHIVED')",
                        name="ck_automations_status"),
        CheckConstraint("offset_days BETWEEN -180 AND 180", name="ck_automations_offset"),
    )

    name: Mapped[str] = mapped_column(String(160), nullable=False)
    trigger_event: Mapped[str] = mapped_column(String(40), nullable=False)
    offset_days: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    run_at_local: Mapped[str] = mapped_column(String(5), nullable=False, server_default="07:00")
    # Which milestones of that event type: {} = all; {"term_numbers": [3]},
    # {"item_kinds": ["EXAM_PERIOD"]}.
    milestone_filter: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    conditions: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    scope: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    audience: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    action: Mapped[str] = mapped_column(String(60), nullable=False)
    params: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    status: Mapped[str] = mapped_column(String(12), nullable=False, server_default="DRAFT")
    template_key: Mapped[str | None] = mapped_column(String(60), nullable=True)
    # When it was (last) switched on: occurrences due before this are never
    # planned, so activating an automation can't fire for a date already past.
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )

    def __repr__(self) -> str:
        return f"<Automation {self.name!r} {self.trigger_event}{self.offset_days:+d} {self.action} {self.status}>"


class RunStatus(str, Enum):
    PLANNED = "PLANNED"
    RUNNING = "RUNNING"
    RETRY_WAIT = "RETRY_WAIT"
    SUCCEEDED = "SUCCEEDED"
    PARTIAL = "PARTIAL"        # some targets failed; a retry does the rest
    SKIPPED = "SKIPPED"        # a condition was false at run time
    FAILED = "FAILED"          # attempts exhausted / permanent error
    CANCELLED = "CANCELLED"    # milestone gone, automation paused / archived, or skipped by an admin
    MISSED = "MISSED"          # past its late limit (e.g. worker down); can be run by hand


OPEN_STATUSES = ("PLANNED", "RETRY_WAIT", "RUNNING")
DONE_STATUSES = ("SUCCEEDED", "PARTIAL", "SKIPPED", "FAILED", "CANCELLED", "MISSED")


class AutomationRun(BaseModel):
    """One planned / executed occurrence of an automation."""

    __tablename__ = "automation_runs"
    __table_args__ = (
        UniqueConstraint("automation_id", "occurrence_key", name="uq_automation_runs_occurrence"),
        Index("ix_automation_runs_due", "due_at",
              postgresql_where=text("status IN ('PLANNED','RETRY_WAIT')")),
        Index("ix_automation_runs_running", "lease_until",
              postgresql_where=text("status = 'RUNNING'")),
        Index("ix_automation_runs_tenant", "tenant_id", "status", "due_at"),
        CheckConstraint(
            "status IN ('PLANNED','RUNNING','RETRY_WAIT','SUCCEEDED','PARTIAL',"
            "'SKIPPED','FAILED','CANCELLED','MISSED')",
            name="ck_automation_runs_status",
        ),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False,
    )
    automation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("automations.id", ondelete="CASCADE"), nullable=False,
    )
    occurrence_key: Mapped[str] = mapped_column(String(160), nullable=False)
    milestone_key: Mapped[str] = mapped_column(String(120), nullable=False)
    # The milestone as planned (title, dates) — what the admin saw.
    milestone_snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    late_limit_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(12), nullable=False, server_default="PLANNED")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    result: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Who started it: None = the schedule; a user id = "Run now" / retry.
    triggered_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    note: Mapped[str | None] = mapped_column(String(300), nullable=True)

    def __repr__(self) -> str:
        return f"<AutomationRun {self.occurrence_key} {self.status}>"
