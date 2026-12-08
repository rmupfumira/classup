"""Outbound WhatsApp message log — one row per send.

Every WhatsApp message the app sends lands here so a super admin can
reconstruct the full conversation with any parent — paired with
``whatsapp_inbound_messages`` on the same phone number.

Written from two call sites:
- ``app/api/v1/whatsapp.py`` — bot replies to a parent's inbound.
  ``inbound_message_id`` is populated so the UI can show "in reply to".
- ``app/services/parent_notifier.py`` — admin-triggered sends
  (attendance alert, invoice sent, event reminder, etc.). No
  ``inbound_message_id``.

Not tenant-scoped (``tenant_id`` nullable) for symmetry with the
inbound table — an admin test send to an unrecognised number still
gets logged with tenant NULL.

With the orchestrator pipeline (``WA_PIPELINE_V2``) the table is also the
*part* table: a bot reply is planned as one or more parts (``part_seq``,
``kind``, ``payload``) in the fenced plan commit, then sent by the outbound
dispatcher. ``state`` is the send state (design §15.2); ``delivery_status``
is derived from Meta's receipts (§15.6). Legacy and template rows keep the
new columns null or defaulted (``state='ACCEPTED'``).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    SmallInteger,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class PartState(StrEnum):
    """Send state of an outbound part (design §15.2)."""

    PENDING = "PENDING"
    SENDING = "SENDING"
    RETRY_WAIT = "RETRY_WAIT"
    UNKNOWN = "UNKNOWN"
    ACCEPTED = "ACCEPTED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"


class DeliveryStatus(StrEnum):
    """Delivery status derived from receipts (design §15.6)."""

    NONE = "NONE"
    SENT = "SENT"
    DELIVERED = "DELIVERED"
    READ = "READ"
    FAILED = "FAILED"


# Send states that still need the dispatcher; the partial index covers them.
PART_OPEN_STATES: tuple[str, ...] = (
    PartState.PENDING.value,
    PartState.SENDING.value,
    PartState.RETRY_WAIT.value,
    PartState.UNKNOWN.value,
)
PART_TERMINAL_STATES: tuple[str, ...] = (
    PartState.ACCEPTED.value,
    PartState.FAILED.value,
    PartState.CANCELLED.value,
    PartState.EXPIRED.value,
)


class WhatsAppOutboundMessage(Base):
    """One row per outbound WhatsApp send (and per planned bot part)."""

    __tablename__ = "whatsapp_outbound_messages"
    __table_args__ = (
        Index(
            "idx_whatsapp_outbound_phone_created",
            "to_phone",
            "created_at",
        ),
        Index(
            "idx_whatsapp_outbound_tenant_created",
            "tenant_id",
            "created_at",
        ),
        Index(
            "idx_whatsapp_outbound_target_user",
            "target_user_id",
        ),
        # One part per (inbound, suffix): "in:<inbound_id>:<suffix>".
        Index(
            "uq_wa_outbound_dedupe",
            "dedupe_key",
            unique=True,
            postgresql_where=text("dedupe_key IS NOT NULL"),
        ),
        # Receipt matching by wamid.
        Index("ix_wa_outbound_meta_id", "meta_message_id"),
        # Super admin conversations: one school's threads, by phone.
        Index("ix_wa_outbound_tenant_phone_created", "tenant_id", "to_phone", "created_at"),
        # Per-sender ordering of parts still to send.
        Index(
            "ix_wa_outbound_pending",
            "to_phone", "created_at", "part_seq",
            postgresql_where=text(
                "state IN ('PENDING', 'SENDING', 'RETRY_WAIT', 'UNKNOWN')"
            ),
        ),
        Index(
            "ix_wa_outbound_inbound",
            "inbound_message_id",
            postgresql_where=text("inbound_message_id IS NOT NULL"),
        ),
        Index(
            "ix_wa_outbound_correction_of",
            "correction_of_part_id",
            postgresql_where=text("correction_of_part_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )

    tenant_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="SET NULL"),
        nullable=True,
    )
    target_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    to_phone: Mapped[str] = mapped_column(String(32), nullable=False)
    message_type: Mapped[str] = mapped_column(String(30), nullable=False)
    template_name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    body_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    meta_message_id: Mapped[str | None] = mapped_column(String(128), nullable=True)

    inbound_message_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("whatsapp_inbound_messages.id", ondelete="SET NULL"),
        nullable=True,
    )

    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    sent_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    # --- Part / delivery state (orchestrator pipeline, design §15) ---
    state: Mapped[str] = mapped_column(
        String(12), nullable=False,
        default=PartState.ACCEPTED.value, server_default=PartState.ACCEPTED.value,
    )
    delivery_status: Mapped[str] = mapped_column(
        String(10), nullable=False,
        default=DeliveryStatus.NONE.value, server_default=DeliveryStatus.NONE.value,
    )
    # A failed receipt coexists with delivered/read.
    status_conflict: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    part_seq: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    # text | interactive_buttons | interactive_list | document | image |
    # correction | apology
    kind: Mapped[str | None] = mapped_column(String(24), nullable=True)
    dedupe_key: Mapped[str | None] = mapped_column(String(160), nullable=True)
    # Rendered text/buttons, or a recipe (internal ids) for media.
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    duplicate_tolerant: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    # Window close or staleness limit, whichever is earlier.
    deliver_before: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Inbound claim_version of the turn that planned the part.
    planned_claim_version: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    claim_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=0, server_default="0"
    )
    next_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # End of the receipt wait after an ambiguous (UNKNOWN) outcome.
    reconcile_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    failure_reason: Mapped[str | None] = mapped_column(String(40), nullable=True)
    correction_of_part_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "whatsapp_outbound_messages.id", ondelete="SET NULL",
            name="fk_wa_outbound_correction_of",
        ),
        nullable=True,
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        onupdate=lambda: datetime.now(UTC),
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
