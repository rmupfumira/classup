"""Scenario 16: a database connection fails during a turn.

``DBFailure`` makes Postgres drop the connection on a chosen statement:
the sender lookup inside the turn, the plan commit's DONE transition,
or a capability's billing query.

Expected (design §14.5): a Postgres error is recoverable — the inbound
goes RETRY_WAIT with ``last_error_class = DB_ERROR`` (nothing of the
failed attempt is committed: no turn row, no parts), the next attempt
answers exactly once. A failure inside a capability is answered
honestly ("couldn't fetch that right now") or retried — never with a
wrong figure.
"""

from __future__ import annotations

import json

import pytest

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


def _sender_lookup(statement: str) -> bool:
    s = statement.lower()
    return "from users" in s and "whatsapp_phone" in s


def _plan_commit(statement: str) -> bool:
    s = " ".join(statement.split()).lower()
    return "update whatsapp_inbound_messages set status = 'done'" in s


async def _retry_then_answer(school, inbound_id, failure: wf.DBFailure) -> None:
    with failure:
        assert await run_inbound([school.phone]) == 1
    assert failure.hits == 1
    row = await inbound(inbound_id)
    assert row.status == "RETRY_WAIT" and row.last_error_class == "DB_ERROR"
    assert row.attempts == 1 and row.next_attempt_at is not None
    assert await turns_for(inbound_id) == [] and await parts_for(inbound_id) == []

    assert await run_inbound([school.phone]) == 0        # not due yet
    await make_inbound_due(inbound_id)
    assert await run_inbound([school.phone]) == 1
    row = await inbound(inbound_id)
    assert row.status == "DONE" and row.attempts == 2
    assert len(await turns_for(inbound_id)) == 1
    await drain_outbound(school)
    assert len(school.meta.accepted_to(school.phone)) == 1


async def test_connection_lost_mid_turn_is_retried(world, v2):
    school = await world.school()
    inbound_id = await send_inbound(school.phone, text="hello")
    await _retry_then_answer(school, inbound_id, wf.DBFailure(_sender_lookup))


async def test_connection_lost_at_plan_commit_is_retried(world, v2):
    school = await world.school()
    inbound_id = await send_inbound(school.phone, text="hello")
    await _retry_then_answer(school, inbound_id, wf.DBFailure(_plan_commit))


async def test_capability_query_failure_never_shows_a_wrong_balance(world, v2):
    school = await world.school()
    inbound_id = await send_inbound(school.phone, list_id="menu:balance")
    failure = wf.DBFailure("billing_invoices")
    with failure:
        await run_inbound([school.phone])
    assert failure.hits == 1
    row = await inbound(inbound_id)
    if row.status == "RETRY_WAIT":
        await make_inbound_due(inbound_id)
        await run_inbound([school.phone])
        row = await inbound(inbound_id)
    assert row.status == "DONE"
    await drain_outbound(school)
    [text] = school.meta.texts_to(school.phone)
    assert "2,000.00" in text or "couldn't fetch" in text
    for wrong in ("R0.00", "1,500.00 outstanding", "500.00 outstanding"):
        assert wrong not in text


@pytest.mark.xfail(strict=True, reason="WA-QA-16: the AI engine saves Redis history before the "
                   "fenced plan commit; a failed commit leaves an undelivered answer in history")
async def test_failed_commit_leaves_no_phantom_ai_history(world, v2, ai_runtime, monkeypatch):
    """The parent never received attempt 1's answer (its plan commit
    failed), so attempt 2's model must not be told it was said."""
    wf.use_redis(monkeypatch, wf.MemoryRedis())
    school = await world.school(ai=True)

    def balance_llm(marker: str, seen: list) -> wf.FakeLLM:
        def call(request):
            seen.append(request)
            return wf.llm_result(wf.tool_use("get_fee_balance", {"child": "c1"}, "t"))

        def answer(results):
            return {"message": f"{marker} the balance is "
                               f"{{{wf.fact_id(results, 't', 'balance')}}}."}
        return wf.FakeLLM([call, wf.respond_from(answer)])

    inbound_id = await send_inbound(school.phone, text="What do I owe?")
    failure = wf.DBFailure(_plan_commit)
    with failure:
        await run_inbound([school.phone], llm=balance_llm("Phantom:", []))
    assert failure.hits == 1 and (await inbound(inbound_id)).status == "RETRY_WAIT"
    await make_inbound_due(inbound_id)
    seen: list = []
    await run_inbound([school.phone], llm=balance_llm("Delivered:", seen))
    await drain_outbound(school)
    wf.reset_redis_caches()
    assert [t.split(" the")[0] for t in school.meta.texts_to(school.phone)] == ["Delivered:"]
    assert "Phantom:" not in json.dumps(seen[0]["messages"])
