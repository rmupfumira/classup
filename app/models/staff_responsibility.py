"""School-level staff responsibilities (head, deputy head).

docs/assessment-reporting-design.md §3 (owner decision D2, 2026-12-11).
A responsibility is held by a staff user of the school; it is not a role:
a teacher who is the deputy head stays a TEACHER everywhere else and only
gains the head's report review / approval / publication rights. School
admins may always act as head as well.

Campuses are on hold (2026-12-11): when they come, a nullable campus key
joins this table and ``assessment_access.is_head`` scopes by it.
"""

from __future__ import annotations

import uuid
from enum import Enum

from sqlalchemy import CheckConstraint, ForeignKey, Index, String, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import TenantScopedModel


class Responsibility(str, Enum):
    HEAD = "HEAD"
    DEPUTY_HEAD = "DEPUTY_HEAD"


RESPONSIBILITIES = [r.value for r in Responsibility]


class StaffResponsibility(TenantScopedModel):
    __tablename__ = "staff_responsibilities"
    __table_args__ = (
        Index(
            "uq_staff_responsibilities_live", "tenant_id", "user_id", "responsibility",
            unique=True, postgresql_where=text("deleted_at IS NULL"),
        ),
        CheckConstraint(
            "responsibility IN ('HEAD','DEPUTY_HEAD')", name="ck_staff_responsibilities_kind",
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True,
    )
    responsibility: Mapped[str] = mapped_column(String(20), nullable=False)
    assigned_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )

    user = relationship("User", foreign_keys=[user_id], lazy="selectin")
