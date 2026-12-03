"""Scenario 7: Meta accepts an outbound message but the worker crashes
before persisting the response.

The crash is injected between the HTTP response and ``_record`` (the
process dies: nothing about the call's result is written). The part is
left SENDING with a PENDING attempt row (committed before the call).

Expected: when the part lease expires the part becomes UNKNOWN (never
straight back to PENDING); a receipt carrying the attempt id settles it
ACCEPTED with no resend; without any receipt the reconcile window ends in
at most ONE ambiguous retry (documented duplicate risk, flagged when both
copies are later proven), and a second ambiguous outcome ends FAILED /
UNCERTAIN with no third call.
"""

from __future__ import annotations

import pytest

from app.services.wa_bot import timing
from tests import wa_fakes as wf
from tests.test_wa_scenarios._support import (
    Clock,
    attempts_for,
    parts_for,
    receipts,
    run_inbound,
    send_inbound,
    turns_for,
)


class Crash(BaseException):
    """The worker process dies (not an Exception: nothing catches it)."""


async def _crash_after_accept(school, clock: Clock):
    inbound_id = await send_inbound(school.phone, text="hello")
    assert await run_inbound([school.phone]) == 1
    dying = school.outbound(clock=clock)

    async def _die(*_a, **_k):
        raise Crash()

    dying._record = _die
    with pytest.raises(Crash):
        await dying.run_once(only_phones=[school.phone])
    [part] = await parts_for(inbound_id)
    assert part.state == "SENDING" and part.meta_message_id is None
    [attempt] = await attempts_for(part.id)
    assert attempt.outcome == "PENDING"
    assert len(school.meta.accepted) == 1         # the parent has the message
    return inbound_id, part


async def test_receipt_settles_unknown_without_resend(world, v2):
    school = await world.school()
    clock = Clock()
    inbound_id, part = await _crash_after_accept(school, clock)

    clock.advance(timing.PART_LEASE_TEXT_S + 1)
    survivor = school.outbound(clock=clock)
    await survivor.run_once(only_phones=[school.phone])
    [part] = await parts_for(inbound_id)
    assert part.state == "UNKNOWN" and part.reconcile_until is not None
    [attempt] = await attempts_for(part.id)
    assert attempt.outcome == "AMBIGUOUS"

    await receipts(*wf.receipts_for(school.meta.accepted, "delivered"))
    await survivor.run_once(only_phones=[school.phone])
    [part] = await parts_for(inbound_id)
    assert part.state == "ACCEPTED" and part.meta_message_id == school.meta.accepted[0].wamid
    assert part.delivery_status == "DELIVERED"
    assert len(school.meta.requests) == 1          # never re-sent
    assert (await turns_for(inbound_id))[0].delivery_summary == "COMPLETE"


async def test_no_receipt_means_one_ambiguous_retry_at_most(world, v2):
    school = await world.school()
    clock = Clock()
    inbound_id, part = await _crash_after_accept(school, clock)
    survivor = school.outbound(clock=clock)

    clock.advance(timing.PART_LEASE_TEXT_S + 1)
    await survivor.run_once(only_phones=[school.phone])              # → UNKNOWN
    clock.advance(timing.UNKNOWN_RECONCILE_S + 1)
    await survivor.run_once(only_phones=[school.phone])              # → RETRY_WAIT
    [part] = await parts_for(inbound_id)
    assert part.state in ("RETRY_WAIT", "ACCEPTED")
    clock.advance(max(timing.PART_RETRY_DELAYS_S) + 1)
    for _ in range(3):
        await survivor.run_once(only_phones=[school.phone])
    [part] = await parts_for(inbound_id)
    assert part.state == "ACCEPTED"
    assert len(school.meta.requests) == 2           # exactly one ambiguous retry
    attempts = await attempts_for(part.id)
    assert [a.outcome for a in attempts] == ["AMBIGUOUS", "ACCEPTED"]

    # Both copies are later proven delivered: the duplicate is flagged.
    await receipts(*wf.receipts_for(school.meta.accepted, "delivered"))
    clock.advance(1)
    await survivor.run_once(only_phones=[school.phone])
    attempts = await attempts_for(part.id)
    assert [a.duplicate_confirmed for a in attempts] == [True, False]


async def test_second_ambiguous_outcome_fails_uncertain(world, v2):
    school = await world.school()
    clock = Clock()
    inbound_id, part = await _crash_after_accept(school, clock)
    school.meta.script = [wf.TIMEOUT_AFTER_SEND]      # the retry is ambiguous too
    survivor = school.outbound(clock=clock)
    clock.advance(timing.PART_LEASE_TEXT_S + 1)
    await survivor.run_once(only_phones=[school.phone])
    clock.advance(timing.UNKNOWN_RECONCILE_S + 1)
    await survivor.run_once(only_phones=[school.phone])
    clock.advance(max(timing.PART_RETRY_DELAYS_S) + 1)
    await survivor.run_once(only_phones=[school.phone])              # retry: timeout after send
    [part] = await parts_for(inbound_id)
    assert part.state == "UNKNOWN"
    clock.advance(timing.UNKNOWN_RECONCILE_S + 1)
    for _ in range(3):
        clock.advance(max(timing.PART_RETRY_DELAYS_S) + 1)
        await survivor.run_once(only_phones=[school.phone])
    [part] = await parts_for(inbound_id)
    assert (part.state, part.failure_reason) == ("FAILED", "UNCERTAIN")
    assert len(school.meta.requests) == 2           # never a third copy
    assert (await turns_for(inbound_id))[0].delivery_summary == "UNCERTAIN"
