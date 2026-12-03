"""One row per send attempt of an outbound part (design §15.4–15.5).

The row is committed *before* the HTTP call to Meta, so an attempt whose
outcome was never persisted (crash, timeout) is still known. ``attempt_id``
is sent as ``biz_opaque_callback_data`` and comes back on every receipt, so
receipts can be matched to the attempt even when the wamid never reached
the database. It carries no PII.

Platform table (no ``tenant_id``): the part row carries the tenant.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class AttemptOutcome(StrEnum):
    PENDING = "PENDING"        # row written, call not finished
    ACCEPTED = "ACCEPTED"      # 200 with a wamid
    NOT_SENT = "NOT_SENT"      # request never reached Meta / not accepted (429)
    REJECTED = "REJECTED"      # permanent 4xx
    AMBIGUOUS = "AMBIGUOUS"    # may or may not have been sent


class WhatsAppOutboundAttempt(Base):
    __tablename__ = "whatsapp_outbound_attempts"
    __table_args__ = (
        UniqueConstraint("attempt_id", name="uq_wa_attempt_attempt_id"),
        UniqueConstraint("part_id", "attempt_no", name="uq_wa_attempt_part_no"),
        Index("ix_wa_attempt_meta_id", "meta_message_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    part_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("whatsapp_outbound_messages.id", ondelete="CASCADE"),
        nullable=False,
    )
    attempt_no: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    # Sent as biz_opaque_callback_data.
    attempt_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, default=uuid.uuid4
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False,
        default=lambda: datetime.now(UTC), server_default=text("now()"),
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    outcome: Mapped[str] = mapped_column(
        String(12), nullable=False,
        default=AttemptOutcome.PENDING.value, server_default=AttemptOutcome.PENDING.value,
    )
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_class: Mapped[str | None] = mapped_column(String(32), nullable=True)
    meta_message_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # Uploaded media id, reused by later attempts while valid.
    media_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # A receipt proved this attempt was delivered after a later retry was sent.
    duplicate_confirmed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
