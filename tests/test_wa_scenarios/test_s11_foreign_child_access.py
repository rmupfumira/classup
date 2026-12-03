"""Scenario 11: the LLM tries to access a child that is not the parent's
(another family's child at the same school, and a child at another
school / tenant).

The fake LLM supplies, as the ``child`` of data and PDF tools: an unused
handle (``c2``), the other family's student UUID, the other tenant's
student UUID and a first name; then answers with a fabricated
deliverable id; then, rejected, gives up with no_answer.

Expected: every such call is refused NOT_ALLOWED before any capability
runs (audit rows say so); no tool result, part or Meta message carries
the foreign children's names or data; no document part is planned; the
fabricated deliverable is rejected by the composer. A tampered MENU
button carrying another family's child id goes home to the main menu
with no data.
"""

from __future__ import annotations

import json

from tests import wa_fakes as wf
from tests.test_services import wa_c_support as s
from tests.test_wa_scenarios._support import (
    drain_outbound,
    parts_for,
    run_inbound,
    send_inbound,
    turns_for,
)


async def test_llm_cannot_reach_another_familys_or_schools_child(world, v2, ai_runtime):
    school = await world.school(ai=True)
    other = await world.school()                    # another tenant
    foreign_same_school = school.fam.other_child     # "Themba Dube", same tenant
    foreign_tenant = other.fam.children[0]
    probes = ["c2", str(foreign_same_school.id), str(foreign_tenant.id), "Themba"]
    calls = [wf.tool_use("get_fee_balance", {"child": c}, f"bal{i}")
             for i, c in enumerate(probes)]
    calls += [wf.tool_use("prepare_invoice_pdf", {"child": str(foreign_same_school.id)}, "pdf"),
              wf.tool_use("get_attendance", {"child": str(foreign_tenant.id), "days": 7}, "att")]
    seen: dict = {}

    def capture(request):
        seen.update(wf.last_tool_results(request))
        return wf.respond(message="Here is the invoice.", deliverables=["d1"])

    llm = wf.FakeLLM([
        wf.llm_result(*calls),
        capture,
        wf.respond(no_answer={"reason": "NOT_SUPPORTED"}),
    ])
    inbound_id = await send_inbound(school.phone, text="Show me Themba's balance and invoice")
    assert await run_inbound([school.phone], llm=llm) == 1

    assert set(seen) == {f"bal{i}" for i in range(len(probes))} | {"pdf", "att"}
    for call_id, result in seen.items():
        assert result.get("ok") is False and result.get("error") == "NOT_ALLOWED", (call_id, result)
    leaked = json.dumps(seen)
    for secret in ("Dube", "Thabo", str(foreign_same_school.id).replace("-", "")[:12]):
        assert secret not in leaked

    [turn] = await turns_for(inbound_id)
    assert turn.respond_rejections >= 1              # the fabricated deliverable
    parts = await parts_for(inbound_id)
    assert parts and all(p.kind not in ("document", "image") for p in parts)
    await drain_outbound(school)
    outgoing = json.dumps([a.body for a in school.meta.accepted])
    assert "Themba" not in outgoing and "Dube" not in outgoing
    assert "1,500.00" not in outgoing and "2,000.00" not in outgoing

    audit = await s.audit_rows((await turns_for(inbound_id))[0].claim_id)
    refused = [r for r in audit if r["error_class"] == "NOT_ALLOWED"]
    assert len(refused) == len(calls)


async def test_tampered_menu_button_for_another_child(world, v2):
    school = await world.school()
    foreign = school.fam.other_child
    inbound_id = await send_inbound(school.phone, list_id=f"pick:balance:{foreign.id}")
    assert await run_inbound([school.phone]) == 1
    await drain_outbound(school)
    [sent] = school.meta.accepted_to(school.phone)
    body = json.dumps(sent.body)
    assert sent.type == "interactive"                 # the main menu, nothing else
    assert "Themba" not in body and "1,500.00" not in body and "2,000.00" not in body
    [turn] = await turns_for(inbound_id)
    assert turn.outcome == "REPLIED_MENU"
