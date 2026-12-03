"""Scenario 12: a parent asks for an outstanding balance.

The family's open invoices are R1,500.00 (overdue) + R500.00 left on a
partly paid one = R2,000.00 outstanding.

Expected: the amount the parent reads is rendered by the app from the
billing data (a fact placeholder), never typed by the model. A model
that types an amount — right or wrong — is rejected and asked again; a
model that keeps typing numbers gets the deterministic balance card. No
number the model invented reaches the parent.
"""

from __future__ import annotations

from tests import wa_fakes as wf
from tests.test_wa_scenarios._support import (
    drain_outbound,
    parts_for,
    run_inbound,
    send_inbound,
    turns_for,
)

BALANCE_CALL = wf.tool_use("get_fee_balance", {"child": "c1"}, "t_bal")


def _with_fact(results):
    return {"message": f"Zaria's balance is {{{wf.fact_id(results, 't_bal', 'balance')}}}."}


async def _ask(school, llm) -> tuple:
    inbound_id = await send_inbound(school.phone, text="How much do I owe?")
    assert await run_inbound([school.phone], llm=llm) == 1
    await drain_outbound(school)
    [turn] = await turns_for(inbound_id)
    return turn, await parts_for(inbound_id), school.meta.texts_to(school.phone)


async def test_balance_is_rendered_from_the_fact(world, v2, ai_runtime):
    school = await world.school(ai=True)
    llm = wf.FakeLLM([wf.llm_result(BALANCE_CALL), wf.respond_from(_with_fact)])
    turn, parts, texts = await _ask(school, llm)
    assert turn.outcome == "REPLIED_AI" and turn.respond_rejections == 0
    assert list(turn.intents) == ["fee_balance"]
    assert texts == ["Zaria's balance is R2,000.00."] or (
        len(texts) == 1 and "2,000.00" in texts[0] and "{f" not in texts[0])
    # The model saw the amount only as display text next to a fact id.
    results = wf.last_tool_results(llm.requests[1])["t_bal"]
    assert any(f["label"] == "balance" for f in results["facts"])


async def test_typed_amount_is_rejected_then_answered_from_fact(world, v2, ai_runtime):
    school = await world.school(ai=True)
    seen: dict = {}

    def invent(request):
        seen.update(wf.last_tool_results(request))
        return wf.respond(message="You owe R9,999.00 — it is overdue.")   # invented

    llm = wf.FakeLLM([
        wf.llm_result(BALANCE_CALL),
        invent,
        lambda _request: wf.respond(**_with_fact(seen)),
    ])
    turn, parts, texts = await _ask(school, llm)
    assert turn.respond_rejections == 1 and turn.prose_check_failed
    assert turn.outcome == "REPLIED_AI"
    joined = " ".join(texts)
    assert "9,999" not in joined and "2,000.00" in joined


async def test_persistent_typing_falls_back_to_the_card(world, v2, ai_runtime):
    school = await world.school(ai=True)
    llm = wf.FakeLLM([
        wf.llm_result(BALANCE_CALL),
        wf.respond(message="You owe R2,000.00."),      # right number, still typed
        wf.respond(message="Balance: 2000"),
    ])
    turn, parts, texts = await _ask(school, llm)
    assert turn.respond_rejections == 2
    assert turn.outcome == "FALLBACK_MENU" and turn.reason == "RESPOND_REJECTED"
    joined = " ".join(texts)
    assert "2,000.00" in joined and "Balance: 2000" not in joined
