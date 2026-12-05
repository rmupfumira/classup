"""Fenced claims on inbound WhatsApp messages (design §14.1–14.5).

The inbound row is the work item. Its ``status`` walks

    RECEIVED → PROCESSING → DONE | SKIPPED | RETRY_WAIT | DEAD
    RETRY_WAIT → PROCESSING (when ``next_attempt_at`` is due)
    PROCESSING → PROCESSING (lease expired, re-claimed by another worker)

**Head-of-line claim.** Only the oldest unfinished message per sender,
by ``(provider_ts, created_at, id)``, can be claimed, and only while no
other message from that sender is PROCESSING under a live lease. The
head decision runs under ``pg_advisory_xact_lock('wa-in:<digits>')``:
held for milliseconds, released at commit, never pinned to a connection.

**Fencing.** A claim bumps ``claim_version`` and sets a fresh ``claim_id``.
Every later write by that attempt is conditional on

    id = :id AND claim_id = :claim_id AND status = 'PROCESSING' AND lease_until > now()

so a worker that lost its lease (paused, partitioned, too slow) can't
change anything: its writes affect 0 rows and its transaction rolls back.

**Heartbeat** (``heartbeat``) renews the lease on its own short connection
and never beyond ``claimed_at + TURN_DEADLINE_S``.

**Plan commit** (``commit_plan``) writes the outbound parts, the turn row,
the conversation update and the DONE transition in one transaction, then
NOTIFYs ``wa_send``. A stale worker's plan never becomes visible.

Correlation: while a turn runs, ``current_inbound_id()`` /
``current_claim_id()`` (contextvars ``wa_current_inbound_id`` and
``wa_current_claim_id``, set by ``correlation_scope``) name the inbound
message and the attempt, and the log ``request_id`` is the inbound id.
``ai_telemetry.record_tool_call`` stamps them on ``ai_tool_calls``.

All of this is platform-level work (the message log is cross-tenant until
the sender is matched) and runs under ``rls_bypass``.
"""

from __future__ import annotations

import contextvars
import importlib
import logging
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.whatsapp_bot_turn import DeliverySummary, TurnOutcome, WhatsAppBotTurn
from app.models.whatsapp_inbound import InboundStatus
from app.services.wa_bot import timing
from app.services.wa_bot._frozen import freeze
from app.services.wa_bot.notify import WA_SEND, WA_WORK, notify
from app.services.wa_bot.outbound import parts as outbound_parts
from app.services.wa_bot.outbound import window as outbound_window
from app.services.wa_bot.plan import PartKind, Plan, PlannedPart, TurnRecord

logger = logging.getLogger(__name__)

# job_dead_letters.job_name for a DEAD inbound. "Re-run" on /admin/jobs
# queues this job, which puts the message back to RECEIVED.
DEAD_LETTER_JOB: Final[str] = "whatsapp_inbound_requeue"

APOLOGY_TEXT: Final[str] = (
    "Sorry, I couldn't answer that. Please try again or tap Contact the school."
)
APOLOGY_SUFFIX: Final[str] = "apology"

# Error classes (``last_error_class``, varchar(32)).
ERR_TURN_DEADLINE: Final[str] = "TURN_DEADLINE"
ERR_ATTEMPTS_EXHAUSTED: Final[str] = "ATTEMPTS_EXHAUSTED"
ERR_INTERNAL: Final[str] = "INTERNAL"
ERR_DB: Final[str] = "DB_ERROR"
ERR_STALE: Final[str] = "STALE"
# The conversation (or a LINK code) changed under the turn: re-run it.
ERR_STATE_CONFLICT: Final[str] = "STATE_CONFLICT"

_CONVERSATION_MODULE: Final[str] = "app.services.wa_bot.conversation"


# ---------------------------------------------------------------------------
# Correlation
# ---------------------------------------------------------------------------

_current_inbound_id: contextvars.ContextVar[uuid.UUID | None] = contextvars.ContextVar(
    "wa_current_inbound_id", default=None
)
_current_claim_id: contextvars.ContextVar[uuid.UUID | None] = contextvars.ContextVar(
    "wa_current_claim_id", default=None
)


def current_inbound_id() -> uuid.UUID | None:
    """The inbound message the current turn answers (None outside a turn)."""
    return _current_inbound_id.get()


def current_claim_id() -> uuid.UUID | None:
    """The claim (attempt) the current turn runs under (None in the
    legacy pipeline, which has no claims)."""
    return _current_claim_id.get()


@contextmanager
def correlation_scope(inbound_id: uuid.UUID, claim_id: uuid.UUID | None = None) -> Iterator[None]:
    """Correlate everything in the block with one inbound message: the
    contextvars above, the log ``request_id`` (= the inbound id) and the
    log / Sentry fields ``inbound_id`` and ``claim_id`` (the turn adds
    ``tenant_id`` and ``route`` once it knows them)."""
    from app.observability import log_context, request_id_scope

    t1 = _current_inbound_id.set(inbound_id)
    t2 = _current_claim_id.set(claim_id)
    try:
        with request_id_scope(str(inbound_id)), \
                log_context(inbound_id=inbound_id, claim_id=claim_id):
            yield
    finally:
        _current_claim_id.reset(t2)
        _current_inbound_id.reset(t1)


# ---------------------------------------------------------------------------
# Claim
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class Claim:
    inbound_id: uuid.UUID
    claim_id: uuid.UUID
    claim_version: int
    from_phone: str
    attempt: int                       # attempts after this claim (1-based)
    claimed_at: datetime
    # Extensions (not in the contract signature; defaults keep it compatible).
    provider_ts: datetime | None = None
    received_at: datetime | None = None  # created_at of the inbound row
    last_error_class: str | None = None  # from the previous attempt, if any

    @property
    def ordering_ts(self) -> datetime:
        """The sender-order timestamp (Meta's, else our insert time)."""
        return self.provider_ts or self.received_at or self.claimed_at


class PlanRoutingError(ValueError):
    """A plan addressed to someone other than the claimed sender (or with
    a user that is not in the plan's school). Refused before any write."""


def log_failure(log: logging.Logger, message: str, exc: BaseException) -> None:
    """Log a turn-path failure without leaking message content.

    A SQLAlchemy statement error's ``str()`` carries the bound parameters
    (the reply text, payloads, the parent's number), and the driver error
    under it can carry key values in its DETAIL. For those, only the
    exception classes and the SQLSTATE are logged, with no traceback (so
    nothing reaches Sentry either). Other exceptions keep their traceback:
    those are bugs and need it."""
    from sqlalchemy.exc import StatementError

    if isinstance(exc, StatementError):
        orig = getattr(exc, "orig", None)
        sqlstate = (getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
                    or getattr(getattr(orig, "__cause__", None), "sqlstate", None))
        log.error("%s (%s from %s, sqlstate %s)", message, type(exc).__name__,
                  type(orig).__name__ if orig is not None else "-", sqlstate or "-")
        return
    log.error("%s (%s)", message, type(exc).__name__, exc_info=exc)


@contextmanager
def _platform() -> Iterator[None]:
    from app.utils.rls import rls_bypass

    with rls_bypass("whatsapp: inbound work queue (claims, fenced writes)"):
        yield


def _session() -> AsyncSession:
    from app.database import async_session_factory

    return async_session_factory()


def _digits(phone: str) -> str:
    return "".join(ch for ch in phone if ch.isdigit()) or phone


_PENDING = "('RECEIVED', 'PROCESSING', 'RETRY_WAIT')"

# Claimable head per sender, oldest first.
_CANDIDATES_SQL = f"""
SELECT h.from_phone FROM (
    SELECT DISTINCT ON (from_phone)
           id, from_phone, status, lease_until, next_attempt_at, provider_ts, created_at
      FROM whatsapp_inbound_messages
     WHERE status IN {_PENDING} {{phone_filter}}
     ORDER BY from_phone, provider_ts, created_at, id
) h
WHERE (h.status = 'RECEIVED'
       OR (h.status = 'RETRY_WAIT' AND h.next_attempt_at <= now())
       OR (h.status = 'PROCESSING' AND h.lease_until < now()))
  -- A sender with a turn in flight can't be claimed (see _CLAIM_SQL):
  -- leave it out so it doesn't use up a slot every round.
  AND NOT EXISTS (
        SELECT 1 FROM whatsapp_inbound_messages o
         WHERE o.from_phone = h.from_phone AND o.id <> h.id
           AND o.status = 'PROCESSING' AND o.lease_until >= now())
ORDER BY h.provider_ts, h.created_at, h.id
LIMIT :limit
"""

_HEAD_SQL = f"""
SELECT id, claim_version FROM whatsapp_inbound_messages
 WHERE from_phone = :phone AND status IN {_PENDING}
 ORDER BY provider_ts, created_at, id
 LIMIT 1
"""

# Claimable only if it is the head (checked by the caller under the lock),
# its own state allows it, and no other message from this sender is being
# processed under a live lease (a late message with an older provider_ts
# becomes head while a newer one is in flight: it waits).
_CLAIM_SQL = """
UPDATE whatsapp_inbound_messages AS m
   SET status = 'PROCESSING',
       claim_version = m.claim_version + 1,
       claim_id = :claim_id,
       claimed_at = now(),
       lease_until = now() + make_interval(secs => :lease),
       attempts = m.attempts + 1,
       next_attempt_at = NULL
 WHERE m.id = :id AND m.claim_version = :seen_version
   AND (m.status = 'RECEIVED'
        OR (m.status = 'RETRY_WAIT' AND m.next_attempt_at <= now())
        OR (m.status = 'PROCESSING' AND m.lease_until < now()))
   AND NOT EXISTS (
        SELECT 1 FROM whatsapp_inbound_messages o
         WHERE o.from_phone = m.from_phone AND o.id <> m.id
           AND o.status = 'PROCESSING' AND o.lease_until >= now())
RETURNING m.id, m.claim_version, m.attempts, m.claimed_at, m.from_phone,
          m.provider_ts, m.created_at, m.last_error_class
"""

# The fence every write by a turn carries.
_FENCE = (
    "id = :id AND claim_id = :claim_id AND status = 'PROCESSING' AND lease_until > now()"
)


def _fence_params(claim: Claim) -> dict[str, Any]:
    return {"id": claim.inbound_id, "claim_id": claim.claim_id}


async def claim_next(*, limit: int = timing.CLAIM_BATCH,
                     only_phones: Sequence[str] | None = None) -> list[Claim]:
    """Claim up to ``limit`` messages, at most one per sender (its head).

    ``only_phones`` restricts the claim to those senders (tests must pass
    it: the database is shared)."""
    claims: list[Claim] = []
    for phone in await claim_candidates(limit=limit, only_phones=only_phones):
        claim = await claim_sender(phone)
        if claim is not None:
            claims.append(claim)
    return claims


async def claim_candidates(*, limit: int = timing.CLAIM_BATCH,
                           only_phones: Sequence[str] | None = None) -> list[str]:
    """Senders whose head message is claimable now, oldest first (one
    read; ``claim_sender`` then claims each under its lock). The
    dispatcher claims and starts them one at a time, so a turn begins
    while the next sender is being claimed."""
    if limit <= 0:
        return []
    if only_phones is not None and not only_phones:
        return []
    with _platform():
        async with _session() as s:
            if only_phones is not None:
                stmt = text(_CANDIDATES_SQL.format(
                    phone_filter="AND from_phone IN :phones"
                )).bindparams(bindparam("phones", expanding=True))
                params: dict[str, Any] = {"phones": list(only_phones), "limit": limit}
            else:
                stmt = text(_CANDIDATES_SQL.format(phone_filter=""))
                params = {"limit": limit}
            phones = list((await s.execute(stmt, params)).scalars().all())
            await s.commit()
    return phones


async def claim_sender(phone: str) -> Claim | None:
    """Claim ``phone``'s head message if it is still claimable (None if
    another worker got there first or the head changed)."""
    with _platform():
        return await _claim_sender(phone)


async def _claim_sender(phone: str) -> Claim | None:
    """The claim transaction for one sender (design §14.2)."""
    async with _session() as s:
        async with s.begin():
            await s.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                {"k": f"wa-in:{_digits(phone)}"},
            )
            head = (await s.execute(text(_HEAD_SQL), {"phone": phone})).mappings().first()
            if head is None:
                return None
            claim_id = uuid.uuid4()
            row = (await s.execute(text(_CLAIM_SQL), {
                "id": head["id"],
                "seen_version": head["claim_version"],
                "claim_id": claim_id,
                "lease": float(timing.INBOUND_LEASE_S),
            })).mappings().first()
            if row is None:
                return None
    claim = Claim(
        inbound_id=row["id"],
        claim_id=claim_id,
        claim_version=int(row["claim_version"]),
        from_phone=row["from_phone"],
        attempt=int(row["attempts"]),
        claimed_at=row["claimed_at"],
        provider_ts=row["provider_ts"],
        received_at=row["created_at"],
        last_error_class=row["last_error_class"],
    )
    logger.info(
        "WhatsApp inbound %s claimed (claim %s, version %d, attempt %d)",
        claim.inbound_id, claim.claim_id, claim.claim_version, claim.attempt,
    )
    return claim


# ---------------------------------------------------------------------------
# Heartbeat
# ---------------------------------------------------------------------------

_HEARTBEAT_SQL = f"""
UPDATE whatsapp_inbound_messages
   SET lease_until = now() + make_interval(secs => :lease)
 WHERE {_FENCE}
   AND claimed_at + make_interval(secs => :deadline) > now()
RETURNING id
"""


async def heartbeat(claim: Claim) -> bool:
    """Renew the lease on a short connection of its own (never the turn's
    session). False = ownership lost (re-claimed, finished elsewhere,
    lease already expired, or past ``claimed_at + TURN_DEADLINE_S``).
    Database errors propagate: the caller decides from its last
    confirmed lease whether it still owns the claim."""
    from app.database import engine

    with _platform():
        async with engine.connect() as conn:
            async with conn.begin():
                row = (await conn.execute(text(_HEARTBEAT_SQL), {
                    **_fence_params(claim),
                    "lease": float(timing.INBOUND_LEASE_S),
                    "deadline": float(timing.TURN_DEADLINE_S),
                })).first()
    return row is not None


# ---------------------------------------------------------------------------
# Contract dependencies (other workstreams)
# ---------------------------------------------------------------------------

def _outbound_parts():
    return outbound_parts


def _outbound_window():
    return outbound_window


def _conversation_module():
    """WS-D's conversation module (``apply_update`` in the plan commit)."""
    return importlib.import_module(_CONVERSATION_MODULE)


# ---------------------------------------------------------------------------
# Terminal and retry transitions
# ---------------------------------------------------------------------------

# The plan owner check (the user, if any, belongs to the plan's school) is
# a CTE of the same statement: the fenced DONE update runs only when it
# holds, and the result says which of the two failed.
_DONE_SQL = f"""
WITH owner AS (
    SELECT CAST(:user_id AS uuid) IS NULL
           OR EXISTS (SELECT 1 FROM users u
                       WHERE u.id = CAST(:user_id AS uuid)
                         AND u.tenant_id IS NOT DISTINCT FROM CAST(:tenant_id AS uuid)) AS ok
), done AS (
    UPDATE whatsapp_inbound_messages
       SET status = 'DONE', processed_at = now(),
           tenant_id = COALESCE(CAST(:tenant_id AS uuid), tenant_id),
           matched_user_id = COALESCE(CAST(:user_id AS uuid), matched_user_id)
     WHERE {_FENCE} AND (SELECT ok FROM owner)
    RETURNING id
)
SELECT (SELECT ok FROM owner) AS owner_ok, (SELECT id FROM done) AS id
"""


def _turn_row(claim: Claim, record: TurnRecord, *, tenant_id, user_id,
              delivery_summary: DeliverySummary) -> WhatsAppBotTurn:
    columns = record.columns()
    if columns["queue_lag_ms"] is None:
        start = claim.received_at or claim.provider_ts
        if start is not None:
            columns["queue_lag_ms"] = max(0, int((claim.claimed_at - start).total_seconds() * 1000))
    return WhatsAppBotTurn(
        id=uuid.uuid4(),
        inbound_message_id=claim.inbound_id,
        claim_id=claim.claim_id,
        tenant_id=tenant_id,
        user_id=user_id,
        delivery_summary=delivery_summary.value,
        **columns,
    )


# One structured INFO line per committed turn (design §13.1). Its own
# logger so it can be routed / sampled separately.
turn_logger = logging.getLogger("app.services.wa_bot.turns")

# ``wa_turn`` fields, in order. Ids, codes, counts and timings only: never
# message text, amounts, names or phone numbers (the phone is masked).
WA_TURN_FIELDS: Final[tuple[str, ...]] = (
    "inbound_id", "claim_id", "tenant_id", "user_id", "phone", "attempt", "mode", "route",
    "outcome", "reason", "answer_mode", "delivery_summary", "parts", "capability_calls",
    "capability_errors", "knowledge_hits", "knowledge_no_answer", "respond_rejections",
    "prose_check_failed", "model", "iterations", "input_tokens", "output_tokens",
    "cache_read_tokens", "queue_lag_ms", "llm_ms", "capabilities_ms", "total_ms",
)


def wa_turn_fields(claim: Claim, row: WhatsAppBotTurn, *, parts: int) -> dict[str, Any]:
    from app.services.whatsapp_service import mask_phone

    values = {
        "inbound_id": claim.inbound_id, "claim_id": claim.claim_id,
        "tenant_id": row.tenant_id, "user_id": row.user_id,
        "phone": mask_phone(claim.from_phone), "attempt": claim.attempt, "parts": parts,
    }
    for name in WA_TURN_FIELDS:
        if name not in values:
            values[name] = getattr(row, name, None)
    return {k: (str(v) if isinstance(v, uuid.UUID) else v) for k, v in values.items()}


def log_turn(claim: Claim, row: WhatsAppBotTurn, *, parts: int) -> None:
    """Emit the ``wa_turn`` line: ``key=value`` in the message (text logs)
    and the same fields as JSON keys (``LOG_FORMAT=json``). Never raises."""
    try:
        fields = wa_turn_fields(claim, row, parts=parts)
        rendered = " ".join(f"{k}={'-' if v is None else v}" for k, v in fields.items())
        turn_logger.info("wa_turn %s", rendered,
                         extra={"event_fields": {"event": "wa_turn", **fields}})
    except Exception:  # pragma: no cover - logging must not fail a committed turn
        logger.warning("wa_turn line could not be written", exc_info=True)


# STOP / START: only accounts still on the claimed sender's number.
_OPT_IN_SQL = """
UPDATE users SET whatsapp_opted_in = :opted_in, updated_at = now()
 WHERE id IN :ids AND whatsapp_phone_digits = :digits AND deleted_at IS NULL
RETURNING id
"""


async def _apply_effects(s: AsyncSession, claim: Claim, plan: Plan) -> None:
    """The plan's flow-step effects (design §12), in the plan transaction
    after the fence held: LINK redaction and redemption, STOP / START."""
    from app.models import WhatsAppInboundMessage
    from app.services import whatsapp_verification as wa_verify
    from app.services.wa_bot import inbound_steps as steps
    from app.services.wa_bot.errors import StateConflictError

    effects = plan.effects
    if effects.redact_link_code:
        row = await s.get(WhatsAppInboundMessage, claim.inbound_id, populate_existing=True)
        steps.redact_link_code(row)
    if effects.link is not None:
        linked = await wa_verify.redeem(s, claim.from_phone, effects.link.code)
        got = linked.id if linked is not None else None
        if got != effects.link.expected_user_id:
            # The reply announces another outcome (the code was used,
            # expired or locked since the turn checked it): re-run.
            logger.warning("WhatsApp inbound %s: LINK outcome changed before commit",
                           claim.inbound_id)
            raise StateConflictError("LINK_OUTCOME_CHANGED")
    if effects.opt_in is not None:
        change = effects.opt_in
        stmt = text(_OPT_IN_SQL).bindparams(bindparam("ids", expanding=True))
        updated = (await s.execute(stmt, {
            "opted_in": change.opted_in, "ids": list(change.user_ids),
            "digits": _digits(claim.from_phone),
        })).scalars().all()
        logger.info("WhatsApp inbound %s: %s applied to %d of %d account(s)",
                    claim.inbound_id, "START" if change.opted_in else "STOP",
                    len(updated), len(change.user_ids))


async def _after_opt_in(change) -> None:
    """After a committed STOP: drop the AI history cache so a later
    START begins clean (the legacy STOP does the same)."""
    if change.opted_in:
        return
    from app.services.bot_session_store import get_bot_session_store

    store = get_bot_session_store()
    for user_id in change.user_ids:
        await store.clear(user_id)


async def _save_history(history) -> None:
    """After a committed plan: cache the AI text history (design §11.2).
    Only here, never during the turn, so an answer that was not committed
    (and so is never delivered) never reaches the next model call. The
    store logs and absorbs a Redis failure: the history is a cache, and
    the next turn rebuilds it from the message logs."""
    from app.services.bot_session_store import get_bot_session_store

    await get_bot_session_store().save_history(history.user_id, history.as_list())


async def commit_plan(claim: Claim, plan: Plan) -> bool:
    """The fence (design §14.2): in one transaction, mark the inbound DONE
    under the claim, insert the outbound parts, the turn row and the
    conversation update, and NOTIFY ``wa_send``. Returns False (nothing
    written) when the claim no longer holds.

    This is the last point before delivery, so the plan's routing is
    checked against the claim: ``to_phone`` must be the claimed sender's
    number, and ``user_id`` (if any) must belong to ``tenant_id``.
    Otherwise ``PlanRoutingError`` is raised and nothing is written.

    The plan's effects (STOP / START, LINK redaction and redemption) and
    its conversation update (``conversation.apply_update``, optimistic on
    the row version) are written in the same transaction, after the fence
    held. When the state the turn planned against changed (a version
    conflict, a LINK code whose outcome is no longer the announced one)
    ``StateConflictError`` is raised, nothing is written and the caller
    re-runs the turn (``mark_retry`` with ``STATE_CONFLICT``)."""
    if _digits(plan.to_phone or "") != _digits(claim.from_phone):
        raise PlanRoutingError(
            f"plan for inbound {claim.inbound_id} is addressed to another number"
        )
    with _platform():
        async with _session() as s:
            async with s.begin():
                # One statement: the owner check, then the fenced DONE update
                # (only when the owner check held). Nothing is written when
                # either fails.
                done = (await s.execute(text(_DONE_SQL), {
                    **_fence_params(claim),
                    "tenant_id": plan.tenant_id,
                    "user_id": plan.user_id,
                })).one()
                if not done.owner_ok:
                    raise PlanRoutingError(
                        f"plan for inbound {claim.inbound_id} names a user outside its school"
                    )
                if done.id is None:
                    logger.warning(
                        "WhatsApp inbound %s: plan commit fenced out (claim %s lost)",
                        claim.inbound_id, claim.claim_id,
                    )
                    return False
                # Effects first: the parts' gate snapshot must describe the
                # recipient AFTER this plan's STOP / START / LINK, or the
                # STOP confirmation (planned while still opted in) would be
                # cancelled as OPTED_OUT at send time.
                if plan.effects is not None and not plan.effects.empty:
                    await _apply_effects(s, claim, plan)
                    # Write them before the gates re-read the user
                    # (populate_existing would discard unflushed changes).
                    await s.flush()
                if plan.parts:
                    window = await _outbound_window().window_closes_at(s, plan.to_phone)
                    await _outbound_parts().insert_planned_parts(
                        s, claim.inbound_id, claim.claim_version, plan, window,
                    )
                turn_row = _turn_row(claim, plan.turn, tenant_id=plan.tenant_id,
                                     user_id=plan.user_id,
                                     delivery_summary=plan.delivery_summary)
                s.add(turn_row)
                if plan.conversation is not None:
                    # Raises StateConflictError on a stale version: the
                    # whole plan rolls back and the turn is re-run.
                    await _conversation_module().apply_update(s, plan.conversation)
                await s.flush()
                if plan.parts:
                    await notify(s, WA_SEND)
                # The sender's next message may be claimable now.
                await notify(s, WA_WORK)
    if plan.effects is not None and plan.effects.opt_in is not None:
        await _after_opt_in(plan.effects.opt_in)
    if plan.history is not None:
        await _save_history(plan.history)
    logger.info(
        "WhatsApp inbound %s: DONE (claim %s, outcome %s, %d part(s))",
        claim.inbound_id, claim.claim_id, plan.turn.outcome.value, len(plan.parts),
    )
    log_turn(claim, turn_row, parts=len(plan.parts))
    return True


_SKIP_SQL = f"""
UPDATE whatsapp_inbound_messages
   SET status = 'SKIPPED', processed_at = now(), auto_reply_error = :reason
 WHERE {_FENCE}
RETURNING id
"""


async def mark_skipped(claim: Claim, reason: str) -> bool:
    """SKIPPED under the claim (superseded by a newer message)."""
    with _platform():
        async with _session() as s:
            async with s.begin():
                row = (await s.execute(text(_SKIP_SQL), {
                    **_fence_params(claim), "reason": (reason or "skipped")[:500],
                })).first()
                if row is not None:
                    await notify(s, WA_WORK)
    if row is None:
        logger.warning("WhatsApp inbound %s: skip fenced out (claim %s)",
                       claim.inbound_id, claim.claim_id)
        return False
    logger.info("WhatsApp inbound %s: SKIPPED (claim %s)", claim.inbound_id, claim.claim_id)
    return True


_RETRY_SQL = f"""
UPDATE whatsapp_inbound_messages
   SET status = 'RETRY_WAIT',
       next_attempt_at = now() + make_interval(secs => :delay),
       last_error_class = :error_class
 WHERE {_FENCE}
RETURNING id
"""


async def mark_retry(claim: Claim, error_class: str) -> bool:
    """RETRY_WAIT with backoff (30 s, 120 s, ±20 %), or DEAD once the
    attempts are used up. A lost state race (``STATE_CONFLICT``) is
    re-run after ``STATE_CONFLICT_RETRY_S`` instead: nothing failed, the
    turn only has to see the new state."""
    if claim.attempt >= timing.INBOUND_MAX_ATTEMPTS:
        return await mark_dead(claim, error_class)
    if error_class == ERR_STATE_CONFLICT:
        delay = timing.state_conflict_retry_delay()
    else:
        delay = timing.inbound_retry_delay(claim.attempt)
    with _platform():
        async with _session() as s:
            async with s.begin():
                row = (await s.execute(text(_RETRY_SQL), {
                    **_fence_params(claim), "delay": float(delay),
                    "error_class": error_class[:32],
                })).first()
    if row is None:
        logger.warning("WhatsApp inbound %s: retry fenced out (claim %s)",
                       claim.inbound_id, claim.claim_id)
        return False
    logger.warning(
        "WhatsApp inbound %s: attempt %d failed (%s); retry in %.0fs",
        claim.inbound_id, claim.attempt, error_class, delay,
    )
    return True


_DEAD_SQL = f"""
UPDATE whatsapp_inbound_messages
   SET status = 'DEAD', processed_at = now(),
       last_error_class = :error_class, auto_reply_error = :error
 WHERE {_FENCE}
RETURNING id, tenant_id, matched_user_id, from_phone
"""


def apology_part() -> PlannedPart:
    return PlannedPart(
        kind=PartKind.APOLOGY.value, body=APOLOGY_TEXT, payload=freeze({}),
        dedupe_suffix=APOLOGY_SUFFIX,
    )


async def _record_dead_letter(s: AsyncSession, claim: Claim, error_class: str,
                              tenant_id: uuid.UUID | None) -> None:
    """Open (or bump) the dead-letter row, in the DEAD transaction."""
    from sqlalchemy import select

    from app.models import JobDeadLetter

    kwargs = {"inbound_id": str(claim.inbound_id)}
    now = datetime.now(UTC)
    error = f"{error_class} after {claim.attempt} attempt(s), claim {claim.claim_id}"
    row = (await s.execute(
        select(JobDeadLetter).where(
            JobDeadLetter.job_name == DEAD_LETTER_JOB,
            JobDeadLetter.resolved_at.is_(None),
            JobDeadLetter.kwargs == kwargs,
        ).with_for_update().limit(1)
    )).scalar_one_or_none()
    if row is not None:
        row.failure_count += 1
        row.attempts = claim.attempt
        row.error = error
        row.last_failed_at = now
    else:
        s.add(JobDeadLetter(
            job_name=DEAD_LETTER_JOB, kind="BACKGROUND", kwargs=kwargs,
            tenant_id=tenant_id, error=error, attempts=claim.attempt,
            failure_count=1, first_failed_at=now, last_failed_at=now,
        ))


async def _redact_unredeemed_link(s: AsyncSession, claim: Claim) -> None:
    """A LINK code is redeemed (and redacted) only by a committed plan. A
    message that dies without one must not keep its code in the log."""
    from app.models import WhatsAppInboundMessage
    from app.services import whatsapp_verification as wa_verify
    from app.services.wa_bot import inbound_steps as steps

    row = await s.get(WhatsAppInboundMessage, claim.inbound_id, populate_existing=True)
    if row is not None and wa_verify.parse_link_message(row.text or "") is not None:
        steps.redact_link_code(row)
        logger.info("WhatsApp inbound %s: unredeemed LINK code redacted", claim.inbound_id)


async def mark_dead(claim: Claim, error_class: str) -> bool:
    """DEAD under the claim, in one transaction with a ``job_dead_letters``
    row, a FAILED turn row and, while the 24 h window is open, one fixed
    apology part (dedupe key ``in:<inbound_id>:apology``)."""
    error_class = error_class[:32]
    with _platform():
        async with _session() as s:
            async with s.begin():
                row = (await s.execute(text(_DEAD_SQL), {
                    **_fence_params(claim), "error_class": error_class,
                    "error": f"dead: {error_class}",
                })).mappings().first()
                if row is None:
                    logger.warning("WhatsApp inbound %s: DEAD fenced out (claim %s)",
                                   claim.inbound_id, claim.claim_id)
                    return False
                tenant_id, user_id = row["tenant_id"], row["matched_user_id"]
                await _redact_unredeemed_link(s, claim)
                await _record_dead_letter(s, claim, error_class, tenant_id)
                apology = await _plan_apology(s, claim, row["from_phone"], tenant_id, user_id,
                                              error_class)
                turn_row = _turn_row(
                    claim, TurnRecord(outcome=TurnOutcome.FAILED, reason=error_class),
                    tenant_id=tenant_id, user_id=user_id,
                    delivery_summary=(DeliverySummary.PENDING if apology
                                      else DeliverySummary.NONE),
                )
                s.add(turn_row)
                await s.flush()
                if apology:
                    await notify(s, WA_SEND)
                await notify(s, WA_WORK)
    logger.error(
        "WhatsApp inbound %s: DEAD after %d attempt(s) (%s); apology %s",
        claim.inbound_id, claim.attempt, error_class, "planned" if apology else "not sent",
    )
    log_turn(claim, turn_row, parts=1 if apology else 0)
    return True


async def _plan_apology(s: AsyncSession, claim: Claim, phone: str, tenant_id, user_id,
                        error_class: str) -> bool:
    """Insert the apology part when the window is open. Runs in a
    savepoint: if it fails, DEAD and the dead letter still commit (the
    failure is logged; the dead letter is what operators act on)."""
    try:
        async with s.begin_nested():
            window = await _outbound_window().window_closes_at(s, phone)
            if window is None or window <= datetime.now(UTC):
                logger.info("WhatsApp inbound %s: window closed, no apology", claim.inbound_id)
                return False
            plan = Plan(
                parts=(apology_part(),),
                turn=TurnRecord(outcome=TurnOutcome.FAILED, reason=error_class),
                conversation=None, tenant_id=tenant_id, user_id=user_id, to_phone=phone,
            )
            await _outbound_parts().insert_planned_parts(
                s, claim.inbound_id, claim.claim_version, plan, window,
            )
        return True
    except Exception as exc:
        log_failure(logger, f"WhatsApp inbound {claim.inbound_id}: could not plan the apology",
                    exc)
        return False


# ---------------------------------------------------------------------------
# Admin re-run of a DEAD message
# ---------------------------------------------------------------------------

_REQUEUE_SQL = """
UPDATE whatsapp_inbound_messages
   SET status = 'RECEIVED', attempts = 0, next_attempt_at = NULL, lease_until = NULL,
       claim_id = NULL, claimed_at = NULL, processed_at = NULL, last_error_class = NULL
 WHERE id = :id AND status = 'DEAD'
RETURNING id
"""


async def requeue_dead(inbound_id: uuid.UUID | str) -> bool:
    """Put a DEAD message back in the queue (``/admin/jobs`` re-run).
    ``claim_version`` keeps counting, so old claims stay fenced out.
    An apology already planned is not repeated (its dedupe key holds)."""
    inbound_id = uuid.UUID(str(inbound_id))
    with _platform():
        async with _session() as s:
            async with s.begin():
                row = (await s.execute(text(_REQUEUE_SQL), {"id": inbound_id})).first()
                if row is not None:
                    await notify(s, WA_WORK)
    if row is None:
        logger.info("WhatsApp inbound %s: not DEAD, nothing to re-run", inbound_id)
        return False
    logger.info("WhatsApp inbound %s: re-queued from DEAD", inbound_id)
    return True


__all__ = [
    "APOLOGY_TEXT",
    "Claim",
    "DEAD_LETTER_JOB",
    "InboundStatus",
    "PlanRoutingError",
    "apology_part",
    "claim_candidates",
    "claim_next",
    "claim_sender",
    "commit_plan",
    "correlation_scope",
    "current_claim_id",
    "current_inbound_id",
    "heartbeat",
    "log_failure",
    "mark_dead",
    "mark_retry",
    "mark_skipped",
    "requeue_dead",
]
