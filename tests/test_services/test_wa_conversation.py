"""WS-D conversation state (design §11–12): ``wa_bot.conversation`` and the
v2 pipeline's use of it.

- load / apply_update, optimistic version check, no double write;
- a version conflict at plan commit rolls the whole plan back and the
  dispatcher re-runs the turn;
- expiry of pending state and flows; active child cleared when unlinked;
- Redis cleared mid-conversation: the AI history is rebuilt from the
  logs and Contact the school continues from Postgres;
- STOP / START and LINK redemption applied only by a committed plan;
- a clarification answered after the child handles moved, the retry
  shortcut, tenant isolation of conversation rows.

Every test uses its own school and a random phone, claims only its own
rows (``only_phones``) and cleans up (contract §0)."""

from __future__ import annotations

import dataclasses
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError

from app.database import get_db_context
from app.models import ParentStudent, Student, WhatsAppBotTurn, WhatsAppInboundMessage
from app.models.whatsapp_bot_turn import TurnOutcome
from app.models.whatsapp_conversation import WhatsAppConversation
from app.services.wa_bot import claims, conversation, pipeline
from app.services.wa_bot._frozen import freeze
from app.services.wa_bot.context import PendingKind
from app.services.wa_bot.errors import StateConflictError
from app.services.wa_bot.inbound_dispatcher import InboundDispatcher
from app.services.wa_bot.llm.breaker import CircuitBreaker
from app.services.wa_bot.plan import ConversationUpdate, Plan, PlannedPart, TurnRecord
from app.utils.rls import rls_bypass
from tests.contact_fixtures import fakes  # noqa: F401  (fixture)
from tests.test_services import wa_c_support as s

MENU_FEATURES = {"whatsapp_enabled": True, "billing": True}
AI_FEATURES = {"whatsapp_enabled": True, "whatsapp_ai_enabled": True, "billing": True}


@pytest.fixture
def runtime(monkeypatch):
    """Plan features, AI config, caps, rate limits (Redis-free), a local
    breaker and a dict-backed AI history cache (``history``: clear it to
    simulate a Redis flush)."""
    from app.services import ai_config, ai_telemetry, bot_session_store, whatsapp_bot
    from app.services.wa_bot.engines import ai as ai_engine

    history: dict[uuid.UUID, list] = {}

    class Store:
        async def get_history(self, user_id, n):
            return list(history.get(user_id, []))[-n:]

        async def save_history(self, user_id, items):
            history[user_id] = list(items)

        async def clear(self, user_id):
            history.pop(user_id, None)

    state = SimpleNamespace(plan=dict(MENU_FEATURES), cfg=s.ai_config(), history=history,
                            breaker=CircuitBreaker(use_redis=False))

    async def _plan(db, tenant_id):
        return dict(state.plan) if tenant_id else None

    async def _cfg(db):
        return state.cfg

    allowed = SimpleNamespace(allowed=True, current=1, cap=100, scope="test")
    monkeypatch.setattr(whatsapp_bot, "_load_plan_features", _plan)
    monkeypatch.setattr(ai_config, "get_config", _cfg)
    for name in ("check_and_increment_user_quota", "check_and_increment_tenant_quota",
                 "check_and_increment_global_messages"):
        monkeypatch.setattr(ai_telemetry, name, AsyncMock(return_value=allowed))
    monkeypatch.setattr(ai_telemetry, "check_model_call_budget", AsyncMock(return_value=True))
    monkeypatch.setattr(ai_telemetry, "record_model_tokens", AsyncMock(return_value=None))
    monkeypatch.setattr(ai_telemetry, "check_user_rate_limit", AsyncMock(return_value=True))
    monkeypatch.setattr(ai_engine, "get_breaker", lambda: state.breaker)
    monkeypatch.setattr(bot_session_store, "get_bot_session_store", lambda: Store())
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


@pytest_asyncio.fixture
async def other(db):
    family = await s.make_family(db, n_children=1, with_data=False)
    try:
        yield family
    finally:
        await s.cleanup(family)


def _session():
    return get_db_context()


async def _row(fam) -> WhatsAppConversation | None:
    with rls_bypass("test: bypass inside a transaction"):
        async with _session() as db:
            return (await db.execute(select(WhatsAppConversation).where(
                WhatsAppConversation.tenant_id == fam.tenant_id,
                WhatsAppConversation.user_id == fam.parent.id))).scalar_one_or_none()


async def _load(fam, **kw) -> conversation.ConversationState:
    with rls_bypass("test: bypass inside a transaction"):
        async with _session() as db:
            return await conversation.load(db, fam.tenant_id, fam.parent.id, **kw)


async def _apply(upd: ConversationUpdate) -> int:
    with rls_bypass("test: bypass inside a transaction"):
        async with _session() as db:
            return await conversation.apply_update(db, upd)


async def _sql(statement: str, **params) -> None:
    with rls_bypass("test: bypass inside a transaction"):
        async with _session() as db:
            await db.execute(text(statement), params)


async def _turn(fam, message, *, llm=None, age=timedelta(0)):
    claim = await s.store_and_claim(fam.phone, message, age=age)
    return claim, await pipeline.run_turn(claim, llm=llm)


async def _turn_and_commit(fam, message, *, llm=None):
    claim, plan = await _turn(fam, message, llm=llm)
    assert await s.commit(claim, plan), plan.turn
    return claim, plan


async def _reclaim(claim):
    new = dataclasses.replace(claim, claim_id=uuid.uuid4(),
                              claim_version=claim.claim_version + 1, attempt=claim.attempt + 1)
    with rls_bypass("test: bypass inside a transaction"):
        async with _session() as db:
            await db.execute(update(WhatsAppInboundMessage)
                             .where(WhatsAppInboundMessage.id == claim.inbound_id)
                             .values(claim_id=new.claim_id, claim_version=new.claim_version,
                                     status="PROCESSING",
                                     lease_until=datetime.now(UTC) + timedelta(seconds=60)))
    return new


async def _steal(claim) -> None:
    await _sql("UPDATE whatsapp_inbound_messages SET claim_id = :c WHERE id = :i",
               c=uuid.uuid4(), i=claim.inbound_id)


async def _opted_in(db, fam) -> bool:
    from app.models import User

    return (await db.get(User, fam.parent.id, populate_existing=True)).whatsapp_opted_in


def _plan_for(fam, claim, upd: ConversationUpdate | None, *, body="Hello") -> Plan:
    return Plan(parts=(PlannedPart("text", body, freeze({}), "p0"),),
                turn=TurnRecord(outcome=TurnOutcome.REPLIED_MENU), conversation=upd,
                tenant_id=fam.tenant_id, user_id=fam.parent.id, to_phone=claim.from_phone)


# ---------------------------------------------------------------------------
# load / apply_update / versions
# ---------------------------------------------------------------------------

async def test_load_insert_and_update(db, fam2, runtime):
    state = await _load(fam2)
    assert not state.exists and state.version == 0 and state.active_child_id is None
    assert set(state.linked_student_ids) == {c.id for c in fam2.children}
    assert state.locale == "en"

    draft = conversation.ConversationDraft(state)
    assert draft.to_update() is None                      # nothing to write
    draft.set_active_child(fam2.children[1].id)
    upd = draft.to_update()
    assert upd.conversation_id is None and upd.expected_version == 0
    assert await _apply(upd) == 1

    state = await _load(fam2)
    assert state.exists and state.version == 1
    assert state.active_child_id == fam2.children[1].id
    draft = conversation.ConversationDraft(state)
    assert draft.to_update() is None                      # unchanged → no write
    with pytest.raises(ValueError):
        draft.set_active_child(fam2.other_child.id)       # not this parent's child
    draft.set_flow({"state": "contact_topic", "student_id": str(fam2.children[0].id)})
    assert await _apply(draft.to_update()) == 2
    state = await _load(fam2)
    assert state.flow["state"] == "contact_topic" and state.flow_expires_at > datetime.now(UTC)


async def test_version_conflict_writes_nothing(db, fam2, runtime):
    # Two writers start from "no row": only one insert wins.
    a = conversation.ConversationDraft(await _load(fam2))
    b = conversation.ConversationDraft(await _load(fam2))
    a.set_active_child(fam2.children[0].id)
    b.set_active_child(fam2.children[1].id)
    await _apply(a.to_update())
    with pytest.raises(conversation.ConversationConflictError):
        await _apply(b.to_update())
    # Two writers start from version 1: only the first update wins.
    a = conversation.ConversationDraft(await _load(fam2))
    b = conversation.ConversationDraft(await _load(fam2))
    a.set_active_child(fam2.children[1].id)
    b.clear_pending()
    b.set_flow({"state": "contact_topic"})
    assert await _apply(a.to_update()) == 2
    with pytest.raises(StateConflictError):
        await _apply(b.to_update())
    row = await _row(fam2)
    assert row.version == 2 and row.active_child_id == fam2.children[1].id and row.flow is None


async def test_conflict_at_commit_rolls_back_the_whole_plan(db, fam2, runtime):
    state = await _load(fam2)
    draft = conversation.ConversationDraft(state)
    draft.set_active_child(fam2.children[0].id)
    claim = await s.store_and_claim(fam2.phone, s.text_msg("hi"))
    # Someone else creates the row first (e.g. a correction's retry shortcut).
    other_draft = conversation.ConversationDraft(state)
    other_draft.set_active_child(fam2.children[1].id)
    await _apply(other_draft.to_update())

    with pytest.raises(StateConflictError):
        await s.commit(claim, _plan_for(fam2, claim, draft.to_update()))
    row = await s.inbound_row(claim.inbound_id)
    assert row.status == "PROCESSING"                     # not DONE
    with rls_bypass("test: bypass inside a transaction"):
        async with _session() as session:
            turns = (await session.execute(select(WhatsAppBotTurn).where(
                WhatsAppBotTurn.inbound_message_id == claim.inbound_id))).scalars().all()
            parts = (await session.execute(text(
                "SELECT count(*) FROM whatsapp_outbound_messages WHERE inbound_message_id = :i"),
                {"i": claim.inbound_id})).scalar()
    assert turns == [] and parts == 0
    assert (await _row(fam2)).active_child_id == fam2.children[1].id


async def test_dispatcher_reruns_a_turn_after_a_version_conflict(db, fam2, runtime):
    """A conversation write lands between the turn and its commit: the
    commit raises, nothing is written, the inbound goes to RETRY_WAIT
    (STATE_CONFLICT, short delay) and the re-run commits once."""
    zaria = next(c for c in fam2.children if c.first_name == "Zaria")
    await s.store_and_claim(fam2.phone, s.list_msg(f"pick:balance:{zaria.id}"),
                            status="RECEIVED")
    calls = []

    async def runner(claim):
        plan = await pipeline.run_turn(claim)
        calls.append(claim.claim_id)
        if len(calls) == 1:
            with rls_bypass("test: bypass inside a transaction"):
                async with _session() as session:
                    await conversation.record_retry_shortcut(
                        session, tenant_id=fam2.tenant_id, user_id=fam2.parent.id,
                        capability="invoice_pdf", student_id=zaria.id, keywords=["invoice"])
        return plan

    dispatcher = InboundDispatcher(turn_runner=runner, only_phones=[fam2.phone], listen=False)
    assert await dispatcher.run_once() == 1
    with rls_bypass("test: bypass inside a transaction"):
        async with _session() as session:
            row = (await session.execute(select(WhatsAppInboundMessage).where(
                WhatsAppInboundMessage.from_phone == fam2.phone))).scalar_one()
            assert row.status == "RETRY_WAIT" and row.last_error_class == "STATE_CONFLICT"
            assert row.next_attempt_at <= datetime.now(UTC) + timedelta(seconds=5)
            await session.execute(update(WhatsAppInboundMessage)
                                  .where(WhatsAppInboundMessage.id == row.id)
                                  .values(next_attempt_at=datetime.now(UTC)))
            assert (await session.execute(select(WhatsAppBotTurn).where(
                WhatsAppBotTurn.inbound_message_id == row.id))).scalars().all() == []

    assert await dispatcher.run_once() == 1
    with rls_bypass("test: bypass inside a transaction"):
        async with _session() as session:
            row = await session.get(WhatsAppInboundMessage, row.id, populate_existing=True)
            turns = (await session.execute(select(WhatsAppBotTurn).where(
                WhatsAppBotTurn.inbound_message_id == row.id))).scalars().all()
    assert row.status == "DONE" and len(turns) == 1 and turns[0].claim_id == calls[1]
    conv = await _row(fam2)
    # Both writes landed, in order: the shortcut (v1), then the turn (v2).
    assert conv.version == 2 and conv.active_child_id == zaria.id
    assert conv.pending["kind"] == "RETRY_DELIVERY"


# ---------------------------------------------------------------------------
# Expiry, unlinked children
# ---------------------------------------------------------------------------

async def test_expired_pending_and_flow_are_ignored_then_cleared(db, fam2, runtime):
    past = datetime.now(UTC) - timedelta(minutes=1)
    await _apply(ConversationUpdate(
        tenant_id=fam2.tenant_id, user_id=fam2.parent.id, conversation_id=None,
        expected_version=0, active_child_id=None,
        pending=freeze({"kind": "FREE_TEXT", "options": [], "created_at": past.isoformat()}),
        pending_expires_at=past, flow=freeze({"state": "contact_compose"}), flow_expires_at=past,
    ))
    state = await _load(fam2)
    assert state.pending is None and state.flow is None
    assert state.pending_state(()) is None
    upd = conversation.ConversationDraft(state).to_update()
    assert upd is not None and upd.pending is None and upd.flow is None
    await _apply(upd)
    row = await _row(fam2)
    assert row.pending is None and row.flow is None and row.version == 2

    # Through a turn: an expired flow no longer captures free text.
    await _apply(dataclasses.replace(
        conversation.ConversationDraft(await _load(fam2)).to_update(force=True),
        flow=freeze({"state": "contact_compose", "student_id": str(fam2.children[0].id)}),
        flow_expires_at=past))
    _claim, plan = await _turn(fam2, s.text_msg("hello"))
    assert plan.turn.route == "menu"
    assert plan.conversation is not None and plan.conversation.flow is None


async def test_unlinked_child_is_no_longer_active(db, fam2, runtime):
    zaria = next(c for c in fam2.children if c.first_name == "Zaria")
    draft = conversation.ConversationDraft(await _load(fam2))
    draft.set_active_child(zaria.id)
    await _apply(draft.to_update())
    assert (await _load(fam2)).active_child_id == zaria.id

    await _sql("DELETE FROM parent_students WHERE parent_id = :p AND student_id = :s",
               p=fam2.parent.id, s=zaria.id)
    state = await _load(fam2)
    assert state.active_child_id is None and zaria.id not in state.linked_student_ids
    upd = conversation.ConversationDraft(state).to_update()
    assert upd is not None and upd.active_child_id is None
    # The pipeline's context never sees it, and the turn clears the row.
    claim, plan = await _turn(fam2, s.text_msg("hello"))
    assert plan.conversation is not None and plan.conversation.active_child_id is None
    assert await s.commit(claim, plan)
    assert (await _row(fam2)).active_child_id is None


async def test_soft_deleted_child_cannot_be_picked(db, fam2, runtime):
    zaria = next(c for c in fam2.children if c.first_name == "Zaria")
    draft = conversation.ConversationDraft(await _load(fam2))
    draft.set_active_child(zaria.id)
    await _apply(draft.to_update())
    await _sql("UPDATE students SET deleted_at = now() WHERE id = :s", s=zaria.id)
    assert (await _load(fam2)).active_child_id is None


# ---------------------------------------------------------------------------
# Redis cleared mid-conversation
# ---------------------------------------------------------------------------

async def test_ai_history_rebuilt_from_logs_after_redis_flush(db, fam, runtime):
    runtime.plan = dict(AI_FEATURES)
    llm = s.FakeLLM([s.result(s.tool_use("respond", {"message": "Hello there!"}))])
    await _turn_and_commit(fam, s.text_msg("hi"), llm=llm)
    assert runtime.history[fam.parent.id][-1]["content"] == "Hello there!"

    runtime.history.clear()                                 # Redis flushed
    llm2 = s.FakeLLM([s.result(s.tool_use("respond", {"message": "Sure."}))])
    claim, plan = await _turn(fam, s.text_msg("and tomorrow?"), llm=llm2)
    assert plan.turn.outcome is TurnOutcome.REPLIED_AI
    messages = llm2.requests[0]["messages"]
    assert messages[:2] == [{"role": "user", "content": "hi"},
                            {"role": "assistant", "content": "Hello there!"}]
    assert messages[-1]["content"] == "and tomorrow?"
    # The history is cached only once the plan commits (WA-QA-16).
    assert fam.parent.id not in runtime.history
    assert await s.commit(claim, plan)
    # The cache is warm again.
    assert [m["content"] for m in runtime.history[fam.parent.id]] == [
        "hi", "Hello there!", "and tomorrow?", "Sure."]


async def test_fenced_out_plan_caches_no_ai_history(db, fam, runtime):
    """A stale worker's answer (its claim was taken over before the plan
    commit) was never delivered, so it never reaches the history cache;
    the re-run's committed answer does (WA-QA-16)."""
    runtime.plan = dict(AI_FEATURES)
    llm = s.FakeLLM([s.result(s.tool_use("respond", {"message": "Stale answer."}))])
    claim, plan = await _turn(fam, s.text_msg("hi"), llm=llm)
    assert plan.history is not None
    new = await _reclaim(claim)
    assert not await s.commit(claim, plan)                  # fenced out
    assert fam.parent.id not in runtime.history

    llm2 = s.FakeLLM([s.result(s.tool_use("respond", {"message": "Fresh answer."}))])
    plan2 = await pipeline.run_turn(new, llm=llm2)
    assert "Stale answer." not in str(llm2.requests[0]["messages"])
    assert await s.commit(new, plan2)
    assert [m["content"] for m in runtime.history[fam.parent.id]] == ["hi", "Fresh answer."]


async def test_clarification_question_is_rebuilt_from_logs(db, fam2, runtime):
    """Redis flushed between a clarification and its answer: the rebuilt
    history still holds the original question and the clarification
    asked (an interactive part), so "[I mean Zaria.]" has its context
    (WA-QA-19b)."""
    runtime.plan = dict(AI_FEATURES)
    llm = s.FakeLLM([s.result(s.tool_use("respond", {"needs_clarification": {
        "kind": "CHILD_CHOICE", "question": "Which child do you mean?",
        "options": ["c1", "c2"]}}))])
    await _turn_and_commit(fam2, s.text_msg("how much do I owe?"), llm=llm)
    assert [m["content"] for m in runtime.history[fam2.parent.id]] == [
        "how much do I owe?", "Which child do you mean?"]
    runtime.history.clear()                                 # Redis flushed

    llm2 = s.FakeLLM([s.result(s.tool_use("respond", {"message": "Thanks!"}))])
    await _turn_and_commit(fam2, s.button_msg("clarify:child:c2", "Zaria"), llm=llm2)
    assert llm2.requests[0]["messages"] == [
        {"role": "user", "content": "how much do I owe?"},
        {"role": "assistant", "content": "Which child do you mean?"},
        {"role": "user", "content": "[I mean Zaria.]"},
    ]


async def test_contact_flow_continues_from_postgres(db, fam, runtime, fakes):  # noqa: F811
    """Contact the school in v2 never touches the Redis session store: a
    flush mid-flow loses nothing, and a replayed Send (the first plan was
    fenced out after the thread was created) never sends twice."""
    from app.models.message import Message
    from app.services import whatsapp_contact_flow

    async def threads() -> int:
        with rls_bypass("test: bypass inside a transaction"):
            async with _session() as session:
                return len((await session.execute(select(Message.id).where(
                    Message.sender_id == fam.parent.id,
                    Message.message_type == "SCHOOL_CONTACT"))).all())

    _c, plan = await _turn_and_commit(fam, s.button_msg("menu:contact"))
    assert plan.turn.route == "contact_flow"
    assert (await _row(fam)).flow["state"] == "contact_topic"
    whatsapp_contact_flow._store = None                    # Redis / memory flushed
    assert await whatsapp_contact_flow.get_contact_session_store().get(fam.parent.id) is None

    _c, plan = await _turn_and_commit(fam, s.list_msg("contact:topic:LEARNING"))
    assert "Type your message" in plan.parts[0].body
    whatsapp_contact_flow._store = None
    _c, plan = await _turn_and_commit(fam, s.text_msg("Zaria lost her reading book."))
    assert plan.parts[0].kind == "interactive_buttons"
    assert (await _row(fam)).flow["state"] == "contact_confirm"

    claim, plan = await _turn(fam, s.button_msg("contact:send"))
    assert await threads() == 1
    # The Send marker was committed with the thread, before the plan.
    assert (await _row(fam)).flow["send_key"] == str(claim.inbound_id)
    await _steal(claim)
    assert await s.commit(claim, plan) is False            # fenced out
    claim = await _reclaim(claim)
    again = await pipeline.run_turn(claim)
    assert again.parts[0].body.startswith("✅")
    assert await s.commit(claim, again)
    assert await threads() == 1
    assert (await _row(fam)).flow is None


# ---------------------------------------------------------------------------
# Flow-step effects only on a committed plan
# ---------------------------------------------------------------------------

async def test_stop_and_start_only_on_successful_commit(db, fam, runtime):
    claim, plan = await _turn(fam, s.text_msg("STOP"))
    assert plan.effects.opt_in.opted_in is False
    assert await _opted_in(db, fam) is True                # nothing yet
    await _steal(claim)
    assert await s.commit(claim, plan) is False
    assert await _opted_in(db, fam) is True                # lost fence: unchanged

    claim = await _reclaim(claim)
    plan = await pipeline.run_turn(claim)
    assert await s.commit(claim, plan)
    assert await _opted_in(db, fam) is False

    claim, plan = await _turn(fam, s.text_msg("START"))
    assert await _opted_in(db, fam) is False
    assert await s.commit(claim, plan)
    assert await _opted_in(db, fam) is True


async def test_stale_stop_still_applies_without_reply(db, fam, runtime):
    claim, plan = await _turn(fam, s.text_msg("stop"), age=timedelta(hours=7))
    assert plan.turn.outcome is TurnOutcome.NO_REPLY and plan.turn.reason == "STALE"
    assert plan.parts == () and plan.effects.opt_in.opted_in is False
    assert await s.commit(claim, plan)
    assert await _opted_in(db, fam) is False


async def test_stop_effect_skips_accounts_that_left_the_number(db, fam, runtime):
    claim, plan = await _turn(fam, s.text_msg("STOP"))
    # The parent changed their WhatsApp number before the plan committed.
    await _sql("UPDATE users SET whatsapp_phone = :p WHERE id = :u",
               p=f"+{s.random_phone()}", u=fam.parent.id)
    assert await s.commit(claim, plan)
    assert await _opted_in(db, fam) is True


async def _issue_link_code(db, fam) -> str:
    from app.models import User
    from app.services import whatsapp_verification as wa_verify

    user = await db.get(User, fam.parent.id, populate_existing=True)
    user.whatsapp_verified_at = None
    issued = await wa_verify.issue_code(db, user, f"+{fam.phone}")
    await db.commit()
    return issued.code


async def test_link_redemption_is_atomic_with_the_commit(db, fam, runtime):
    from app.models import User
    from app.services import whatsapp_verification as wa_verify

    code = await _issue_link_code(db, fam)
    try:
        claim, plan = await _turn(fam, s.text_msg(f"LINK CLASSUP {code}"))
        assert bodies(plan) == [wa_verify.LINK_OK_TEXT]
        # The code is used elsewhere before this plan commits: the reply
        # would now be wrong, so nothing is written and the turn re-runs.
        await _sql("UPDATE whatsapp_link_codes SET used_at = now() WHERE user_id = :u",
                   u=fam.parent.id)
        with pytest.raises(StateConflictError):
            await s.commit(claim, plan)
        row = await s.inbound_row(claim.inbound_id)
        assert row.status == "PROCESSING" and row.text == f"LINK CLASSUP {code}"
        assert (await db.get(User, fam.parent.id, populate_existing=True)
                ).whatsapp_verified_at is None

        again = await pipeline.run_turn(claim)
        assert bodies(again) == [wa_verify.LINK_FAIL_TEXT]
        assert await s.commit(claim, again)
        row = await s.inbound_row(claim.inbound_id)
        assert row.status == "DONE" and code not in (row.text or "")
        assert code not in str(row.raw_payload)
    finally:
        await _sql("DELETE FROM whatsapp_link_codes WHERE tenant_id = :t", t=fam.tenant_id)


async def test_dead_link_message_is_redacted(db, fam, runtime):
    claim = await s.store_and_claim(fam.phone, s.text_msg("LINK CLASSUP 654321"))
    assert await claims.mark_dead(s.real_claim(claim), "INTERNAL")
    row = await s.inbound_row(claim.inbound_id)
    assert row.status == "DEAD" and "654321" not in (row.text or "")
    assert "654321" not in str(row.raw_payload)
    await _sql("DELETE FROM job_dead_letters WHERE kwargs->>'inbound_id' = :i",
               i=str(claim.inbound_id))


def bodies(plan) -> list[str | None]:
    return [p.body for p in plan.parts]


# ---------------------------------------------------------------------------
# Clarification, active child, retry shortcut
# ---------------------------------------------------------------------------

async def test_clarification_survives_a_restart_and_moved_handles(db, fam2, runtime):
    runtime.plan = dict(AI_FEATURES)
    llm = s.FakeLLM([s.result(s.tool_use("respond", {"needs_clarification": {
        "kind": "CHILD_CHOICE", "question": "Which child do you mean?",
        "options": ["c1", "c2"]}}))])
    _c, plan = await _turn_and_commit(fam2, s.text_msg("how is my child doing?"), llm=llm)
    assert [b["id"] for b in plan.parts[0].payload["buttons"]] == [
        "clarify:child:c1", "clarify:child:c2"]                # Thabo, Zaria
    conv = await _row(fam2)
    assert conv.pending["kind"] == "CHILD_CHOICE"
    zaria = next(c for c in fam2.children if c.first_name == "Zaria")
    assert {o["handle"]: o["student_id"] for o in conv.pending["options"]}["c2"] == str(zaria.id)

    # A new child sorts first: handles move (Aaron c1, Thabo c2, Zaria c3).
    aaron = Student(id=uuid.uuid4(), tenant_id=fam2.tenant_id, first_name="Aaron",
                    last_name="Moyo", class_id=fam2.school_class.id, is_active=True)
    db.add(aaron)
    await db.flush()
    db.add(ParentStudent(id=uuid.uuid4(), parent_id=fam2.parent.id, student_id=aaron.id,
                         relationship_type="PARENT", is_primary=False))
    await db.commit()
    runtime.history.clear()                                 # and Redis was flushed

    llm2 = s.FakeLLM([s.result(s.tool_use("respond", {"message": "Thanks!"}))])
    _c, plan2 = await _turn_and_commit(fam2, s.button_msg("clarify:child:c2", "Zaria"),
                                       llm=llm2)
    assert plan2.turn.route == "clarify"
    assert llm2.requests[0]["messages"][-1]["content"] == "[I mean Zaria.]"
    conv = await _row(fam2)
    assert conv.active_child_id == zaria.id and conv.pending is None

    # Later turns are told which child the chat was about.
    llm3 = s.FakeLLM([s.result(s.tool_use("respond", {"message": "Ok."}))])
    await _turn(fam2, s.text_msg("and her teacher?"), llm=llm3)
    assert llm3.requests[0]["messages"][-1]["content"].endswith(
        "[Earlier in this chat the parent was talking about c3.]")


async def test_menu_pick_sets_the_active_child(db, fam2, runtime):
    zaria = next(c for c in fam2.children if c.first_name == "Zaria")
    _c, plan = await _turn_and_commit(fam2, s.list_msg(f"pick:balance:{zaria.id}"))
    assert "Total outstanding" in plan.parts[0].body
    assert (await _row(fam2)).active_child_id == zaria.id
    state = await _load(fam2)
    assert state.last_intents == ("fee_balance",)


async def test_retry_shortcut_reruns_the_deliverable(db, fam, runtime):
    child = fam.children[0]
    with rls_bypass("test: bypass inside a transaction"):
        async with _session() as session:
            await conversation.record_retry_shortcut(
                session, tenant_id=fam.tenant_id, user_id=fam.parent.id,
                capability="invoice_pdf", student_id=child.id, keywords=["invoice"])
    state = await _load(fam)
    assert state.pending_kind is PendingKind.RETRY_DELIVERY

    _c, plan = await _turn_and_commit(fam, s.text_msg("Invoice"))
    assert plan.turn.route == "retry" and plan.turn.outcome is TurnOutcome.REPLIED_FLOW
    doc = next(p for p in plan.parts if p.kind == "document")
    assert doc.payload["recipe"] == "invoice_pdf" and doc.payload["student_id"] == str(child.id)
    assert (await _row(fam)).pending is None                # used up


async def test_correction_records_the_retry_shortcut(db, fam, runtime):
    from app.services.wa_bot.outbound import corrections

    child = fam.children[0]
    part = SimpleNamespace(
        id=uuid.uuid4(), tenant_id=fam.tenant_id, target_user_id=fam.parent.id,
        payload={"recipe": "report_pdf", "student_id": str(child.id)})
    with rls_bypass("test: bypass inside a transaction"):
        async with _session() as session:
            await corrections._record_retry_shortcut(
                session, part, closes_at=datetime.now(UTC) + timedelta(hours=2),
                now=datetime.now(UTC))
    conv = await _row(fam)
    assert conv.pending["capability"] == "report_pdf" and conv.pending["keywords"] == ["report"]
    assert conv.pending_expires_at <= datetime.now(UTC) + timedelta(hours=2)


# ---------------------------------------------------------------------------
# Tenant isolation
# ---------------------------------------------------------------------------

async def test_conversation_rows_are_tenant_safe(db, fam, other, runtime):
    # A row naming a user from another school cannot exist (composite FK).
    with pytest.raises(IntegrityError):
        await _apply(ConversationUpdate(
            tenant_id=other.tenant_id, user_id=fam.parent.id, conversation_id=None,
            expected_version=0, active_child_id=None))
    # Nor an active child from another school.
    with pytest.raises(IntegrityError):
        await _apply(ConversationUpdate(
            tenant_id=fam.tenant_id, user_id=fam.parent.id, conversation_id=None,
            expected_version=0, active_child_id=other.children[0].id))

    draft = conversation.ConversationDraft(await _load(fam))
    draft.set_active_child(fam.children[0].id)
    await _apply(draft.to_update())
    row = await _row(fam)
    # Another school's turn can neither read nor update it.
    state = await _load(other)
    assert not state.exists and state.active_child_id is None
    with pytest.raises(StateConflictError):
        await _apply(ConversationUpdate(
            tenant_id=other.tenant_id, user_id=other.parent.id, conversation_id=row.id,
            expected_version=row.version, active_child_id=None))
    assert (await _row(fam)).active_child_id == fam.children[0].id

    # A plan may only carry its own user's conversation.
    with pytest.raises(ValueError):
        Plan(parts=(), turn=TurnRecord(outcome=TurnOutcome.NO_REPLY),
             conversation=ConversationUpdate(
                 tenant_id=other.tenant_id, user_id=other.parent.id, conversation_id=None,
                 expected_version=0, active_child_id=None),
             tenant_id=fam.tenant_id, user_id=fam.parent.id, to_phone=fam.phone)

    # POPIA clean-up removes the row.
    with rls_bypass("test: bypass inside a transaction"):
        async with _session() as session:
            assert await conversation.delete_for_user(session, fam.tenant_id,
                                                      fam.parent.id) == 1
    assert await _row(fam) is None


async def test_backlog_is_kept_while_a_v2_contact_flow_is_open(db, fam, runtime):
    await _apply(dataclasses.replace(
        conversation.ConversationDraft(await _load(fam)).to_update(force=True),
        flow=freeze({"state": "contact_compose"}),
        flow_expires_at=datetime.now(UTC) + timedelta(minutes=10)))
    older = await s.store_and_claim(fam.phone, s.text_msg("hi"), age=timedelta(seconds=30),
                                    status="RECEIVED")
    await s.store_and_claim(fam.phone, s.text_msg("more text"), status="RECEIVED")
    assert await pipeline.is_supersedable(older.inbound_id) is False
