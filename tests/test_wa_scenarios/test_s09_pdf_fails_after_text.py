"""Scenario 9: the text response succeeds but its PDF attachment fails.

The AI answers "your balance is {fact}, here is the invoice" with a text
part and an invoice-PDF part (a recipe). The text is accepted; the media
upload fails (permanently, or transiently on every attempt).

Expected: the inbound is DONE (delivery problems never re-run the turn);
the PDF part ends FAILED; exactly one correction text ("I couldn't send
the invoice PDF…") is planned and delivered after the text, however
many passes run; the turn's delivery summary is PARTIAL.
"""

from __future__ import annotations

from app.services.wa_bot import timing
from tests import wa_fakes as wf
from tests.test_wa_scenarios._support import (
    Clock,
    inbound,
    parts_for,
    run_inbound,
    send_inbound,
    turns_for,
)


def _balance_and_invoice_llm() -> wf.FakeLLM:
    def build(results):
        balance = wf.fact_id(results, "t_bal", "balance")
        return {"message": f"Your balance is {{{balance}}}. Here is the invoice.",
                "deliverables": results["t_pdf"]["deliverables"]}

    return wf.FakeLLM([
        wf.llm_result(wf.tool_use("get_fee_balance", {"child": "c1"}, "t_bal"),
                      wf.tool_use("prepare_invoice_pdf", {"child": "c1"}, "t_pdf")),
        wf.respond_from(build),
    ])


async def _plan(school) -> tuple:
    inbound_id = await send_inbound(school.phone, text="What do I owe? Send the invoice")
    assert await run_inbound([school.phone], llm=_balance_and_invoice_llm()) == 1
    assert (await inbound(inbound_id)).status == "DONE"
    parts = await parts_for(inbound_id)
    assert [p.kind for p in parts] == ["text", "document"]
    return inbound_id, parts


async def _run(school, clock, passes=12):
    dispatcher = school.outbound(clock=clock)
    for _ in range(passes):
        await dispatcher.run_once(only_phones=[school.phone])
        clock.advance(max(timing.PART_RETRY_DELAYS_S) + 1)


async def _assert_one_correction(school, inbound_id) -> None:
    parts = await parts_for(inbound_id)
    by_kind = {p.kind: p for p in parts}
    assert by_kind["text"].state == "ACCEPTED"
    assert by_kind["document"].state == "FAILED"
    corrections = [p for p in parts if p.kind == "correction"]
    assert len(corrections) == 1 and corrections[0].state == "ACCEPTED"
    assert corrections[0].correction_of_part_id == by_kind["document"].id
    texts = school.meta.texts_to(school.phone)
    assert len(texts) == 2                       # the answer, then the correction
    assert "2,000.00" in texts[0]
    assert "invoice PDF" in texts[1]
    assert [a.type for a in school.meta.accepted_to(school.phone)] == ["text", "text"]
    assert (await turns_for(inbound_id))[0].delivery_summary == "PARTIAL"


async def test_permanent_upload_failure_gets_one_correction(world, v2, ai_runtime):
    school = await world.school(ai=True)
    school.meta.media_script = [wf.MEDIA_REJECTED]
    inbound_id, _ = await _plan(school)
    await _run(school, Clock())
    await _assert_one_correction(school, inbound_id)
    assert school.meta.uploads == 1              # a permanent rejection is not retried


async def test_transient_upload_failures_exhaust_then_correct(world, v2, ai_runtime):
    school = await world.school(ai=True)
    school.meta.media_script = [wf.MEDIA_5XX] * timing.PART_MAX_ATTEMPTS
    inbound_id, _ = await _plan(school)
    await _run(school, Clock())
    await _assert_one_correction(school, inbound_id)
    assert school.meta.uploads == timing.PART_MAX_ATTEMPTS
