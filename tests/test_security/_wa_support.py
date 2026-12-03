"""Shared fixtures for the WhatsApp orchestrator security tests (T9).

Two schools (tenants), each with a verified, opted-in parent on a random
phone, children, invoices and the usual school data
(``tests.test_services.wa_c_support.make_family``). Turns run through the
real ``pipeline.run_turn`` with a scripted fake LLM (no network). Every
test claims only its own rows and removes what it made.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from app.services.wa_bot import pipeline
from app.services.wa_bot.llm.breaker import CircuitBreaker
from tests.test_services import wa_c_support as s

PLAN_FEATURES = {"whatsapp_enabled": True, "whatsapp_ai_enabled": True, "billing": True}


@pytest.fixture
def runtime(monkeypatch):
    """Plan features, AI config, the AI caps and rate limits (Redis-free)
    and a process-local circuit breaker."""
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
    for name in ("check_and_increment_user_quota", "check_and_increment_tenant_quota",
                 "check_and_increment_global_messages"):
        monkeypatch.setattr(ai_telemetry, name, AsyncMock(return_value=allowed))
    monkeypatch.setattr(ai_telemetry, "check_model_call_budget", AsyncMock(return_value=True))
    monkeypatch.setattr(ai_telemetry, "record_model_tokens", AsyncMock(return_value=None))
    monkeypatch.setattr(ai_telemetry, "check_user_rate_limit", AsyncMock(return_value=True))
    monkeypatch.setattr(ai_engine, "get_breaker", lambda: state.breaker)
    return state


@pytest_asyncio.fixture
async def fam_a(db):
    family = await s.make_family(db, n_children=1, ai=True)
    try:
        yield family
    finally:
        await s.cleanup(family)


@pytest_asyncio.fixture
async def fam_b(db):
    """Another school: its parent, children and invoices are foreign to A."""
    family = await s.make_family(db, n_children=2, ai=True)
    try:
        yield family
    finally:
        await s.cleanup(family)


async def turn(fam, message, *, llm=None):
    claim = await s.store_and_claim(fam.phone, message)
    return claim, await pipeline.run_turn(claim, llm=llm)


def plan_text(plan) -> str:
    """Everything the parent would see in a plan (bodies and payloads)."""
    import json

    return json.dumps([{"body": p.body, "payload": dict(p.payload)} for p in plan.parts],
                      default=str)


def foreign_markers(fam) -> list[str]:
    """Values that would show another family's data leaked."""
    out = [str(c.id) for c in [*fam.children, fam.other_child]]
    out += [inv.invoice_number for inv in fam.invoices]
    return out
