"""Outbound parts: created by the fenced plan commit, one row per part.

``insert_planned_parts`` is called by ``claims.commit_plan`` (WS-A) inside
the plan-commit transaction, so parts exist only if the turn's claim still
held (design §14.2). Each part is a ``whatsapp_outbound_messages`` row in
state ``PENDING`` with a unique ``dedupe_key`` (``in:<inbound_id>:<suffix>``),
so committing the same plan twice cannot create a part twice.

Also here: the turn's ``delivery_summary`` (design §14.6), derived from its
parts' send states and maintained by the outbound dispatcher.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import WhatsAppBotTurn, WhatsAppOutboundMessage
from app.models.whatsapp_bot_turn import DeliverySummary
from app.models.whatsapp_outbound import DeliveryStatus, PartState
from app.services.wa_bot.outbound import gates
from app.services.wa_bot.outbound.window import phone_digits
from app.services.wa_bot.plan import PartKind, Plan, PlannedPart
from app.services.wa_bot.timing import STALE_REPLY_S
from app.utils.rls import rls_bypass

logger = logging.getLogger(__name__)

# whatsapp_outbound_messages.message_type for each part kind (the admin
# feed and the legacy log use these values).
MESSAGE_TYPES: dict[str, str] = {
    PartKind.TEXT.value: "text",
    PartKind.INTERACTIVE_BUTTONS.value: "interactive_buttons",
    PartKind.INTERACTIVE_LIST.value: "interactive_list",
    PartKind.DOCUMENT.value: "document",
    PartKind.IMAGE.value: "image",
    PartKind.CORRECTION.value: "text",
    PartKind.APOLOGY.value: "text",
}

# Kinds that are not themselves the answer (they don't count toward the
# turn's delivery summary).
_SUMMARY_EXCLUDED_KINDS = frozenset({PartKind.CORRECTION.value})

NOTIFY_SEND_SQL = text("SELECT pg_notify('wa_send', '')")


def deliver_before(now: datetime, window_closes_at: datetime | None) -> datetime:
    """Window close or the 6 h staleness limit, whichever is earlier."""
    stale = now + timedelta(seconds=STALE_REPLY_S)
    if window_closes_at is None:
        return stale
    return min(stale, window_closes_at)


def part_row_values(
    part: PlannedPart,
    *,
    seq: int,
    inbound_id: uuid.UUID,
    claim_version: int | None,
    plan: Plan,
    to_phone: str,
    created_at: datetime,
    deliver_before_at: datetime,
    gate_snapshot: gates.GateState | None,
) -> dict[str, Any]:
    payload = part.payload_json()
    if gate_snapshot is not None:
        payload[gates.GATE_KEY] = gate_snapshot.as_json()
    return {
        "id": uuid.uuid4(),
        "tenant_id": plan.tenant_id,
        "target_user_id": plan.user_id,
        "to_phone": to_phone,
        "message_type": MESSAGE_TYPES[part.kind],
        "body_text": part.body,
        "inbound_message_id": inbound_id,
        "state": PartState.PENDING.value,
        "delivery_status": DeliveryStatus.NONE.value,
        "part_seq": seq,
        "kind": part.kind,
        "dedupe_key": part.dedupe_key(inbound_id),
        "payload": payload,
        "duplicate_tolerant": part.duplicate_tolerant,
        "deliver_before": deliver_before_at,
        "planned_claim_version": claim_version,
        "attempts": 0,
        "created_at": created_at,
        "updated_at": created_at,
    }


async def insert_planned_parts(
    session: AsyncSession,
    inbound_id: uuid.UUID,
    claim_version: int | None,
    plan: Plan,
    window_closes_at: datetime | None,
) -> list[uuid.UUID]:
    """Insert ``plan.parts`` as ``PENDING`` rows (no commit; the caller's
    fenced transaction commits). ``ON CONFLICT (dedupe_key) DO NOTHING``.

    Returns the part ids in ``part_seq`` order, including parts that already
    existed for the same dedupe keys. ``NOTIFY wa_send`` is issued in the
    same transaction, so the dispatcher wakes when (and only if) it commits.
    """
    if not plan.parts:
        return []
    to_phone = phone_digits(plan.to_phone)
    if not to_phone:
        raise ValueError("plan.to_phone has no digits")
    now = datetime.now(UTC)
    before = deliver_before(now, window_closes_at)
    with rls_bypass("whatsapp: plan outbound parts"):
        snapshot = await gates.evaluate(
            session, user_id=plan.user_id, tenant_id=plan.tenant_id, phone=to_phone,
        )
        rows = [
            part_row_values(
                part, seq=seq, inbound_id=inbound_id, claim_version=claim_version,
                plan=plan, to_phone=to_phone, created_at=now, deliver_before_at=before,
                gate_snapshot=snapshot,
            )
            for seq, part in enumerate(plan.parts)
        ]
        await session.execute(
            pg_insert(WhatsAppOutboundMessage)
            .values(rows)
            .on_conflict_do_nothing(
                index_elements=["dedupe_key"],
                index_where=text("dedupe_key IS NOT NULL"),
            )
        )
        keys = [r["dedupe_key"] for r in rows]
        found = dict((await session.execute(
            select(WhatsAppOutboundMessage.dedupe_key, WhatsAppOutboundMessage.id)
            .where(WhatsAppOutboundMessage.dedupe_key.in_(keys))
        )).all())
        await session.execute(NOTIFY_SEND_SQL)
    logger.info(
        "wa-out: planned %d part(s) for inbound %s to %s",
        len(rows), inbound_id, mask(to_phone),
    )
    return [found[k] for k in keys if k in found]


def mask(phone: str | None) -> str:
    from app.services.whatsapp_service import mask_phone

    return mask_phone(phone)


# ---------------------------------------------------------------------------
# Turn delivery summary (design §14.6)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PartSummaryInput:
    kind: str | None
    state: str
    delivery_status: str = DeliveryStatus.NONE.value
    failure_reason: str | None = None


_OPEN = frozenset({
    PartState.PENDING.value, PartState.SENDING.value,
    PartState.RETRY_WAIT.value, PartState.UNKNOWN.value,
})
_POSITIVE_DELIVERY = frozenset({
    DeliveryStatus.SENT.value, DeliveryStatus.DELIVERED.value, DeliveryStatus.READ.value,
})


def derive_delivery_summary(parts: Iterable[PartSummaryInput]) -> DeliverySummary:
    """Pure: the turn's delivery summary from its parts (corrections excluded).

    - ``PENDING``     some part is still being sent;
    - ``COMPLETE``    every part was accepted (and none settled as failed);
    - ``UNDELIVERED`` nothing reached the parent;
    - ``PARTIAL``     some parts reached the parent and some definitely did not;
    - ``UNCERTAIN``   otherwise, when some part may or may not have been sent
                      (``FAILED`` with reason ``UNCERTAIN``);
    - ``NONE``        the turn had nothing to deliver.
    """
    items = [p for p in parts if p.kind not in _SUMMARY_EXCLUDED_KINDS]
    if not items:
        return DeliverySummary.NONE
    if any(p.state in _OPEN for p in items):
        return DeliverySummary.PENDING
    ok = bad = uncertain = 0
    for p in items:
        if p.state == PartState.ACCEPTED.value:
            if p.delivery_status == DeliveryStatus.FAILED.value:
                bad += 1
            else:
                ok += 1
        elif p.state == PartState.FAILED.value and p.failure_reason == "UNCERTAIN":
            # A late receipt proved an uncertain part did reach the parent.
            if p.delivery_status in _POSITIVE_DELIVERY:
                ok += 1
            else:
                uncertain += 1
        else:
            bad += 1
    if bad == 0 and uncertain == 0:
        return DeliverySummary.COMPLETE
    if ok and bad:
        return DeliverySummary.PARTIAL
    if uncertain:
        return DeliverySummary.UNCERTAIN
    return DeliverySummary.UNDELIVERED


async def refresh_turn_summary(session: AsyncSession, inbound_id: uuid.UUID | None) -> str | None:
    """Recompute the delivery summary of the inbound's (latest) turn and
    store it when it changed. Returns the summary, or None without a turn."""
    if inbound_id is None:
        return None
    rows = (await session.execute(
        select(
            WhatsAppOutboundMessage.kind, WhatsAppOutboundMessage.state,
            WhatsAppOutboundMessage.delivery_status, WhatsAppOutboundMessage.failure_reason,
        ).where(
            WhatsAppOutboundMessage.inbound_message_id == inbound_id,
            WhatsAppOutboundMessage.kind.is_not(None),
        )
    )).all()
    summary = derive_delivery_summary(
        PartSummaryInput(kind=r[0], state=r[1], delivery_status=r[2], failure_reason=r[3])
        for r in rows
    )
    turn_id = (await session.execute(
        select(WhatsAppBotTurn.id)
        .where(WhatsAppBotTurn.inbound_message_id == inbound_id)
        .order_by(WhatsAppBotTurn.created_at.desc())
        .limit(1)
    )).scalar_one_or_none()
    if turn_id is None:
        return summary.value
    await session.execute(
        update(WhatsAppBotTurn)
        .where(WhatsAppBotTurn.id == turn_id,
               WhatsAppBotTurn.delivery_summary != summary.value)
        .values(delivery_summary=summary.value)
    )
    return summary.value


async def refresh_turn_summaries(session: AsyncSession, inbound_ids: Sequence[uuid.UUID | None]) -> None:
    for inbound_id in {i for i in inbound_ids if i is not None}:
        await refresh_turn_summary(session, inbound_id)
