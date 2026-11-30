"""Short-lived codes that prove a parent holds a WhatsApp number (F-02).

The parent asks for a code in Profile → WhatsApp → Connect, then sends
``LINK CLASSUP <code>`` from that number. The webhook finds the open
codes for the sending number and compares hashes; the plain code is
never stored. Single use, 15-minute life, burned after 5 wrong guesses.

The webhook looks codes up by ``phone_digits`` across tenants (it only
knows the sending number); every other query filters by ``tenant_id``.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class WhatsAppLinkCode(Base):
    """One code a parent asked for to connect a WhatsApp number."""

    __tablename__ = "whatsapp_link_codes"
    __table_args__ = (
        Index(
            "idx_whatsapp_link_codes_phone_open",
            "phone_digits",
            postgresql_where=text("used_at IS NULL"),
        ),
        Index("idx_whatsapp_link_codes_user_created", "user_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4,
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    # E.164 digits (no "+") of the number the parent typed. The code only
    # works when it arrives from exactly this number.
    phone_digits: Mapped[str] = mapped_column(String(20), nullable=False)
    # HMAC-SHA256 hex of (user, number, code) keyed with APP_SECRET_KEY.
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failed_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=text("now()"),
    )
