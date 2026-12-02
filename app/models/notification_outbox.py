"""Transactional outbox for parent notifications sent through providers.

A row is written in the same transaction as the change it reports (an
attendance event today), so a notification exists only for committed
work. The ``notification_outbox`` job sends due rows after commit, with
retries; providers are never called while a database transaction is open.

Delivery is at-least-once: a worker that dies after the provider accepted
a message but before the row was marked SENT re-sends it once its claim
expires. ``sent_at`` means the provider accepted the message, not that it
was delivered.
"""

import uuid
from datetime import datetime
from enum import Enum

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import BaseModel


class OutboxChannel(str, Enum):
    EMAIL = "EMAIL"
    WHATSAPP = "WHATSAPP"


class OutboxStatus(str, Enum):
    PENDING = "PENDING"    # waiting for its first or next attempt
    SENDING = "SENDING"    # claimed by a worker until ``locked_until``
    SENT = "SENT"          # the provider accepted it
    SKIPPED = "SKIPPED"    # nothing to send (opted out, no phone, channel off)
    FAILED = "FAILED"      # permanent error (bad address, template rejected)
    DEAD = "DEAD"          # retryable errors until max attempts ran out


class NotificationOutbox(BaseModel):
    __tablename__ = "notification_outbox"
    __table_args__ = (
        UniqueConstraint("tenant_id", "dedupe_key", name="uq_notification_outbox_dedupe"),
        Index(
            "idx_notification_outbox_due", "channel", "next_attempt_at",
            postgresql_where=text("status IN ('PENDING', 'SENDING')"),
        ),
        Index("idx_notification_outbox_source", "source_type", "source_id"),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True,
    )
    channel: Mapped[str] = mapped_column(String(20), nullable=False)
    kind: Mapped[str] = mapped_column(String(40), nullable=False)  # attendance_alert | attendance_pickup
    recipient_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=True,
    )
    # What caused it (attendance_event id) and the one-per-event/channel/
    # recipient key that stops duplicates at the database.
    source_type: Mapped[str] = mapped_column(String(40), nullable=False)
    source_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    dedupe_key: Mapped[str] = mapped_column(String(200), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)

    status: Mapped[str] = mapped_column(String(20), nullable=False, default=OutboxStatus.PENDING.value)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"),
    )
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    provider_message_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Set only by a provider delivery receipt; none is wired up yet.
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
