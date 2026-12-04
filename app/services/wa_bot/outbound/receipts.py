"""Delivery receipts (design §15.5, §15.6).

The gateway hands Meta's ``statuses`` payloads to ``ingest_status_payload``,
which stores every event verbatim in ``whatsapp_delivery_events`` (deduped
on ``(meta_message_id, status, meta_timestamp)``) and wakes the outbound
dispatcher. ``process_unmatched`` then matches events to attempts and parts
(by ``attempt_id`` from ``biz_opaque_callback_data``, else by wamid),
settles UNKNOWN parts, derives each part's ``delivery_status`` and plans
corrections.

Receipts arrive out of order, so the status is *derived* from all of a
part's events and never depends on arrival order:

    READ       if any read event
    DELIVERED  else if any delivered event
    FAILED     else if any failed event (once the 60 s settle delay passed)
    SENT       else if any sent event
    NONE       otherwise
    status_conflict = a failed event coexists with delivered/read

The settle delay is applied when matching: a ``failed`` event is matched
only once it is ``RECEIPT_SETTLE_S`` old, so positive evidence that arrives
just after it is already there. (An UNKNOWN part is still settled at once
by any event for its attempt, failed included: a failed receipt proves Meta
accepted the message.) Unmatched events are retried for
``UNMATCHED_EVENT_RETRY_S`` (newest first, each with a doubling per-process
backoff), then kept for diagnosis.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, case, exists, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import WhatsAppDeliveryEvent, WhatsAppOutboundAttempt, WhatsAppOutboundMessage
from app.models.whatsapp_outbound import DeliveryStatus
from app.services.wa_bot.outbound import attempts as att
from app.services.wa_bot.outbound import corrections
from app.services.wa_bot.outbound.parts import (
    NOTIFY_SEND_SQL,
    refresh_turn_summary,
    summary_key,
)
from app.services.wa_bot.outbound.window import phone_digits
from app.services.wa_bot.timing import RECEIPT_SETTLE_S, UNMATCHED_EVENT_RETRY_S
from app.services.whatsapp_service import parse_status_events
from app.utils.rls import rls_bypass

logger = logging.getLogger(__name__)

STATUS_SENT = "sent"
STATUS_DELIVERED = "delivered"
STATUS_READ = "read"
STATUS_FAILED = "failed"

SessionFactory = Callable[[], Any]


def _default_factory() -> SessionFactory:
    from app.database import async_session_factory

    return async_session_factory


@contextlib.asynccontextmanager
async def _pinned_session(factory: SessionFactory):
    """A session that keeps one pooled connection for its whole life.

    An ordinary session hands its connection back to the pool at every
    commit, so a pass of N short transactions would check out (and
    pre-ping) N connections. Bound to a connection, the session begins and
    commits its own transaction on it each time, and the connection is
    checked out once. A factory that is not a sessionmaker (tests) is used
    as it is."""
    kw = getattr(factory, "kw", None)
    if not isinstance(kw, Mapping):
        async with factory() as session:
            yield session
        return
    bind = kw.get("bind")
    if bind is None:
        from app.database import engine as bind
    async with bind.connect() as conn:
        async with factory(bind=conn) as session:
            yield session


def _field(event: Any, name: str) -> Any:
    if isinstance(event, Mapping):
        return event.get(name)
    return getattr(event, name, None)


def derive_delivery_status(
    events: Iterable[Any], *, now: datetime | None = None,
) -> tuple[str, bool]:
    """Pure: ``(delivery_status, status_conflict)`` from a part's events.

    ``events`` are mappings or objects with ``status`` (Meta's string) and
    ``received_at``. With ``now``, a ``failed`` event counts only after the
    settle delay; without, every failed event counts as settled. Unknown
    statuses are kept verbatim in the table and ignored here.
    """
    seen: set[str] = set()
    failed_settled = False
    settle = timedelta(seconds=RECEIPT_SETTLE_S)
    for e in events:
        status = str(_field(e, "status") or "").strip().lower()
        seen.add(status)
        if status == STATUS_FAILED:
            received = _field(e, "received_at")
            if now is None or received is None or received <= now - settle:
                failed_settled = True
    positive = STATUS_READ in seen or STATUS_DELIVERED in seen
    conflict = STATUS_FAILED in seen and positive
    if STATUS_READ in seen:
        return DeliveryStatus.READ.value, conflict
    if STATUS_DELIVERED in seen:
        return DeliveryStatus.DELIVERED.value, conflict
    if failed_settled:
        return DeliveryStatus.FAILED.value, conflict
    if STATUS_SENT in seen:
        return DeliveryStatus.SENT.value, conflict
    return DeliveryStatus.NONE.value, conflict


async def ingest_status_payload(
    body: dict, *, session_factory: SessionFactory | None = None,
) -> int:
    """Store every receipt in a webhook body (duplicates ignored) and wake
    the outbound dispatcher. Returns the number of new events."""
    events = parse_status_events(body)
    if not events:
        return 0
    factory = session_factory or _default_factory()
    now = datetime.now(UTC)
    inserted = 0
    with rls_bypass("whatsapp: delivery receipts"):
        async with factory() as session:
            for ev in events:
                ev = {**ev, "attempt_id": await _trusted_attempt_id(session, ev)}
                new_id = (await session.execute(
                    pg_insert(WhatsAppDeliveryEvent)
                    .values(
                        id=uuid.uuid4(),
                        meta_message_id=ev["meta_message_id"],
                        attempt_id=ev["attempt_id"],
                        status=ev["status"],
                        meta_timestamp=ev["meta_timestamp"],
                        error_code=ev["error_code"],
                        error_title=ev["error_title"],
                        received_at=now,
                    )
                    .on_conflict_do_nothing(constraint="uq_wa_delivery_event")
                    .returning(WhatsAppDeliveryEvent.id)
                )).scalar_one_or_none()
                if new_id is not None:
                    inserted += 1
            if inserted:
                await session.execute(NOTIFY_SEND_SQL)
            await session.commit()
    if inserted:
        logger.info("wa-out: stored %d delivery event(s)", inserted)
    return inserted


async def _trusted_attempt_id(session: AsyncSession, ev: Mapping[str, Any]) -> uuid.UUID | None:
    """The receipt's ``attempt_id`` (from ``biz_opaque_callback_data``),
    or None when the receipt contradicts that attempt.

    The callback data is only an echo of what the sender put in the
    request, so it is not proof on its own: a receipt whose recipient is
    not the attempt's part's number, or whose wamid differs from the wamid
    Meta already gave that attempt, is kept but matched by its wamid
    alone. It can then never settle, or mark delivered, a part sent to
    someone else."""
    attempt_id = ev.get("attempt_id")
    if attempt_id is None:
        return None
    row = (await session.execute(
        select(WhatsAppOutboundAttempt.meta_message_id, WhatsAppOutboundMessage.to_phone)
        .join(WhatsAppOutboundMessage, WhatsAppOutboundMessage.id == WhatsAppOutboundAttempt.part_id)
        .where(WhatsAppOutboundAttempt.attempt_id == attempt_id)
    )).first()
    if row is None:
        return attempt_id
    # Only a phone-number recipient is compared (Meta may name a user by
    # another kind of id; then the wamid check alone applies).
    raw_recipient = str(ev.get("recipient_id") or "").strip().lstrip("+")
    recipient = raw_recipient if raw_recipient.isdigit() else ""
    wamid_conflict = bool(row.meta_message_id) and row.meta_message_id != ev.get("meta_message_id")
    recipient_conflict = bool(recipient) and recipient != phone_digits(row.to_phone or "")
    if wamid_conflict or recipient_conflict:
        logger.warning(
            "wa-out: receipt names attempt %s but its %s does not match; matching by wamid only",
            attempt_id, "wamid" if wamid_conflict else "recipient",
        )
        return None
    return attempt_id


def _phone_filter(only_phones: Sequence[str] | None):
    """Events that can only match parts for ``only_phones`` (test scoping)."""
    phones = [phone_digits(p) for p in only_phones or [] if phone_digits(p)]
    by_attempt = exists(
        select(WhatsAppOutboundAttempt.id)
        .join(WhatsAppOutboundMessage, WhatsAppOutboundMessage.id == WhatsAppOutboundAttempt.part_id)
        .where(
            WhatsAppOutboundMessage.to_phone.in_(phones),
            or_(
                WhatsAppOutboundAttempt.attempt_id == WhatsAppDeliveryEvent.attempt_id,
                WhatsAppOutboundAttempt.meta_message_id == WhatsAppDeliveryEvent.meta_message_id,
            ),
        )
    )
    by_part = exists(
        select(WhatsAppOutboundMessage.id).where(
            WhatsAppOutboundMessage.to_phone.in_(phones),
            WhatsAppOutboundMessage.meta_message_id == WhatsAppDeliveryEvent.meta_message_id,
        )
    )
    return phones, or_(by_attempt, by_part)


async def process_unmatched(
    only_phones: Sequence[str] | None = None,
    *,
    now: datetime | None = None,
    limit: int = 200,
    session_factory: SessionFactory | None = None,
) -> int:
    """Match waiting receipts to attempts/parts and act on them. Returns the
    number of events matched."""
    now = now or datetime.now(UTC)
    factory = session_factory or _default_factory()
    # One session on one connection for the whole pass (one pool
    # checkout), one short transaction per event: each event is still
    # locked FOR UPDATE SKIP LOCKED and matched, with its part locked, in
    # its own transaction, so a matcher never holds two part locks (two
    # workers matching receipts for the same parts cannot deadlock).
    with rls_bypass("whatsapp: delivery receipts"):
        async with _pinned_session(factory) as session:
            q = select(WhatsAppDeliveryEvent.id).where(
                WhatsAppDeliveryEvent.part_id.is_(None),
                WhatsAppDeliveryEvent.received_at > now - timedelta(seconds=UNMATCHED_EVENT_RETRY_S),
                or_(
                    WhatsAppDeliveryEvent.status != STATUS_FAILED,
                    WhatsAppDeliveryEvent.received_at <= now - timedelta(seconds=RECEIPT_SETTLE_S),
                ),
            )
            phones: list[str] = []
            if only_phones is not None:
                phones, cond = _phone_filter(only_phones)
                if not phones:
                    return 0
                q = q.where(cond)
            # Newest first: a backlog of events that never match (receipts
            # for sends we never logged) cannot starve fresh receipts.
            ids = list((await session.execute(
                q.order_by(WhatsAppDeliveryEvent.received_at.desc())
                .limit(limit + min(len(_backoff), 5 * limit))
            )).scalars().all())
            await session.commit()
            _backoff.prune(now)
            due = [i for i in ids if _backoff.due(i, now)][:limit]
            matched = 0
            for event_id in due:
                try:
                    hit = await _match_event(session, event_id, phones, now)
                    await session.commit()
                except Exception:
                    # One bad event must not stop the pass; it is retried later.
                    logger.exception("wa-out: matching delivery event %s failed", event_id)
                    _backoff.missed(event_id, now)
                    await _reset(session)
                    continue
                finally:
                    # Nothing loaded for one event may be reused for the
                    # next (each reads its rows fresh, under its own locks).
                    session.expunge_all()
                if hit:
                    matched += 1
                    _backoff.forget(event_id)
                else:
                    _backoff.missed(event_id, now)
    return matched


async def _reset(session: AsyncSession) -> None:
    """Roll back after a failed event so the session can take the next
    one (a broken connection is replaced by the pool on next use)."""
    try:
        await session.rollback()
    except Exception:
        logger.warning("wa-out: rollback after a failed receipt match failed", exc_info=True)


class _MatchBackoff:
    """Per-process backoff for receipts that did not match yet (a receipt
    can arrive before its wamid is stored, so it is retried, but one that
    never matches is not re-scanned every pass for the whole retry window).

    Delays double from ``first_s`` up to ``max_s``. Entries are dropped
    once the event is past ``UNMATCHED_EVENT_RETRY_S`` (no longer selected).
    """

    def __init__(self, first_s: float = 5.0, max_s: float = 60.0) -> None:
        self._first = first_s
        self._max = max_s
        self._state: dict[uuid.UUID, tuple[int, datetime, datetime]] = {}

    def __len__(self) -> int:
        return len(self._state)

    def due(self, event_id: uuid.UUID, now: datetime) -> bool:
        entry = self._state.get(event_id)
        return entry is None or entry[1] <= now

    def missed(self, event_id: uuid.UUID, now: datetime) -> None:
        tries, _next, first_seen = self._state.get(event_id, (0, now, now))
        delay = min(self._max, self._first * (2 ** tries))
        self._state[event_id] = (tries + 1, now + timedelta(seconds=delay), first_seen)

    def forget(self, event_id: uuid.UUID) -> None:
        self._state.pop(event_id, None)

    def prune(self, now: datetime) -> None:
        horizon = now - timedelta(seconds=UNMATCHED_EVENT_RETRY_S)
        for event_id in [k for k, v in self._state.items() if v[2] < horizon]:
            del self._state[event_id]


_backoff = _MatchBackoff()


async def _find_target(
    session: AsyncSession, event: WhatsAppDeliveryEvent,
) -> tuple[WhatsAppOutboundMessage | None, WhatsAppOutboundAttempt | None]:
    """The attempt the event is evidence for, and its part (locked FOR
    UPDATE), in one statement: the attempt named by the event's
    ``attempt_id`` unless that attempt already has another wamid (one send
    has one wamid: a receipt for another message that names this attempt,
    stored before ingest checked it, is not evidence for it); otherwise the
    latest attempt with the event's wamid. Only the part row is locked."""
    attempt_cls, part_cls = WhatsAppOutboundAttempt, WhatsAppOutboundMessage
    by_id = None
    if event.attempt_id is not None:
        by_id = and_(
            attempt_cls.attempt_id == event.attempt_id,
            or_(attempt_cls.meta_message_id.is_(None),
                attempt_cls.meta_message_id == event.meta_message_id),
        )
    by_wamid = attempt_cls.meta_message_id == event.meta_message_id
    q = (
        select(attempt_cls, part_cls)
        .join(part_cls, part_cls.id == attempt_cls.part_id)
        .where(or_(by_id, by_wamid) if by_id is not None else by_wamid)
    )
    if by_id is not None:
        # The attempt named by id first, then the newest by wamid.
        q = q.order_by(case((attempt_cls.attempt_id == event.attempt_id, 0), else_=1))
    row = (await session.execute(
        q.order_by(attempt_cls.attempt_no.desc())
        .limit(1)
        .with_for_update(of=part_cls)
    )).first()
    if row is not None:
        attempt, part = row
        return part, attempt
    # Legacy / template sends have no attempt rows: match the log row by wamid.
    part = (await session.execute(
        select(WhatsAppOutboundMessage)
        .where(WhatsAppOutboundMessage.meta_message_id == event.meta_message_id)
        .order_by(WhatsAppOutboundMessage.created_at.desc())
        .limit(1)
        .with_for_update()
    )).scalar_one_or_none()
    return part, None


async def _match_event(
    session: AsyncSession, event_id: uuid.UUID, phones: Sequence[str], now: datetime,
) -> bool:
    event = (await session.execute(
        select(WhatsAppDeliveryEvent)
        .where(WhatsAppDeliveryEvent.id == event_id, WhatsAppDeliveryEvent.part_id.is_(None))
        .with_for_update(skip_locked=True)
    )).scalar_one_or_none()
    if event is None:
        return False
    part, attempt = await _find_target(session, event)
    if part is None or (phones and part.to_phone not in phones):
        return False
    before = summary_key(part.state, part.delivery_status, part.failure_reason)
    event.part_id = part.id
    event.matched_at = now
    await session.flush()
    if attempt is not None:
        await att.accept_from_evidence(session, part, attempt, event.meta_message_id, now=now)
    await settle_delivery(session, part, now=now)
    # Most receipts (``delivered`` after ``sent``, ``read`` after
    # ``delivered``) change nothing the turn's summary depends on.
    if summary_key(part.state, part.delivery_status, part.failure_reason) != before:
        await refresh_turn_summary(session, part.inbound_message_id)
    return True


async def settle_delivery(
    session: AsyncSession, part: WhatsAppOutboundMessage, *, now: datetime,
) -> str:
    """Re-derive the part's delivery status from all its matched events,
    store it, and plan a correction when it settled at FAILED."""
    rows = (await session.execute(
        select(WhatsAppDeliveryEvent.status, WhatsAppDeliveryEvent.received_at)
        .where(WhatsAppDeliveryEvent.part_id == part.id)
    )).all()
    status, conflict = derive_delivery_status(
        ({"status": s, "received_at": r} for s, r in rows), now=now,
    )
    if status != part.delivery_status or conflict != part.status_conflict:
        part.delivery_status = status
        part.status_conflict = conflict
        part.updated_at = now
        await session.flush()
    if status == DeliveryStatus.FAILED.value:
        await corrections.maybe_correct(session, part, now=now)
    return status


async def evidence_attempt(
    session: AsyncSession, part_id: uuid.UUID,
) -> tuple[WhatsAppOutboundAttempt, str] | None:
    """Any receipt (matched or not, failed included) for an attempt of this
    part: proof that the attempt reached Meta. Returns (attempt, wamid)."""
    row = (await session.execute(
        select(WhatsAppOutboundAttempt, WhatsAppDeliveryEvent.meta_message_id)
        .join(
            WhatsAppDeliveryEvent,
            or_(
                WhatsAppDeliveryEvent.attempt_id == WhatsAppOutboundAttempt.attempt_id,
                and_(
                    WhatsAppOutboundAttempt.meta_message_id.is_not(None),
                    WhatsAppDeliveryEvent.meta_message_id == WhatsAppOutboundAttempt.meta_message_id,
                ),
            ),
        )
        .where(WhatsAppOutboundAttempt.part_id == part_id)
        .order_by(WhatsAppOutboundAttempt.attempt_no)
        .limit(1)
    )).first()
    if row is None:
        return None
    return row[0], row[1]
