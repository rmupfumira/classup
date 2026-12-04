"""One row per inbound attempt that reached the fenced plan commit.

Records *what the bot decided to say* (``outcome`` + ``reason``), with the
turn's metrics, separately from the inbound processing status and from
delivery (``delivery_summary``, kept up to date by the outbound
dispatcher). See design §14.6 and §19.

``tenant_id`` is nullable (unknown senders still get a turn). Written by
the platform pipeline under ``rls_bypass``; it carries the
``tenant_isolation`` policy like the inbound and outbound logs.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class TurnOutcome(StrEnum):
    REPLIED_AI = "REPLIED_AI"
    REPLIED_MENU = "REPLIED_MENU"
    REPLIED_FLOW = "REPLIED_FLOW"
    FALLBACK_MENU = "FALLBACK_MENU"
    NO_REPLY = "NO_REPLY"
    FAILED = "FAILED"


class DeliverySummary(StrEnum):
    PENDING = "PENDING"
    COMPLETE = "COMPLETE"
    PARTIAL = "PARTIAL"
    UNDELIVERED = "UNDELIVERED"
    UNCERTAIN = "UNCERTAIN"
    NONE = "NONE"          # nothing to deliver (NO_REPLY)


class WhatsAppBotTurn(Base):
    __tablename__ = "whatsapp_bot_turns"
    __table_args__ = (
        Index("ix_wa_turn_inbound", "inbound_message_id"),
        Index("ix_wa_turn_tenant_created", "tenant_id", "created_at"),
        Index("ix_wa_turn_created", "created_at"),
        # One parent's history, newest first (migration 20261205_000201).
        Index("ix_wa_turns_tenant_user_created", "tenant_id", "user_id",
              text("created_at DESC")),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    inbound_message_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("whatsapp_inbound_messages.id", ondelete="SET NULL"),
        nullable=True,
    )
    claim_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, unique=True)
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=True,
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    mode: Mapped[str | None] = mapped_column(String(16), nullable=True)
    route: Mapped[str | None] = mapped_column(String(16), nullable=True)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(40), nullable=True)
    delivery_summary: Mapped[str] = mapped_column(
        String(12), nullable=False,
        default=DeliverySummary.PENDING.value, server_default=DeliverySummary.PENDING.value,
    )
    intents: Mapped[list[Any]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    model: Mapped[str | None] = mapped_column(String(80), nullable=True)
    iterations: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    cache_read_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    capability_calls: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    capability_errors: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    respond_rejections: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    prose_check_failed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    knowledge_hits: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    knowledge_no_answer: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    queue_lag_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    llm_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    capabilities_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    prompt_version: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # Knowledge versions/sections this turn's reply drew on (design §8.3):
    # [{document_id, version_id, version_no, section_id, page_start,
    #   page_end, retrieval, score}]. No text.
    citations: Mapped[list[Any]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    # DATA / KNOWLEDGE / MIXED / CONVERSATIONAL / NO_ANSWER (populated by P1).
    answer_mode: Mapped[str | None] = mapped_column(String(16), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False,
        default=lambda: datetime.now(UTC), server_default=text("now()"),
    )
