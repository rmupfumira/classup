"""Statement budgets and invariants for the WhatsApp worker's hot paths
(perf Wave C, docs/perf/caching-and-data-access-2026-12-05.md).

Counts are statements this process sends to Postgres (SQLAlchemy
``before_cursor_execute``) and transactions (``begin``), so other agents
using the shared database don't affect them. A budget failing means a
change added statements to a hot path: either it is worth it (raise the
budget, say why) or it is a regression.

Measured on the Wave C branch (2026-12-05), budgets leave little slack:

| Phase | Before | After | Budget |
|---|---|---|---|
| MENU turn ("hello"), claim → plan commit | 40–45 | ~32 | 34 |
| Claim + send one part (gate snapshot warm) | 22 | 9 | 10 |
| Match one receipt that changes the summary | 10 | 6 | 7 |
| Match one receipt that changes nothing it depends on | 10 | 6 | 6 |
"""

from __future__ import annotations

import contextlib
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import event, select, update

from app.database import async_session_factory, engine
from app.models import TenantSubscription, User, WhatsAppOutboundMessage
from app.services.wa_bot import tenant_gate
from app.services.wa_bot.outbound import receipts as receipts_mod
from app.services.wa_bot.outbound.dispatcher import _ClaimLostError
from app.utils.rls import rls_bypass
from tests import wa_fakes as wf
from tests.test_wa_scenarios._support import (
    attempts_for,
    drain_outbound,
    parts_for,
    receipts,
    run_inbound,
    send_inbound,
    turns_for,
)

TURN_BUDGET = 34
SEND_ONE_PART_BUDGET = 10
RECEIPT_BUDGET = 7
RECEIPT_NO_CHANGE_BUDGET = 6


@dataclass
class Counter:
    statements: list[str] = field(default_factory=list)
    transactions: int = 0

    @property
    def n(self) -> int:
        return len(self.statements)

    def touching(self, table: str) -> list[str]:
        return [s for s in self.statements if table in s]


@contextlib.contextmanager
def count_sql():
    c = Counter()
    sync = engine.sync_engine

    def _stmt(conn, cursor, statement, parameters, context, executemany):
        c.statements.append(" ".join(statement.split()))

    def _begin(conn):
        c.transactions += 1

    event.listen(sync, "before_cursor_execute", _stmt)
    event.listen(sync, "begin", _begin)
    try:
        yield c
    finally:
        event.remove(sync, "before_cursor_execute", _stmt)
        event.remove(sync, "begin", _begin)


async def _answered(world, text: str = "hello"):
    """A school whose parent's message has been planned (one part)."""
    school = await world.school()
    inbound_id = await send_inbound(school.phone, text=text)
    assert await run_inbound([school.phone]) == 1
    return school, inbound_id


async def _claim_one(dispatcher, phone: str):
    now = datetime.now(UTC)
    with rls_bypass("test: claim"):
        [claim] = await dispatcher._claim([phone], now)
    return claim


# ---------------------------------------------------------------------------
# Budgets per phase
# ---------------------------------------------------------------------------

async def test_turn_budget(world, v2):
    school = await world.school()
    await send_inbound(school.phone, text="hello")
    with count_sql() as c:
        assert await run_inbound([school.phone]) == 1
    assert c.n <= TURN_BUDGET, f"turn ran {c.n} statements:\n" + "\n".join(c.statements)
    # One read of the subscription and plan (the gate snapshot) per turn,
    # none again at the plan commit; the plan owner check is in the DONE
    # update.
    assert len(c.touching("FROM tenant_subscriptions")) <= 1
    assert not [s for s in c.statements if s.startswith("SELECT tenant_id FROM users")]


async def test_send_one_part_budget(world, v2):
    school, inbound_id = await _answered(world)
    dispatcher = school.outbound()
    with count_sql() as c:
        claim = await _claim_one(dispatcher, school.phone)
        with rls_bypass("test: send"):
            await dispatcher._send_claimed(claim)
    [part] = await parts_for(inbound_id)
    assert part.state == "ACCEPTED"
    assert c.n <= SEND_ONE_PART_BUDGET, \
        f"claim + send ran {c.n} statements:\n" + "\n".join(c.statements)
    # The part is not re-read after the claim (the claim UPDATE returns it).
    assert not [s for s in c.statements
                if s.startswith("SELECT") and "FROM whatsapp_outbound_messages" in s
                and "FOR UPDATE" in s]
    assert (await turns_for(inbound_id))[0].delivery_summary == "COMPLETE"


async def test_receipt_budgets_and_no_refresh_without_change(world, v2):
    school, inbound_id = await _answered(world)
    await drain_outbound(school)
    [sent] = school.meta.accepted_to(school.phone)

    # "sent": the delivery status moves NONE → SENT, which the summary
    # reads ("reached the parent"), so the summary is refreshed once.
    await receipts(*wf.receipts_for([sent], "sent"))
    with count_sql() as c:
        assert await receipts_mod.process_unmatched([school.phone]) == 1
    assert c.n <= RECEIPT_BUDGET, f"receipt ran {c.n}:\n" + "\n".join(c.statements)
    assert len(c.touching("whatsapp_bot_turns")) == 1

    # "delivered" after "sent": the part's state and its summary class
    # don't change, so no summary refresh at all.
    await receipts(*wf.receipts_for([sent], "delivered"))
    with count_sql() as c:
        assert await receipts_mod.process_unmatched([school.phone]) == 1
    assert c.touching("whatsapp_bot_turns") == []
    assert c.n <= RECEIPT_NO_CHANGE_BUDGET, f"receipt ran {c.n}:\n" + "\n".join(c.statements)
    # And no duplicate check: the attempt was already ACCEPTED.
    assert not [s for s in c.statements if s.startswith("UPDATE whatsapp_outbound_attempts")]

    [part] = await parts_for(inbound_id)
    assert part.delivery_status == "DELIVERED"
    assert (await turns_for(inbound_id))[0].delivery_summary == "COMPLETE"


async def test_many_receipts_share_one_session(world, v2):
    """A pass matches each event in its own transaction, on one pooled
    connection (one session) for the whole pass."""
    school, inbound_id = await _answered(world)
    await drain_outbound(school)
    [sent] = school.meta.accepted_to(school.phone)
    await receipts(*wf.receipts_for([sent], "sent"), *wf.receipts_for([sent], "delivered"),
                   *wf.receipts_for([sent], "read"))
    checkouts = []

    def _checkout(*_a):
        checkouts.append(1)

    sync = engine.sync_engine
    event.listen(sync.pool, "checkout", _checkout)
    try:
        with count_sql() as c:
            assert await receipts_mod.process_unmatched([school.phone]) == 3
    finally:
        event.remove(sync.pool, "checkout", _checkout)
    assert len(checkouts) == 1
    assert c.transactions == 4          # the id list, then one per event
    [part] = await parts_for(inbound_id)
    assert part.delivery_status == "READ" and not part.status_conflict


# ---------------------------------------------------------------------------
# Receipts: duplicates and out of order still settle
# ---------------------------------------------------------------------------

async def test_out_of_order_and_duplicate_receipts_settle(world, v2):
    school, inbound_id = await _answered(world)
    await drain_outbound(school)
    [sent] = school.meta.accepted_to(school.phone)
    for status in ("read", "sent", "delivered", "read", "sent"):
        await receipts(*wf.receipts_for([sent], status))
        await receipts_mod.process_unmatched([school.phone])
    # The same receipt twice is stored once (Meta retries).
    await receipts(*wf.receipts_for([sent], "delivered", ts=1))
    await receipts(*wf.receipts_for([sent], "delivered", ts=1))
    await receipts_mod.process_unmatched([school.phone])
    [part] = await parts_for(inbound_id)
    assert part.state == "ACCEPTED"
    assert part.delivery_status == "READ" and not part.status_conflict
    assert (await turns_for(inbound_id))[0].delivery_summary == "COMPLETE"
    [attempt] = await attempts_for(part.id)
    assert attempt.outcome == "ACCEPTED" and not attempt.duplicate_confirmed


async def test_receipt_settles_unknown_part_and_marks_duplicates(world, v2):
    """Two attempts proven by receipts: the part settles ACCEPTED and the
    earlier copy is flagged (duplicate check runs when an attempt newly
    becomes ACCEPTED, whatever the arrival order)."""
    school, inbound_id = await _answered(world)
    [part] = await parts_for(inbound_id)
    first, second = uuid.uuid4(), uuid.uuid4()
    async with async_session_factory() as s, s.begin():
        from app.models import WhatsAppOutboundAttempt

        now = datetime.now(UTC)
        await s.execute(update(WhatsAppOutboundMessage)
                        .where(WhatsAppOutboundMessage.id == part.id)
                        .values(state="UNKNOWN", attempts=2,
                                reconcile_until=now + timedelta(minutes=2)))
        for no, aid in ((1, first), (2, second)):
            s.add(WhatsAppOutboundAttempt(id=uuid.uuid4(), part_id=part.id, attempt_no=no,
                                          attempt_id=aid, started_at=now, outcome="AMBIGUOUS"))
    to = school.phone
    # The later attempt's receipt first, then the earlier one's.
    await receipts(wf.Receipt(f"wamid.{school.meta.tag}.b", "sent", attempt_id=str(second),
                              recipient=to))
    await receipts_mod.process_unmatched([to])
    await receipts(wf.Receipt(f"wamid.{school.meta.tag}.a", "sent", attempt_id=str(first),
                              recipient=to))
    await receipts_mod.process_unmatched([to])
    [part] = await parts_for(inbound_id)
    assert part.state == "ACCEPTED" and part.delivery_status == "SENT"
    a1, a2 = await attempts_for(part.id)
    assert (a1.outcome, a2.outcome) == ("ACCEPTED", "ACCEPTED")
    assert a1.duplicate_confirmed and not a2.duplicate_confirmed
    assert (await turns_for(inbound_id))[0].delivery_summary == "COMPLETE"


# ---------------------------------------------------------------------------
# Fences: every write after a lost claim is refused
# ---------------------------------------------------------------------------

async def _steal(part_id) -> uuid.UUID:
    """Another worker took the part over (its lease ran out)."""
    other = uuid.uuid4()
    async with async_session_factory() as s, s.begin():
        await s.execute(update(WhatsAppOutboundMessage)
                        .where(WhatsAppOutboundMessage.id == part_id)
                        .values(claim_id=other))
    return other


async def test_fenced_writes_refused_after_a_lost_claim(world, v2):
    from app.services.wa_bot.outbound import attempts as att
    from app.services.whatsapp_service import SendOutcome

    school, inbound_id = await _answered(world)
    dispatcher = school.outbound()
    claim = await _claim_one(dispatcher, school.phone)
    other = await _steal(claim.part_id)
    now = datetime.now(UTC)

    # The attempt row (lease check + renewal + count in one UPDATE).
    async with async_session_factory() as s:
        assert await att.insert_attempt(
            s, claim.part_id, claim.claim_id, now=now,
            lease_need_s=20, renew_lease_s=45) is None
        await s.rollback()

    # The accepted-outcome fast path writes nothing and hands over.
    async with async_session_factory() as s:
        assert await dispatcher._record_accepted(
            s, claim, uuid.uuid4(), 1, SendOutcome("ACCEPTED", meta_message_id="wamid.x"),
            now) is False
        await s.rollback()

    # The whole send stops before any call.
    with rls_bypass("test: send"):
        await dispatcher._send_claimed(claim)
    assert school.meta.requests == []
    [part] = await parts_for(inbound_id)
    assert (part.state, part.claim_id, part.attempts) == ("SENDING", other, 0)
    assert await attempts_for(part.id) == []


async def test_accepted_after_the_claim_was_lost_still_records_evidence(world, v2):
    """A 200 that comes back after another worker took the part: the part
    is not moved by us, but the attempt is ACCEPTED (it reached Meta)."""
    from app.services.wa_bot.outbound import attempts as att
    from app.services.whatsapp_service import SendOutcome

    school, inbound_id = await _answered(world)
    dispatcher = school.outbound()
    claim = await _claim_one(dispatcher, school.phone)
    now = datetime.now(UTC)
    async with async_session_factory() as s:
        attempt = await att.insert_attempt(s, claim.part_id, claim.claim_id, now=now,
                                           lease_need_s=20, renew_lease_s=45)
        await s.commit()
    other = await _steal(claim.part_id)
    await dispatcher._record(claim, attempt.attempt_id, attempt.attempt_no, {"deliver_before": None},
                             SendOutcome("ACCEPTED", meta_message_id="wamid.late"))
    [part] = await parts_for(inbound_id)
    assert (part.state, part.claim_id) == ("SENDING", other)   # live lease: left to its owner
    [row] = await attempts_for(part.id)
    assert row.outcome == "ACCEPTED" and row.meta_message_id == "wamid.late"


async def test_lease_is_renewed_with_the_attempt_row(world, v2):
    from app.services.wa_bot.outbound import attempts as att

    school, inbound_id = await _answered(world)
    dispatcher = school.outbound()
    claim = await _claim_one(dispatcher, school.phone)
    now = datetime.now(UTC)
    async with async_session_factory() as s, s.begin():
        await s.execute(update(WhatsAppOutboundMessage)
                        .where(WhatsAppOutboundMessage.id == claim.part_id)
                        .values(lease_until=now + timedelta(seconds=5)))
    async with async_session_factory() as s:
        assert await att.insert_attempt(s, claim.part_id, claim.claim_id, now=now,
                                        lease_need_s=20, renew_lease_s=45) is not None
        await s.commit()
    [part] = await parts_for(inbound_id)
    assert part.lease_until >= now + timedelta(seconds=44)
    # An expired lease is a lost claim (no attempt, no call).
    async with async_session_factory() as s, s.begin():
        await s.execute(update(WhatsAppOutboundMessage)
                        .where(WhatsAppOutboundMessage.id == claim.part_id)
                        .values(lease_until=now - timedelta(seconds=1)))
    async with async_session_factory() as s:
        assert await att.insert_attempt(s, claim.part_id, claim.claim_id, now=now,
                                        lease_need_s=20, renew_lease_s=45) is None


# ---------------------------------------------------------------------------
# Gate snapshots
# ---------------------------------------------------------------------------

class _Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


async def test_gate_snapshot_expires_after_ttl_and_is_per_school(world, v2, monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(tenant_gate._cache, "clock", clock)
    a = await world.school()
    b = await world.school()
    loads = tenant_gate._cache.loads
    async with async_session_factory() as s:
        snap_a = await tenant_gate.get(s, a.tenant_id)
        assert snap_a.serves_whatsapp() and snap_a.tenant_id == a.tenant_id
        assert await tenant_gate.get(s, a.tenant_id) is snap_a          # cached
        snap_b = await tenant_gate.get(s, b.tenant_id)                   # own entry
        assert snap_b.tenant_id == b.tenant_id and snap_b is not snap_a
        assert tenant_gate._cache.loads == loads + 2

        # Suspend school A: within the TTL the snapshot still serves it
        # (the accepted staleness); after the TTL it is re-read.
        await s.execute(update(TenantSubscription)
                        .where(TenantSubscription.tenant_id == a.tenant_id)
                        .values(status="SUSPENDED"))
        await s.commit()
        clock.t += tenant_gate.TTL_S - 1
        assert (await tenant_gate.get(s, a.tenant_id)).serves_whatsapp()
        clock.t += 2
        fresh = await tenant_gate.get(s, a.tenant_id)
        assert not fresh.serves_whatsapp()
        assert fresh.subscription_block_reason() == "subscription-suspended"
        # A blocked school is never kept: every read goes to the database.
        n = tenant_gate._cache.loads
        await tenant_gate.get(s, a.tenant_id)
        assert tenant_gate._cache.loads == n + 1
        # School B was never affected by A's entry.
        assert tenant_gate.cached(b.tenant_id) is None     # its own TTL ran out too
        assert (await tenant_gate.get(s, b.tenant_id)).serves_whatsapp()


async def test_gate_snapshot_is_plain_immutable_data(world, v2):
    school = await world.school()
    async with async_session_factory() as s:
        snap = await tenant_gate.get(s, school.tenant_id)
    import dataclasses

    import pytest

    with pytest.raises(dataclasses.FrozenInstanceError):
        snap.plan_features = {}  # type: ignore[misc]
    with pytest.raises(TypeError):
        snap.plan_features["whatsapp_enabled"] = False  # type: ignore[index]
    with pytest.raises(TypeError):
        snap.tenant.settings["features"] = {}  # type: ignore[index]
    # Callers get their own plain copy of the plan features.
    features = snap.plan_features_dict()
    features["whatsapp_enabled"] = False
    assert snap.plan_features["whatsapp_enabled"] is True
    from sqlalchemy.orm import DeclarativeBase
    for value in (snap, snap.tenant, snap.subscription):
        assert not isinstance(value, DeclarativeBase)


# ---------------------------------------------------------------------------
# STOP is never cached
# ---------------------------------------------------------------------------

async def test_stop_takes_effect_on_the_next_turn(world, v2):
    from app.services.wa_bot import guards
    from app.services.whatsapp_bot import OPT_OUT_TEXT

    school = await world.school()
    first = await send_inbound(school.phone, text="hello")
    assert await run_inbound([school.phone]) == 1
    await drain_outbound(school)
    assert tenant_gate.cached(school.tenant_id) is not None     # school snapshot warm

    stop = await send_inbound(school.phone, text="STOP")
    assert await run_inbound([school.phone]) == 1
    await drain_outbound(school)
    async with async_session_factory() as s:
        user = await s.get(User, school.fam.parent.id)
        assert user.whatsapp_opted_in is False

    after = await send_inbound(school.phone, text="hello")
    assert await run_inbound([school.phone]) == 1
    [turn] = await turns_for(after)
    assert turn.route == guards.GATE_OPTED_OUT[:16]
    [part] = await parts_for(after)
    assert part.body_text == guards.OPTED_OUT_TEXT
    await drain_outbound(school)
    texts = school.meta.texts_to(school.phone)
    assert texts[-1] == guards.OPTED_OUT_TEXT
    assert [p.state for p in await parts_for(first)] == ["ACCEPTED"]
    [stop_part] = await parts_for(stop)
    assert stop_part.body_text == OPT_OUT_TEXT
    # The STOP confirmation is delivered (its gate snapshot is taken after
    # the STOP effect), and it is the message before the opted-out reply.
    assert (stop_part.state, stop_part.failure_reason) == ("ACCEPTED", None)
    assert OPT_OUT_TEXT in texts


async def test_stop_cancels_a_part_planned_before_it(world, v2):
    """A part planned while opted in and sent after STOP is cancelled,
    even with the school's snapshot cached (the user row is read fresh)."""
    school, inbound_id = await _answered(world)
    assert tenant_gate.cached(school.tenant_id) is not None
    async with async_session_factory() as s, s.begin():
        await s.execute(update(User).where(User.id == school.fam.parent.id)
                        .values(whatsapp_opted_in=False))
    await drain_outbound(school)
    [part] = await parts_for(inbound_id)
    assert (part.state, part.failure_reason) == ("CANCELLED", "OPTED_OUT")
    assert school.meta.requests == []


# ---------------------------------------------------------------------------
# The delivery summary in SQL matches the pure function
# ---------------------------------------------------------------------------

async def test_summary_sql_matches_derive_delivery_summary(world, v2):
    import itertools

    from app.models.whatsapp_outbound import DeliveryStatus, PartState
    from app.services.wa_bot.outbound import parts as parts_mod

    school, inbound_id = await _answered(world)
    [part] = await parts_for(inbound_id)
    second_id = uuid.uuid4()
    async with async_session_factory() as s, s.begin():
        row = (await s.execute(select(WhatsAppOutboundMessage)
                               .where(WhatsAppOutboundMessage.id == part.id))).scalar_one()
        s.add(WhatsAppOutboundMessage(
            id=second_id, tenant_id=row.tenant_id, target_user_id=row.target_user_id,
            to_phone=row.to_phone, message_type="document", inbound_message_id=inbound_id,
            state="PENDING", delivery_status="NONE", part_seq=1, kind="document",
            dedupe_key=f"in:{inbound_id}:perf-doc", payload={}, attempts=0,
            duplicate_tolerant=False,
        ))
    states = [s.value for s in PartState]
    statuses = [d.value for d in DeliveryStatus]
    reasons = [None, "UNCERTAIN", "OPTED_OUT"]
    combos = list(itertools.product(states, statuses, reasons))
    # Pair every combination for part 0 with a rotating one for part 1.
    async with async_session_factory() as s:
        for i, (st, ds, fr) in enumerate(combos):
            st2, ds2, fr2 = combos[(i * 7 + 3) % len(combos)]
            for pid, values in ((part.id, (st, ds, fr)), (second_id, (st2, ds2, fr2))):
                await s.execute(update(WhatsAppOutboundMessage)
                                .where(WhatsAppOutboundMessage.id == pid)
                                .values(state=values[0], delivery_status=values[1],
                                        failure_reason=values[2]))
            got = await parts_mod.refresh_turn_summary(s, inbound_id)
            want = parts_mod.derive_delivery_summary([
                parts_mod.PartSummaryInput(part.kind, st, ds, fr),
                parts_mod.PartSummaryInput("document", st2, ds2, fr2),
            ]).value
            assert got == want, (st, ds, fr, st2, ds2, fr2)
        await s.rollback()


async def test_claim_lost_error_is_raised_for_a_stolen_part_snapshot(world, v2):
    """_prepare no longer re-reads the part, so a stolen claim is caught
    by the first fenced write (_finish / insert_attempt)."""
    school, inbound_id = await _answered(world)
    dispatcher = school.outbound()
    claim = await _claim_one(dispatcher, school.phone)
    await _steal(claim.part_id)
    from app.services.wa_bot.outbound import attempts as att

    async with async_session_factory() as s:
        assert await att.insert_attempt(
            s, claim.part_id, claim.claim_id, now=datetime.now(UTC),
            outcome="NOT_SENT", require_live_lease=False) is None
    try:
        await dispatcher._finish(claim, att.Transition("CANCELLED", "OPTED_OUT"), log="test")
    except _ClaimLostError:
        pass
    else:  # pragma: no cover
        raise AssertionError("a stolen claim must not be finished")
    [part] = await parts_for(inbound_id)
    assert part.state == "SENDING"
