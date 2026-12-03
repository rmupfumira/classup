"""Meta delivery receipts (``statuses`` webhook payloads), one row each.

Receipts arrive out of order and may precede our own wamid commit, so they
are stored verbatim and matched to attempts/parts afterwards (by
``attempt_id`` from ``biz_opaque_callback_data``, else by wamid). The
part's ``delivery_status`` is *derived* from all its events (design §15.6).
Unmatched rows wait here for matching (10 min), then stay 7 days for
diagnosis. No PII beyond ids; error titles are Meta's generic strings.

Platform table (no ``tenant_id``).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class WhatsAppDeliveryEvent(Base):
    __tablename__ = "whatsapp_delivery_events"
    __table_args__ = (
        # Meta retries status webhooks; the same receipt is stored once.
        # NULLS NOT DISTINCT so a receipt without a timestamp dedupes too.
        UniqueConstraint(
            "meta_message_id", "status", "meta_timestamp",
            name="uq_wa_delivery_event",
            postgresql_nulls_not_distinct=True,
        ),
        Index("ix_wa_delivery_event_attempt", "attempt_id"),
        Index("ix_wa_delivery_event_part", "part_id"),
        Index(
            "ix_wa_delivery_event_unmatched",
            "received_at",
            postgresql_where=text("part_id IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    meta_message_id: Mapped[str] = mapped_column(String(128), nullable=False)
    # From biz_opaque_callback_data, when Meta echoes it.
    attempt_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # Verbatim from Meta: sent | delivered | read | failed | (future values).
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    meta_timestamp: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_title: Mapped[str | None] = mapped_column(String(200), nullable=True)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False,
        default=lambda: datetime.now(UTC), server_default=text("now()"),
    )
    part_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("whatsapp_outbound_messages.id", ondelete="SET NULL"),
        nullable=True,
    )
    matched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
