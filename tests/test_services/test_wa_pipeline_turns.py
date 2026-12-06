"""v2 turn pipeline tests (WS-C): run_turn → Plan for MENU, AI (fake LLM,
no network), flows and gates; guard order and texts identical to the
legacy chain; TurnContext immutability; reply_to_parts; supersede rule.

Every test uses its own tenant and a random phone, claims only its own
rows and cleans them up (contract §0)."""

from __future__ import annotations

import dataclasses
import uuid
from datetime import UTC, datetime, timedelta
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from app.models.whatsapp_bot_turn import TurnOutcome
from app.services.wa_bot import guards, pipeline
from app.services.wa_bot._frozen import ensure_immutable, freeze
from app.services.wa_bot.context import ChildRef, TurnContext
from app.services.wa_bot.llm.breaker import CircuitBreaker
from app.services.wa_bot.llm.port import LLMError, LLMErrorKind
from app.services.wa_bot.plan import invoice_pdf_recipe
from app.services.whatsapp_menu_bot import (
    ButtonReply,
    DocumentReply,
    ImageReply,
    MultiReply,
    TextReply,
)
from tests.test_services import wa_c_support as s

PLAN_FEATURES = {"whatsapp_enabled": True, "whatsapp_ai_enabled": True, "billing": True}


@pytest.fixture
def runtime(monkeypatch):
    """Plan features, AI config, caps and rate limits (Redis-free), and a
    process-local breaker."""
    from app.services import ai_config, ai_telemetry, whatsapp_bot
    from app.services.wa_bot.engines import ai as ai_engine

    state = SimpleNamespace(plan=dict(PLAN_FEATURES), cfg=s.ai_config(),
                            breaker=CircuitBreaker(use_redis=False))

    async def _plan(db, tenant_id):
        return dict(state.plan) if tenant_id else None

    async def _cfg(db):
        return state.cfg

    allowed = SimpleNamespace(allowed=True, current=1, cap=100, scope="test")
    monkeypatch.setattr(whatsapp_bot, "_load_plan_features", _plan)
    monkeypatch.setattr(ai_config, "get_config", _cfg)
    monkeypatch.setattr(ai_telemetry, "check_and_increment_user_quota",
                        AsyncMock(return_value=allowed))
    monkeypatch.setattr(ai_telemetry, "check_and_increment_tenant_quota",
                        AsyncMock(return_value=allowed))
    monkeypatch.setattr(ai_telemetry, "check_and_increment_global_messages",
                        AsyncMock(return_value=allowed))
    monkeypatch.setattr(ai_telemetry, "check_model_call_budget", AsyncMock(return_value=True))
    monkeypatch.setattr(ai_telemetry, "record_model_tokens", AsyncMock(return_value=None))
    monkeypatch.setattr(ai_telemetry, "check_user_rate_limit", AsyncMock(return_value=True))
    monkeypatch.setattr(ai_engine, "get_breaker", lambda: state.breaker)
    return state


@pytest_asyncio.fixture
async def fam(db):
    family = await s.make_family(db, n_children=1, ai=True)
    try:
        yield family
    finally:
        await s.cleanup(family)


@pytest_asyncio.fixture
async def fam2(db):
    family = await s.make_family(db, n_children=2, ai=True)
    try:
        yield family
    finally:
        await s.cleanup(family)


def bodies(plan) -> list[str | None]:
    return [p.body for p in plan.parts]


async def turn(fam, message, *, llm=None, age=timedelta(0)):
    claim = await s.store_and_claim(fam.phone, message, age=age)
    return claim, await pipeline.run_turn(claim, llm=llm)


# ---------------------------------------------------------------------------
# MENU
# ---------------------------------------------------------------------------

async def test_menu_mode_text_gets_main_menu(db, fam, runtime):
    from app.services.whatsapp_menu_bot import main_menu_reply

    runtime.plan = {"whatsapp_enabled": True, "billing": True}       # no AI in the plan
    claim, plan = await turn(fam, s.text_msg("hello"))
    assert plan.turn.outcome is TurnOutcome.REPLIED_MENU
    assert plan.turn.mode == "MENU" and plan.turn.route == "menu"
    expected = main_menu_reply(fam.parent.first_name, True)
    assert [p.kind for p in plan.parts] == ["interactive_list"]
    assert plan.parts[0].body == expected.body
    assert plan.parts[0].payload["sections"][0]["rows"][0]["id"] == "menu:attendance"
    assert plan.parts[0].dedupe_suffix == "p0"
    assert plan.tenant_id == fam.tenant_id and plan.user_id == fam.parent.id
    row = await s.inbound_row(claim.inbound_id)
    assert row.matched_user_id == fam.parent.id and row.tenant_id == fam.tenant_id


async def test_button_tap_in_ai_mode_goes_to_menu(db, fam, runtime):
    llm = s.FakeLLM([])
    claim, plan = await turn(fam, s.list_msg("menu:balance", "Balance"), llm=llm)
    assert plan.turn.outcome is TurnOutcome.REPLIED_MENU
    assert llm.requests == []
    assert "Total outstanding" in plan.parts[0].body
    rows = await s.audit_rows(claim.claim_id)
    assert [(r["tool_name"], r["source"], r["outcome"]) for r in rows] == [
        ("fee_balance", "MENU", "ok")]


# ---------------------------------------------------------------------------
# AI
# ---------------------------------------------------------------------------

def _respond_with(builder):
    """A step that answers with respond(builder(tool results by tool name))."""
    def step(request):
        results = s.last_tool_results(request)
        return s.result(s.tool_use("respond", builder(results)))
    return step


async def test_ai_happy_path_parts_with_recipe(db, fam, runtime):
    bal = s.tool_use("get_fee_balance", {"child": "c1"}, "t_bal")
    pdf = s.tool_use("prepare_invoice_pdf", {"child": "c1"}, "t_pdf")

    def build(results):
        balance_fact = next(f for f in results["t_bal"]["facts"] if f["label"] == "balance")
        return {"message": f"Here's Zaria's account. The balance is {{{balance_fact['id']}}}.",
                "cards": [results["t_bal"]["card"]],
                "deliverables": results["t_pdf"]["deliverables"]}

    llm = s.FakeLLM([s.result(bal, pdf), _respond_with(build)])
    claim, plan = await turn(fam, s.text_msg("What do I owe? Send the invoice"), llm=llm)
    assert plan.turn.outcome is TurnOutcome.REPLIED_AI, plan.turn
    assert [p.kind for p in plan.parts] == ["text", "document"]
    text = plan.parts[0].body
    assert "2,000.00." in text and "The balance is " in text
    assert "2,000.00*" in text and "Total outstanding: *" in text           # the balance card
    recipe = plan.parts[1].payload
    assert recipe["recipe"] == "invoice_pdf" and recipe["parent_id"] == str(fam.parent.id)
    assert recipe["student_id"] == str(fam.children[0].id)
    assert plan.turn.intents == ("fee_balance", "invoice_pdf")
    assert plan.turn.iterations == 2 and plan.turn.input_tokens == 200
    assert plan.turn.capability_calls == 2 and plan.turn.prompt_version
    # The model never saw a UUID; the system prompt carries handles.
    assert "c1 — Zaria" in llm.requests[0]["system_blocks"][0]
    assert str(fam.children[0].id) not in str(llm.requests)
    assert llm.requests[0]["tool_choice"] == {"type": "auto"}
    rows = await s.audit_rows(claim.claim_id)
    assert {(r["tool_name"], r["source"]) for r in rows} == {("fee_balance", "AI"),
                                                             ("invoice_pdf", "AI")}
    assert all(r["whatsapp_message_id"] == str(claim.inbound_id) for r in rows)


async def test_invented_values_rejected_then_fallback_cards(db, fam, runtime):
    bal = s.tool_use("get_fee_balance", {"child": "c1"}, "t_bal")
    llm = s.FakeLLM([
        s.result(bal),
        s.result(s.tool_use("respond", {"message": "You owe R2000 by 15 March."})),
        s.result(s.tool_use("respond", {"message": "All good, Zaria is fully paid."})),
    ])
    claim, plan = await turn(fam, s.text_msg("balance?"), llm=llm)
    assert plan.turn.outcome is TurnOutcome.FALLBACK_MENU
    assert plan.turn.respond_rejections == 2 and plan.turn.prose_check_failed
    assert plan.turn.reason == "RESPOND_REJECTED"
    assert plan.parts[0].body.startswith("Here's what I found:")
    assert "2,000.00*" in plan.parts[0].body
    assert all("R2000" not in b and "fully paid" not in b for b in bodies(plan))
    # After the first rejection, respond is forced and the model is told why.
    assert llm.requests[2]["tool_choice"] == {"type": "tool", "name": "respond"}
    rejected = s.last_tool_results(llm.requests[2])
    assert any(r.get("error") == "REJECTED" for r in rejected.values())


async def test_unknown_fact_then_valid_answer(db, fam, runtime):
    bal = s.tool_use("get_fee_balance", {"child": "c1"}, "t_bal")
    llm = s.FakeLLM([
        s.result(bal),
        s.result(s.tool_use("respond", {"message": "Balance: {f42}"})),
        s.result(s.tool_use("respond", {"message": "Here it is.", "cards": ["balance:c1"]})),
    ])
    _claim, plan = await turn(fam, s.text_msg("balance?"), llm=llm)
    assert plan.turn.outcome is TurnOutcome.REPLIED_AI
    assert plan.turn.respond_rejections == 1 and not plan.turn.prose_check_failed


async def test_foreign_card_rejected_and_no_results_falls_back_to_menu(db, fam, runtime):
    llm = s.FakeLLM([
        s.result(s.tool_use("respond", {"message": "Here.", "cards": ["balance:c2"]})),
        s.result(s.tool_use("respond", {"message": "Here.", "cards": ["balance:c1"]})),
    ])
    _claim, plan = await turn(fam, s.text_msg("balance?"), llm=llm)
    assert plan.turn.outcome is TurnOutcome.FALLBACK_MENU
    assert [p.kind for p in plan.parts] == ["interactive_list"]       # the main menu


async def test_plain_text_stop_is_a_protocol_violation(db, fam, runtime):
    llm = s.FakeLLM([
        s.result(text="Your balance is R2000."),
        s.result(s.tool_use("respond", {"no_answer": {"reason": "NOT_SUPPORTED"}})),
    ])
    _claim, plan = await turn(fam, s.text_msg("balance?"), llm=llm)
    assert llm.requests[1]["tool_choice"] == {"type": "tool", "name": "respond"}
    assert plan.turn.outcome is TurnOutcome.REPLIED_AI
    assert plan.parts[0].kind == "interactive_buttons"
    assert "R2000" not in str(bodies(plan))


async def test_clarification_buttons_then_answer(db, fam2, runtime):
    llm = s.FakeLLM([s.result(s.tool_use("respond", {"needs_clarification": {
        "kind": "CHILD_CHOICE", "question": "Which child do you mean?",
        "options": ["c1", "c2"]}}))])
    _claim, plan = await turn(fam2, s.text_msg("how is my child doing at school?"), llm=llm)
    assert plan.turn.outcome is TurnOutcome.REPLIED_AI
    part = plan.parts[0]
    assert part.kind == "interactive_buttons"
    assert [b["id"] for b in part.payload["buttons"]] == ["clarify:child:c1", "clarify:child:c2"]
    assert [b["title"] for b in part.payload["buttons"]] == ["Thabo", "Zaria"]

    llm2 = s.FakeLLM([s.result(s.tool_use("respond", {"message": "Thanks!"}))])
    _claim, plan2 = await turn(fam2, s.button_msg("clarify:child:c2", "Zaria"), llm=llm2)
    assert plan2.turn.route == "clarify"
    assert llm2.requests[0]["messages"][-1]["content"] == "[I mean Zaria.]"


async def test_bad_request_clears_history_and_retries_once(db, fam, runtime, monkeypatch):
    from app.services import bot_session_store

    cleared = []

    class Store:
        async def get_history(self, user_id, n):
            return []

        async def save_history(self, user_id, history):
            return None

        async def clear(self, user_id):
            cleared.append(user_id)

    monkeypatch.setattr(bot_session_store, "get_bot_session_store", lambda: Store())
    llm = s.FakeLLM([LLMError(LLMErrorKind.BAD_REQUEST),
                     s.result(s.tool_use("respond", {"message": "Hello!"}))])
    _claim, plan = await turn(fam, s.text_msg("hi"), llm=llm)
    assert cleared == [fam.parent.id]
    assert plan.turn.outcome is TurnOutcome.REPLIED_AI and bodies(plan) == ["Hello!"]


async def test_provider_failure_falls_back_to_menu_and_counts(db, fam, runtime):
    llm = s.FakeLLM([LLMError(LLMErrorKind.RETRYABLE)])
    _claim, plan = await turn(fam, s.text_msg("hi"), llm=llm)
    assert plan.turn.outcome is TurnOutcome.FALLBACK_MENU
    assert plan.turn.reason == "LLM_RETRYABLE"
    assert plan.parts[0].kind == "interactive_list"
    assert len(runtime.breaker._fails) == 1


async def test_open_breaker_skips_the_model(db, fam, runtime):
    for _ in range(5):
        await runtime.breaker.record_failure()
    llm = s.FakeLLM([])
    _claim, plan = await turn(fam, s.text_msg("hi"), llm=llm)
    assert plan.turn.reason == "BREAKER_OPEN" and llm.requests == []


async def test_breaker_closes_after_open_period():
    clock = [1000.0]
    breaker = CircuitBreaker(use_redis=False, clock=lambda: clock[0])
    for _ in range(4):
        assert not await breaker.record_failure()
    assert await breaker.record_failure()
    assert await breaker.is_open()
    clock[0] += 121
    assert not await breaker.is_open()


async def test_ai_caps_fall_back_to_menu(db, fam, runtime, monkeypatch):
    from app.services import ai_telemetry

    monkeypatch.setattr(ai_telemetry, "check_and_increment_user_quota", AsyncMock(
        return_value=SimpleNamespace(allowed=False, current=201, cap=200, scope="user")))
    llm = s.FakeLLM([])
    _claim, plan = await turn(fam, s.text_msg("hi"), llm=llm)
    assert plan.turn.outcome is TurnOutcome.FALLBACK_MENU and plan.turn.reason == "AI_CAP_USER"
    assert llm.requests == []


# ---------------------------------------------------------------------------
# Gates: order and texts identical to the legacy chain
# ---------------------------------------------------------------------------

async def _legacy(db, fam, text):
    from app.models import Tenant, User
    from app.services.whatsapp_bot import handle_inbound_message
    from app.utils.rls import tenant_scope, without_bypass

    user = await db.get(User, fam.parent.id, populate_existing=True)
    tenant = await db.get(Tenant, fam.tenant_id)
    with without_bypass(), tenant_scope(fam.tenant_id):
        return await handle_inbound_message(db, tenant, user, fam.phone, text, None,
                                            all_users=[user])


async def _set(db, fam, **values):
    from app.models import User

    user = await db.get(User, fam.parent.id)
    for k, v in values.items():
        setattr(user, k, v)
    await db.commit()


async def test_stop_and_start_flip_the_flag(db, fam, runtime):
    from app.models import User

    claim, plan = await turn(fam, s.text_msg("STOP"))
    assert plan.turn.outcome is TurnOutcome.REPLIED_FLOW and plan.turn.route == "stop"
    assert bodies(plan)[0].startswith("You've been unsubscribed")
    # The flag changes with the plan commit, not during the turn.
    assert plan.effects.opt_in.opted_in is False
    assert (await db.get(User, fam.parent.id, populate_existing=True)).whatsapp_opted_in is True
    assert await s.commit(claim, plan)
    assert (await db.get(User, fam.parent.id, populate_existing=True)).whatsapp_opted_in is False
    claim, plan = await turn(fam, s.text_msg("start"))
    assert plan.turn.route == "start" and bodies(plan)[0].startswith("You're subscribed")
    assert await s.commit(claim, plan)
    assert (await db.get(User, fam.parent.id, populate_existing=True)).whatsapp_opted_in is True


async def test_opted_out_gets_resume_text_but_stop_still_wins(db, fam, runtime):
    await _set(db, fam, whatsapp_opted_in=False)
    _claim, plan = await turn(fam, s.text_msg("balance please"))
    assert bodies(plan) == [guards.OPTED_OUT_TEXT] and plan.turn.route == "opted_out"
    _mode, legacy = await _legacy(db, fam, "balance please")
    assert legacy.body == guards.OPTED_OUT_TEXT
    _claim, plan = await turn(fam, s.text_msg("stop"))
    assert plan.turn.route == "stop"


async def test_unverified_gets_connect_prompt_but_start_still_wins(db, fam, runtime):
    from app.services import whatsapp_verification as wa_verify

    await _set(db, fam, whatsapp_verified_at=None)
    _claim, plan = await turn(fam, s.text_msg("hello"))
    assert bodies(plan) == [wa_verify.CONNECT_PROMPT_TEXT] and plan.turn.route == "unverified"
    _mode, legacy = await _legacy(db, fam, "hello")
    assert legacy.body == wa_verify.CONNECT_PROMPT_TEXT
    _claim, plan = await turn(fam, s.text_msg("START"))
    assert plan.turn.route == "start"


async def test_off_is_silent_except_stop(db, fam, runtime):
    runtime.plan = {"whatsapp_enabled": False}
    _claim, plan = await turn(fam, s.text_msg("hello"))
    assert plan.turn.outcome is TurnOutcome.NO_REPLY and plan.parts == ()
    assert plan.turn.reason == "GATE_OFF" and plan.turn.mode == "OFF"
    _claim, plan = await turn(fam, s.text_msg("STOP"))
    assert plan.turn.outcome is TurnOutcome.REPLIED_FLOW and plan.turn.route == "stop"


async def test_staff_number_gets_parent_only_text(db, fam, runtime):
    from app.models import User
    from app.services.whatsapp_identity import STAFF_TEXT

    teacher = await db.get(User, fam.teacher.id)
    teacher.whatsapp_phone = f"+{fam.phone}"
    teacher.whatsapp_verified_at = datetime.now(UTC)
    parent = await db.get(User, fam.parent.id)
    parent.whatsapp_phone = None
    await db.commit()
    _claim, plan = await turn(fam, s.text_msg("hello"))
    assert bodies(plan) == [STAFF_TEXT] and plan.turn.route == "staff"


async def test_gate_order_matches_legacy_for_each_case(db, fam, runtime):
    """The same inputs through the shared chain and the legacy entry point
    stop at the same gate with the same reply."""
    from app.models import Tenant, User
    from app.utils.rls import tenant_scope, without_bypass

    cases = [
        (dict(whatsapp_opted_in=False), "hi", guards.GATE_OPTED_OUT),
        (dict(whatsapp_opted_in=True, whatsapp_verified_at=None), "hi", guards.GATE_UNVERIFIED),
        (dict(whatsapp_verified_at=datetime.now(UTC)), "hi", guards.PASS),
    ]
    for values, text, gate_name in cases:
        await _set(db, fam, **values)
        user = await db.get(User, fam.parent.id, populate_existing=True)
        tenant = await db.get(Tenant, fam.tenant_id)
        with without_bypass(), tenant_scope(fam.tenant_id):
            gate = await guards.run_gates(db, tenant, user, fam.phone, text, None, None, [user])
        assert gate.gate == gate_name
        mode, legacy = await _legacy(db, fam, text)
        assert mode is gate.mode
        if gate_name != guards.PASS:
            assert legacy.body == gate.reply.body


# ---------------------------------------------------------------------------
# Flows, staleness, lateness, claims
# ---------------------------------------------------------------------------

async def test_link_code_is_redacted_and_answered_neutrally(db, fam, runtime):
    from app.services import whatsapp_verification as wa_verify

    claim, plan = await turn(fam, s.text_msg("LINK CLASSUP 123456"))
    assert plan.turn.route == "link" and bodies(plan) == [wa_verify.LINK_FAIL_TEXT]
    assert "123456" not in repr(plan)
    assert await s.commit(claim, plan)
    row = await s.inbound_row(claim.inbound_id)
    assert row.text == "LINK CLASSUP ******" and "123456" not in str(row.raw_payload)


async def test_stale_message_gets_no_reply(db, fam, runtime):
    _claim, plan = await turn(fam, s.text_msg("hello"), age=timedelta(hours=7))
    assert plan.turn.outcome is TurnOutcome.NO_REPLY and plan.turn.reason == "STALE"


async def test_late_reply_opens_with_apology(db, fam, runtime):
    runtime.plan = {"whatsapp_enabled": True}
    _claim, plan = await turn(fam, s.text_msg("hello"), age=timedelta(minutes=5))
    assert plan.parts[0].body == pipeline.SLOW_REPLY_TEXT and plan.parts[0].dedupe_suffix == "late"
    assert plan.parts[1].kind == "interactive_list"


async def test_lost_claim_plans_nothing(db, fam, runtime):
    claim = await s.store_and_claim(fam.phone, s.text_msg("hello"))
    stolen = dataclasses.replace(claim, claim_id=uuid.uuid4())
    plan = await pipeline.run_turn(stolen)
    assert plan.turn.outcome is TurnOutcome.NO_REPLY and plan.turn.reason == "NOT_CLAIMED"


async def test_unknown_number_is_silent(db, runtime):
    claim = await s.store_and_claim(s.random_phone(), s.text_msg("hello"))
    try:
        plan = await pipeline.run_turn(claim)
        assert plan.turn.outcome is TurnOutcome.NO_REPLY and plan.turn.reason == "NO_MATCH"
    finally:
        from sqlalchemy import text as sql_text

        from app.database import get_db_context
        from app.utils.rls import rls_bypass

        with rls_bypass("test: bypass inside a transaction"):
            async with get_db_context() as session:
                await session.execute(sql_text(
                    "DELETE FROM whatsapp_inbound_messages WHERE id = :i"),
                    {"i": claim.inbound_id})
                await session.commit()


async def test_supersede_rule(db, fam, runtime):
    older = await s.store_and_claim(fam.phone, s.text_msg("hi"), age=timedelta(seconds=30),
                                    status="RECEIVED")
    stop = await s.store_and_claim(fam.phone, s.text_msg("STOP"), age=timedelta(seconds=20),
                                   status="RECEIVED")
    newest = await s.store_and_claim(fam.phone, s.text_msg("balance"), status="RECEIVED")
    assert await pipeline.is_supersedable(older.inbound_id) is True
    assert await pipeline.is_supersedable(stop.inbound_id) is False
    assert await pipeline.is_supersedable(newest.inbound_id) is False


# ---------------------------------------------------------------------------
# TurnContext and reply_to_parts
# ---------------------------------------------------------------------------

async def test_turn_context_is_deep_immutable(db, fam2, runtime):
    from app.models import Tenant, User
    from app.services.whatsapp_bot import BotMode
    from app.utils.rls import tenant_scope, without_bypass

    user = await db.get(User, fam2.parent.id)
    tenant = await db.get(Tenant, fam2.tenant_id)
    claim = s.FakeClaim(uuid.uuid4(), uuid.uuid4(), 1, fam2.phone, 1, datetime.now(UTC))
    now = datetime.now(UTC)
    from app.services.wa_bot.context import WindowState

    with without_bypass(), tenant_scope(fam2.tenant_id):
        ctx = await pipeline.build_context(
            db, claim=claim, user=user, tenant=tenant, mode=BotMode.AI,
            plan_features=PLAN_FEATURES,
            window=WindowState(last_inbound_at=now, closes_at=now + timedelta(hours=24)))
    ensure_immutable(ctx)
    assert ctx.handles == ("c1", "c2")
    assert [c.first_name for c in ctx.children] == ["Thabo", "Zaria"]       # portal order
    assert ctx.features >= {"billing", "whatsapp_enabled", "whatsapp_ai_enabled"}
    with pytest.raises(dataclasses.FrozenInstanceError):
        ctx.active_child = "c1"
    with pytest.raises(dataclasses.FrozenInstanceError):
        ctx.children[0].first_name = "x"
    assert isinstance(ctx.children, tuple) and isinstance(ctx.features, frozenset)
    for f in dataclasses.fields(TurnContext):
        assert not isinstance(getattr(ctx, f.name), (dict, list, set))
    moved = ctx.with_active_child("c2")
    assert moved.active_child == "c2" and ctx.active_child is None
    with pytest.raises(ValueError):
        dataclasses.replace(ctx, children=(*ctx.children, ChildRef(
            handle="c3", student_id=uuid.uuid4(), tenant_id=uuid.uuid4(), first_name="X")))


def test_reply_to_parts_maps_every_type():
    recipe = invoice_pdf_recipe(student_id=uuid.uuid4(), invoice_id=uuid.uuid4(),
                                parent_id=uuid.uuid4(), tenant_id=uuid.uuid4())
    reply = MultiReply(parts=[
        TextReply(body="Hello"),
        ButtonReply(body="Pick", buttons=[{"id": "a", "title": "A"}]),
        DocumentReply(file_bytes=b"", mime_type="application/pdf", filename="",
                      caption="Invoice", recipe=recipe),
    ])
    parts = pipeline.reply_to_parts(reply)
    assert [(p.kind, p.dedupe_suffix) for p in parts] == [
        ("text", "p0"), ("interactive_buttons", "p1"), ("document", "p2")]
    assert isinstance(parts[1].payload, MappingProxyType)
    assert parts[2].payload["recipe"] == "invoice_pdf" and parts[2].body == "Invoice"


def test_reply_to_parts_refuses_bytes():
    with pytest.raises(ValueError):
        pipeline.reply_to_parts(DocumentReply(file_bytes=b"%PDF", mime_type="application/pdf",
                                              filename="x.pdf"))
    with pytest.raises(ValueError):
        pipeline.reply_to_parts(ImageReply(image_bytes=b"jpg", mime_type="image/jpeg"))
    assert pipeline.reply_to_parts(None) == ()
    assert freeze({}) == pipeline.reply_to_parts(TextReply(body="x"))[0].payload


# ---------------------------------------------------------------------------
# Review fixes: fencing, LINK re-runs, onboarding dedupe, late delivery,
# respond alone, loggable rejection codes
# ---------------------------------------------------------------------------

async def _row_update(inbound_id, **values):
    from sqlalchemy import update

    from app.database import get_db_context
    from app.models import WhatsAppInboundMessage
    from app.utils.rls import rls_bypass

    with rls_bypass("test: bypass inside a transaction"):
        async with get_db_context() as session:
            await session.execute(update(WhatsAppInboundMessage)
                                  .where(WhatsAppInboundMessage.id == inbound_id).values(**values))
            await session.commit()


async def _reclaim(claim):
    """What the dispatcher does when it re-runs a row (retry or expired
    lease): a new claim id, PROCESSING, a fresh lease."""
    new = dataclasses.replace(claim, claim_id=uuid.uuid4(), claim_version=claim.claim_version + 1,
                              attempt=claim.attempt + 1)
    await _row_update(claim.inbound_id, claim_id=new.claim_id, claim_version=new.claim_version,
                      status="PROCESSING", lease_until=datetime.now(UTC) + timedelta(seconds=60))
    return new


async def _issue_link_code(db, fam) -> str:
    from app.models import User
    from app.services import whatsapp_verification as wa_verify

    user = await db.get(User, fam.parent.id, populate_existing=True)
    user.whatsapp_verified_at = None
    issued = await wa_verify.issue_code(db, user, f"+{fam.phone}")
    await db.commit()
    return issued.code


async def _drop_link_codes(fam):
    from sqlalchemy import text as sql_text

    from app.database import get_db_context
    from app.utils.rls import rls_bypass

    with rls_bypass("test: bypass inside a transaction"):
        async with get_db_context() as session:
            await session.execute(sql_text("DELETE FROM whatsapp_link_codes WHERE tenant_id = :t"),
                                  {"t": fam.tenant_id})
            await session.commit()


async def test_expired_lease_or_finished_row_is_not_claimed(db, fam, runtime):
    claim = await s.store_and_claim(fam.phone, s.text_msg("hello"))
    await _row_update(claim.inbound_id, lease_until=datetime.now(UTC) - timedelta(seconds=1))
    plan = await pipeline.run_turn(claim)
    assert plan.turn.outcome is TurnOutcome.NO_REPLY and plan.turn.reason == "NOT_CLAIMED"
    claim = await s.store_and_claim(fam.phone, s.text_msg("hello"))
    await _row_update(claim.inbound_id, status="DONE")
    plan = await pipeline.run_turn(claim)
    assert plan.turn.reason == "NOT_CLAIMED"
    assert await pipeline.holds_claim(claim) is False


async def test_link_redeem_and_redaction_commit_together(db, fam, runtime):
    from app.models import User
    from app.services import whatsapp_verification as wa_verify

    code = await _issue_link_code(db, fam)
    try:
        claim, plan = await turn(fam, s.text_msg(f"LINK CLASSUP {code}"))
        assert plan.turn.route == "link" and bodies(plan) == [wa_verify.LINK_OK_TEXT]
        assert plan.user_id == fam.parent.id
        # The turn only checked the code: nothing is redeemed or redacted yet.
        user = await db.get(User, fam.parent.id, populate_existing=True)
        assert user.whatsapp_verified_at is None
        assert (await s.inbound_row(claim.inbound_id)).text == f"LINK CLASSUP {code}"

        # A re-run before any commit plans the same outcome (reads only).
        claim = await _reclaim(claim)
        again = await pipeline.run_turn(claim)
        assert bodies(again) == [wa_verify.LINK_OK_TEXT] and again.user_id == fam.parent.id

        assert await s.commit(claim, again)
        row = await s.inbound_row(claim.inbound_id)
        assert row.text == "LINK CLASSUP ******" and code not in str(row.raw_payload)
        assert row.matched_user_id == fam.parent.id and row.status == "DONE"
        user = await db.get(User, fam.parent.id, populate_existing=True)
        assert wa_verify.is_verified_for(user, fam.phone)
    finally:
        await _drop_link_codes(fam)


async def test_link_from_an_unregistered_number_says_so(db, fam, runtime):
    from app.services import whatsapp_verification as wa_verify

    claim = await s.store_and_claim("263719000555", s.text_msg("LINK CLASSUP 123456"))
    plan = await pipeline.run_turn(claim)
    assert plan.turn.route == "link"
    assert bodies(plan) == [wa_verify.LINK_UNKNOWN_NUMBER_TEXT]
    assert plan.effects.link.expected_user_id is None
    assert "123456" not in repr(plan)
    assert await s.commit(claim, plan)
    row = await s.inbound_row(claim.inbound_id)
    assert row.text == "LINK CLASSUP ******"


async def test_redacted_link_rerun_answers_from_the_record(db, fam, runtime):
    """A LINK message whose code is already redacted (stale-backlog
    redaction, re-queued DEAD row) never redeems and never reaches MENU /
    AI: it answers from the verification on record."""
    from app.services import whatsapp_verification as wa_verify

    from app.services.wa_bot import inbound_steps as steps

    claim = await s.store_and_claim(fam.phone, s.text_msg("LINK CLASSUP 123456"))
    row = await s.inbound_row(claim.inbound_id)
    await _row_update(claim.inbound_id, text=steps.REDACTED_LINK_TEXT,
                      raw_payload=steps.redacted_link_payload(row.raw_payload))
    plan = await pipeline.run_turn(claim)
    assert plan.turn.route == "link" and plan.effects is None
    # Verified long before this message: not linked by it.
    assert bodies(plan) == [wa_verify.LINK_FAIL_TEXT]


async def test_link_rerun_after_a_failed_code_says_failed(db, fam, runtime):
    from app.services import whatsapp_verification as wa_verify

    claim, plan = await turn(fam, s.text_msg("LINK CLASSUP 000001"))
    assert bodies(plan) == [wa_verify.LINK_FAIL_TEXT]
    again = await pipeline.run_turn(await _reclaim(claim))
    # The parent was verified long before this message: not linked by it.
    assert again.turn.route == "link" and bodies(again) == [wa_verify.LINK_FAIL_TEXT]


async def test_redacted_link_stays_flow_critical(db, fam, runtime):
    from app.services.wa_bot import inbound_steps as steps

    assert steps.is_link_text("LINK CLASSUP ******") and steps.is_link_text("link classup 123456")
    assert steps.is_flow_critical({"text": "LINK CLASSUP ******", "message_type": "text"}, "text")
    older, _plan = await turn(fam, s.text_msg("LINK CLASSUP 123456"), age=timedelta(seconds=30))
    await _row_update(older.inbound_id, status="RETRY_WAIT")
    await s.store_and_claim(fam.phone, s.text_msg("balance"), status="RECEIVED")
    assert await pipeline.is_supersedable(older.inbound_id) is False


async def test_link_lost_claim_rolls_back_the_redemption(db, fam, runtime):
    from sqlalchemy import select

    from app.models import User, WhatsAppLinkCode

    code = await _issue_link_code(db, fam)
    claim = await s.store_and_claim(fam.phone, s.text_msg(f"LINK CLASSUP {code}"))
    try:
        plan = await pipeline.run_turn(claim)
        # Another worker re-claims the row before this plan commits.
        await _row_update(claim.inbound_id, claim_id=uuid.uuid4())
        assert await s.commit(claim, plan) is False
        user = await db.get(User, fam.parent.id, populate_existing=True)
        assert user.whatsapp_verified_at is None            # nothing redeemed
        assert (await s.inbound_row(claim.inbound_id)).text == f"LINK CLASSUP {code}"
        codes = (await db.execute(select(WhatsAppLinkCode).where(
            WhatsAppLinkCode.user_id == fam.parent.id).execution_options(
            populate_existing=True))).scalars().all()
        assert codes and all(c.used_at is None for c in codes)
    finally:
        await _drop_link_codes(fam)


async def test_stale_link_code_is_still_redacted(db, fam, runtime):
    claim, plan = await turn(fam, s.text_msg("LINK CLASSUP 123456"), age=timedelta(hours=7))
    assert plan.turn.outcome is TurnOutcome.NO_REPLY and plan.turn.reason == "STALE"
    assert plan.effects.redact_link_code and plan.effects.link is None
    assert await s.commit(claim, plan)
    row = await s.inbound_row(claim.inbound_id)
    assert row.text == "LINK CLASSUP ******" and "123456" not in str(row.raw_payload)


async def test_lost_claim_leaves_the_stop_flag_alone(db, fam, runtime):
    from app.models import User

    claim, plan = await turn(fam, s.text_msg("STOP"))
    assert plan.turn.route == "stop" and plan.effects.opt_in is not None
    await _row_update(claim.inbound_id, claim_id=uuid.uuid4())       # re-claimed elsewhere
    assert await s.commit(claim, plan) is False
    assert (await db.get(User, fam.parent.id, populate_existing=True)).whatsapp_opted_in is True


async def test_lost_claim_stops_before_the_ai_runs(db, fam, runtime, monkeypatch):
    monkeypatch.setattr(pipeline, "holds_claim", AsyncMock(return_value=False))
    llm = s.FakeLLM([])
    _claim, plan = await turn(fam, s.text_msg("what do I owe?"), llm=llm)
    assert plan.turn.reason == "NOT_CLAIMED" and llm.requests == []


async def _onboarding_family(db, fam):
    from app.models import User

    user = await db.get(User, fam.parent.id)
    user.whatsapp_phone, user.whatsapp_verified_at, user.phone = None, None, f"+{fam.phone}"
    other = await db.get(User, fam.other_parent.id)
    if other.whatsapp_phone and other.whatsapp_phone.lstrip("+") == fam.phone:
        other.whatsapp_phone = None
    await db.commit()


async def _commit_turn_row(claim, plan):
    """The part of ``claims.commit_plan`` (WS-A) this rule depends on: the
    turn row, inserted only when the plan commits."""
    from app.database import get_db_context
    from app.models.whatsapp_bot_turn import WhatsAppBotTurn
    from app.utils.rls import rls_bypass

    with rls_bypass("test: bypass inside a transaction"):
        async with get_db_context() as session:
            session.add(WhatsAppBotTurn(inbound_message_id=claim.inbound_id,
                                        claim_id=claim.claim_id, tenant_id=plan.tenant_id,
                                        user_id=plan.user_id, route=plan.turn.route,
                                        outcome=plan.turn.outcome.value,
                                        delivery_summary=plan.delivery_summary.value))
            await session.commit()


async def test_onboarding_counts_as_sent_only_after_the_plan_commits(db, fam, runtime,
                                                                       monkeypatch):
    from app.services.wa_bot import inbound_steps as steps

    monkeypatch.setattr(steps, "onboarding_already_sent", AsyncMock(return_value=False))
    mark = AsyncMock()
    monkeypatch.setattr(steps, "mark_onboarding_sent", mark)
    await _onboarding_family(db, fam)

    claim, plan = await turn(fam, s.text_msg("hi"))
    assert bodies(plan) == [steps.ONBOARDING_TEXT] and plan.turn.route == "onboarding"
    # The plan was never committed (crash / fenced out): the re-run still
    # plans the prompt instead of staying silent for 24 h.
    again = await pipeline.run_turn(await _reclaim(claim))
    assert bodies(again) == [steps.ONBOARDING_TEXT]
    mark.assert_not_awaited()

    committed = await _reclaim(claim)
    await _commit_turn_row(committed, again)
    try:
        _claim, later = await turn(fam, s.text_msg("hello?"))
        assert later.turn.outcome is TurnOutcome.NO_REPLY
        assert later.turn.reason == "ONBOARDING_RECENT"
    finally:
        from sqlalchemy import text as sql_text

        from app.database import get_db_context
        from app.utils.rls import rls_bypass

        with rls_bypass("test: bypass inside a transaction"):
            async with get_db_context() as session:
                await session.execute(sql_text(
                    "DELETE FROM whatsapp_bot_turns WHERE claim_id = :c"),
                    {"c": committed.claim_id})
                await session.commit()


async def test_late_delivered_chit_chat_is_supersedable_by_an_answered_message(db, fam, runtime):
    hi = await s.store_and_claim(fam.phone, s.text_msg("hi"), age=timedelta(seconds=10),
                                 status="RECEIVED")
    balance = await s.store_and_claim(fam.phone, s.text_msg("balance"), age=timedelta(seconds=8))
    await _row_update(balance.inbound_id, status="DONE")
    assert await pipeline.is_supersedable(hi.inbound_id) is True
    # An answered message from outside the catch-up window does not count.
    await _row_update(hi.inbound_id, provider_ts=datetime.now(UTC) - timedelta(hours=2),
                      created_at=datetime.now(UTC) - timedelta(seconds=1))
    assert await pipeline.is_supersedable(hi.inbound_id) is False
    # Flow-critical messages are never skipped, even then.
    stop = await s.store_and_claim(fam.phone, s.text_msg("STOP"), age=timedelta(seconds=12),
                                   status="RECEIVED")
    assert await pipeline.is_supersedable(stop.inbound_id) is False


async def test_respond_alongside_other_tool_calls_is_never_composed(db, fam, runtime):
    att = s.tool_use("get_attendance", {"child": "c1"}, "t_att")
    bal = s.tool_use("get_fee_balance", {"child": "c1"}, "t_bal")
    blind = s.tool_use("respond", {"message": "Your balance is {f1}.", "cards": []}, "t_r1")
    llm = s.FakeLLM([
        s.result(att, bal, blind),
        s.result(s.tool_use("respond", {"message": "Here it is.", "cards": ["balance:c1"]})),
    ])
    _claim, plan = await turn(fam, s.text_msg("attendance and balance"), llm=llm)
    assert plan.turn.outcome is TurnOutcome.REPLIED_AI
    assert all("Your balance is" not in (b or "") for b in bodies(plan))
    assert "Total outstanding" in plan.parts[0].body
    seen = s.last_tool_results(llm.requests[1])
    assert seen["t_r1"]["error"] == "REJECTED" and "on its own" in seen["t_r1"]["message"]
    assert "facts" in seen["t_att"] and "facts" in seen["t_bal"]     # both results delivered
    assert llm.requests[1]["tool_choice"] == {"type": "tool", "name": "respond"}
    assert plan.turn.respond_rejections == 0


async def test_respond_alongside_tools_twice_falls_back(db, fam, runtime):
    bal = s.tool_use("get_fee_balance", {"child": "c1"})
    llm = s.FakeLLM([
        s.result(bal, s.tool_use("respond", {"message": "Balance {f1}"})),
        s.result(s.tool_use("get_fee_balance", {"child": "c1"}),
                 s.tool_use("respond", {"message": "Balance {f2}"})),
    ])
    _claim, plan = await turn(fam, s.text_msg("balance"), llm=llm)
    assert plan.turn.outcome is TurnOutcome.FALLBACK_MENU
    assert plan.turn.reason == "PROTOCOL_VIOLATION"
    assert plan.parts[0].body.startswith("Here's what I found:")


async def test_rejection_log_has_codes_not_model_text(db, fam2, runtime, caplog):
    import logging

    llm = s.FakeLLM([
        s.result(s.tool_use("respond", {
            "message": "Here.", "cards": ["R2,000 balance"],
            "needs_clarification": {"kind": "CHILD_CHOICE", "question": "Which one?",
                                    "options": ["Zaria", "Thabo"]}})),
        s.result(s.tool_use("respond", {"no_answer": {"reason": "NOT_SUPPORTED"}})),
    ])
    with caplog.at_level(logging.INFO, logger="app.services.wa_bot.engines.ai"):
        _claim, plan = await turn(fam2, s.text_msg("which child?"), llm=llm)
    assert plan.turn.respond_rejections == 1
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "AI respond rejected" in logged
    assert "UNKNOWN_CARD" in logged and "BAD_CHILD_OPTION x2" in logged
    assert "Zaria" not in logged and "Thabo" not in logged and "R2,000" not in logged
    # The model is still told exactly what was wrong.
    told = s.last_tool_results(llm.requests[1])
    assert any("Zaria" in r.get("message", "") for r in told.values())
