"""Scenario 15: a message arrives outside the WhatsApp customer-service
window (or the window closes before the reply goes out).

Expected (design §15.8, lead ruling: no template): a message Meta
delivers more than 24 h late is DONE with NO_REPLY and no part, no Meta
call; a planned reply whose window has closed by send time ends EXPIRED
/ WINDOW_CLOSED without calling Meta; Meta's 131047 (window closed) ends
the part EXPIRED with no retry; a DEAD message with the window closed
plans no apology.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.services.wa_bot import claims, timing
from tests import wa_fakes as wf
from tests.test_wa_scenarios._support import (
    Clock,
    drain_outbound,
    expire_inbound_lease,
    inbound,
    parts_for,
    run_inbound,
    send_inbound,
    turns_for,
)


async def test_message_older_than_the_window_gets_no_reply(world, v2):
    school = await world.school()
    inbound_id = await send_inbound(school.phone, text="hello",
                                    ts=datetime.now(UTC) - timedelta(hours=25))
    assert await run_inbound([school.phone]) == 1
    row = await inbound(inbound_id)
    assert row.status == "DONE"
    [turn] = await turns_for(inbound_id)
    assert turn.outcome == "NO_REPLY" and turn.delivery_summary == "NONE"
    assert await parts_for(inbound_id) == []
    await drain_outbound(school)
    assert school.meta.requests == []


async def test_window_closing_before_send_expires_the_part(world, v2):
    school = await world.school()
    inbound_id = await send_inbound(school.phone, text="hello")
    await run_inbound([school.phone])
    clock = Clock()
    clock.advance(timing.WINDOW_S + 60)
    await drain_outbound(school, dispatcher=school.outbound(clock=clock))
    [part] = await parts_for(inbound_id)
    assert part.state == "EXPIRED" and part.failure_reason in ("WINDOW_CLOSED", "STALE")
    assert school.meta.requests == []
    assert (await turns_for(inbound_id))[0].delivery_summary == "UNDELIVERED"


async def test_meta_131047_expires_without_retry(world, v2):
    school = await world.school()
    school.meta.script = [wf.WINDOW_CLOSED_131047]
    inbound_id = await send_inbound(school.phone, text="hello")
    await run_inbound([school.phone])
    clock = Clock()
    dispatcher = school.outbound(clock=clock)
    for _ in range(4):
        await dispatcher.run_once(only_phones=[school.phone])
        clock.advance(max(timing.PART_RETRY_DELAYS_S) + 1)
    [part] = await parts_for(inbound_id)
    assert (part.state, part.failure_reason) == ("EXPIRED", "WINDOW_CLOSED")
    assert len(school.meta.requests) == 1


async def test_dead_letter_outside_the_window_sends_no_apology(world, v2):
    school = await world.school()
    inbound_id = await send_inbound(school.phone, text="hello",
                                    ts=datetime.now(UTC) - timedelta(hours=25))
    for _ in range(timing.INBOUND_MAX_ATTEMPTS):
        await claims.claim_next(limit=5, only_phones=[school.phone])
        await expire_inbound_lease(inbound_id)
    await run_inbound([school.phone])
    assert (await inbound(inbound_id)).status == "DEAD"
    assert await parts_for(inbound_id) == []
    await drain_outbound(school)
    assert school.meta.requests == []
