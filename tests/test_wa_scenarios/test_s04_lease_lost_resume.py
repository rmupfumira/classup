"""Scenario 4: a worker loses its lease and later resumes.

Worker A claims a message and stalls (GC pause, network partition) with
its plan computed but not committed. Its lease expires; worker B
re-claims and answers. Then A wakes up.

Expected: A's late writes are fenced out — its plan commit returns
False and writes nothing (no parts, no turn row, no status change), so
the parent gets exactly B's answer. When A's heartbeat notices the loss
while the turn is still running, the turn is cancelled. A worker that
stalls before its turn even started gets NOT_CLAIMED from the pipeline
and performs no effect.
"""

from __future__ import annotations

import asyncio

from app.services.wa_bot import pipeline
from app.services.wa_bot.inbound_dispatcher import InboundDispatcher
from tests.test_wa_scenarios._support import (
    drain_outbound,
    expire_inbound_lease,
    inbound,
    parts_for,
    run_inbound,
    send_inbound,
    turns_for,
)


class Stall:
    """A turn runner that computes the real plan, then stalls until
    released (``before=True``: stalls before the turn starts)."""

    def __init__(self, *, before: bool = False) -> None:
        self.before = before
        self.paused = asyncio.Event()
        self.release = asyncio.Event()
        self.plans = []
        self.cancelled = False

    async def __call__(self, claim):
        try:
            if self.before:
                self.paused.set()
                await self.release.wait()
            plan = await pipeline.run_turn(claim)
            self.plans.append(plan)
            if not self.before:
                self.paused.set()
                await self.release.wait()
            return plan
        except asyncio.CancelledError:
            self.cancelled = True
            raise


async def _race(school, stall: Stall, *, heartbeat_s: float):
    a = InboundDispatcher(turn_runner=stall, listen=False, heartbeat_s=heartbeat_s)
    task = asyncio.create_task(a.run_once(only_phones=[school.phone]))
    await asyncio.wait_for(stall.paused.wait(), 60)
    return a, task


async def test_late_plan_commit_is_fenced_out(world, v2):
    school = await world.school()
    inbound_id = await send_inbound(school.phone, text="hello")
    stall = Stall()
    a, task = await _race(school, stall, heartbeat_s=3600)
    a_claim_id = (await inbound(inbound_id)).claim_id

    await expire_inbound_lease(inbound_id)
    assert await run_inbound([school.phone]) == 1          # worker B
    after_b = await inbound(inbound_id)
    assert after_b.status == "DONE" and after_b.claim_id != a_claim_id
    b_parts = await parts_for(inbound_id)

    stall.release.set()                                      # A resumes
    assert await asyncio.wait_for(task, 60) == 1
    assert stall.plans and stall.plans[0].parts               # A did plan a reply...
    assert a.claims_lost == 1 and a.turns_done == 0           # ...and it was fenced out
    row = await inbound(inbound_id)
    assert (row.status, row.claim_id, row.claim_version) == (
        "DONE", after_b.claim_id, after_b.claim_version)
    assert [p.id for p in await parts_for(inbound_id)] == [p.id for p in b_parts]
    turns = await turns_for(inbound_id)
    assert len(turns) == 1 and turns[0].claim_id == after_b.claim_id

    await drain_outbound(school)
    assert len(school.meta.accepted_to(school.phone)) == 1


async def test_heartbeat_detects_loss_and_cancels_the_turn(world, v2):
    school = await world.school()
    inbound_id = await send_inbound(school.phone, text="hello")
    stall = Stall()
    a, task = await _race(school, stall, heartbeat_s=0.2)
    await expire_inbound_lease(inbound_id)
    assert await run_inbound([school.phone]) == 1           # B answers
    # A's heartbeat sees the claim gone and cancels its turn (A never
    # needs to be released).
    assert await asyncio.wait_for(task, 30) == 1
    assert stall.cancelled and a.claims_lost == 1
    assert len(await turns_for(inbound_id)) == 1
    await drain_outbound(school)
    assert len(school.meta.accepted_to(school.phone)) == 1


async def test_stall_before_the_turn_has_no_effect(world, v2):
    school = await world.school()
    inbound_id = await send_inbound(school.phone, text="hello")
    stall = Stall(before=True)
    a, task = await _race(school, stall, heartbeat_s=3600)
    await expire_inbound_lease(inbound_id)
    assert await run_inbound([school.phone]) == 1           # B answers
    stall.release.set()
    assert await asyncio.wait_for(task, 60) == 1
    [plan] = stall.plans
    assert plan.turn.reason == "NOT_CLAIMED" and not plan.parts
    assert a.claims_lost == 1
    assert len(await turns_for(inbound_id)) == 1
    await drain_outbound(school)
    assert len(school.meta.accepted_to(school.phone)) == 1
