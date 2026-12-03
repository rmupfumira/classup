"""Scenario 6: Redis becomes unavailable while pending messages exist.

Messages are stored while Redis is up; then Redis goes down (every
command raises ``ConnectionError``); more messages arrive during the
outage.

Expected: nothing is lost or stuck — the work queue is Postgres, so the
dispatchers claim and answer every pending message (backlog collapse
applies as usual); the webhook keeps storing during the outage (the
per-phone rate limit falls back to a Postgres count); MENU answers are
unaffected; an AI school's Redis-backed daily caps fail closed, so its
turns are answered from MENU (FALLBACK_MENU), never dropped.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from tests import wa_fakes as wf
from tests.test_wa_scenarios._support import (
    drain_outbound,
    inbound,
    run_inbound,
    send_inbound,
    turns_for,
)


async def test_pending_messages_survive_a_redis_outage(world, v2, monkeypatch):
    from app.services import ai_config
    from tests.test_services import wa_c_support as s

    cfg = s.ai_config()

    async def _cfg(_db):
        return cfg

    monkeypatch.setattr(ai_config, "get_config", _cfg)    # AI configured; caps NOT patched
    menu_school = await world.school()
    ai_school = await world.school(ai=True)
    wf.use_redis(monkeypatch, wf.MemoryRedis())
    t0 = datetime.now(UTC) - timedelta(seconds=30)
    before = [await send_inbound(menu_school.phone, text="hello", ts=t0),
              await send_inbound(ai_school.phone, text="what do I owe?", ts=t0)]

    down = wf.FailingRedis()
    wf.use_redis(monkeypatch, down)
    during = [await send_inbound(menu_school.phone, list_id="menu:balance",
                                 ts=t0 + timedelta(seconds=5))]
    assert down.calls > 0           # the gateway did try Redis and fell back

    phones = [menu_school.phone, ai_school.phone]
    assert await run_inbound(phones, rounds=4) >= 3
    for inbound_id in [*before, *during]:
        assert (await inbound(inbound_id)).status in ("DONE", "SKIPPED")
    assert (await inbound(during[0])).status == "DONE"

    [ai_turn] = await turns_for(before[1])
    assert ai_turn.outcome == "FALLBACK_MENU"
    assert ai_turn.reason and ai_turn.reason.startswith("AI_CAP")

    await drain_outbound(menu_school)
    await drain_outbound(ai_school)
    balance = " ".join(menu_school.meta.texts_to(menu_school.phone))
    assert "2,000.00" in balance      # the balance answer reached the parent
    assert ai_school.meta.accepted_to(ai_school.phone)   # the AI parent got the menu
    wf.reset_redis_caches()
