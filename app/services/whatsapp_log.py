"""Outbound WhatsApp persistence helper.

Two callers use this:
- ``app/api/v1/whatsapp.py`` — bot reply funnel (``_send_reply``).
- ``app/services/parent_notifier.py`` — admin-triggered notification
  dispatcher (``_send_template``).

Between them we cover every send that constitutes a "message the
parent sees" — attendance alerts, invoices, event reminders, and
the bot's inbound-reply chain. Ops sends like the super admin
test-send are intentionally not logged (they never reach real
parents through the app's conversation flow).

With the orchestrator pipeline (``WA_PIPELINE_V2``) bot replies are no
longer logged here: they are planned as part rows
(``wa_bot.outbound.parts``) and the outbound dispatcher keeps their send
state, attempts and delivery status. ``record_outbound`` remains the log
for the legacy reply path and for template notifications, and
``purge_delivery_records`` covers the delivery records' retention.

The helper is best-effort: a persistence failure NEVER blocks or
propagates back to the caller. Failing loudly on a DB write from
inside a fire-and-forget notification path would poison the
notification's own error handling — the caller doesn't want to
know.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models import WhatsAppOutboundMessage
from app.models.whatsapp_outbound import PartState
from app.services.whatsapp_service import mask_phone

logger = logging.getLogger(__name__)


def _extract_meta_message_id(response: dict | None) -> str | None:
    """Meta's send response shape is ``{messages: [{id: '...'}]}``."""
    if not response:
        return None
    try:
        messages = response.get("messages") or []
        if messages and isinstance(messages, list):
            return (messages[0] or {}).get("id")
    except (AttributeError, IndexError, TypeError):
        pass
    return None


async def record_outbound(
    db: AsyncSession,
    *,
    to_phone: str,
    message_type: str,
    body_text: str | None,
    template_name: str | None = None,
    tenant_id: uuid.UUID | None = None,
    target_user_id: uuid.UUID | None = None,
    inbound_message_id: uuid.UUID | None = None,
    sent_by_user_id: uuid.UUID | None = None,
    response: dict | None = None,
    error: str | None = None,
) -> None:
    """Insert one outbound row. Never raises.

    ``response`` is the raw dict Meta returns from a successful send —
    we extract ``meta_message_id`` from it. Pass ``response=None`` +
    ``error="..."`` for a failed send so the row still lands (so
    admins can see WHY a message never went out).
    """
    try:
        meta_message_id = _extract_meta_message_id(response)
        db.add(WhatsAppOutboundMessage(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            target_user_id=target_user_id,
            to_phone=(to_phone or "").lstrip("+"),
            message_type=message_type,
            template_name=template_name,
            body_text=(body_text or "")[:8000] if body_text else None,
            meta_message_id=meta_message_id,
            inbound_message_id=inbound_message_id,
            error=(error or None) if error else None,
            sent_by_user_id=sent_by_user_id,
            # Send state (same rule as the migration backfill): a logged
            # send with an error and no wamid never reached Meta's queue.
            state=(PartState.FAILED.value if error and not meta_message_id
                   else PartState.ACCEPTED.value),
        ))
        # No flush() here — let the caller's own commit/flush push
        # the row. Awaiting a flush from inside a fire-and-forget
        # helper can hang when the caller's session is mid-transaction
        # or being rolled back (which happens in test fixtures that
        # use nested SAVEPOINTs).
    except Exception:
        # Best-effort — this hook must not disturb the send flow.
        logger.exception(
            "Failed to persist outbound WhatsApp log for %s (type=%s, template=%s)",
            mask_phone(to_phone), message_type, template_name,
        )


def summarise_reply(reply: Any) -> tuple[str, str | None]:
    """Turn a Reply-shaped bot response into (message_type, body_text).

    Handles the reply types the bot returns:
    - ``TextReply`` — text
    - ``ButtonReply`` — interactive_buttons (body + button labels)
    - ``ListReply`` — interactive_list (body + row titles)
    - ``MultiReply`` — first sub-reply's summary; downstream calls
      capture each part separately

    Unknown shapes fall back to ``("text", str(reply))``.
    """
    # Introspect by attribute rather than isinstance so this helper
    # doesn't have to import every reply dataclass and create a
    # circular dep with whatsapp_bot.
    text = getattr(reply, "body", None) or getattr(reply, "text", None) or ""
    buttons = getattr(reply, "buttons", None)
    rows = getattr(reply, "sections", None)
    if buttons:
        titles = ", ".join(b.get("title", "") for b in buttons)
        return "interactive_buttons", f"{text}\n[buttons: {titles}]".strip()
    if rows:
        titles: list[str] = []
        for sec in rows:
            for r in sec.get("rows", []) or []:
                titles.append(r.get("title", ""))
        return "interactive_list", f"{text}\n[list: {', '.join(titles)}]".strip()
    return "text", text or None


# ---------------------------------------------------------------------------
# Retention (F-15 / assessment F-08)
# ---------------------------------------------------------------------------

DEFAULT_RETENTION_DAYS = 180
MIN_RETENTION_DAYS = 7


def retention_days() -> int:
    """Days WhatsApp message logs are kept: ``WHATSAPP_RETENTION_DAYS``
    (default 180, never below 7)."""
    import os

    try:
        days = int(os.environ.get("WHATSAPP_RETENTION_DAYS") or DEFAULT_RETENTION_DAYS)
    except ValueError:
        logger.warning("WHATSAPP_RETENTION_DAYS is not a number; using %d", DEFAULT_RETENTION_DAYS)
        days = DEFAULT_RETENTION_DAYS
    return max(days, MIN_RETENTION_DAYS)


async def purge_old_messages(
    db: AsyncSession, *, days: int, now=None,
) -> dict[str, int]:
    """Delete inbound + outbound WhatsApp rows (phone numbers, message
    text, raw Meta payloads, outbound bodies) older than ``days``.
    Rows younger than that are never touched; running it twice changes
    nothing the second time. The caller commits."""
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import delete

    from app.models import WhatsAppInboundMessage

    days = max(int(days), MIN_RETENTION_DAYS)
    cutoff = (now or datetime.now(UTC)) - timedelta(days=days)
    outbound = await db.execute(
        delete(WhatsAppOutboundMessage)
        .where(WhatsAppOutboundMessage.created_at < cutoff)
        .execution_options(synchronize_session=False)
    )
    inbound = await db.execute(
        delete(WhatsAppInboundMessage)
        .where(WhatsAppInboundMessage.created_at < cutoff)
        .execution_options(synchronize_session=False)
    )
    stats = {"inbound": inbound.rowcount or 0, "outbound": outbound.rowcount or 0}
    logger.info("WhatsApp retention (%d days): deleted %s", days, stats)
    return stats


async def purge_delivery_records(
    db: AsyncSession, *, days: int, now=None,
) -> dict[str, int]:
    """Retention for the orchestrator's delivery records (design §22).

    - send attempts started more than ``days`` ago (they also go with their
      part, ``ON DELETE CASCADE``, which ``purge_old_messages`` removes;
      this bounds them on their own clock too);
    - delivery receipts older than ``days``, and receipts that never matched
      a part once they are 7 days old (kept that long for diagnosis);
    - turn rows older than ``days``.

    Same retention as the message logs (``retention_days``). Idempotent;
    the caller commits.
    """
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import delete, or_

    from app.models import WhatsAppBotTurn, WhatsAppDeliveryEvent, WhatsAppOutboundAttempt
    from app.services.wa_bot.timing import UNMATCHED_EVENT_KEEP_S

    days = max(int(days), MIN_RETENTION_DAYS)
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(days=days)
    unmatched_cutoff = now - timedelta(seconds=UNMATCHED_EVENT_KEEP_S)
    attempts = await db.execute(
        delete(WhatsAppOutboundAttempt)
        .where(WhatsAppOutboundAttempt.started_at < cutoff)
        .execution_options(synchronize_session=False)
    )
    events = await db.execute(
        delete(WhatsAppDeliveryEvent)
        .where(or_(
            WhatsAppDeliveryEvent.received_at < cutoff,
            (WhatsAppDeliveryEvent.part_id.is_(None))
            & (WhatsAppDeliveryEvent.received_at < unmatched_cutoff),
        ))
        .execution_options(synchronize_session=False)
    )
    turns = await db.execute(
        delete(WhatsAppBotTurn)
        .where(WhatsAppBotTurn.created_at < cutoff)
        .execution_options(synchronize_session=False)
    )
    stats = {"outbound_attempts": attempts.rowcount or 0,
             "delivery_events": events.rowcount or 0, "bot_turns": turns.rowcount or 0}
    logger.info("WhatsApp delivery-record retention (%d days): deleted %s", days, stats)
    return stats


async def purge_for_tenant(db: AsyncSession, tenant_id: uuid.UUID) -> dict[str, int]:
    """Delete every WhatsApp log row tied to a school or its users — used
    when the school is permanently deleted, so its parents' numbers and
    messages don't outlive it. The caller commits."""
    from sqlalchemy import delete, or_, select

    from app.models import User, WhatsAppInboundMessage

    user_ids = select(User.id).where(User.tenant_id == tenant_id)
    outbound = await db.execute(
        delete(WhatsAppOutboundMessage).where(or_(
            WhatsAppOutboundMessage.tenant_id == tenant_id,
            WhatsAppOutboundMessage.target_user_id.in_(user_ids),
        )).execution_options(synchronize_session=False)
    )
    inbound = await db.execute(
        delete(WhatsAppInboundMessage).where(or_(
            WhatsAppInboundMessage.tenant_id == tenant_id,
            WhatsAppInboundMessage.matched_user_id.in_(user_ids),
        )).execution_options(synchronize_session=False)
    )
    return {"inbound": inbound.rowcount or 0, "outbound": outbound.rowcount or 0}
