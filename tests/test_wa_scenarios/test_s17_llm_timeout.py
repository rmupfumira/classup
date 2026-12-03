"""Scenario 17: an external LLM request times out.

Expected: a per-call timeout (``LLMError(TIMEOUT)``) or a model that
hangs past the AI loop budget falls back to the MENU answer in the same
turn (FALLBACK_MENU, reason LLM_TIMEOUT / AI_TIMEOUT), counted by the
circuit breaker; after enough failures the breaker opens and AI turns go
straight to MENU without calling the model. A turn that overruns the
hard turn deadline is not committed: the inbound goes RETRY_WAIT
(TURN_DEADLINE) and the next attempt answers once.
"""

from __future__ import annotations

from app.services.wa_bot.engines import ai as ai_engine
from tests import wa_fakes as wf
from tests.test_wa_scenarios._support import (
    drain_outbound,
    inbound,
    make_inbound_due,
    parts_for,
    run_inbound,
    send_inbound,
    turns_for,
)


async def _ask(school, llm, text="What do I owe?", **kw):
    inbound_id = await send_inbound(school.phone, text=text)
    await run_inbound([school.phone], llm=llm, **kw)
    return inbound_id


async def test_per_call_timeout_falls_back_to_menu(world, v2, ai_runtime):
    school = await world.school(ai=True)
    inbound_id = await _ask(school, wf.FakeLLM([wf.llm_timeout()]))
    [turn] = await turns_for(inbound_id)
    assert (turn.outcome, turn.reason) == ("FALLBACK_MENU", "LLM_TIMEOUT")
    assert [p.kind for p in await parts_for(inbound_id)] == ["interactive_list"]
    await drain_outbound(school)
    assert len(school.meta.accepted_to(school.phone)) == 1
    assert len(ai_runtime.breaker._fails) == 1


async def test_hanging_model_hits_the_loop_budget(world, v2, ai_runtime, monkeypatch):
    monkeypatch.setattr(ai_engine, "WHOLE_LOOP_TIMEOUT_S", 0.5)
    school = await world.school(ai=True)
    inbound_id = await _ask(school, wf.FakeLLM([wf.Sleep(5, wf.respond(message="late"))]))
    [turn] = await turns_for(inbound_id)
    assert (turn.outcome, turn.reason) == ("FALLBACK_MENU", "AI_TIMEOUT")
    await drain_outbound(school)
    assert "late" not in school.meta.texts_to(school.phone)


async def test_breaker_opens_after_repeated_timeouts(world, v2, ai_runtime):
    school = await world.school(ai=True)
    for _ in range(ai_runtime.breaker.threshold):
        await _ask(school, wf.FakeLLM([wf.llm_timeout()]))
    llm = wf.FakeLLM([wf.respond(message="should not be called")])
    inbound_id = await _ask(school, llm)
    [turn] = await turns_for(inbound_id)
    assert (turn.outcome, turn.reason) == ("FALLBACK_MENU", "BREAKER_OPEN")
    assert llm.requests == []


async def test_turn_deadline_overrun_is_retried(world, v2, ai_runtime):
    school = await world.school(ai=True)
    hang = wf.FakeLLM([wf.Sleep(30, wf.respond(message="late"))])
    inbound_id = await _ask(school, hang, turn_deadline_s=1.0, task_timeout_s=3.0)
    row = await inbound(inbound_id)
    assert row.status == "RETRY_WAIT" and row.last_error_class == "TURN_DEADLINE"
    assert await turns_for(inbound_id) == [] and await parts_for(inbound_id) == []

    await make_inbound_due(inbound_id)

    def answer(results):
        return {"message": f"Your balance is {{{wf.fact_id(results, 't', 'balance')}}}."}

    ok = wf.FakeLLM([wf.llm_result(wf.tool_use("get_fee_balance", {"child": "c1"}, "t")),
                     wf.respond_from(answer)])
    await run_inbound([school.phone], llm=ok)
    assert (await inbound(inbound_id)).status == "DONE"
    await drain_outbound(school)
    [text] = school.meta.texts_to(school.phone)
    assert "2,000.00" in text and "late" not in text
