"""End-to-end smoke test of the v2 WhatsApp pipeline (``WA_PIPELINE_V2`` on).

One parent message travels the whole integrated path, with nothing mocked
between the workstreams:

    signed Meta webhook (real HMAC) → gateway stores the inbound RECEIVED
    → InboundDispatcher.run_once (real claims + pipeline.run_turn)
    → plan committed: inbound DONE, turn row, parts PENDING
    → OutboundDispatcher.run_once against a Meta ``httpx.MockTransport``
    → parts ACCEPTED → signed status webhook "delivered"
    → receipts matched: delivery_status DELIVERED, turn summary COMPLETE.

Covered paths: MENU (a greeting gets the main menu), AI with a scripted
fake LLM (balance answered through a fact placeholder plus an invoice PDF
built from a recipe at send time), and the knowledge capability (offered
to the model only when the school has a published article).

The database is shared with other agents: each test has its own school
and random phone, scopes every dispatcher call with ``only_phones`` and
removes what it created.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from app.config import settings
from app.database import async_session_factory
from app.models import (
    SubscriptionPlan,
    TenantSubscription,
    WhatsAppBotTurn,
    WhatsAppDeliveryEvent,
    WhatsAppInboundMessage,
)
from app.models.whatsapp_bot_turn import TurnOutcome
from app.services import ai_telemetry, whatsapp_identity
from app.services.wa_bot import pipeline
from app.services.wa_bot.inbound_dispatcher import InboundDispatcher
from app.services.wa_bot.outbound.dispatcher import OutboundDispatcher
from app.services.whatsapp_service import WhatsAppConfig, WhatsAppService
from app.utils.rls import rls_bypass
from tests.test_services import wa_c_support as s
from tests.test_services._wa_inbound_support import (
    NUMBER_ID,
    meta_body,
    parts_for,
    row,
    turns_for,
)
from tests.test_services._wa_inbound_support import (
    cleanup as cleanup_phones,
)
from tests.test_services.test_wa_outbound_dispatch import FakeMeta

APP_SECRET = "meta-app-secret-e2e"
WEBHOOK = "/api/v1/whatsapp/webhook"


# ---------------------------------------------------------------------------
# Environment
# ---------------------------------------------------------------------------

def _service() -> WhatsAppService:
    return WhatsAppService(WhatsAppConfig(
        phone_number_id=NUMBER_ID, business_account_id="999", access_token="EAAG-test",
        verify_token="vt", app_secret=APP_SECRET,
    ))


@pytest.fixture
def v2(monkeypatch):
    """Flag on; Redis absent (Postgres fallbacks); the web's WhatsApp
    service verifies signatures with our test app secret."""
    async def _none():
        return None

    monkeypatch.setattr(settings, "wa_pipeline_v2", True)
    monkeypatch.setattr(settings, "redis_url", None)
    monkeypatch.setattr(ai_telemetry, "_redis_client", _none)
    monkeypatch.setattr(whatsapp_identity, "_redis_client", _none)
    web_svc = _service()

    async def _get(_db):
        return web_svc

    with patch("app.api.v1.whatsapp.get_whatsapp_service_from_db", new=_get):
        yield web_svc


@pytest.fixture
def ai_runtime(monkeypatch):
    """AI config and the Redis-backed daily quotas (allowed)."""
    from app.services import ai_config
    from app.services.wa_bot.engines import ai as ai_engine
    from app.services.wa_bot.llm.breaker import CircuitBreaker

    cfg = s.ai_config()

    async def _cfg(db):
        return cfg

    allowed = SimpleNamespace(allowed=True, current=1, cap=100, scope="test")
    monkeypatch.setattr(ai_config, "get_config", _cfg)
    for name in ("check_and_increment_user_quota", "check_and_increment_tenant_quota",
                 "check_and_increment_global_messages"):
        monkeypatch.setattr(ai_telemetry, name, AsyncMock(return_value=allowed))
    monkeypatch.setattr(ai_telemetry, "check_model_call_budget", AsyncMock(return_value=True))
    monkeypatch.setattr(ai_telemetry, "record_model_tokens", AsyncMock(return_value=None))
    breaker = CircuitBreaker(use_redis=False)
    monkeypatch.setattr(ai_engine, "get_breaker", lambda: breaker)


class School:
    """A school on a real subscription plan, one verified, opted-in parent
    with a child and invoices (``wa_c_support.make_family``)."""

    def __init__(self, fam: s.Family, plan_id: uuid.UUID) -> None:
        self.fam = fam
        self.plan_id = plan_id
        self.meta = FakeMeta()

    @property
    def phone(self) -> str:
        return self.fam.phone

    def outbound(self) -> OutboundDispatcher:
        meta = self.meta

        async def _svc(_session):
            svc = _service()
            svc.http_transport = httpx.MockTransport(meta.handler)
            return svc

        return OutboundDispatcher(service_factory=_svc, listen=False)


async def _school(db, *, ai: bool) -> School:
    fam = await s.make_family(db, n_children=1, ai=ai)
    plan_id = uuid.uuid4()
    features = {"whatsapp_enabled": True, "billing": True}
    if ai:
        features["whatsapp_ai_enabled"] = True
    async with async_session_factory() as session:
        session.add(SubscriptionPlan(
            id=plan_id, name=f"E2E {plan_id.hex[:8]}", price_monthly=Decimal("1.00"),
            trial_days=0, is_active=False, features=features,
        ))
        await session.flush()
        session.add(TenantSubscription(
            id=uuid.uuid4(), tenant_id=fam.tenant_id, plan_id=plan_id, status="ACTIVE",
            current_period_start=date.today(),
            current_period_end=date.today() + timedelta(days=30),
        ))
        await session.commit()
    return School(fam, plan_id)


async def _teardown(school: School) -> None:
    await cleanup_phones([school.phone])
    with rls_bypass("test: e2e cleanup"):
        async with async_session_factory() as session:
            await session.execute(delete(WhatsAppDeliveryEvent).where(
                WhatsAppDeliveryEvent.meta_message_id.like(f"wamid.{school.meta.tag}.%")))
            await session.commit()
    await s.cleanup(school.fam)
    async with async_session_factory() as session:
        await session.execute(delete(SubscriptionPlan).where(SubscriptionPlan.id == school.plan_id))
        await session.commit()


@pytest_asyncio.fixture
async def menu_school(db):
    school = await _school(db, ai=False)
    try:
        yield school
    finally:
        await _teardown(school)


@pytest_asyncio.fixture
async def ai_school(db):
    school = await _school(db, ai=True)
    try:
        yield school
    finally:
        await _teardown(school)


# ---------------------------------------------------------------------------
# Webhooks (real HMAC over the raw body, as Meta signs it)
# ---------------------------------------------------------------------------

async def _post(body: dict) -> httpx.Response:
    from app.main import app

    raw = json.dumps(body).encode()
    sig = "sha256=" + hmac.new(APP_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://testserver") as client:
        return await client.post(WEBHOOK, content=raw, headers={"X-Hub-Signature-256": sig})


def _status_body(phone: str, receipts: list[tuple[str, str]]) -> dict:
    now = int(datetime.now(UTC).timestamp())
    return {"object": "whatsapp_business_account", "entry": [{"id": "waba", "changes": [{
        "field": "messages", "value": {
            "messaging_product": "whatsapp",
            "metadata": {"phone_number_id": NUMBER_ID},
            "statuses": [{"id": wamid, "status": status, "timestamp": str(now),
                          "recipient_id": phone} for wamid, status in receipts],
        }}]}]}


async def _receive(phone: str, text: str) -> uuid.UUID:
    """Parent → webhook. Returns the stored inbound id (status RECEIVED)."""
    body = meta_body(phone, text_body=text, msg_id=f"wamid.IN{uuid.uuid4().hex}",
                     ts=int(datetime.now(UTC).timestamp()))
    response = await _post(body)
    assert response.status_code == 200
    with rls_bypass("test: e2e read"):
        async with async_session_factory() as session:
            [stored] = (await session.execute(
                select(WhatsAppInboundMessage).where(WhatsAppInboundMessage.from_phone == phone)
            )).scalars().all()
    assert stored.status == "RECEIVED" and stored.processed_at is None
    assert stored.provider_ts is not None
    return stored.id


async def _summary(inbound_id: uuid.UUID) -> str:
    with rls_bypass("test: e2e read"):
        async with async_session_factory() as session:
            return (await session.execute(
                select(WhatsAppBotTurn.delivery_summary)
                .where(WhatsAppBotTurn.inbound_message_id == inbound_id)
            )).scalar_one()


async def _deliver_all(school: School, inbound_id: uuid.UUID) -> list:
    """Send every planned part, then report each one delivered."""
    outbound = school.outbound()
    # Parts to one parent go strictly in order: one per pass.
    for _ in range(5):
        await outbound.run_once(only_phones=[school.phone])
        parts = await parts_for(inbound_id)
        if all(p.state != "PENDING" for p in parts):
            break
    assert parts and all(p.state == "ACCEPTED" and p.meta_message_id for p in parts), \
        [(p.kind, p.state, p.failure_reason) for p in parts]
    # Every part accepted by Meta: COMPLETE (until a receipt settles as failed).
    assert await _summary(inbound_id) == "COMPLETE"

    response = await _post(_status_body(
        school.phone, [(p.meta_message_id, "delivered") for p in parts]))
    assert response.status_code == 200
    await outbound.run_once(only_phones=[school.phone])
    parts = await parts_for(inbound_id)
    assert [p.delivery_status for p in parts] == ["DELIVERED"] * len(parts)
    assert await _summary(inbound_id) == "COMPLETE"
    return parts


# ---------------------------------------------------------------------------
# MENU
# ---------------------------------------------------------------------------

async def test_menu_message_round_trip(menu_school, v2):
    school = menu_school
    inbound_id = await _receive(school.phone, "hello")

    processed = await InboundDispatcher(listen=False).run_once(only_phones=[school.phone])
    assert processed == 1
    inbound = await row(inbound_id)
    assert inbound.status == "DONE" and inbound.processed_at is not None
    assert inbound.matched_user_id == school.fam.parent.id
    [turn] = await turns_for(inbound_id)
    assert turn["outcome"] == TurnOutcome.REPLIED_MENU.value and turn["mode"] == "MENU"
    assert turn["claim_id"] == inbound.claim_id
    parts = await parts_for(inbound_id)
    assert [(p.kind, p.state) for p in parts] == [("interactive_list", "PENDING")]
    assert parts[0].dedupe_key == f"in:{inbound_id}:p0"

    await _deliver_all(school, inbound_id)
    [sent] = school.meta.messages
    assert sent["type"] == "interactive" and sent["to"].lstrip("+") == school.phone
    assert sent["interactive"]["type"] == "list"
    # The attempt id rides along so Meta's receipt names the exact attempt.
    assert sent.get("biz_opaque_callback_data")


async def test_duplicate_webhook_answers_once(menu_school, v2):
    school = menu_school
    body = meta_body(school.phone, text_body="hello", msg_id=f"wamid.DUP{uuid.uuid4().hex}",
                     ts=int(datetime.now(UTC).timestamp()))
    assert (await _post(body)).status_code == 200
    assert (await _post(body)).status_code == 200
    dispatcher = InboundDispatcher(listen=False)
    assert await dispatcher.run_once(only_phones=[school.phone]) == 1
    assert await dispatcher.run_once(only_phones=[school.phone]) == 0
    await school.outbound().run_once(only_phones=[school.phone])
    assert len(school.meta.messages) == 1


# ---------------------------------------------------------------------------
# AI: balance through a fact placeholder + an invoice PDF recipe
# ---------------------------------------------------------------------------

def _respond_from(build):
    def step(request):
        return s.result(s.tool_use("respond", build(s.last_tool_results(request))))
    return step


async def test_ai_balance_and_invoice_round_trip(ai_school, v2, ai_runtime):
    school = ai_school
    balance = s.tool_use("get_fee_balance", {"child": "c1"}, "t_bal")
    invoice = s.tool_use("prepare_invoice_pdf", {"child": "c1"}, "t_pdf")

    def build(results):
        fact = next(f for f in results["t_bal"]["facts"] if f["label"] == "balance")
        return {"message": f"Zaria's balance is {{{fact['id']}}}. Here is the invoice.",
                "deliverables": results["t_pdf"]["deliverables"]}

    llm = s.FakeLLM([s.result(balance, invoice), _respond_from(build)])
    inbound_id = await _receive(school.phone, "How much do I owe? Send the invoice please")

    async def _turn(claim):
        return await pipeline.run_turn(claim, llm=llm)

    assert await InboundDispatcher(turn_runner=_turn, listen=False).run_once(
        only_phones=[school.phone]) == 1
    inbound = await row(inbound_id)
    assert inbound.status == "DONE"
    [turn] = await turns_for(inbound_id)
    assert turn["outcome"] == TurnOutcome.REPLIED_AI.value
    assert turn["intents"] == ["fee_balance", "invoice_pdf"]

    parts = await parts_for(inbound_id)
    assert [(p.kind, p.state) for p in parts] == [("text", "PENDING"), ("document", "PENDING")]
    # The placeholder became the app-rendered amount (R2,000.00 outstanding).
    assert parts[0].body_text.startswith("Zaria's balance is ") and "2,000.00" in parts[0].body_text
    recipe = parts[1].payload
    assert recipe["recipe"] == "invoice_pdf"
    assert recipe["parent_id"] == str(school.fam.parent.id)
    assert recipe["student_id"] == str(school.fam.children[0].id)
    # The model never saw an internal id.
    assert str(school.fam.children[0].id) not in json.dumps(llm.requests, default=str)

    await _deliver_all(school, inbound_id)
    kinds = [m["type"] for m in school.meta.messages]
    assert kinds == ["text", "document"]
    document = school.meta.messages[1]["document"]
    assert document["id"].startswith("media-") and document["filename"].endswith(".pdf")
    assert school.meta.uploads == 1

    # Capability audit rows carry the claim and the inbound id.
    audit = await s.audit_rows(inbound.claim_id)
    assert {(r["tool_name"], r["source"]) for r in audit} == {
        ("fee_balance", "AI"), ("invoice_pdf", "AI")}
    assert all(r["whatsapp_message_id"] == str(inbound_id) for r in audit)


# ---------------------------------------------------------------------------
# Knowledge: offered only with a published article; excerpts are facts
# ---------------------------------------------------------------------------

async def _publish_article(db, school: School) -> None:
    from app.services.knowledge_service import get_knowledge_service
    from app.utils.tenant_context import _current_user_id, _current_user_role, _tenant_id

    svc = get_knowledge_service()
    admin = school.fam.admin
    tokens = (_tenant_id.set(school.fam.tenant_id), _current_user_id.set(admin.id),
              _current_user_role.set(admin.role))
    try:
        version = await svc.create_authored(
            db, title="Sick child policy", language="en",
            body="Children with a fever must stay at home for 24 hours after the fever "
                 "has gone. Please tell the office if your child is sick.",
            effective_from=date.today() - timedelta(days=1))
        await svc.submit(db, version.id)
        await svc.approve(db, version.id)
        await svc.publish(db, version.id)
    finally:
        _current_user_role.reset(tokens[2])
        _current_user_id.reset(tokens[1])
        _tenant_id.reset(tokens[0])


async def _ai_turn(school: School, text: str, steps) -> tuple[uuid.UUID, s.FakeLLM]:
    llm = s.FakeLLM(steps)
    inbound_id = await _receive(school.phone, text)

    async def _turn(claim):
        return await pipeline.run_turn(claim, llm=llm)

    assert await InboundDispatcher(turn_runner=_turn, listen=False).run_once(
        only_phones=[school.phone]) == 1
    return inbound_id, llm


def _tool_names(request: dict) -> set[str]:
    return {t["name"] for t in request["tools"]}


async def test_knowledge_tool_hidden_without_published_articles(ai_school, v2, ai_runtime):
    school = ai_school
    inbound_id, llm = await _ai_turn(school, "What is the sick child policy?", [
        s.result(s.tool_use("respond", {"no_answer": {"reason": "KNOWLEDGE_NOT_FOUND"}})),
    ])
    assert "search_school_knowledge" not in _tool_names(llm.requests[0])
    assert "get_fee_balance" in _tool_names(llm.requests[0])
    [turn] = await turns_for(inbound_id)
    assert turn["knowledge_hits"] == 0 and turn["knowledge_no_answer"] is False


async def test_knowledge_answer_round_trip(db, ai_school, v2, ai_runtime):
    school = ai_school
    await _publish_article(db, school)
    search = s.tool_use("search_school_knowledge", {"query": "sick child fever policy"}, "t_k")

    def build(results):
        facts = results["t_k"]["facts"]
        assert all(f["trust"] == "untrusted_staff_text" for f in facts)
        excerpt = next(f for f in facts if f["label"] == "school_article_excerpt_k1")
        citation = next(f for f in facts if f["label"] == "school_article_citation_k1")
        return {"message": f"{{{excerpt['id']}}}\n\n{{{citation['id']}}}"}

    inbound_id, llm = await _ai_turn(school, "What is the sick child policy?",
                                     [s.result(search), _respond_from(build)])
    assert "search_school_knowledge" in _tool_names(llm.requests[0])
    [turn] = await turns_for(inbound_id)
    assert turn["outcome"] == TurnOutcome.REPLIED_AI.value
    assert turn["intents"] == ["knowledge_search"]
    assert turn["knowledge_hits"] >= 1 and turn["knowledge_no_answer"] is False
    # The turn records which version and section the answer quoted (P1:
    # only the hits the reply showed).
    assert turn["answer_mode"] == "KNOWLEDGE"
    assert len(turn["citations"]) == 1
    assert turn["citations"][0]["version_no"] == 1
    assert turn["citations"][0]["retrieval"] == "keyword"
    [part] = await parts_for(inbound_id)
    assert "fever" in part.body_text and "— Sick child policy, v1" in part.body_text

    await _deliver_all(school, inbound_id)
    assert [m["type"] for m in school.meta.messages] == ["text"]


async def test_flag_off_keeps_the_legacy_queue(menu_school, v2, monkeypatch):
    """With the flag off the same webhook still queues the legacy job."""
    from app import jobs

    monkeypatch.setattr(settings, "wa_pipeline_v2", False)
    queued = []

    async def _enqueue(name, /, **kw):
        queued.append((name, kw))
        return "queued"

    monkeypatch.setattr(jobs, "enqueue", _enqueue)
    body = meta_body(menu_school.phone, text_body="hello",
                     ts=int(datetime.now(UTC).timestamp()))
    assert (await _post(body)).status_code == 200
    assert [name for name, _ in queued] == ["whatsapp_inbound"]


async def test_knowledge_upload_to_cited_whatsapp_answer(db, ai_school, v2, ai_runtime,
                                                         monkeypatch):
    """K1 end to end: an admin uploads a PDF → the knowledge_ingest job
    extracts it → review, approve, publish → a parent asks on WhatsApp →
    knowledge_search returns a cited hit → the reply carries the excerpt
    and the app-rendered citation → the turn records version, section and
    pages."""
    from app import jobs
    from app.services.knowledge_service import get_knowledge_service
    from tests.knowledge_helpers import FakeR2, acting_as, make_pdf

    FakeR2().install(monkeypatch)
    school = ai_school
    svc = get_knowledge_service()
    pdf = make_pdf([
        "1. Welcome\nThe school day starts at 07:30.",
        "2. Sick children\nChildren with a fever must stay at home for 24 hours after the "
        "fever has gone. Please tell the office if your child is sick.",
    ], title="Parent Handbook")
    with acting_as(school.fam.admin):
        version = await svc.upload(db, content=pdf, filename="handbook.pdf", language="en",
                                   title="Parent Handbook",
                                   effective_from=date.today() - timedelta(days=1))
    await jobs.drain_inline()
    with acting_as(school.fam.admin):
        for step in (svc.submit, svc.approve, svc.publish):
            await step(db, version.id)

    search = s.tool_use("search_school_knowledge", {"query": "sick child fever"}, "t_k")

    def build(results):
        facts = results["t_k"]["facts"]
        excerpt = next(f for f in facts if f["label"] == "school_article_excerpt_k1")
        citation = next(f for f in facts if f["label"] == "school_article_citation_k1")
        assert citation["kind"] == "CITATION"
        return {"message": f"{{{excerpt['id']}}}\n\n{{{citation['id']}}}"}

    inbound_id, llm = await _ai_turn(school, "What is the sick child policy?",
                                     [s.result(search), _respond_from(build)])
    assert "search_school_knowledge" in _tool_names(llm.requests[0])
    [turn] = await turns_for(inbound_id)
    assert turn["outcome"] == TurnOutcome.REPLIED_AI.value
    assert turn["answer_mode"] == "KNOWLEDGE"
    [cited] = turn["citations"]
    assert cited["version_id"] == str(version.id) and cited["version_no"] == 1
    assert cited["document_id"] == str(version.document_id)
    assert (cited["page_start"], cited["page_end"]) == (2, 2)
    assert cited["retrieval"] == "keyword" and cited["score"] > 0
    [part] = await parts_for(inbound_id)
    assert "fever" in part.body_text
    assert "— Parent Handbook, v1, 2. Sick children (effective" in part.body_text
