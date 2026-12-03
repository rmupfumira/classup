"""The outbound dispatcher: sends committed parts to Meta (design §15).

One pass (``run_once``):

1. **Lease recovery.** A part still ``SENDING`` after its lease expired was
   abandoned by a crashed or paused worker. If its attempt row exists (the
   call may have happened) it becomes ``UNKNOWN`` with a 120 s receipt
   window; otherwise nothing was sent: the lost claim uses up an attempt
   and the part waits the normal retry delay (FAILED once attempts run out).
2. **Receipts.** Waiting delivery events are matched (``receipts``).
3. **Reconciliation.** An ``UNKNOWN`` part whose window passed is settled by
   any receipt for its attempts, else retried once (duplicate-tolerant,
   attempts left, before ``deliver_before``) or ``FAILED`` / ``UNCERTAIN``.
4. **Claims.** Per recipient, only the head part may be claimed: the oldest
   unfinished part by ``(created_at, part_seq, id)``, so text goes before
   its document and earlier inbounds' parts before later ones. The claim
   is a short transaction under a per-phone transaction advisory lock.
5. **Send.** For each claim: send-time re-checks (staleness, window, opt-in,
   active + verified for this number, school + subscription), render the
   recipe for media (re-authorising parent → child; an earlier upload's
   media id is reused; the recipe must be for this part's own recipient and
   school), all bounded by the lease; then, outside that bound, a pre-call
   lease check (renewing it), the attempt row committed
   **before** the HTTP call, one ``send_once`` call, then the classified
   outcome applied under the claim (fenced on ``claim_id``). The call has
   its own bound; overrunning it is recorded as AMBIGUOUS, never dropped.

No in-call retries, no transaction held across an HTTP call. Platform
work runs under ``rls_bypass``; recipe rendering runs as the school.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import WhatsAppOutboundAttempt, WhatsAppOutboundMessage
from app.models.whatsapp_outbound import PART_OPEN_STATES, PartState
from app.models.whatsapp_outbound_attempt import AttemptOutcome
from app.services.wa_bot.errors import CapabilityError, ErrorCode
from app.services.wa_bot.outbound import attempts as att
from app.services.wa_bot.outbound import corrections, gates, receipts, recipes
from app.services.wa_bot.outbound.parts import refresh_turn_summary
from app.services.wa_bot.outbound.window import phone_digits, window_closes_at, window_open
from app.services.wa_bot.plan import MEDIA_KINDS, PartKind
from app.services.wa_bot.timing import (
    CLAIM_BATCH,
    POLL_INTERVAL_S,
    PRE_CALL_MARGIN_S,
    SEND_CONCURRENCY,
    SEND_HTTP_TIMEOUT_S,
    UNKNOWN_RECONCILE_S,
    part_lease_s,
)
from app.services.whatsapp_service import (
    SEND_AMBIGUOUS,
    SendOutcome,
    WhatsAppService,
    get_whatsapp_service_from_db,
    mask_phone,
)
from app.utils.rls import rls_bypass

logger = logging.getLogger(__name__)

SessionFactory = Callable[[], Any]
ServiceFactory = Callable[[AsyncSession], Awaitable[WhatsAppService]]
Clock = Callable[[], datetime]

NOTIFY_CHANNEL = "wa_send"
_TEXT_LIKE = frozenset({
    PartKind.TEXT.value, PartKind.CORRECTION.value, PartKind.APOLOGY.value,
})


def _utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class PartClaim:
    part_id: uuid.UUID
    claim_id: uuid.UUID
    to_phone: str
    kind: str | None
    lease_until: datetime


@dataclass(frozen=True)
class _Prepared:
    """A claimed part ready for its one call."""

    snapshot: dict[str, Any]
    meta_payload: dict
    media_id: str | None


class _ClaimLostError(Exception):
    """The part claim was lost (lease expired and taken over); stop quietly."""


class OutboundDispatcher:
    """Sends committed outbound parts. One instance per worker process."""

    def __init__(
        self,
        *,
        concurrency: int = SEND_CONCURRENCY,
        session_factory: SessionFactory | None = None,
        service_factory: ServiceFactory | None = None,
        clock: Clock | None = None,
        rng: random.Random | None = None,
        listen: bool = True,
    ) -> None:
        if session_factory is None:
            from app.database import async_session_factory

            session_factory = async_session_factory
        self._sessions = session_factory
        self._service_factory = service_factory or get_whatsapp_service_from_db
        self._clock = clock or _utcnow
        self._rng = rng
        self._concurrency = max(1, int(concurrency))
        self._listen = listen
        self._wake = asyncio.Event()
        self._stopping = False

    # ------------------------------------------------------------------
    # Loop
    # ------------------------------------------------------------------

    def wake(self) -> None:
        """Run the next pass now (called on ``NOTIFY wa_send``)."""
        self._wake.set()

    def stop(self) -> None:
        self._stopping = True
        self._wake.set()

    async def run_forever(self) -> None:
        """Run passes until cancelled or ``stop()``: immediately after a
        ``wa_send`` notification, else every ``POLL_INTERVAL_S``."""
        listener = asyncio.create_task(self._listen_loop()) if self._listen else None
        try:
            while not self._stopping:
                self._wake.clear()
                try:
                    done = await self.run_once()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("wa-out: dispatcher pass failed; retrying after the poll interval")
                    done = 0
                if done:
                    continue  # more may be claimable now (next part of a sender)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), timeout=POLL_INTERVAL_S)
        finally:
            if listener is not None:
                listener.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await listener

    async def _listen_loop(self) -> None:
        """LISTEN on ``wa_send`` with its own connection; reconnects with
        backoff. Polling keeps working if this connection is down."""
        from app.database import engine

        delay = 1.0
        while not self._stopping:
            try:
                async with engine.connect() as conn:
                    raw = await conn.get_raw_connection()
                    driver = raw.driver_connection

                    def _on_notify(*_args: Any) -> None:
                        self._wake.set()

                    await driver.add_listener(NOTIFY_CHANNEL, _on_notify)
                    delay = 1.0
                    try:
                        while not self._stopping and not driver.is_closed():
                            await asyncio.sleep(POLL_INTERVAL_S)
                    finally:
                        with contextlib.suppress(Exception):
                            await driver.remove_listener(NOTIFY_CHANNEL, _on_notify)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("wa-out: LISTEN %s failed; polling until it reconnects",
                               NOTIFY_CHANNEL, exc_info=True)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60.0)

    async def run_once(self, only_phones: Sequence[str] | None = None) -> int:
        """One pass. ``only_phones`` restricts every step to those
        recipients (tests on the shared database must pass it). Returns the
        number of state changes made (recoveries, matches, settlements,
        claims)."""
        phones = None if only_phones is None else [d for d in map(phone_digits, only_phones) if d]
        if phones is not None and not phones:
            return 0
        now = self._clock()
        with rls_bypass("whatsapp: outbound part delivery"):
            n = await self._recover_expired(phones, now)
            n += await receipts.process_unmatched(
                phones, now=now, session_factory=self._sessions,
            )
            n += await self._reconcile_unknown(phones, now)
            claims = await self._claim(phones, now)
            if claims:
                sem = asyncio.Semaphore(self._concurrency)

                async def _guarded(claim: PartClaim) -> None:
                    async with sem:
                        await self._send_claimed(claim)

                await asyncio.gather(*(_guarded(c) for c in claims))
        return n + len(claims)

    # ------------------------------------------------------------------
    # 1. Lease recovery
    # ------------------------------------------------------------------

    async def _recover_expired(self, phones: list[str] | None, now: datetime) -> int:
        async with self._sessions() as s:
            q = select(WhatsAppOutboundMessage.id).where(
                WhatsAppOutboundMessage.state == PartState.SENDING.value,
                WhatsAppOutboundMessage.lease_until < now,
            )
            if phones is not None:
                q = q.where(WhatsAppOutboundMessage.to_phone.in_(phones))
            ids = list((await s.execute(q.limit(CLAIM_BATCH * 5))).scalars().all())
        changed = 0
        for part_id in ids:
            try:
                if await self._recover_one(part_id, now):
                    changed += 1
            except Exception:
                # One bad row must not stop the pass (its transaction rolled
                # back with the session); it is retried on the next pass.
                logger.exception("wa-out: lease recovery failed for part %s", part_id)
        return changed

    async def _recover_one(self, part_id: uuid.UUID, now: datetime) -> bool:
        async with self._sessions() as s:
            part = (await s.execute(
                select(WhatsAppOutboundMessage)
                .where(
                    WhatsAppOutboundMessage.id == part_id,
                    WhatsAppOutboundMessage.state == PartState.SENDING.value,
                    WhatsAppOutboundMessage.lease_until < now,
                )
                .with_for_update(skip_locked=True)
            )).scalar_one_or_none()
            if part is None:
                return False
            pending = (await s.execute(
                select(WhatsAppOutboundAttempt).where(
                    WhatsAppOutboundAttempt.part_id == part.id,
                    WhatsAppOutboundAttempt.outcome == AttemptOutcome.PENDING.value,
                )
            )).scalars().all()
            part.claim_id = None
            part.lease_until = None
            part.updated_at = now
            if pending:
                # The call may have reached Meta: wait for a receipt.
                for a in pending:
                    a.outcome = AttemptOutcome.AMBIGUOUS.value
                    a.error_class = att.ERROR_LEASE_EXPIRED
                    a.finished_at = now
                part.state = PartState.UNKNOWN.value
                part.reconcile_until = now + timedelta(seconds=UNKNOWN_RECONCILE_S)
                logger.warning("wa-out: part %s lease expired mid-send -> UNKNOWN", part.id)
            else:
                # No attempt row: Meta was never called for this claim. The
                # lost claim still uses up an attempt, so a part that keeps
                # killing or hanging its worker before the call ends FAILED.
                attempts = await att.add_finished_attempt(
                    s, part, now=now, error_class=att.ERROR_PRECALL_LEASE,
                )
                tr = att.after_precall_failure(
                    attempts=attempts, deliver_before=part.deliver_before, now=now,
                    rng=self._rng,
                )
                self._apply(part, tr, now)
                await s.flush()
                logger.warning("wa-out: part %s lease expired before sending -> %s %s",
                               part.id, tr.state, tr.failure_reason or "")
                await corrections.maybe_correct(s, part, now=now)
                await refresh_turn_summary(s, part.inbound_message_id)
            await s.commit()
        return True

    # ------------------------------------------------------------------
    # 3. UNKNOWN reconciliation
    # ------------------------------------------------------------------

    async def _reconcile_unknown(self, phones: list[str] | None, now: datetime) -> int:
        async with self._sessions() as s:
            q = select(WhatsAppOutboundMessage.id).where(
                WhatsAppOutboundMessage.state == PartState.UNKNOWN.value,
                WhatsAppOutboundMessage.reconcile_until <= now,
            )
            if phones is not None:
                q = q.where(WhatsAppOutboundMessage.to_phone.in_(phones))
            ids = list((await s.execute(q.limit(CLAIM_BATCH * 5))).scalars().all())
        changed = 0
        for part_id in ids:
            try:
                if await self._reconcile_one(part_id, now):
                    changed += 1
            except Exception:
                logger.exception("wa-out: reconciling UNKNOWN part %s failed", part_id)
        return changed

    async def _reconcile_one(self, part_id: uuid.UUID, now: datetime) -> bool:
        async with self._sessions() as s:
            part = (await s.execute(
                select(WhatsAppOutboundMessage)
                .where(
                    WhatsAppOutboundMessage.id == part_id,
                    WhatsAppOutboundMessage.state == PartState.UNKNOWN.value,
                    WhatsAppOutboundMessage.reconcile_until <= now,
                )
                .with_for_update(skip_locked=True)
            )).scalar_one_or_none()
            if part is None:
                return False
            proof = await receipts.evidence_attempt(s, part.id)
            if proof is not None:
                attempt, wamid = proof
                await att.accept_from_evidence(s, part, attempt, wamid, now=now)
            else:
                ambiguous = await att.count_attempts(
                    s, part.id, outcome=AttemptOutcome.AMBIGUOUS.value,
                )
                tr = att.after_reconcile_window(
                    duplicate_tolerant=part.duplicate_tolerant,
                    ambiguous_count=ambiguous,
                    attempts=part.attempts,
                    deliver_before=part.deliver_before,
                    now=now,
                    rng=self._rng,
                )
                self._apply(part, tr, now)
                logger.info("wa-out: part %s UNKNOWN with no receipt -> %s %s",
                            part.id, tr.state, tr.failure_reason or "")
                await s.flush()
                await corrections.maybe_correct(s, part, now=now)
            await refresh_turn_summary(s, part.inbound_message_id)
            await s.commit()
        return True

    # ------------------------------------------------------------------
    # 4. Claims (head of line per recipient)
    # ------------------------------------------------------------------

    async def _claim(self, phones: list[str] | None, now: datetime) -> list[PartClaim]:
        phone_filter = "AND to_phone = ANY(:phones)" if phones is not None else ""
        params: dict[str, Any] = {"now": now, "limit": CLAIM_BATCH,
                                  "open": list(PART_OPEN_STATES)}
        if phones is not None:
            params["phones"] = phones
        async with self._sessions() as s:
            rows = (await s.execute(text(f"""
                SELECT id, to_phone FROM (
                    SELECT DISTINCT ON (to_phone) id, to_phone, state, next_attempt_at, created_at
                      FROM whatsapp_outbound_messages
                     WHERE state = ANY(:open) {phone_filter}
                     ORDER BY to_phone, created_at, part_seq NULLS FIRST, id
                ) heads
                 WHERE state = 'PENDING'
                    OR (state = 'RETRY_WAIT' AND next_attempt_at <= :now)
                 ORDER BY created_at
                 LIMIT :limit
            """), params)).all()
        claims: list[PartClaim] = []
        for part_id, to_phone in rows:
            claim = await self._claim_one(part_id, to_phone, now)
            if claim is not None:
                claims.append(claim)
        return claims

    async def _claim_one(self, part_id: uuid.UUID, to_phone: str, now: datetime) -> PartClaim | None:
        async with self._sessions() as s:
            await s.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                {"k": f"wa-out:{to_phone}"},
            )
            head = (await s.execute(text("""
                SELECT id FROM whatsapp_outbound_messages
                 WHERE to_phone = :phone AND state = ANY(:open)
                 ORDER BY created_at, part_seq NULLS FIRST, id
                 LIMIT 1
            """), {"phone": to_phone, "open": list(PART_OPEN_STATES)})).scalar_one_or_none()
            if head != part_id:
                await s.rollback()
                return None
            kind = (await s.execute(
                select(WhatsAppOutboundMessage.kind).where(WhatsAppOutboundMessage.id == part_id)
            )).scalar_one_or_none()
            claim_id = uuid.uuid4()
            lease_until = now + timedelta(seconds=part_lease_s(kind in MEDIA_KINDS))
            claimed = (await s.execute(
                update(WhatsAppOutboundMessage)
                .where(
                    WhatsAppOutboundMessage.id == part_id,
                    (WhatsAppOutboundMessage.state == PartState.PENDING.value)
                    | ((WhatsAppOutboundMessage.state == PartState.RETRY_WAIT.value)
                       & (WhatsAppOutboundMessage.next_attempt_at <= now)),
                )
                .values(state=PartState.SENDING.value, claim_id=claim_id,
                        lease_until=lease_until, next_attempt_at=None, updated_at=now)
                .returning(WhatsAppOutboundMessage.id)
            )).scalar_one_or_none()
            if claimed is None:
                await s.rollback()
                return None
            await s.commit()
        return PartClaim(part_id, claim_id, to_phone, kind, lease_until)

    # ------------------------------------------------------------------
    # 5. Send one claimed part
    # ------------------------------------------------------------------

    def _apply(self, part: WhatsAppOutboundMessage, tr: att.Transition, now: datetime) -> None:
        part.state = tr.state
        part.failure_reason = tr.failure_reason
        part.next_attempt_at = tr.next_attempt_at
        part.reconcile_until = tr.reconcile_until
        part.claim_id = None
        part.lease_until = None
        part.updated_at = now

    async def _load_claimed(self, s: AsyncSession, claim: PartClaim) -> WhatsAppOutboundMessage:
        part = (await s.execute(
            select(WhatsAppOutboundMessage)
            .where(
                WhatsAppOutboundMessage.id == claim.part_id,
                WhatsAppOutboundMessage.claim_id == claim.claim_id,
                WhatsAppOutboundMessage.state == PartState.SENDING.value,
            )
            .with_for_update()
        )).scalar_one_or_none()
        if part is None:
            raise _ClaimLostError()
        return part

    async def _finish(
        self, claim: PartClaim, tr: att.Transition, *, log: str,
        attempt_error: str | None = None,
    ) -> None:
        """Apply a transition that involved no ``/messages`` call (gates,
        staleness, render or upload failure), fenced on the claim. With
        ``attempt_error``, a finished NOT_SENT attempt row records it."""
        now = self._clock()
        async with self._sessions() as s:
            if attempt_error is not None:
                attempt = await att.insert_attempt(
                    s, claim.part_id, claim.claim_id, now=now,
                    outcome=AttemptOutcome.NOT_SENT.value, error_class=attempt_error[:32],
                    require_live_lease=False,
                )
                if attempt is None:
                    raise _ClaimLostError()
            part = await self._load_claimed(s, claim)
            self._apply(part, tr, now)
            await s.flush()
            logger.info("wa-out: part %s -> %s %s (%s)", part.id, tr.state,
                        tr.failure_reason or "", log)
            await corrections.maybe_correct(s, part, now=now)
            await refresh_turn_summary(s, part.inbound_message_id)
            await s.commit()

    async def _give_back(self, claim: PartClaim, error_class: str) -> None:
        """The claim ended before any ``/messages`` call (pre-call phase
        overran its time, or raised). The claim uses up an attempt (a
        finished ``NOT_SENT`` row) and the part waits the normal retry
        delay, or ends ``FAILED`` / ``ATTEMPTS_EXHAUSTED`` (corrected like
        any failed media part) so it stops blocking its recipient."""
        now = self._clock()
        async with self._sessions() as s:
            attempt = await att.insert_attempt(
                s, claim.part_id, claim.claim_id, now=now,
                outcome=AttemptOutcome.NOT_SENT.value, error_class=error_class[:32],
                require_live_lease=False,
            )
            if attempt is None:
                raise _ClaimLostError()
            part = await self._load_claimed(s, claim)
            tr = att.after_precall_failure(
                attempts=attempt.attempt_no, deliver_before=part.deliver_before, now=now,
                rng=self._rng,
            )
            self._apply(part, tr, now)
            await s.flush()
            logger.warning("wa-out: part %s claim ended before the call (%s) -> %s %s",
                           part.id, error_class, tr.state, tr.failure_reason or "")
            await corrections.maybe_correct(s, part, now=now)
            await refresh_turn_summary(s, part.inbound_message_id)
            await s.commit()

    async def _give_back_safely(self, claim: PartClaim, error_class: str) -> None:
        """``_give_back`` from an error path: if that fails too (database
        down), lease recovery counts the claim when the lease expires."""
        try:
            await self._give_back(claim, error_class)
        except _ClaimLostError:
            logger.warning("wa-out: lost the claim on part %s; another worker owns it",
                           claim.part_id)
        except Exception:
            logger.exception("wa-out: could not give back part %s; lease recovery will",
                             claim.part_id)

    def _precall_budget(self, claim: PartClaim) -> float:
        """Time the pre-call phase may take: what is left of the lease minus
        the margin, so the claim is still ours when it is given back."""
        left = (claim.lease_until - self._clock()).total_seconds()
        return max(1.0, left - PRE_CALL_MARGIN_S)

    async def _send_claimed(self, claim: PartClaim) -> None:
        # Phase 1 (no call yet): re-checks, render, upload, payload. Bounded
        # by the claim's lease; overrunning it uses up an attempt.
        try:
            prepared = await asyncio.wait_for(
                self._prepare(claim), timeout=self._precall_budget(claim),
            )
        except _ClaimLostError:
            logger.warning("wa-out: lost the claim on part %s; another worker owns it",
                           claim.part_id)
            return
        except TimeoutError:
            logger.error("wa-out: part %s took too long to prepare", claim.part_id)
            await self._give_back_safely(claim, att.ERROR_PRECALL_TIMEOUT)
            return
        except Exception:
            logger.exception("wa-out: preparing part %s failed unexpectedly", claim.part_id)
            await self._give_back_safely(claim, att.ERROR_PRECALL_EXCEPTION)
            return
        if prepared is None:
            return
        # Phase 2: lease check, attempt row, exactly one call, outcome. Never
        # cancelled by the claim's deadline between the attempt row and the
        # recorded outcome (the call has its own bound in ``_call``).
        try:
            await self._call(claim, prepared)
        except _ClaimLostError:
            logger.warning("wa-out: lost the claim on part %s; another worker owns it",
                           claim.part_id)
        except Exception:
            logger.exception("wa-out: sending part %s failed unexpectedly", claim.part_id)
            await self._give_back_if_not_called(claim)

    async def _give_back_if_not_called(self, claim: PartClaim) -> None:
        """After an unexpected error in phase 2: give the part back when no
        attempt is pending for it; otherwise the call may have happened and
        lease recovery treats it as such (UNKNOWN)."""
        try:
            async with self._sessions() as s:
                pending = (await s.execute(
                    select(WhatsAppOutboundAttempt.id).where(
                        WhatsAppOutboundAttempt.part_id == claim.part_id,
                        WhatsAppOutboundAttempt.outcome == AttemptOutcome.PENDING.value,
                    ).limit(1)
                )).scalar_one_or_none()
        except Exception:
            logger.exception("wa-out: could not check part %s; lease recovery will",
                             claim.part_id)
            return
        if pending is None:
            await self._give_back_safely(claim, att.ERROR_PRECALL_EXCEPTION)

    async def _prepare(self, claim: PartClaim) -> _Prepared | None:
        """Re-checks and the Meta payload (media rendered and uploaded).
        None when the part was finished here (cancelled, expired, failed,
        waiting for a retry)."""
        async with self._sessions() as s:
            part = await self._load_claimed(s, claim)
            snapshot = {
                "id": part.id, "kind": part.kind, "to_phone": part.to_phone,
                "body": part.body_text, "payload": dict(part.payload or {}),
                "deliver_before": part.deliver_before, "user_id": part.target_user_id,
                "tenant_id": part.tenant_id, "attempts": part.attempts,
            }
            await s.commit()
        now = self._clock()
        blocked = await self._recheck(snapshot, now)
        if blocked is not None:
            await self._finish(claim, blocked, log="send-time re-check")
            return None

        if snapshot["kind"] in MEDIA_KINDS:
            prepared = await self._prepare_media(claim, snapshot)
            if prepared is None:
                return None
            media_id, meta_payload = prepared
            return _Prepared(snapshot, meta_payload, media_id)
        try:
            meta_payload = self._message_payload(snapshot)
        except (ValueError, KeyError, TypeError):
            logger.error("wa-out: part %s has an unsendable payload", claim.part_id)
            await self._finish(
                claim, att.Transition(PartState.FAILED.value, att.REASON_INVALID_PART),
                log="invalid payload",
            )
            return None
        return _Prepared(snapshot, meta_payload, None)

    async def _call(self, claim: PartClaim, prep: _Prepared) -> None:
        async with self._sessions() as s:
            svc = await self._service_factory(s)

        # --- Pre-call lease check, then the attempt row, committed ---
        now = self._clock()
        async with self._sessions() as s:
            if not await self._ensure_lease(s, claim, now):
                raise _ClaimLostError()
            attempt = await att.insert_attempt(
                s, claim.part_id, claim.claim_id, now=now, media_id=prep.media_id,
            )
            if attempt is None:
                raise _ClaimLostError()
            attempt_id = attempt.attempt_id
            attempts_now = attempt.attempt_no
            await s.commit()

        # --- Exactly one call; whatever happens, its outcome is recorded ---
        try:
            outcome = await asyncio.wait_for(
                svc.send_once(prep.meta_payload, biz_opaque_callback_data=str(attempt_id)),
                timeout=SEND_HTTP_TIMEOUT_S + PRE_CALL_MARGIN_S,
            )
        except TimeoutError:
            logger.error("wa-out: part %s call overran its bound; outcome ambiguous",
                         claim.part_id)
            outcome = SendOutcome(SEND_AMBIGUOUS, error_class="CALL_TIMEOUT")
        except Exception as exc:
            # The request may have been written: never treat it as not sent.
            logger.exception("wa-out: part %s call raised; outcome ambiguous", claim.part_id)
            outcome = SendOutcome(SEND_AMBIGUOUS, error_class=type(exc).__name__[:32])
        await self._record(claim, attempt_id, attempts_now, prep.snapshot, outcome)

    async def _recheck(self, snap: dict[str, Any], now: datetime) -> att.Transition | None:
        """Send-time re-checks (§15.8, §15.9). A transition, or None to send."""
        async with self._sessions() as s:
            closes = await window_closes_at(s, snap["to_phone"])
            if not window_open(closes, now):
                return att.Transition(PartState.EXPIRED.value, att.REASON_WINDOW_CLOSED)
            if snap["deliver_before"] is not None and now >= snap["deliver_before"]:
                return att.Transition(PartState.EXPIRED.value, att.REASON_STALE)
            current = await gates.evaluate(
                s, user_id=snap["user_id"], tenant_id=snap["tenant_id"], phone=snap["to_phone"],
            )
        planned = gates.GateState.from_json(snap["payload"].get(gates.GATE_KEY))
        reason = gates.send_block_reason(planned, current, strict=snap["kind"] in MEDIA_KINDS)
        if reason is not None:
            return att.Transition(PartState.CANCELLED.value, reason)
        return None

    async def _ensure_lease(self, s: AsyncSession, claim: PartClaim, now: datetime) -> bool:
        """Remaining lease ≥ call timeout + margin, else renew it while the
        claim still holds. False when the claim is gone."""
        need = timedelta(seconds=SEND_HTTP_TIMEOUT_S + PRE_CALL_MARGIN_S)
        lease_until = (await s.execute(
            select(WhatsAppOutboundMessage.lease_until).where(
                WhatsAppOutboundMessage.id == claim.part_id,
                WhatsAppOutboundMessage.claim_id == claim.claim_id,
                WhatsAppOutboundMessage.state == PartState.SENDING.value,
            )
        )).scalar_one_or_none()
        if lease_until is None or lease_until <= now:
            return False
        if lease_until - now >= need:
            return True
        renewed = (await s.execute(
            update(WhatsAppOutboundMessage)
            .where(
                WhatsAppOutboundMessage.id == claim.part_id,
                WhatsAppOutboundMessage.claim_id == claim.claim_id,
                WhatsAppOutboundMessage.state == PartState.SENDING.value,
                WhatsAppOutboundMessage.lease_until > now,
            )
            .values(lease_until=now + timedelta(seconds=part_lease_s(claim.kind in MEDIA_KINDS)),
                    updated_at=now)
            .returning(WhatsAppOutboundMessage.id)
        )).scalar_one_or_none()
        return renewed is not None

    @staticmethod
    def _message_payload(snap: dict[str, Any]) -> dict:
        kind = snap["kind"]
        to = snap["to_phone"]
        body = snap["body"] or ""
        p = snap["payload"]
        if kind in _TEXT_LIKE or kind is None:
            if not body.strip():
                raise ValueError("empty text part")
            return WhatsAppService.text_payload(to, body)
        if kind == PartKind.INTERACTIVE_BUTTONS.value:
            return WhatsAppService.buttons_payload(
                to, body, list(p["buttons"]), p.get("header"), p.get("footer"),
            )
        if kind == PartKind.INTERACTIVE_LIST.value:
            return WhatsAppService.list_payload(
                to, body, str(p["button_text"]), list(p["sections"]),
                p.get("header"), p.get("footer"),
            )
        raise ValueError(f"not a message kind: {kind}")

    async def _prepare_media(
        self, claim: PartClaim, snap: dict[str, Any],
    ) -> tuple[str, dict] | None:
        """Authorise the recipe, then reuse an earlier upload or render and
        upload. Returns (media_id, Meta payload), or None when the part was
        finished here (cancelled, failed, waiting for a retry)."""
        payload = snap["payload"]
        rendered_meta = payload.get("_rendered") if isinstance(payload.get("_rendered"), dict) else None
        now = self._clock()
        media: recipes.RenderedMedia | None = None
        try:
            # The recipe must be for this part's own recipient and school:
            # a child's document only ever goes to the parent it was
            # authorised for, at the number that parent verified (the
            # strict send-time gates checked that for target_user_id).
            recipes.check_recipient(
                recipes.parse(payload), user_id=snap["user_id"], tenant_id=snap["tenant_id"],
            )
            async with self._sessions() as s:
                reuse = await att.reusable_media_id(s, claim.part_id, now=now)
                if not rendered_meta:
                    reuse = None
                if reuse is not None:
                    # Still re-authorised: a reused upload never reaches a
                    # parent who lost access since it was made.
                    ref = await recipes.authorize(payload, s)
                else:
                    media = await recipes.render(payload, s)
                    ref = recipes.parse(payload)
                await s.commit()
        except CapabilityError as exc:
            await self._media_error(claim, snap, exc)
            return None

        if reuse is not None and rendered_meta is not None:
            filename = str(rendered_meta.get("filename") or "document.pdf")
            caption = rendered_meta.get("caption")
            media_id = reuse
        elif media is not None:
            async with self._sessions() as s:
                svc = await self._service_factory(s)
            upload = await svc.upload_media_once(media.file_bytes, media.mime_type, media.filename)
            if upload.media_id is None:
                attempts = snap["attempts"] + 1
                tr = att.after_upload_failure(
                    permanent=upload.permanent, attempts=attempts,
                    deliver_before=snap["deliver_before"], now=self._clock(), rng=self._rng,
                )
                await self._finish(claim, tr, log="media upload failed",
                                   attempt_error=f"UPLOAD_{upload.error_class or 'FAILED'}")
                return None
            media_id = upload.media_id
            filename, caption = media.filename, media.caption
            await self._remember_render(claim, payload, filename, caption, media.mime_type)
        else:  # render() returns media or raises
            raise RuntimeError("recipe produced no media")

        caption = snap["body"] or ref.caption or caption
        if ref.part_kind == PartKind.IMAGE.value:
            meta_payload = WhatsAppService.image_payload(snap["to_phone"], media_id, caption)
        else:
            meta_payload = WhatsAppService.document_payload(
                snap["to_phone"], media_id, filename, caption,
            )
        return media_id, meta_payload

    async def _remember_render(
        self, claim: PartClaim, payload: dict, filename: str, caption: str | None, mime: str,
    ) -> None:
        """Keep the rendered file's name and caption with the part so a
        later attempt can reuse the uploaded media id without re-rendering."""
        now = self._clock()
        new_payload = {**payload, "_rendered": {"filename": filename, "caption": caption,
                                                "mime_type": mime}}
        async with self._sessions() as s:
            result = await s.execute(
                update(WhatsAppOutboundMessage)
                .where(
                    WhatsAppOutboundMessage.id == claim.part_id,
                    WhatsAppOutboundMessage.claim_id == claim.claim_id,
                    WhatsAppOutboundMessage.state == PartState.SENDING.value,
                )
                .values(payload=new_payload, updated_at=now)
                .returning(WhatsAppOutboundMessage.id)
            )
            if result.scalar_one_or_none() is None:
                raise _ClaimLostError()
            await s.commit()

    async def _media_error(
        self, claim: PartClaim, snap: dict[str, Any], exc: CapabilityError,
    ) -> None:
        now = self._clock()
        if exc.code is ErrorCode.NOT_ALLOWED:
            await self._finish(
                claim, att.Transition(PartState.CANCELLED.value, att.REASON_RECIPE_NOT_ALLOWED),
                log="recipe re-authorisation failed",
            )
            return None
        if exc.code in (ErrorCode.NOT_FOUND, ErrorCode.INVALID_INPUT, ErrorCode.NO_DATA):
            reason = att.REASON_NOT_FOUND if exc.code is not ErrorCode.INVALID_INPUT \
                else att.REASON_INVALID_PART
            await self._finish(
                claim, att.Transition(PartState.FAILED.value, reason), log="recipe record missing",
            )
            return None
        async with self._sessions() as s:
            earlier = await att.count_attempts(s, claim.part_id, error_class=att.ERROR_RENDER)
        tr = att.after_render_failure(
            render_failures=earlier + 1, attempts=snap["attempts"] + 1,
            deliver_before=snap["deliver_before"], now=now, rng=self._rng,
        )
        await self._finish(claim, tr, log=f"render failed ({exc.code.value})",
                           attempt_error=att.ERROR_RENDER)
        return None

    async def _record(
        self, claim: PartClaim, attempt_id: uuid.UUID, attempts_now: int,
        snap: dict[str, Any], outcome: SendOutcome,
    ) -> None:
        """Store the call's outcome (attempt row: always) and move the part
        (fenced on our claim). A claim lost mid-call still gets its
        evidence applied: a 200 proves the attempt reached Meta."""
        now = self._clock()
        async with self._sessions() as s:
            # Lock order: part, then attempt (as receipt matching does), so
            # a receipt matched while this outcome is recorded cannot
            # deadlock with it.
            part = (await s.execute(
                select(WhatsAppOutboundMessage)
                .where(WhatsAppOutboundMessage.id == claim.part_id)
                .with_for_update()
            )).scalar_one()
            attempt = await att.record_outcome(s, attempt_id, outcome, now=now)
            owned = part.claim_id == claim.claim_id and part.state == PartState.SENDING.value
            if attempt is not None and attempt.outcome == AttemptOutcome.ACCEPTED.value \
                    and not outcome.accepted:
                # A receipt for this attempt beat the (ambiguous) response.
                outcome = SendOutcome("ACCEPTED", meta_message_id=attempt.meta_message_id)
            if owned:
                tr = att.after_send(
                    outcome, attempts=attempts_now, deliver_before=snap["deliver_before"],
                    now=now, rng=self._rng,
                )
                self._apply(part, tr, now)
                if outcome.accepted:
                    part.meta_message_id = outcome.meta_message_id or part.meta_message_id
                    part.error = None
                else:
                    part.error = (outcome.error_class or outcome.outcome)[:300]
                await s.flush()
                if outcome.accepted:
                    await att.mark_duplicates(s, part.id)
                logger.info("wa-out: part %s to %s -> %s %s", part.id, mask_phone(part.to_phone),
                            tr.state, tr.failure_reason or "")
            elif outcome.accepted and attempt is not None:
                await att.accept_from_evidence(s, part, attempt, outcome.meta_message_id, now=now)
                logger.warning("wa-out: part %s accepted after its claim was lost", part.id)
            else:
                logger.warning("wa-out: part %s outcome %s arrived after its claim was lost",
                               part.id, outcome.outcome)
            await corrections.maybe_correct(s, part, now=now)
            await refresh_turn_summary(s, part.inbound_message_id)
            await s.commit()
