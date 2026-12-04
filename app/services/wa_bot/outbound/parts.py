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

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import WhatsAppOutboundMessage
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


def summary_key(state: str | None, delivery_status: str | None,
                failure_reason: str | None) -> tuple[str | None, str | None, str]:
    """What of one part the turn's delivery summary depends on
    (``derive_delivery_summary`` reads the delivery status only as
    "settled FAILED" / "reached the parent" / neither). Two parts states
    with the same key give the same summary, so a change that keeps the
    key (a ``delivered`` receipt after ``sent``) needs no refresh."""
    if delivery_status == DeliveryStatus.FAILED.value:
        delivery = "failed"
    elif delivery_status in _POSITIVE_DELIVERY:
        delivery = "positive"
    else:
        delivery = "none"
    return state, failure_reason, delivery


def _sql_in(values: Iterable[str]) -> str:
    return ", ".join(f"'{v}'" for v in sorted(values))


# derive_delivery_summary in one statement: aggregate the inbound's parts,
# pick the summary, and update the latest turn only when it differs. The
# pure function stays the reference (a test checks both agree on every
# combination of part states).
_REFRESH_SUMMARY_SQL = text(f"""
WITH p AS (
    SELECT count(*) AS n,
           count(*) FILTER (WHERE state IN ({_sql_in(_OPEN)})) AS open_n,
           count(*) FILTER (WHERE (state = 'ACCEPTED'
                                   AND COALESCE(delivery_status, 'NONE') <> 'FAILED')
                               OR (state = 'FAILED' AND failure_reason = 'UNCERTAIN'
                                   AND delivery_status IN ({_sql_in(_POSITIVE_DELIVERY)})))
               AS ok_n,
           count(*) FILTER (WHERE state = 'FAILED' AND failure_reason = 'UNCERTAIN'
                              AND COALESCE(delivery_status, 'NONE')
                                  NOT IN ({_sql_in(_POSITIVE_DELIVERY)})) AS unc_n
      FROM whatsapp_outbound_messages
     WHERE inbound_message_id = :inbound_id
       AND kind IS NOT NULL
       AND kind NOT IN ({_sql_in(_SUMMARY_EXCLUDED_KINDS)})
), s AS (
    SELECT CASE
             WHEN n = 0 THEN 'NONE'
             WHEN open_n > 0 THEN 'PENDING'
             WHEN n - ok_n - unc_n = 0 AND unc_n = 0 THEN 'COMPLETE'
             WHEN ok_n > 0 AND n - ok_n - unc_n > 0 THEN 'PARTIAL'
             WHEN unc_n > 0 THEN 'UNCERTAIN'
             ELSE 'UNDELIVERED'
           END AS v
      FROM p
), t AS (
    SELECT id FROM whatsapp_bot_turns
     WHERE inbound_message_id = :inbound_id
     ORDER BY created_at DESC
     LIMIT 1
), u AS (
    UPDATE whatsapp_bot_turns b
       SET delivery_summary = s.v
      FROM s, t
     WHERE b.id = t.id AND b.delivery_summary <> s.v
    RETURNING b.id
)
SELECT v FROM s
""")


async def refresh_turn_summary(session: AsyncSession, inbound_id: uuid.UUID | None) -> str | None:
    """Recompute the delivery summary of the inbound's (latest) turn and
    store it when it changed, in one statement. Returns the summary, or
    None without an inbound."""
    if inbound_id is None:
        return None
    return (await session.execute(
        _REFRESH_SUMMARY_SQL, {"inbound_id": inbound_id},
    )).scalar_one()


async def refresh_turn_summaries(session: AsyncSession, inbound_ids: Sequence[uuid.UUID | None]) -> None:
    for inbound_id in {i for i in inbound_ids if i is not None}:
        await refresh_turn_summary(session, inbound_id)
