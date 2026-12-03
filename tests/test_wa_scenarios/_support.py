"""Shared setup for the WhatsApp orchestrator scenario tests (QA, T10).

Each scenario drives the real path end to end:

    signed webhook → gateway (RECEIVED + NOTIFY) → InboundDispatcher.run_once
    → pipeline.run_turn → claims.commit_plan → OutboundDispatcher.run_once
    (Meta = ``tests.wa_fakes.MetaMock``) → signed receipts → matching.

The database is shared with other agents: every school has its own
tenant and random phone, every dispatcher call passes ``only_phones``,
and every row created for those phones is removed afterwards.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text

from app.config import settings
from app.database import async_session_factory
from app.models import (
    SubscriptionPlan,
    TenantSubscription,
    WhatsAppBotTurn,
    WhatsAppDeliveryEvent,
    WhatsAppInboundMessage,
    WhatsAppOutboundAttempt,
    WhatsAppOutboundMessage,
)
from app.services.wa_bot import pipeline
from app.services.wa_bot.inbound_dispatcher import InboundDispatcher
from app.services.wa_bot.outbound.dispatcher import OutboundDispatcher
from app.utils.rls import rls_bypass
from tests import wa_fakes as wf
from tests.test_services import wa_c_support as s
from tests.test_services._wa_inbound_support import cleanup as cleanup_phones

# ---------------------------------------------------------------------------
# Environment
# ---------------------------------------------------------------------------


@pytest.fixture
def v2(monkeypatch):
    """``WA_PIPELINE_V2`` on, no Redis configured (Postgres fallbacks),
    and the web's WhatsApp service verifying with the QA app secret."""
    monkeypatch.setattr(settings, "wa_pipeline_v2", True)
    wf.use_redis(monkeypatch, None)
    web = wf.wa_service(None)

    async def _get(_db):
        return web

    with patch("app.api.v1.whatsapp.get_whatsapp_service_from_db", new=_get):
        yield web
    wf.reset_redis_caches()


@pytest.fixture
def ai_runtime(monkeypatch):
    """AI configured; daily caps and budgets allow (they are Redis-backed
    and would fail closed without Redis); an in-process breaker."""
    from app.services import ai_config, ai_telemetry
    from app.services.wa_bot.engines import ai as ai_engine
    from app.services.wa_bot.llm.breaker import CircuitBreaker

    cfg = s.ai_config()

    async def _cfg(_db):
        return cfg

    allowed = SimpleNamespace(allowed=True, current=1, cap=100, scope="qa")
    monkeypatch.setattr(ai_config, "get_config", _cfg)
    for name in ("check_and_increment_user_quota", "check_and_increment_tenant_quota",
                 "check_and_increment_global_messages"):
        monkeypatch.setattr(ai_telemetry, name, AsyncMock(return_value=allowed))
    monkeypatch.setattr(ai_telemetry, "check_model_call_budget", AsyncMock(return_value=True))
    monkeypatch.setattr(ai_telemetry, "record_model_tokens", AsyncMock(return_value=None))
    breaker = CircuitBreaker(use_redis=False)
    monkeypatch.setattr(ai_engine, "get_breaker", lambda: breaker)
    return SimpleNamespace(cfg=cfg, breaker=breaker)


# ---------------------------------------------------------------------------
# Schools
# ---------------------------------------------------------------------------

@dataclass
class School:
    fam: s.Family
    plan_id: uuid.UUID
    meta: wf.MetaMock = field(default_factory=wf.MetaMock)

    @property
    def phone(self) -> str:
        return self.fam.phone

    @property
    def tenant_id(self) -> uuid.UUID:
        return self.fam.tenant_id

    def outbound(self, **kw) -> OutboundDispatcher:
        kw.setdefault("listen", False)
        return OutboundDispatcher(service_factory=wf.service_factory(self.meta), **kw)


class World:
    """Schools and phones made by one test; all removed at teardown."""

    def __init__(self, db) -> None:
        self.db = db
        self.schools: list[School] = []
        self.phones: list[str] = []
        self.metas: list[wf.MetaMock] = []

    async def school(self, *, ai: bool = False, n_children: int = 1, billing: bool = True,
                     language: str = "en", plan_features: dict | None = None) -> School:
        fam = await s.make_family(self.db, n_children=n_children, ai=ai, billing=billing,
                                  language=language)
        plan_id = uuid.uuid4()
        features = {"whatsapp_enabled": True, "billing": billing}
        if ai:
            features["whatsapp_ai_enabled"] = True
        features.update(plan_features or {})
        async with async_session_factory() as session:
            session.add(SubscriptionPlan(
                id=plan_id, name=f"QA {plan_id.hex[:8]}", price_monthly=Decimal("1.00"),
                trial_days=0, is_active=False, features=features,
            ))
            await session.flush()
            session.add(TenantSubscription(
                id=uuid.uuid4(), tenant_id=fam.tenant_id, plan_id=plan_id, status="ACTIVE",
                current_period_start=date.today(),
                current_period_end=date.today() + timedelta(days=30),
            ))
            await session.commit()
        school = School(fam, plan_id)
        self.schools.append(school)
        self.phones.append(fam.phone)
        self.metas.append(school.meta)
        return school

    def phone(self) -> str:
        p = wf.new_phone()
        self.phones.append(p)
        return p

    async def teardown(self) -> None:
        await cleanup_phones(self.phones)
        tags = [m.tag for m in self.metas]
        with rls_bypass("test: qa cleanup"):
            async with async_session_factory() as session:
                for tag in tags:
                    await session.execute(delete(WhatsAppDeliveryEvent).where(
                        WhatsAppDeliveryEvent.meta_message_id.like(f"wamid.{tag}.%")))
                await session.commit()
        for school in self.schools:
            await s.cleanup(school.fam)
            async with async_session_factory() as session:
                await session.execute(
                    delete(SubscriptionPlan).where(SubscriptionPlan.id == school.plan_id))
                await session.commit()


@pytest_asyncio.fixture
async def world(db):
    w = World(db)
    try:
        yield w
    finally:
        await w.teardown()


# ---------------------------------------------------------------------------
# Driving the pipeline
# ---------------------------------------------------------------------------

async def send_inbound(phone: str, *, text: str | None = "hello", ts: datetime | None = None,
                       button_id: str | None = None, list_id: str | None = None,
                       msg_id: str | None = None) -> uuid.UUID:
    """Parent → signed webhook. Returns the stored inbound row id."""
    when = ts or datetime.now(UTC)
    msg_id = msg_id or f"wamid.QAIN{uuid.uuid4().hex}"
    body = wf.inbound_body(wf.inbound_message(
        phone, text=text, ts=int(when.timestamp()), msg_id=msg_id,
        button_id=button_id, list_id=list_id))
    response = await wf.post_webhook(body)
    assert response.status_code == 200, response.text
    with rls_bypass("test: qa read"):
        async with async_session_factory() as session:
            return (await session.execute(
                select(WhatsAppInboundMessage.id)
                .where(WhatsAppInboundMessage.meta_message_id == msg_id)
            )).scalar_one()


def runner_with(llm):
    async def _turn(claim):
        return await pipeline.run_turn(claim, llm=llm)
    return _turn


async def run_inbound(phones, *, llm=None, rounds: int = 1, **kw) -> int:
    """Claim and process heads for ``phones`` (``rounds`` passes)."""
    if llm is not None:
        kw.setdefault("turn_runner", runner_with(llm))
    dispatcher = InboundDispatcher(listen=False, **kw)
    total = 0
    for _ in range(rounds):
        total += await dispatcher.run_once(only_phones=list(phones))
    return total


async def drain_outbound(school: School, *, passes: int = 8, dispatcher=None) -> OutboundDispatcher:
    """Send until nothing for the school's phone is claimable now."""
    dispatcher = dispatcher or school.outbound()
    for _ in range(passes):
        if not await dispatcher.run_once(only_phones=[school.phone]):
            break
    return dispatcher


async def inbound(inbound_id: uuid.UUID) -> WhatsAppInboundMessage:
    with rls_bypass("test: qa read"):
        async with async_session_factory() as session:
            return await session.get(WhatsAppInboundMessage, inbound_id)


async def inbounds_for(phone: str) -> list[WhatsAppInboundMessage]:
    with rls_bypass("test: qa read"):
        async with async_session_factory() as session:
            return list((await session.execute(
                select(WhatsAppInboundMessage)
                .where(WhatsAppInboundMessage.from_phone == phone)
                .order_by(WhatsAppInboundMessage.provider_ts, WhatsAppInboundMessage.created_at)
            )).scalars().all())


async def parts_for_phone(phone: str) -> list[WhatsAppOutboundMessage]:
    with rls_bypass("test: qa read"):
        async with async_session_factory() as session:
            return list((await session.execute(
                select(WhatsAppOutboundMessage)
                .where(WhatsAppOutboundMessage.to_phone == phone)
                .order_by(WhatsAppOutboundMessage.created_at, WhatsAppOutboundMessage.part_seq)
            )).scalars().all())


async def parts_for(inbound_id: uuid.UUID) -> list[WhatsAppOutboundMessage]:
    with rls_bypass("test: qa read"):
        async with async_session_factory() as session:
            return list((await session.execute(
                select(WhatsAppOutboundMessage)
                .where(WhatsAppOutboundMessage.inbound_message_id == inbound_id)
                .order_by(WhatsAppOutboundMessage.created_at, WhatsAppOutboundMessage.part_seq)
            )).scalars().all())


async def attempts_for(part_id: uuid.UUID) -> list[WhatsAppOutboundAttempt]:
    with rls_bypass("test: qa read"):
        async with async_session_factory() as session:
            return list((await session.execute(
                select(WhatsAppOutboundAttempt)
                .where(WhatsAppOutboundAttempt.part_id == part_id)
                .order_by(WhatsAppOutboundAttempt.attempt_no)
            )).scalars().all())


async def turns_for(inbound_id: uuid.UUID) -> list[WhatsAppBotTurn]:
    with rls_bypass("test: qa read"):
        async with async_session_factory() as session:
            return list((await session.execute(
                select(WhatsAppBotTurn)
                .where(WhatsAppBotTurn.inbound_message_id == inbound_id)
                .order_by(WhatsAppBotTurn.created_at)
            )).scalars().all())


async def sql(statement: str, **params) -> list:
    with rls_bypass("test: qa sql"):
        async with async_session_factory() as session:
            result = await session.execute(text(statement), params)
            rows = list(result.mappings().all()) if result.returns_rows else []
            await session.commit()
            return rows


async def expire_inbound_lease(inbound_id: uuid.UUID) -> None:
    await sql("UPDATE whatsapp_inbound_messages SET lease_until = now() - interval '1 second' "
              "WHERE id = :id", id=inbound_id)


async def make_inbound_due(inbound_id: uuid.UUID) -> None:
    await sql("UPDATE whatsapp_inbound_messages SET next_attempt_at = now() - interval "
              "'1 second' WHERE id = :id", id=inbound_id)


async def make_parts_due(phone: str) -> None:
    await sql("UPDATE whatsapp_outbound_messages SET next_attempt_at = now() - interval "
              "'1 second' WHERE to_phone = :p AND state = 'RETRY_WAIT'", p=phone)


async def receipts(*items: wf.Receipt) -> None:
    response = await wf.post_webhook(wf.status_body(*items))
    assert response.status_code == 200, response.text


class Clock:
    """An outbound-dispatcher clock the test can move forward."""

    def __init__(self) -> None:
        self.now = datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now = max(self.now, datetime.now(UTC)) + timedelta(seconds=seconds)
