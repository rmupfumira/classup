"""P1: answer modes and the citation rule through the whole v2 pipeline
(webhook → queue → turn → parts → fake Meta), with ``WA_ANSWER_MODES``
on (default) and off.

- A knowledge answer whose model left out the citation is delivered with
  the app-rendered citation; the turn records ``answer_mode=KNOWLEDGE``
  and the one hit used. Off: no citation appended, every hit recorded.
- A data answer whose model keeps implying a status ("all sorted") is
  rejected twice and the parent gets the deterministic balance card;
  ``answer_mode=DATA``. Off: the implication reaches the parent.
"""

from __future__ import annotations

from datetime import date, timedelta

from app.config import settings
from tests import wa_fakes as wf
from tests.test_wa_scenarios._support import (
    drain_outbound,
    run_inbound,
    send_inbound,
    turns_for,
)


async def _publish(db, school, title: str, body: str) -> None:
    from app.services.knowledge_service import get_knowledge_service
    from app.utils.tenant_context import _current_user_id, _current_user_role, _tenant_id

    svc = get_knowledge_service()
    admin = school.fam.admin
    tokens = (_tenant_id.set(school.tenant_id), _current_user_id.set(admin.id),
              _current_user_role.set(admin.role))
    try:
        version = await svc.create_authored(db, title=title, language="en", body=body,
                                            effective_from=date.today() - timedelta(days=1))
        await svc.submit(db, version.id)
        await svc.approve(db, version.id)
        await svc.publish(db, version.id)
    finally:
        _current_user_role.reset(tokens[2])
        _current_user_id.reset(tokens[1])
        _tenant_id.reset(tokens[0])


async def _ask(school, text, llm):
    inbound_id = await send_inbound(school.phone, text=text)
    assert await run_inbound([school.phone], llm=llm) == 1
    await drain_outbound(school)
    [turn] = await turns_for(inbound_id)
    return turn, " ".join(school.meta.texts_to(school.phone))


def _excerpt_only(request):
    results = wf.last_tool_results(request)["k"]
    excerpt = next(f["id"] for f in results["facts"] if f["label"] == "school_article_excerpt_k1")
    return wf.respond(message=f"{{{excerpt}}}")


def _knowledge_llm():
    return wf.FakeLLM([
        wf.llm_result(wf.tool_use("search_school_knowledge",
                                  {"query": "sick child fever policy"}, "k")),
        _excerpt_only,
    ])


async def test_missing_citation_is_appended_and_recorded(db, world, v2, ai_runtime):
    school = await world.school(ai=True)
    await _publish(db, school, "Sick child policy",
                   "Children with a fever must stay at home for a day after the fever.")
    turn, joined = await _ask(school, "What is the sick child policy?", _knowledge_llm())
    assert turn.outcome == "REPLIED_AI" and turn.respond_rejections == 0
    assert "fever" in joined and "— Sick child policy, v1" in joined
    assert turn.answer_mode == "KNOWLEDGE"
    [cited] = turn.citations
    assert cited["version_no"] == 1 and cited["retrieval"] == "keyword"


async def test_flag_off_leaves_the_citation_out(db, world, v2, ai_runtime, monkeypatch):
    monkeypatch.setattr(settings, "wa_answer_modes", False)
    school = await world.school(ai=True)
    await _publish(db, school, "Sick child policy",
                   "Children with a fever must stay at home for a day after the fever.")
    turn, joined = await _ask(school, "What is the sick child policy?", _knowledge_llm())
    assert turn.outcome == "REPLIED_AI"
    assert "fever" in joined and "— Sick child policy" not in joined
    assert turn.answer_mode == "KNOWLEDGE"
    assert len(turn.citations) == turn.knowledge_hits


def _sorted_llm():
    def all_sorted(request):
        return wf.respond(message="Good news, you're all sorted!", cards=["balance:c1"])

    return wf.FakeLLM([
        wf.llm_result(wf.tool_use("get_fee_balance", {"child": "c1"}, "t_bal")),
        all_sorted, all_sorted,
    ])


async def test_status_implication_never_reaches_the_parent(world, v2, ai_runtime):
    school = await world.school(ai=True)
    turn, joined = await _ask(school, "Are my fees OK?", _sorted_llm())
    assert turn.outcome == "FALLBACK_MENU" and turn.reason == "RESPOND_REJECTED"
    assert turn.respond_rejections == 2 and turn.prose_check_failed is True
    assert turn.answer_mode == "DATA"
    assert "all sorted" not in joined and "Good news" not in joined
    assert "2,000.00" in joined                     # the deterministic card


async def test_flag_off_lets_the_implication_through(world, v2, ai_runtime, monkeypatch):
    monkeypatch.setattr(settings, "wa_answer_modes", False)
    school = await world.school(ai=True)
    turn, joined = await _ask(school, "Are my fees OK?", _sorted_llm())
    assert turn.outcome == "REPLIED_AI" and turn.respond_rejections == 0
    assert "all sorted" in joined
