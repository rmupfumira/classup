"""Send attempts and part transitions (design §15.2, §15.4, §15.5).

Every POST to Meta has a ``whatsapp_outbound_attempts`` row committed
*before* the call; its ``attempt_id`` travels as ``biz_opaque_callback_data``
so a receipt can prove the attempt reached Meta even when its wamid was
never stored. The pure functions here decide the part's next state from an
outcome; the dispatcher applies them under its part claim.
"""

from __future__ import annotations

import logging
import random
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import case, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import WhatsAppOutboundAttempt, WhatsAppOutboundMessage
from app.models.whatsapp_outbound import PartState
from app.models.whatsapp_outbound_attempt import AttemptOutcome
from app.services.wa_bot.timing import (
    PART_MAX_ATTEMPTS,
    UNKNOWN_RECONCILE_S,
    part_retry_delay,
)
from app.services.whatsapp_service import (
    SEND_ACCEPTED,
    SEND_AMBIGUOUS,
    SEND_NOT_SENT,
    SEND_REJECTED,
    SendOutcome,
)

logger = logging.getLogger(__name__)

# failure_reason values (whatsapp_outbound_messages.failure_reason, varchar 40).
REASON_UNCERTAIN = "UNCERTAIN"
REASON_ATTEMPTS_EXHAUSTED = "ATTEMPTS_EXHAUSTED"
REASON_WINDOW_CLOSED = "WINDOW_CLOSED"
REASON_STALE = "STALE"
REASON_RENDER_FAILED = "RENDER_FAILED"
REASON_NOT_FOUND = "NOT_FOUND"
REASON_RECIPE_NOT_ALLOWED = "RECIPE_NOT_ALLOWED"
REASON_INVALID_PART = "INVALID_PART"
REASON_UPLOAD_REJECTED = "UPLOAD_REJECTED"

# attempt error_class for media that never reached a /messages call.
ERROR_RENDER = "RENDER_FAILED"
ERROR_LEASE_EXPIRED = "LEASE_EXPIRED"
# A claim that ended before any /messages call: the lease expired with no
# attempt row (worker died or hung), the pre-call phase overran its time,
# or an unexpected error was raised before the call. Each one uses up an
# attempt so a part that can never get to the call ends FAILED instead of
# blocking its recipient's queue until it goes stale.
ERROR_PRECALL_LEASE = "PRECALL_LEASE_EXPIRED"
ERROR_PRECALL_TIMEOUT = "PRECALL_TIMEOUT"
ERROR_PRECALL_EXCEPTION = "PRECALL_ERROR"

# Media render failures: retried once, then FAILED (§15.4).
MAX_RENDER_FAILURES = 2

# Meta keeps uploaded media for 30 days; reuse well inside that.
MEDIA_REUSE_S = 24 * 3600


@dataclass(frozen=True)
class Transition:
    state: str
    failure_reason: str | None = None
    next_attempt_at: datetime | None = None
    reconcile_until: datetime | None = None


def _retry_or_give_up(
    *, attempts: int, deliver_before: datetime | None, now: datetime,
    rng: random.Random | None, min_delay: float = 0.0, exhausted_reason: str,
) -> Transition:
    if attempts >= PART_MAX_ATTEMPTS:
        return Transition(PartState.FAILED.value, exhausted_reason)
    at = now + timedelta(seconds=part_retry_delay(max(attempts, 1), rng, min_delay=min_delay))
    if deliver_before is not None and at >= deliver_before:
        return Transition(PartState.EXPIRED.value, REASON_STALE)
    return Transition(PartState.RETRY_WAIT.value, next_attempt_at=at)


def after_send(
    outcome: SendOutcome, *, attempts: int, deliver_before: datetime | None,
    now: datetime, rng: random.Random | None = None,
) -> Transition:
    """The part's state after one classified ``/messages`` call.

    ``attempts`` counts this attempt.
    """
    if outcome.outcome == SEND_ACCEPTED:
        return Transition(PartState.ACCEPTED.value)
    if outcome.outcome == SEND_AMBIGUOUS:
        # Never retried in-call: wait for a receipt carrying the attempt id.
        return Transition(
            PartState.UNKNOWN.value,
            reconcile_until=now + timedelta(seconds=UNKNOWN_RECONCILE_S),
        )
    if outcome.outcome == SEND_REJECTED:
        if outcome.window_closed:
            return Transition(PartState.EXPIRED.value, REASON_WINDOW_CLOSED)
        return Transition(PartState.FAILED.value, (outcome.error_class or "REJECTED")[:40])
    if outcome.outcome == SEND_NOT_SENT:
        return _retry_or_give_up(
            attempts=attempts, deliver_before=deliver_before, now=now, rng=rng,
            min_delay=outcome.retry_after_s or 0.0,
            exhausted_reason=REASON_ATTEMPTS_EXHAUSTED,
        )
    raise ValueError(f"unknown send outcome {outcome.outcome!r}")


def after_reconcile_window(
    *, duplicate_tolerant: bool, ambiguous_count: int, attempts: int,
    deliver_before: datetime | None, now: datetime, rng: random.Random | None = None,
) -> Transition:
    """An UNKNOWN part whose receipt window passed with no receipt (§15.5).

    At most **one** ambiguous retry per part (so at most two copies), only
    for duplicate-tolerant parts, with attempts left, before
    ``deliver_before``. Otherwise ``FAILED`` / ``UNCERTAIN``.
    """
    if (
        duplicate_tolerant
        and ambiguous_count <= 1
        and attempts < PART_MAX_ATTEMPTS
        and (deliver_before is None or now < deliver_before)
    ):
        at = now + timedelta(seconds=part_retry_delay(max(attempts, 1), rng))
        return Transition(PartState.RETRY_WAIT.value, next_attempt_at=at)
    return Transition(PartState.FAILED.value, REASON_UNCERTAIN)


def after_render_failure(
    *, render_failures: int, attempts: int, deliver_before: datetime | None,
    now: datetime, rng: random.Random | None = None,
) -> Transition:
    """``render_failures`` counts this one: retried once, then FAILED."""
    if render_failures >= MAX_RENDER_FAILURES:
        return Transition(PartState.FAILED.value, REASON_RENDER_FAILED)
    return _retry_or_give_up(
        attempts=attempts, deliver_before=deliver_before, now=now, rng=rng,
        exhausted_reason=REASON_RENDER_FAILED,
    )


def after_precall_failure(
    *, attempts: int, deliver_before: datetime | None, now: datetime,
    rng: random.Random | None = None,
) -> Transition:
    """A claim ended before the ``/messages`` call (``attempts`` counts it):
    retried after the normal part delay, ``FAILED`` /
    ``ATTEMPTS_EXHAUSTED`` once the attempts are used up."""
    return _retry_or_give_up(
        attempts=attempts, deliver_before=deliver_before, now=now, rng=rng,
        exhausted_reason=REASON_ATTEMPTS_EXHAUSTED,
    )


def after_upload_failure(
    *, permanent: bool, attempts: int, deliver_before: datetime | None,
    now: datetime, rng: random.Random | None = None,
) -> Transition:
    if permanent:
        return Transition(PartState.FAILED.value, REASON_UPLOAD_REJECTED)
    return _retry_or_give_up(
        attempts=attempts, deliver_before=deliver_before, now=now, rng=rng,
        exhausted_reason=REASON_ATTEMPTS_EXHAUSTED,
    )


# ---------------------------------------------------------------------------
# Attempt rows
# ---------------------------------------------------------------------------

async def insert_attempt(
    session: AsyncSession,
    part_id: uuid.UUID,
    claim_id: uuid.UUID,
    *,
    now: datetime,
    media_id: str | None = None,
    outcome: str = AttemptOutcome.PENDING.value,
    error_class: str | None = None,
    require_live_lease: bool = True,
    lease_need_s: float | None = None,
    renew_lease_s: float | None = None,
) -> WhatsAppOutboundAttempt | None:
    """Bump the part's attempt count and add an attempt row, **fenced** on
    the part claim (state SENDING, our claim id, and, for a call about to
    be made, a lease that has not expired). None when the claim was lost:
    the caller must not call Meta.

    With ``lease_need_s`` / ``renew_lease_s`` (the call path), the same
    fenced UPDATE also renews the lease to ``now + renew_lease_s`` when
    less than ``lease_need_s`` of it is left, so the call cannot outlive
    the claim (what a separate lease check and renewal did before)."""
    conds = [
        WhatsAppOutboundMessage.id == part_id,
        WhatsAppOutboundMessage.claim_id == claim_id,
        WhatsAppOutboundMessage.state == PartState.SENDING.value,
    ]
    if require_live_lease:
        conds.append(WhatsAppOutboundMessage.lease_until > now)
    values: dict = {"attempts": WhatsAppOutboundMessage.attempts + 1, "updated_at": now}
    if lease_need_s is not None and renew_lease_s is not None:
        values["lease_until"] = case(
            (WhatsAppOutboundMessage.lease_until < now + timedelta(seconds=lease_need_s),
             now + timedelta(seconds=renew_lease_s)),
            else_=WhatsAppOutboundMessage.lease_until,
        )
    attempt_no = (await session.execute(
        update(WhatsAppOutboundMessage)
        .where(*conds)
        .values(**values)
        .returning(WhatsAppOutboundMessage.attempts)
    )).scalar_one_or_none()
    if attempt_no is None:
        return None
    finished = outcome != AttemptOutcome.PENDING.value
    attempt = WhatsAppOutboundAttempt(
        id=uuid.uuid4(),
        part_id=part_id,
        attempt_no=attempt_no,
        attempt_id=uuid.uuid4(),
        started_at=now,
        finished_at=now if finished else None,
        outcome=outcome,
        error_class=error_class,
        media_id=media_id,
    )
    session.add(attempt)
    await session.flush()
    return attempt


async def add_finished_attempt(
    session: AsyncSession,
    part: WhatsAppOutboundMessage,
    *,
    now: datetime,
    error_class: str,
) -> int:
    """Count a claim that ended without a call on a part the caller holds
    locked (lease recovery): bump ``attempts`` and add a finished
    ``NOT_SENT`` attempt row. Returns the new attempt count."""
    part.attempts = (part.attempts or 0) + 1
    part.updated_at = now
    session.add(WhatsAppOutboundAttempt(
        id=uuid.uuid4(),
        part_id=part.id,
        attempt_no=part.attempts,
        attempt_id=uuid.uuid4(),
        started_at=now,
        finished_at=now,
        outcome=AttemptOutcome.NOT_SENT.value,
        error_class=error_class[:32],
    ))
    await session.flush()
    return part.attempts


async def record_outcome(
    session: AsyncSession, attempt_id: uuid.UUID, outcome: SendOutcome, *, now: datetime,
) -> WhatsAppOutboundAttempt | None:
    """Store what one call returned on its attempt row. Unconditional (it is
    a fact about the attempt), except that an attempt already proven
    ACCEPTED by a receipt is never downgraded."""
    attempt = (await session.execute(
        select(WhatsAppOutboundAttempt)
        .where(WhatsAppOutboundAttempt.attempt_id == attempt_id)
        .with_for_update()
    )).scalar_one_or_none()
    if attempt is None:
        return None
    if attempt.outcome != AttemptOutcome.ACCEPTED.value or outcome.accepted:
        attempt.outcome = outcome.outcome
    attempt.finished_at = attempt.finished_at or now
    attempt.http_status = outcome.http_status
    attempt.error_code = outcome.error_code
    attempt.error_class = outcome.error_class
    if outcome.meta_message_id:
        attempt.meta_message_id = outcome.meta_message_id
    await session.flush()
    return attempt


async def record_accepted(
    session: AsyncSession, part_id: uuid.UUID, attempt_id: uuid.UUID,
    outcome: SendOutcome, *, now: datetime,
) -> None:
    """``record_outcome`` for an accepted call, as one UPDATE (no read).
    The caller has just moved the part under its claim in the same
    transaction (and holds the part's row lock), so this write follows
    the fenced one; ``attempt_id`` is unique to that claim's call."""
    values: dict = {
        "outcome": AttemptOutcome.ACCEPTED.value,
        "finished_at": func.coalesce(WhatsAppOutboundAttempt.finished_at, now),
        "http_status": outcome.http_status,
        "error_code": outcome.error_code,
        "error_class": outcome.error_class,
    }
    if outcome.meta_message_id:
        values["meta_message_id"] = outcome.meta_message_id
    await session.execute(
        update(WhatsAppOutboundAttempt)
        .where(WhatsAppOutboundAttempt.attempt_id == attempt_id,
               WhatsAppOutboundAttempt.part_id == part_id)
        .values(**values)
        .execution_options(synchronize_session=False)
    )


async def count_attempts(
    session: AsyncSession, part_id: uuid.UUID, *, outcome: str | None = None,
    error_class: str | None = None,
) -> int:
    q = select(func.count()).select_from(WhatsAppOutboundAttempt).where(
        WhatsAppOutboundAttempt.part_id == part_id,
    )
    if outcome is not None:
        q = q.where(WhatsAppOutboundAttempt.outcome == outcome)
    if error_class is not None:
        q = q.where(WhatsAppOutboundAttempt.error_class == error_class)
    return int((await session.execute(q)).scalar_one())


async def reusable_media_id(
    session: AsyncSession, part_id: uuid.UUID, *, now: datetime,
) -> str | None:
    """A media id an earlier attempt of this part uploaded, still valid."""
    return (await session.execute(
        select(WhatsAppOutboundAttempt.media_id)
        .where(
            WhatsAppOutboundAttempt.part_id == part_id,
            WhatsAppOutboundAttempt.media_id.is_not(None),
            WhatsAppOutboundAttempt.started_at > now - timedelta(seconds=MEDIA_REUSE_S),
        )
        .order_by(WhatsAppOutboundAttempt.attempt_no.desc())
        .limit(1)
    )).scalar_one_or_none()


async def accept_from_evidence(
    session: AsyncSession,
    part: WhatsAppOutboundMessage,
    attempt: WhatsAppOutboundAttempt,
    wamid: str | None,
    *,
    now: datetime,
    check_duplicates: bool | None = None,
) -> bool:
    """A receipt (or a late HTTP 200) proves ``attempt`` reached Meta.

    The attempt becomes ACCEPTED. The part becomes ACCEPTED when it was
    waiting on that question (UNKNOWN, RETRY_WAIT, or SENDING with an
    expired lease); a part whose live claim is mid-call is left to that
    call. Terminal parts stay terminal (the delivery status still records
    the receipt). Returns True when the part transitioned.

    Duplicates are re-checked (``mark_duplicates``) only when the set of
    accepted attempts can have changed: the attempt became ACCEPTED here.
    Every write that makes an
    attempt ACCEPTED runs the check in its own transaction, so an attempt
    that was already ACCEPTED needs none. ``check_duplicates=True`` forces
    it (a caller that set ACCEPTED itself just before).
    """
    newly_accepted = attempt.outcome != AttemptOutcome.ACCEPTED.value
    if wamid and not attempt.meta_message_id:
        attempt.meta_message_id = wamid
    if attempt.outcome != AttemptOutcome.ACCEPTED.value:
        attempt.outcome = AttemptOutcome.ACCEPTED.value
        attempt.finished_at = attempt.finished_at or now
    wamid = attempt.meta_message_id or wamid
    lease_live = part.lease_until is not None and part.lease_until > now
    moved = False
    if part.state in (PartState.UNKNOWN.value, PartState.RETRY_WAIT.value) or (
        part.state == PartState.SENDING.value and not lease_live
    ):
        part.state = PartState.ACCEPTED.value
        part.claim_id = None
        part.lease_until = None
        part.reconcile_until = None
        part.next_attempt_at = None
        part.failure_reason = None
        part.updated_at = now
        moved = True
        logger.info("wa-out: part %s ACCEPTED on evidence for attempt %s",
                    part.id, attempt.attempt_id)
    if wamid and not part.meta_message_id:
        part.meta_message_id = wamid
        part.updated_at = now
    await session.flush()
    if check_duplicates is None:
        check_duplicates = newly_accepted
    if check_duplicates:
        await mark_duplicates(session, part.id)
    return moved


async def mark_duplicates(session: AsyncSession, part_id: uuid.UUID) -> int:
    """When more than one attempt of a part is proven accepted, the parent
    got more than one copy: flag every accepted attempt but the latest."""
    latest = (
        select(func.max(WhatsAppOutboundAttempt.attempt_no))
        .where(
            WhatsAppOutboundAttempt.part_id == part_id,
            WhatsAppOutboundAttempt.outcome == AttemptOutcome.ACCEPTED.value,
        )
        .scalar_subquery()
    )
    result = await session.execute(
        update(WhatsAppOutboundAttempt)
        .where(
            WhatsAppOutboundAttempt.part_id == part_id,
            WhatsAppOutboundAttempt.outcome == AttemptOutcome.ACCEPTED.value,
            WhatsAppOutboundAttempt.attempt_no < latest,
            WhatsAppOutboundAttempt.duplicate_confirmed.is_(False),
        )
        .values(duplicate_confirmed=True)
        .execution_options(synchronize_session=False)
    )
    n = result.rowcount or 0
    if n:
        logger.warning("wa-out: duplicate_sent part=%s copies=%d", part_id, n + 1)
    return n
