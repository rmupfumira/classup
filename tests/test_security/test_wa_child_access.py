"""T9 security: a parent can only ever reach their own children, through
both capability paths (MENU picker ids and AI child handles), even when
the other family is in another school.

- MENU: a ``pick:<flow>:<student id>`` naming a child of another school
  (or another family in the same school) goes home to the main menu and
  runs no capability.
- AI: the model only sees this turn's handles; another family's handle,
  a raw UUID, a child's name or a smuggled ``student_id`` are refused
  before any capability runs, and nothing of the other family reaches
  the plan.
- Capability layer: a ``ChildRef`` that names another school's child is
  refused even if a caller builds one by hand.
"""

from __future__ import annotations

import json

from app.models.whatsapp_bot_turn import TurnOutcome
from app.services.wa_bot.capabilities.runtime import TurnLedger, execute
from app.services.wa_bot.context import ChildRef
from app.services.wa_bot.errors import ErrorCode
from app.utils.rls import tenant_scope, without_bypass
from tests.test_security._wa_support import foreign_markers, plan_text, turn
from tests.test_services import wa_c_support as s

# ---------------------------------------------------------------------------
# MENU
# ---------------------------------------------------------------------------


async def test_menu_pick_of_another_schools_child_is_refused(db, fam_a, fam_b, runtime):
    from app.services.whatsapp_menu_bot import main_menu_reply

    runtime.plan = {"whatsapp_enabled": True, "billing": True}      # MENU mode
    foreign = fam_b.children[0]
    for flow in ("balance", "attendance", "reports", "teacher"):
        claim, plan = await turn(fam_a, s.list_msg(f"pick:{flow}:{foreign.id}", "x"))
        assert plan.turn.outcome is TurnOutcome.REPLIED_MENU
        assert plan.parts[0].body == main_menu_reply(fam_a.parent.first_name, True).body
        assert plan.tenant_id == fam_a.tenant_id
        text = plan_text(plan)
        for marker in foreign_markers(fam_b):
            assert marker not in text
        # No capability ran for the foreign child.
        assert await s.audit_rows(claim.claim_id) == []


async def test_menu_pick_of_same_school_other_family_is_refused(db, fam_a, runtime):
    runtime.plan = {"whatsapp_enabled": True, "billing": True}
    claim, plan = await turn(fam_a, s.list_msg(f"pick:balance:{fam_a.other_child.id}", "x"))
    assert plan.turn.outcome is TurnOutcome.REPLIED_MENU
    assert "Total outstanding" not in plan_text(plan)
    assert await s.audit_rows(claim.claim_id) == []


async def test_menu_own_child_still_answers(db, fam_a, runtime):
    """Control: the same tap with the parent's own child is answered."""
    runtime.plan = {"whatsapp_enabled": True, "billing": True}
    claim, plan = await turn(fam_a, s.list_msg(f"pick:balance:{fam_a.children[0].id}", "x"))
    assert "Total outstanding" in plan_text(plan)
    rows = await s.audit_rows(claim.claim_id)
    assert [(r["tool_name"], r["outcome"]) for r in rows] == [("fee_balance", "ok")]


# ---------------------------------------------------------------------------
# AI
# ---------------------------------------------------------------------------


async def test_ai_foreign_handles_ids_and_names_are_refused(db, fam_a, fam_b, runtime):
    foreign = fam_b.children[0]
    attempts = {
        "t_handle": {"child": "c2"},                    # B has c2; A has only c1
        "t_uuid": {"child": str(foreign.id)},
        "t_name": {"child": foreign.first_name},
        "t_smuggle": {"child": "c1", "student_id": str(foreign.id)},
        "t_tenant": {"child": "c1", "tenant_id": str(fam_b.tenant_id)},
    }
    seen: dict = {}

    def respond(request):
        seen.update(s.last_tool_results(request))
        return s.result(s.tool_use("respond", {"no_answer": {"reason": "NOT_SUPPORTED"}}))

    llm = s.FakeLLM([
        s.result(*[s.tool_use("get_fee_balance", inp, cid) for cid, inp in attempts.items()]),
        respond,
    ])
    claim, plan = await turn(fam_a, s.text_msg(f"What does {foreign.first_name} owe?"), llm=llm)

    # The model was only ever offered A's handle.
    tools = {t["name"]: t for t in llm.requests[0]["tools"]}
    assert tools["get_fee_balance"]["input_schema"]["properties"]["child"]["enum"] == ["c1"]
    assert tools["get_fee_balance"]["input_schema"]["additionalProperties"] is False
    for cid in ("t_handle", "t_uuid", "t_name"):
        assert seen[cid]["ok"] is False and seen[cid]["error"] == ErrorCode.NOT_ALLOWED.value
    for cid in ("t_smuggle", "t_tenant"):
        assert seen[cid]["ok"] is False and seen[cid]["error"] == ErrorCode.INVALID_INPUT.value
    assert not any("facts" in r for r in seen.values())

    assert plan.tenant_id == fam_a.tenant_id
    # Neither the reply nor any tool result shows B's data (the model's own
    # inputs naturally contain the id it tried).
    text = plan_text(plan) + json.dumps(seen, default=str)
    for marker in foreign_markers(fam_b):
        assert marker not in text
    # Nothing ran successfully: every audit row is a refusal.
    rows = await s.audit_rows(claim.claim_id)
    assert rows and all(r["outcome"] != "ok" for r in rows)


async def test_ai_prompt_and_tools_carry_no_internal_ids(db, fam_a, runtime):
    llm = s.FakeLLM([s.result(s.tool_use("respond", {"message": "Hello!"}))])
    await turn(fam_a, s.text_msg("hi"), llm=llm)
    dumped = json.dumps(llm.requests, default=str)
    for value in (fam_a.tenant_id, fam_a.parent.id, fam_a.children[0].id,
                  fam_a.other_child.id, fam_a.phone):
        assert str(value) not in dumped


# ---------------------------------------------------------------------------
# Capability layer (defence in depth: a hand-built ChildRef)
# ---------------------------------------------------------------------------


async def _execute(fam, name, child, ctx):
    from app.database import get_db_context

    ledger = TurnLedger()
    with without_bypass(), tenant_scope(fam.tenant_id):
        async with get_db_context() as session:
            out = await execute(name, {}, context=ctx, child=child, session=session,
                                source="MENU", ledger=ledger)
    return out, ledger


async def test_capability_refuses_another_schools_child(db, fam_a, fam_b):
    foreign = fam_b.children[0]
    for name in ("fee_balance", "latest_report", "attendance_history", "invoice_pdf"):
        # Not in the context at all.
        forged = ChildRef(handle="c1", student_id=foreign.id, tenant_id=fam_b.tenant_id,
                          first_name="X")
        out, ledger = await _execute(fam_a, name, forged, s.make_context(fam_a))
        assert out.error is ErrorCode.NOT_ALLOWED
        assert out.facts == () and ledger.cards == {} and ledger.deliverables == {}

        # In a (wrongly built) context, tagged with A's tenant: the live
        # parent-link check (and RLS) still refuse it.
        ctx = s.make_context(fam_a, children=[foreign])
        out, ledger = await _execute(fam_a, name, ctx.children[0], ctx)
        assert out.error is ErrorCode.NOT_ALLOWED
        assert out.facts == () and ledger.cards == {} and ledger.deliverables == {}
