"""Dead-letter store for background jobs (F-21).

One row per job that kept failing after its retries: a queued
(``@background``) job's final failure, a scheduled job's per-school
failure, or a scheduled job that crashed outright. Platform-wide (super
admin view at /admin/jobs), so not tenant-scoped; ``tenant_id`` says which
school the failure belongs to when there is one.

A repeat failure of the same job + kwargs + school while a row is still
open bumps ``failure_count`` on that row instead of adding a new one.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import BaseModel


class JobDeadLetter(BaseModel):
    __tablename__ = "job_dead_letters"

    job_name: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    # BACKGROUND | SCHEDULED
    kind: Mapped[str] = mapped_column(String(20), nullable=False, default="BACKGROUND")
    kwargs: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="SET NULL"),
        nullable=True, index=True,
    )
    # Exception type + message (truncated).
    error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # Attempts made in the last failing run (retries included).
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # How many runs ended here while the row was open.
    failure_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    first_failed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_failed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Set when a super admin re-runs or dismisses the row.
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # RERUN | DISMISSED
    resolution: Mapped[str | None] = mapped_column(String(20), nullable=True)
    resolved_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    rerun_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
