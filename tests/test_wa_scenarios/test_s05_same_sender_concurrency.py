"""Scenario 5: two messages from the same sender arrive concurrently.

Expected: one turn at a time per sender, even with several dispatchers
racing; messages are taken in Meta's order (``provider_ts``) whatever
order the webhooks arrived in; flow-critical messages (STOP / START) are
all applied in that order and the final state reflects the newest one;
replies go out in the same order. Chit-chat backlog collapses: the
older menu tap is SKIPPED and only the newest is answered.
"""

from __future__ import annotations

import asyncio
import random
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.database import async_session_factory
from app.models import User
from app.services.wa_bot import pipeline
from app.utils.rls import rls_bypass
from tests import wa_fakes as wf
from tests.test_wa_scenarios._support import (
    drain_outbound,
    inbound,
    inbounds_for,
    run_inbound,
    send_inbound,
)


class Tracker:
    """Wraps the real turn: records order and per-sender concurrency."""

    def __init__(self) -> None:
        self.active: dict[str, int] = {}
        self.max_active = 0
        self.order: list = []

    async def __call__(self, claim):
        n = self.active.get(claim.from_phone, 0) + 1
        self.active[claim.from_phone] = n
        self.max_active = max(self.max_active, n)
        self.order.append(claim.inbound_id)
        try:
            await asyncio.sleep(0.3)   # widen the race window
            return await pipeline.run_turn(claim)
        finally:
            self.active[claim.from_phone] -= 1


async def _opted_in(user_id) -> bool:
    with rls_bypass("test: qa read"):
        async with async_session_factory() as session:
            return (await session.execute(
                select(User.whatsapp_opted_in).where(User.id == user_id))).scalar_one()


async def _race(phone: str, tracker: Tracker, workers: int = 3, rounds: int = 4) -> None:
    async def worker():
        for _ in range(rounds):
            await run_inbound([phone], turn_runner=tracker)
    await asyncio.gather(*(worker() for _ in range(workers)))


async def test_stop_then_start_applied_in_meta_order(world, v2):
    school = await world.school()
    t0 = datetime.now(UTC) - timedelta(seconds=10)
    stop_msg = wf.inbound_message(school.phone, text="STOP", ts=int(t0.timestamp()))
    start_msg = wf.inbound_message(school.phone, text="START",
                                   ts=int((t0 + timedelta(seconds=2)).timestamp()))
    # Webhooks arrive concurrently, the newer one first.
    responses = await asyncio.gather(
        wf.post_webhook(wf.inbound_body(start_msg)), wf.post_webhook(wf.inbound_body(stop_msg)))
    assert [r.status_code for r in responses] == [200, 200]

    tracker = Tracker()
    await _race(school.phone, tracker)
    rows = await inbounds_for(school.phone)           # provider_ts order
    assert [r.meta_message_id for r in rows] == [stop_msg["id"], start_msg["id"]]
    assert [r.status for r in rows] == ["DONE", "DONE"]
    assert tracker.order == [r.id for r in rows]       # STOP's turn ran first
    assert tracker.max_active == 1
    assert await _opted_in(school.fam.parent.id) is True

    await drain_outbound(school)
    texts = school.meta.texts_to(school.phone)
    assert len(texts) == 2
    assert "START" in texts[0]                          # STOP confirmation (says how to resume)
    assert texts[1] != texts[0]                         # then the START confirmation


async def test_menu_backlog_collapses_one_turn_at_a_time(world, v2):
    school = await world.school()
    t0 = datetime.now(UTC) - timedelta(seconds=10)
    older = await send_inbound(school.phone, list_id="menu:balance", ts=t0)
    newer = await send_inbound(school.phone, list_id="menu:help", ts=t0 + timedelta(seconds=1))
    tracker = Tracker()
    await _race(school.phone, tracker)
    assert tracker.max_active == 1
    assert (await inbound(older)).status == "SKIPPED"
    assert (await inbound(newer)).status == "DONE"
    await drain_outbound(school)
    accepted = school.meta.accepted_to(school.phone)
    # The catch-up apology, then the help answer: one reply, in order;
    # the superseded balance request is not answered.
    texts = [wf.message_text(a.body) for a in accepted]
    assert texts[0] == "Sorry for the slow reply." and len(texts) == 2
    assert not any("2,000.00" in t for t in texts)


def _settings_write(statement: str) -> bool:
    s = statement.lower()
    return "system_settings" in s and ("insert" in s or "update" in s)


@pytest.mark.xfail(strict=True, reason="WA-QA-05: remember_business_number swallows a failed "
                   "system_settings write without rolling back; the turn then dies with "
                   "PendingRollbackError (DB_ERROR) and is retried")
async def test_business_number_write_failure_does_not_poison_the_turn(world, v2):
    """Concurrent first turns (several senders, or several workers) all
    try to store Meta's display number; all but one hit the unique key on
    ``system_settings``. The step is documented best-effort, so the turn
    must still answer in its first attempt. Simulated here by failing the
    write itself (a unique violation behaves the same: the shared turn
    session is left in a failed transaction)."""
    school = await world.school()
    display = "+27 21 555 " + "".join(random.choice("0123456789") for _ in range(4))
    body = wf.inbound_body(wf.inbound_message(school.phone, text="hello"), display=display)
    assert (await wf.post_webhook(body)).status_code == 200
    # Fail every write for the whole test, so the shared config never changes.
    with wf.DBFailure(_settings_write, times=10, server_error=True) as failure:
        assert await run_inbound([school.phone]) == 1
        [row] = await inbounds_for(school.phone)
        assert failure.hits >= 1
        assert row.status == "DONE", (row.status, row.last_error_class)
