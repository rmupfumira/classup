"""Scenario 14: a parent asks something that cannot be answered from the
available data.

Expected: the model's no_answer becomes the app's fixed, honest "I can't
answer that" text (with a way forward), never an invented answer; a
knowledge search that finds nothing is recorded on the turn
(``knowledge_no_answer``) and answered with no_answer
KNOWLEDGE_NOT_FOUND; the turn is REPLIED_AI and delivered. A MENU-only
school answers free text with the main menu.
"""

from __future__ import annotations

from datetime import date, timedelta

from tests import wa_fakes as wf
from tests.test_wa_scenarios._support import (
    drain_outbound,
    parts_for,
    run_inbound,
    send_inbound,
    turns_for,
)


async def _ask(school, text, llm=None):
    inbound_id = await send_inbound(school.phone, text=text)
    assert await run_inbound([school.phone], llm=llm) == 1
    await drain_outbound(school)
    [turn] = await turns_for(inbound_id)
    return turn, await parts_for(inbound_id), school.meta.texts_to(school.phone)


async def test_out_of_scope_gets_the_fixed_no_answer(world, v2, ai_runtime):
    school = await world.school(ai=True)
    llm = wf.FakeLLM([wf.respond(no_answer={"reason": "OUT_OF_SCOPE"})])
    turn, parts, texts = await _ask(school, "What's the capital of Peru?", llm)
    assert turn.outcome == "REPLIED_AI"
    assert parts and all(p.state == "ACCEPTED" for p in parts)
    assert texts and "Lima" not in " ".join(texts)
    assert turn.knowledge_no_answer is False


async def test_knowledge_search_with_no_hit(db, world, v2, ai_runtime):
    from app.services.knowledge_service import get_knowledge_service
    from app.utils.tenant_context import _current_user_id, _current_user_role, _tenant_id

    school = await world.school(ai=True)
    svc = get_knowledge_service()
    admin = school.fam.admin
    tokens = (_tenant_id.set(school.tenant_id), _current_user_id.set(admin.id),
              _current_user_role.set(admin.role))
    try:
        version = await svc.create_authored(
            db, title="Sick child policy", language="en",
            body="Children with a fever must stay at home for 24 hours after the fever.",
            effective_from=date.today() - timedelta(days=1))
        await svc.submit(db, version.id)
        await svc.approve(db, version.id)
        await svc.publish(db, version.id)
    finally:
        _current_user_role.reset(tokens[2])
        _current_user_id.reset(tokens[1])
        _tenant_id.reset(tokens[0])

    found = {}

    def give_up(request):
        found.update(wf.last_tool_results(request))
        return wf.respond(no_answer={"reason": "KNOWLEDGE_NOT_FOUND"})

    llm = wf.FakeLLM([
        wf.llm_result(wf.tool_use("search_school_knowledge",
                                  {"query": "swimming gala transport arrangements"}, "k")),
        give_up,
    ])
    turn, parts, texts = await _ask(school, "How are kids transported to the swimming gala?", llm)
    assert found["k"].get("ok", True) is not False
    assert not [f for f in found["k"].get("facts", []) if "excerpt" in f["label"]]
    assert turn.knowledge_no_answer is True and turn.knowledge_hits == 0
    assert turn.citations == []
    assert turn.outcome == "REPLIED_AI" and texts
    assert "fever" not in " ".join(texts)


async def test_menu_school_answers_free_text_with_the_menu(world, v2):
    school = await world.school()
    turn, parts, texts = await _ask(school, "Is there school on Friday?")
    assert turn.outcome == "REPLIED_MENU"
    assert [p.kind for p in parts] == ["interactive_list"]
