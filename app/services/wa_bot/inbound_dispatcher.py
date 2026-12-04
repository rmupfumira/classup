"""Inbound dispatcher: claims stored WhatsApp messages and runs turns
(design §14, §16).

Work is discovered from Postgres only: ``LISTEN wa_work`` on a dedicated
asyncpg connection, plus a poll every ``POLL_INTERVAL_S`` (covers a lost
notification or a dropped LISTEN connection). Redis plays no part.

For each claim (at most ``TURN_CONCURRENCY`` at once, one per sender):

1. Backlog rules (``pipeline.is_supersedable``, the legacy rule): an older
   menu tap / greeting / question with a newer message from the same
   sender within ``CATCH_UP_WINDOW_S`` is SKIPPED, unless the backlog
   holds a "Contact the school" step or the parent is mid-way through
   one. Any message older than ``STALE_REPLY_S`` gets no reply (NO_REPLY,
   ``STALE_BACKLOG``), except STOP / START, which still take effect.
2. The turn (``pipeline.run_turn``) runs under ``asyncio.wait_for``
   (``TURN_DEADLINE_S``) inside an outer ``DISPATCH_TASK_TIMEOUT_S``,
   with a heartbeat task renewing the lease every ``HEARTBEAT_S`` on its
   own connection. Lost ownership cancels the turn: the new owner
   handles the message and this attempt is abandoned.
3. The plan is committed under the claim (``claims.commit_plan``). A
   failure goes to ``claims.mark_retry`` (RETRY_WAIT, then DEAD). A plan
   that lost a state race (conversation version, LINK outcome:
   ``StateConflictError``) rolled back whole and is re-run after a short
   delay (``STATE_CONFLICT``).

A turn never sends: the outbound dispatcher delivers committed parts.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from app.database import async_session_factory
from app.models import WhatsAppInboundMessage
from app.models.whatsapp_bot_turn import TurnOutcome
from app.services import whatsapp_verification as wa_verify
from app.services.wa_bot import claims, pipeline, timing
from app.services.wa_bot import inbound_steps as wa_steps
from app.services.wa_bot.claims import Claim
from app.services.wa_bot.errors import CapabilityError, ErrorCode, StateConflictError
from app.services.wa_bot.notify import WA_WORK, PgListener
from app.services.wa_bot.plan import Plan, TurnRecord
from app.services.whatsapp_bot import _is_start, _is_stop
from app.services.whatsapp_service import mask_phone

logger = logging.getLogger(__name__)

TurnRunner = Callable[[Claim], Awaitable[Plan]]

# Recoverable dependency failures (design §14.5).
_RETRYABLE_CODES = frozenset({
    ErrorCode.DEPENDENCY_UNAVAILABLE, ErrorCode.TIMEOUT, ErrorCode.RATE_LIMITED,
})
# The reason recorded on a stale backlog message's turn.
STALE_REASON = "STALE_BACKLOG"


async def _default_turn_runner(claim: Claim) -> Plan:
    return await pipeline.run_turn(claim)


SupersedeCheck = Callable[[uuid.UUID], Awaitable[bool]]


def classify_error(exc: BaseException) -> str:
    """``last_error_class`` for a failed turn (varchar(32))."""
    if isinstance(exc, TimeoutError):
        return claims.ERR_TURN_DEADLINE
    if isinstance(exc, StateConflictError):
        return claims.ERR_STATE_CONFLICT
    if isinstance(exc, CapabilityError):
        return exc.code.value if exc.code in _RETRYABLE_CODES else claims.ERR_INTERNAL
    if isinstance(exc, (SQLAlchemyError, DBAPIError, OSError)):
        return claims.ERR_DB
    return claims.ERR_INTERNAL


class InboundDispatcher:
    """Claims and processes inbound messages.

    ``turn_runner`` defaults to ``pipeline.run_turn``; tests inject a fake.
    ``only_phones`` restricts every claim to those senders (tests must set
    it: the database is shared). The timing arguments default to
    ``wa_bot.timing``; tests shorten them.
    """

    def __init__(
        self,
        *,
        turn_runner: TurnRunner | None = None,
        supersede_check: SupersedeCheck | None = None,
        concurrency: int = timing.TURN_CONCURRENCY,
        poll_interval_s: float = timing.POLL_INTERVAL_S,
        turn_deadline_s: float = timing.TURN_DEADLINE_S,
        task_timeout_s: float = timing.DISPATCH_TASK_TIMEOUT_S,
        heartbeat_s: float = timing.HEARTBEAT_S,
        lease_s: float = timing.INBOUND_LEASE_S,
        only_phones: Sequence[str] | None = None,
        listen: bool = True,
        drain_grace_s: float = timing.DRAIN_GRACE_S,
    ) -> None:
        if task_timeout_s <= turn_deadline_s:
            raise ValueError("task_timeout_s must exceed turn_deadline_s")
        if concurrency < 1:
            raise ValueError("concurrency must be >= 1")
        self.turn_runner: TurnRunner = turn_runner or _default_turn_runner
        self.supersede_check: SupersedeCheck = supersede_check or pipeline.is_supersedable
        self.concurrency = concurrency
        self.poll_interval_s = poll_interval_s
        self.turn_deadline_s = turn_deadline_s
        self.task_timeout_s = task_timeout_s
        self.heartbeat_s = heartbeat_s
        self.lease_s = lease_s
        self.only_phones = list(only_phones) if only_phones is not None else None
        self.listen = listen
        self.drain_grace_s = drain_grace_s
        self._wake = asyncio.Event()
        self._active: set[asyncio.Task] = set()
        self._draining = False
        # Pipeline health counters (design §19).
        self.claims_lost = 0
        self.turns_done = 0
        self.cancelled_on_drain = 0

    def begin_drain(self) -> None:
        """Graceful drain (design §12.4): claim nothing more and stop
        LISTEN. Turns in flight keep their heartbeats and get
        ``drain_grace_s`` to commit; ``run_forever`` then cancels the rest
        (their leases lapse and another worker re-runs them)."""
        if not self._draining:
            logger.info("WhatsApp inbound dispatcher draining (%d turn(s) in flight)",
                        len(self._active))
        self._draining = True
        self._wake.set()

    @property
    def draining(self) -> bool:
        return self._draining

    @property
    def in_flight(self) -> int:
        return len(self._active)

    # -- public -----------------------------------------------------------

    async def run_once(self, only_phones: Sequence[str] | None = None) -> int:
        """One round: claim up to ``concurrency`` heads and process them
        to the end. Returns the number of claims processed."""
        phones = list(only_phones) if only_phones is not None else self.only_phones
        batch = await claims.claim_next(limit=self.concurrency, only_phones=phones)
        if batch:
            await asyncio.gather(*(self._run_claim(c) for c in batch))
        return len(batch)

    async def run_forever(self) -> None:
        """Process until cancelled or drained (``begin_drain``). Raises only
        on a bug in the loop itself (the supervisor then exits the process)."""
        listener_task = None
        if self.listen:
            listener = PgListener([WA_WORK], lambda _ch: self._wake.set())
            listener_task = asyncio.create_task(listener.run_forever(), name="wa-inbound-listen")
        logger.info("WhatsApp inbound dispatcher started (concurrency %d)", self.concurrency)
        try:
            while not self._draining:
                if listener_task is not None and listener_task.done():
                    # run_forever never returns; surface the bug.
                    listener_task.result()
                    raise RuntimeError("the LISTEN loop ended")
                self._wake.clear()
                free = self.concurrency - len(self._active)
                if free > 0:
                    spawned = 0
                    try:
                        # Claim and start one sender at a time: a turn runs
                        # while the next sender is being claimed.
                        for phone in await claims.claim_candidates(
                                limit=free, only_phones=self.only_phones):
                            if self._draining:
                                break
                            claim = await claims.claim_sender(phone)
                            if claim is not None:
                                self._spawn(claim)
                                spawned += 1
                    except Exception:
                        logger.exception("WhatsApp inbound claim failed; retrying after the poll")
                    if spawned and spawned == free:
                        continue  # maybe more waiting; slots are full now anyway
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=self.poll_interval_s)
                except TimeoutError:
                    pass
            # Draining: no more claims, no more LISTEN; let turns finish.
            if listener_task is not None:
                listener_task.cancel()
            await self._drain_active()
        finally:
            if listener_task is not None:
                listener_task.cancel()
            for task in list(self._active):
                task.cancel()
            await asyncio.gather(
                *self._active, *([listener_task] if listener_task else []),
                return_exceptions=True,
            )
            logger.info("WhatsApp inbound dispatcher stopped")

    # -- internals --------------------------------------------------------

    async def _drain_active(self) -> None:
        """Wait up to ``drain_grace_s`` for turns in flight (their
        heartbeats keep renewing the lease meanwhile), then cancel the rest:
        nothing was committed for them, so their claims lapse and the
        messages are re-run by the next worker."""
        if not self._active:
            return
        pending = set(self._active)
        logger.info("WhatsApp inbound: waiting up to %ss for %d turn(s) in flight",
                    self.drain_grace_s, len(pending))
        _done, still = await asyncio.wait(pending, timeout=self.drain_grace_s)
        if still:
            self.cancelled_on_drain += len(still)
            logger.warning("WhatsApp inbound: drain grace over; cancelling %d turn(s) "
                           "(their leases lapse and they are re-run)", len(still))
            for task in still:
                task.cancel()
            await asyncio.gather(*still, return_exceptions=True)

    def _spawn(self, claim: Claim) -> None:
        task = asyncio.create_task(self._run_claim(claim), name=f"wa-turn-{claim.inbound_id}")
        self._active.add(task)

        def _done(t: asyncio.Task) -> None:
            self._active.discard(t)
            self._wake.set()  # a slot is free, and the sender's next head may be due

        task.add_done_callback(_done)

    async def _run_claim(self, claim: Claim) -> None:
        """One claim under the outer task timeout. Never raises (except
        cancellation): a failure here is recovered by the lease."""
        with claims.correlation_scope(claim.inbound_id, claim.claim_id):
            try:
                await asyncio.wait_for(self._process(claim), timeout=self.task_timeout_s)
            except TimeoutError:
                logger.error(
                    "WhatsApp inbound %s: dispatch task timed out after %ss; "
                    "the lease will expire and the message will be re-claimed",
                    claim.inbound_id, self.task_timeout_s,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                claims.log_failure(
                    logger, f"WhatsApp inbound {claim.inbound_id}: dispatch failed; the lease "
                    "will expire and the message will be re-claimed", exc,
                )

    async def _process(self, claim: Claim) -> None:
        if claim.attempt > timing.INBOUND_MAX_ATTEMPTS:
            # Re-claimed after its last attempt's lease ran out (a crash or
            # a hang every time).
            await claims.mark_dead(claim, claim.last_error_class or claims.ERR_ATTEMPTS_EXHAUSTED)
            return

        try:
            verdict = await self._backlog_verdict(claim)
        except Exception as exc:
            # Same path as a failed turn: a fenced RETRY_WAIT with its error
            # class (not a 60 s lease expiry with no recorded cause).
            await self._fail(claim, exc)
            return
        if verdict == "skip":
            await claims.mark_skipped(claim, wa_steps.SUPERSEDED)
            return
        if verdict == "stale":
            plan = Plan(
                parts=(), turn=TurnRecord(outcome=TurnOutcome.NO_REPLY, reason=STALE_REASON),
                conversation=None, tenant_id=None, user_id=None, to_phone=claim.from_phone,
            )
            if await claims.commit_plan(claim, plan):
                logger.info("WhatsApp inbound %s: stale backlog, no reply", claim.inbound_id)
            return

        lost = asyncio.Event()
        turn = asyncio.create_task(
            asyncio.wait_for(self.turn_runner(claim), timeout=self.turn_deadline_s),
            name=f"wa-turn-run-{claim.inbound_id}",
        )
        beat = asyncio.create_task(self._heartbeat_loop(claim, turn, lost),
                                   name=f"wa-heartbeat-{claim.inbound_id}")
        started = time.monotonic()
        try:
            try:
                plan = await turn
            except asyncio.CancelledError:
                if lost.is_set() and not _current_task_cancelling():
                    self.claims_lost += 1
                    logger.warning(
                        "WhatsApp inbound %s: claim %s lost after %.1fs; turn abandoned",
                        claim.inbound_id, claim.claim_id, time.monotonic() - started,
                    )
                    return
                raise
            except Exception as exc:
                await self._fail(claim, exc)
                return
        finally:
            beat.cancel()
            await asyncio.gather(beat, return_exceptions=True)

        try:
            committed = await claims.commit_plan(claim, plan)
        except Exception as exc:
            # Logged once, by _fail (parameters stripped: they hold the reply).
            await self._fail(claim, exc)
            return
        if committed:
            self.turns_done += 1
        else:
            self.claims_lost += 1

    async def _fail(self, claim: Claim, exc: BaseException) -> None:
        error_class = classify_error(exc)
        if error_class == claims.ERR_TURN_DEADLINE:
            logger.warning("WhatsApp inbound %s: turn deadline (%ss) exceeded",
                           claim.inbound_id, self.turn_deadline_s)
        elif error_class == claims.ERR_STATE_CONFLICT:
            # Expected under concurrency: the plan rolled back; re-run soon.
            logger.warning("WhatsApp inbound %s: state changed before the plan committed "
                           "(%s); re-running the turn", claim.inbound_id,
                           getattr(exc, "reason", "-"))
        else:
            claims.log_failure(logger, f"WhatsApp inbound {claim.inbound_id}: turn failed "
                               f"({error_class})", exc)
        # The same bug twice on the same input will not fix itself.
        if error_class == claims.ERR_INTERNAL and claim.last_error_class == claims.ERR_INTERNAL:
            await claims.mark_dead(claim, error_class)
        else:
            await claims.mark_retry(claim, error_class)

    async def _heartbeat_loop(self, claim: Claim, turn: asyncio.Task, lost: asyncio.Event) -> None:
        """Renew the lease every ``heartbeat_s``. Cancel the turn when the
        database says the claim is gone, or when no renewal has been
        confirmed for as long as the lease lasts (we can no longer prove
        we own it: e.g. a blocked or dead connection)."""
        confirmed_until = time.monotonic() + self.lease_s
        while not turn.done():
            await asyncio.sleep(self.heartbeat_s)
            if turn.done():
                return
            try:
                remaining = max(0.1, confirmed_until - time.monotonic())
                ok = await asyncio.wait_for(claims.heartbeat(claim), timeout=remaining)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("WhatsApp inbound %s: heartbeat failed (%s)",
                               claim.inbound_id, type(exc).__name__)
                if time.monotonic() >= confirmed_until:
                    lost.set()
                    turn.cancel()
                    return
                continue
            if not ok:
                logger.warning("WhatsApp inbound %s: heartbeat says claim %s is gone",
                               claim.inbound_id, claim.claim_id)
                lost.set()
                turn.cancel()
                return
            confirmed_until = time.monotonic() + self.lease_s

    async def _backlog_verdict(self, claim: Claim) -> str:
        """``skip`` / ``stale`` / ``run`` for the claimed head (design §14.3).

        Supersede is ``pipeline.is_supersedable`` (the legacy backlog rule
        plus late-delivered chit-chat behind an answered message)."""
        if await self.supersede_check(claim.inbound_id):
            logger.info(
                "WhatsApp backlog from %s: %s superseded by a newer message",
                mask_phone(claim.from_phone), claim.inbound_id,
            )
            return "skip"
        age = datetime.now(UTC) - claim.ordering_ts
        if age <= timedelta(seconds=timing.STALE_REPLY_S):
            return "run"
        # Design §14.5: stale backlog beyond 6 h is answered with nothing,
        # whatever it is (a menu tap, a contact step, a photo, a link code).
        # Only STOP / START still apply: an opt-out must take effect
        # however late.
        with claims._platform():
            async with async_session_factory() as db:
                row = await db.get(WhatsAppInboundMessage, claim.inbound_id)
                if row is None:
                    return "run"
                body = (wa_steps.parsed_message(row).get("text") or "").strip()
                if body and (_is_stop(body) or _is_start(body)):
                    return "run"
                if wa_verify.parse_link_message(body) is not None:
                    # Never leave an unredeemed code in the log.
                    wa_steps.redact_link_code(row)
                    await db.commit()
        return "stale"


def _current_task_cancelling() -> bool:
    """True when the task running this code was itself cancelled (e.g.
    shutdown), as opposed to the turn being cancelled by its heartbeat."""
    task = asyncio.current_task()
    return bool(task is not None and task.cancelling())


async def wait_for_db(timeout_s: float = 30.0) -> None:
    """Block until Postgres answers (used before starting dispatchers)."""
    from app.database import engine

    deadline = time.monotonic() + timeout_s
    while True:
        try:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
            return
        except Exception:
            if time.monotonic() >= deadline:
                raise
            await asyncio.sleep(1.0)
