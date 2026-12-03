"""Durable per-parent WhatsApp conversation state (design §11.3).

Active child, pending clarification and contact-flow state, one row per
``(tenant_id, user_id)``. Tenant-safe by construction: composite foreign
keys to ``users (tenant_id, id)`` and ``students (tenant_id, id)`` make it
impossible to store a user or child from another school.

The child foreign key is ``ON DELETE SET NULL (active_child_id)`` in the
database (Postgres 15+ column list: only the child is nulled, never
``tenant_id``). SQLAlchemy cannot express that clause, so the model
declares the constraint without an ON DELETE action; the migration
(``20261203_000103``) owns the real DDL. Soft deletes don't fire foreign
keys, so per-turn rebuild from live links stays the ownership check.

Updates are optimistic (``version``) and written in the fenced plan commit.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class WhatsAppConversation(Base):
    __tablename__ = "whatsapp_conversations"
    __table_args__ = (
        UniqueConstraint("tenant_id", "user_id", name="uq_wa_conv_tenant_user"),
        ForeignKeyConstraint(
            ["tenant_id", "user_id"], ["users.tenant_id", "users.id"],
            name="fk_wa_conv_user", ondelete="CASCADE",
        ),
        # Real DDL: ON DELETE SET NULL (active_child_id) — see module docstring.
        ForeignKeyConstraint(
            ["tenant_id", "active_child_id"], ["students.tenant_id", "students.id"],
            name="fk_wa_conv_child",
        ),
        Index("ix_wa_conv_updated", "updated_at"),
        Index(
            "ix_wa_conv_child", "tenant_id", "active_child_id",
            postgresql_where=text("active_child_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    active_child_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # {kind, options:[{handle, student_id}], request_text_ref, created_at}
    pending: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    pending_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Contact-the-school flow state (file ids, topic, draft).
    flow: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    flow_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False,
        default=lambda: datetime.now(UTC), server_default=text("now()"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False,
        default=lambda: datetime.now(UTC), server_default=text("now()"),
        onupdate=lambda: datetime.now(UTC),
    )
