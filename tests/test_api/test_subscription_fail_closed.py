"""The subscription gate fails closed (audit F-27).

A database error never grants access. TenantMiddleware's verdict is
retried once on a fresh session (a transient blip still lets a paying
school in); if that fails too the request gets a 503 "try again" page,
not a redirect to /subscription (which would loop on the same outage).
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from app.middleware import subscription as sub_mw
from app.services.subscription_service import SubscriptionService

TENANT = uuid.uuid4()


class _BrokenSession:
    async def execute(self, *a, **k):
        raise ConnectionError("db down")

    async def commit(self):
        raise ConnectionError("db down")

    async def rollback(self):
        return None

    async def get(self, *a, **k):
        raise ConnectionError("db down")


@pytest.fixture(autouse=True)
def _clear_cache():
    sub_mw.invalidate_subscription_cache()
    yield
    sub_mw.invalidate_subscription_cache()


async def test_evaluate_returns_none_on_db_error():
    assert await sub_mw.evaluate_subscription(_BrokenSession(), TENANT) is None
    assert not sub_mw.cached_access_granted(TENANT)


async def test_failed_trial_enrolment_is_undecided(monkeypatch):
    async def no_sub(self, db, tenant_id):
        return None

    async def enrol_fails(self, db, tenant_id):
        raise RuntimeError("insert failed")

    class _Session:
        async def commit(self): ...
        async def rollback(self): ...

    monkeypatch.setattr(SubscriptionService, "get_tenant_subscription", no_sub)
    monkeypatch.setattr(SubscriptionService, "auto_enroll_trial", enrol_fails)
    assert await sub_mw.evaluate_subscription(_Session(), TENANT) is None


async def test_lost_enrolment_race_uses_the_winners_row(monkeypatch):
    calls = {"n": 0}

    async def sub_after_race(self, db, tenant_id):
        calls["n"] += 1
        return None if calls["n"] == 1 else object()

    async def enrol_conflict(self, db, tenant_id):
        raise RuntimeError("unique violation")

    class _Session:
        async def commit(self): ...
        async def rollback(self): ...

    monkeypatch.setattr(SubscriptionService, "get_tenant_subscription", sub_after_race)
    monkeypatch.setattr(SubscriptionService, "auto_enroll_trial", enrol_conflict)
    monkeypatch.setattr(SubscriptionService, "subscription_grants_access",
                        lambda self, s: True)
    assert await sub_mw.evaluate_subscription(_Session(), TENANT) is True


def _app(state_verdict="unset"):
    async def ok(request):
        return PlainTextResponse("in")

    class SetState(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            if state_verdict != "unset":
                request.state.subscription_active = state_verdict
            return await call_next(request)

    app = Starlette(routes=[Route("/dashboard", ok), Route("/api/v1/students", ok)])
    app.add_middleware(sub_mw.SubscriptionMiddleware)
    app.add_middleware(SetState)  # runs first (outermost)
    return app


@pytest.fixture
def gated(monkeypatch):
    monkeypatch.setattr(sub_mw, "needs_subscription_check", lambda path: True)
    monkeypatch.setattr(sub_mw, "get_tenant_id_or_none", lambda: TENANT)


def _fresh_session(monkeypatch, *, fails=False):
    import app.database as database

    @asynccontextmanager
    async def ctx():
        if fails:
            raise ConnectionError("pool exhausted")
        yield object()

    monkeypatch.setattr(database, "get_db_context", ctx)


async def _get(app, path):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        return await c.get(path)


async def test_undecided_then_fallback_grants(gated, monkeypatch):
    _fresh_session(monkeypatch)
    seen = []

    async def ev(db, tid):
        seen.append(tid)
        return True

    monkeypatch.setattr(sub_mw, "evaluate_subscription", ev)
    r = await _get(_app(state_verdict=None), "/dashboard")
    assert r.status_code == 200 and r.text == "in" and seen == [TENANT]


async def test_both_checks_fail_web_gets_503_page_not_redirect(gated, monkeypatch):
    _fresh_session(monkeypatch)

    async def ev(db, tid):
        return None

    monkeypatch.setattr(sub_mw, "evaluate_subscription", ev)
    r = await _get(_app(state_verdict=None), "/dashboard")
    assert r.status_code == 503
    assert "location" not in r.headers
    assert r.headers["retry-after"] == "30"
    assert "couldn" in r.text and "subscription" in r.text


async def test_fresh_session_unavailable_api_gets_503_json(gated, monkeypatch):
    _fresh_session(monkeypatch, fails=True)
    r = await _get(_app(), "/api/v1/students")
    assert r.status_code == 503
    assert r.json()["status"] == "error"
    assert "location" not in r.headers


async def test_blocked_verdict_still_redirects(gated, monkeypatch):
    r = await _get(_app(state_verdict=False), "/dashboard")
    assert r.status_code == 302 and r.headers["location"] == "/subscription"
    r = await _get(_app(state_verdict=False), "/api/v1/students")
    assert r.status_code == 402


async def test_granted_verdict_passes(gated):
    r = await _get(_app(state_verdict=True), "/dashboard")
    assert r.status_code == 200
