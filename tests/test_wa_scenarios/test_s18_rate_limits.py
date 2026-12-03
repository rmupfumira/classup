"""Scenario 18: rate limits — Meta (429, 131056) and the LLM provider.

Expected:
- Meta 429 / 131056 mean "not processed": the part waits (RETRY_WAIT,
  at least ``RATE_LIMIT_MIN_DELAY_S`` or Meta's Retry-After), is not
  re-sent before that, and is then delivered once; a part that is rate
  limited on every attempt ends FAILED / ATTEMPTS_EXHAUSTED after
  ``PART_MAX_ATTEMPTS`` calls (never a tight loop).
- An LLM rate limit answers from MENU in the same turn
  (FALLBACK_MENU, reason LLM_RATE_LIMIT).
- A sender flooding the webhook is capped at 30 stored messages a minute
  even without Redis (Postgres count), and still gets 200s.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

from app.services.wa_bot import timing
from tests import wa_fakes as wf
from tests.test_wa_scenarios._support import (
    Clock,
    drain_outbound,
    inbounds_for,
    parts_for,
    run_inbound,
    send_inbound,
    turns_for,
)


async def _planned(school):
    inbound_id = await send_inbound(school.phone, text="hello")
    await run_inbound([school.phone])
    return inbound_id


async def test_meta_429_waits_then_delivers_once(world, v2):
    school = await world.school()
    school.meta.script = [wf.RATE_429]
    inbound_id = await _planned(school)
    clock = Clock()
    dispatcher = school.outbound(clock=clock)
    await dispatcher.run_once(only_phones=[school.phone])
    [part] = await parts_for(inbound_id)
    assert part.state == "RETRY_WAIT"
    assert part.next_attempt_at >= clock.now + timedelta(seconds=timing.RATE_LIMIT_MIN_DELAY_S - 1)
    await dispatcher.run_once(only_phones=[school.phone])        # too early
    assert len(school.meta.requests) == 1
    clock.advance(timing.RATE_LIMIT_MIN_DELAY_S + 1)
    await dispatcher.run_once(only_phones=[school.phone])
    [part] = await parts_for(inbound_id)
    assert part.state == "ACCEPTED"
    assert len(school.meta.requests) == 2 and len(school.meta.accepted) == 1


async def test_pair_rate_131056_honours_retry_after(world, v2):
    school = await world.school()
    school.meta.script = [wf.Act("error", status=400, code=131056, retry_after=20)]
    inbound_id = await _planned(school)
    clock = Clock()
    dispatcher = school.outbound(clock=clock)
    await dispatcher.run_once(only_phones=[school.phone])
    [part] = await parts_for(inbound_id)
    assert part.state == "RETRY_WAIT"
    assert part.next_attempt_at >= clock.now + timedelta(seconds=19)
    clock.advance(21)
    await dispatcher.run_once(only_phones=[school.phone])
    assert (await parts_for(inbound_id))[0].state == "ACCEPTED"
    assert len(school.meta.accepted) == 1


async def test_persistent_rate_limit_gives_up_after_max_attempts(world, v2):
    school = await world.school()
    school.meta.script = [wf.RATE_429] * (timing.PART_MAX_ATTEMPTS + 2)
    inbound_id = await _planned(school)
    clock = Clock()
    dispatcher = school.outbound(clock=clock)
    for _ in range(timing.PART_MAX_ATTEMPTS + 3):
        await dispatcher.run_once(only_phones=[school.phone])
        clock.advance(max(timing.PART_RETRY_DELAYS_S) + timing.RATE_LIMIT_MIN_DELAY_S + 1)
    [part] = await parts_for(inbound_id)
    assert (part.state, part.failure_reason) == ("FAILED", "ATTEMPTS_EXHAUSTED")
    assert len(school.meta.requests) == timing.PART_MAX_ATTEMPTS
    assert (await turns_for(inbound_id))[0].delivery_summary == "UNDELIVERED"


async def test_llm_rate_limit_answers_from_menu(world, v2, ai_runtime):
    school = await world.school(ai=True)
    inbound_id = await send_inbound(school.phone, text="What do I owe?")
    await run_inbound([school.phone], llm=wf.FakeLLM([wf.llm_rate_limited()]))
    [turn] = await turns_for(inbound_id)
    assert (turn.outcome, turn.reason) == ("FALLBACK_MENU", "LLM_RATE_LIMIT")
    await drain_outbound(school)
    assert len(school.meta.accepted_to(school.phone)) == 1


async def test_webhook_flood_is_capped_without_redis(world, v2):
    phone = world.phone()
    for i in range(32):
        body = wf.inbound_body(wf.inbound_message(phone, text=f"spam {i}",
                                                  msg_id=f"wamid.QAFLOOD{uuid.uuid4().hex}"))
        assert (await wf.post_webhook(body)).status_code == 200
    assert len(await inbounds_for(phone)) == 30
