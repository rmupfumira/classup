"""Scenario 19: a conversation continues after Redis data has been cleared.

The AI keeps its text history in Redis (``whatsapp:bot:<user_id>``, 24 h).
Here Redis is an in-memory fake that loses its data between two turns
(restart / eviction: ``MemoryRedis.flushall``).

Expected:
- the next turn still runs and answers correctly (nothing depends on
  Redis to be *safe*) — PASS today;
- (design §11.2–11.3, Phase 4 / WS-D) the context survives: the AI text
  history is rebuilt from the inbound/outbound logs, and a pending
  clarification lives in ``whatsapp_conversations``. WS-D is not built,
  so these are strict xfails:
  - WA-QA-19a: after Redis is cleared, the model no longer sees the
    previous exchange;
  - WA-QA-19b: answering a CHILD_CHOICE clarification loses the
    original question even with Redis healthy — a clarification turn
    never saves history (``AIEngine.run`` saves only when the reply
    starts with text), and ``TurnContext.pending`` is always None, so
    the model receives only "[I mean Thabo.]".
"""

from __future__ import annotations

import json

import pytest

from tests import wa_fakes as wf
from tests.test_wa_scenarios._support import (
    drain_outbound,
    inbound,
    run_inbound,
    send_inbound,
    turns_for,
)

QUESTION = "How much do I owe?"


def _balance_llm(seen: list, child: str = "c1") -> wf.FakeLLM:
    def call_balance(request):
        seen.append(request)
        return wf.llm_result(wf.tool_use("get_fee_balance", {"child": child}, "t"))

    def answer(results):
        return {"message": f"The balance is {{{wf.fact_id(results, 't', 'balance')}}}."}

    return wf.FakeLLM([call_balance, wf.respond_from(answer)])


async def _two_turns(world, monkeypatch, *, flush: bool):
    redis = wf.MemoryRedis()
    wf.use_redis(monkeypatch, redis)
    school = await world.school(ai=True)
    await send_inbound(school.phone, text=QUESTION)
    await run_inbound([school.phone], llm=_balance_llm([]))
    await drain_outbound(school)
    assert redis.keys_matching("whatsapp:bot:*")          # turn 1 history is cached
    if flush:
        await redis.flushall()
    seen: list = []
    second = await send_inbound(school.phone, text="And what was that again?")
    await run_inbound([school.phone], llm=_balance_llm(seen))
    await drain_outbound(school)
    wf.reset_redis_caches()
    return school, second, seen


async def test_history_kept_while_redis_holds_it(world, v2, ai_runtime, monkeypatch):
    school, second, seen = await _two_turns(world, monkeypatch, flush=False)
    assert QUESTION in json.dumps(seen[0]["messages"])


async def test_turn_still_answered_after_redis_is_cleared(world, v2, ai_runtime, monkeypatch):
    school, second, seen = await _two_turns(world, monkeypatch, flush=True)
    assert (await inbound(second)).status == "DONE"
    [turn] = await turns_for(second)
    assert turn.outcome == "REPLIED_AI"
    texts = school.meta.texts_to(school.phone)
    assert len(texts) == 2 and "2,000.00" in texts[-1] and "{f" not in texts[-1]


@pytest.mark.xfail(strict=True, reason="WA-QA-19a: AI history lives only in Redis; not "
                   "rebuilt from the message logs after Redis loses it (WS-D)")
async def test_history_survives_redis_being_cleared(world, v2, ai_runtime, monkeypatch):
    school, second, seen = await _two_turns(world, monkeypatch, flush=True)
    assert QUESTION in json.dumps(seen[0]["messages"])


@pytest.mark.xfail(strict=True, reason="WA-QA-19b: a CHILD_CHOICE answer loses the original "
                   "question (clarification turns save no history; pending is never stored)")
async def test_clarification_answer_keeps_the_question(world, v2, ai_runtime, monkeypatch):
    wf.use_redis(monkeypatch, wf.MemoryRedis())             # Redis healthy throughout
    school = await world.school(ai=True, n_children=2)
    await send_inbound(school.phone, text=QUESTION)
    await run_inbound([school.phone], llm=wf.FakeLLM([wf.respond(needs_clarification={
        "kind": "CHILD_CHOICE", "question": "Which child do you mean?",
        "options": ["c1", "c2"]})]))
    await drain_outbound(school)
    [clarify] = school.meta.accepted_to(school.phone)
    buttons = clarify.body["interactive"]["action"]["buttons"]
    thabo = next(b["reply"]["id"] for b in buttons if b["reply"]["title"].startswith("Thabo"))
    seen: list = []
    await send_inbound(school.phone, button_id=thabo)
    await run_inbound([school.phone], llm=_balance_llm(seen, child="c2"))
    wf.reset_redis_caches()
    assert QUESTION in json.dumps(seen[0]["messages"])
