"""The 24-hour customer-service window (design §15.8).

Free-form messages (bot replies, corrections, apologies) may be sent only
within 24 h of the parent's **latest** inbound message from that number:
``closes_at = max(provider_ts) + 24 h``. Checked when the plan is committed
and again before every send attempt; Meta's 131047 is the backstop.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import WhatsAppInboundMessage
from app.services.wa_bot.timing import WINDOW_S

WINDOW = timedelta(seconds=WINDOW_S)


def phone_digits(phone: str | None) -> str:
    return "".join(ch for ch in str(phone or "") if ch.isdigit())


async def last_inbound_at(session: AsyncSession, phone: str) -> datetime | None:
    """Meta's timestamp of the newest inbound message from ``phone`` (our
    insert time when Meta sent none)."""
    digits = phone_digits(phone)
    if not digits:
        return None
    return (await session.execute(
        select(func.max(func.coalesce(
            WhatsAppInboundMessage.provider_ts, WhatsAppInboundMessage.created_at,
        ))).where(or_(
            WhatsAppInboundMessage.from_phone == digits,
            WhatsAppInboundMessage.from_phone == "+" + digits,
        ))
    )).scalar_one_or_none()


async def window_closes_at(session: AsyncSession, phone: str) -> datetime | None:
    """When the free-form window for ``phone`` closes, or None when the
    number never messaged us (no window at all)."""
    last = await last_inbound_at(session, phone)
    return None if last is None else last + WINDOW


def window_open(closes_at: datetime | None, now: datetime) -> bool:
    return closes_at is not None and now < closes_at
