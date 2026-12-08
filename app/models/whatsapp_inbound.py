"""Inbound WhatsApp message log.

Every message Meta delivers to /api/v1/whatsapp/webhook is stored here so the
super admin can watch messages arriving live and confirm the pipeline works
end-to-end. Also handy diagnostic history when a user reports "I sent a
message but nothing happened."

Not tenant-scoped (tenant_id is nullable) because we only know which tenant
a message belongs to after resolving the sender's phone → user → user.tenant.
Unknown senders still get logged (with a null tenant_id + null matched_user_id).

With the orchestrator pipeline (``WA_PIPELINE_V2``) the row is also the
work item: ``status`` walks RECEIVED → PROCESSING → DONE / SKIPPED /
RETRY_WAIT / DEAD under a fenced claim (``claim_version`` is the fencing
token, ``claim_id`` names one attempt, ``lease_until`` bounds ownership).
Only the oldest unfinished message per sender, by
``(provider_ts, created_at, id)``, can be claimed. ``processed_at`` is
still set on entry to a terminal state. See
docs/whatsapp-ai-orchestrator-design.md §14.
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


class InboundStatus(StrEnum):
    """Processing state of an inbound message (design §14.1)."""

    RECEIVED = "RECEIVED"
    PROCESSING = "PROCESSING"
    RETRY_WAIT = "RETRY_WAIT"
    DONE = "DONE"
    SKIPPED = "SKIPPED"
    DEAD = "DEAD"


# Statuses that still need work; the partial indexes below cover them.
INBOUND_PENDING_STATUSES: tuple[str, ...] = (
    InboundStatus.RECEIVED.value,
    InboundStatus.PROCESSING.value,
    InboundStatus.RETRY_WAIT.value,
)
_PENDING_SQL = "status IN ('RECEIVED', 'PROCESSING', 'RETRY_WAIT')"


class WhatsAppInboundMessage(Base):
    """One row per inbound WhatsApp message from Meta's webhook."""

    __tablename__ = "whatsapp_inbound_messages"
    __table_args__ = (
        # Meta occasionally retries a webhook — the meta_message_id is stable,
        # so a UNIQUE index gives us free dedup at the DB layer.
        Index(
            "uq_whatsapp_inbound_meta_message_id",
            "meta_message_id",
            unique=True,
            postgresql_where="meta_message_id IS NOT NULL",
        ),
        Index("idx_whatsapp_inbound_created_at", "created_at"),
        Index("idx_whatsapp_inbound_from_phone", "from_phone"),
        # Super admin conversations: one school's threads, by phone.
        Index("ix_wa_inbound_tenant_phone_created", "tenant_id", "from_phone", "created_at"),
        # Head-of-line claim: the oldest unfinished message per sender.
        Index(
            "ix_wa_inbound_pending_sender",
            "from_phone", "provider_ts", "created_at", "id",
            postgresql_where=text(_PENDING_SQL),
        ),
        # Oldest-pending metric.
        Index(
            "ix_wa_inbound_pending_age",
            "created_at",
            postgresql_where=text(_PENDING_SQL),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )

    # Nullable — we set this once we've matched the sender to a user, since
    # users are tenant-scoped. Unknown senders never get a tenant.
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="SET NULL"),
        nullable=True,
    )
    matched_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    # Always populated by Meta
    from_phone: Mapped[str] = mapped_column(String(32), nullable=False)
    message_type: Mapped[str] = mapped_column(String(30), nullable=False)  # text|button|interactive|image|...
    text: Mapped[str | None] = mapped_column(Text, nullable=True)
    meta_message_id: Mapped[str | None] = mapped_column(String(128), nullable=True)

    # The full webhook body (or the message chunk) for debugging. Kept as
    # JSONB so we can query into it later if we ever need to.
    raw_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)

    # Auto-reply status — for the POC, we always try. Later this holds
    # bot-flow state or "not applicable" for interactive flows.
    auto_replied: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    auto_reply_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Set when the worker claims the row (``whatsapp_inbound`` job). The
    # webhook only stores + queues; a row with processed_at set is never
    # handled again, so Meta retries and duplicate jobs reply once.
    processed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # --- Work-queue state (orchestrator pipeline, design §14) ---
    status: Mapped[str] = mapped_column(
        String(12), nullable=False,
        default=InboundStatus.RECEIVED.value, server_default=InboundStatus.RECEIVED.value,
    )
    # Fencing token: +1 on every claim. Later writes by a turn are
    # conditional on the claim they hold.
    claim_version: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    claim_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=0, server_default="0"
    )
    next_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_error_class: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Meta's message timestamp (sender order); falls back to created_at.
    provider_ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
