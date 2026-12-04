"""A7: one shared Redis client per process (app.redis).

The AI quota check used to build a new client and pool on every call
(~12 per AI message) and never close them.
"""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest

from app import redis as shared
from app.services import ai_telemetry


class _FakeClient:
    def __init__(self):
        self.store: dict[str, int] = {}
        self.closed = False

    async def incr(self, key):
        self.store[key] = self.store.get(key, 0) + 1
        return self.store[key]

    async def expire(self, key, ttl):
        return True

    async def aclose(self):
        self.closed = True


@pytest.fixture
def redis_url(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "redis_url", "redis://fake:6379/0")
    shared.reset_redis_clients()
    yield
    shared.reset_redis_clients()


async def test_repeated_calls_build_one_client(redis_url):
    calls = []

    def from_url(url, **kw):
        calls.append((url, kw))
        return _FakeClient()

    with patch("redis.asyncio.from_url", side_effect=from_url):
        clients = {id(shared.get_redis()) for _ in range(5)}
    assert len(calls) == 1 and len(clients) == 1
    url, kw = calls[0]
    assert url == "redis://fake:6379/0"
    assert kw["decode_responses"] is True and kw["max_connections"] == shared.MAX_CONNECTIONS


async def test_ai_quota_checks_share_the_client(redis_url):
    """A dozen quota checks (one AI message's worth) build one client."""
    calls = 0
    fake = _FakeClient()

    def from_url(url, **kw):
        nonlocal calls
        calls += 1
        return fake

    user = uuid.uuid4()
    with patch("redis.asyncio.from_url", side_effect=from_url):
        for _ in range(12):
            res = await ai_telemetry.check_and_increment_user_quota(user, 100)
            assert res.allowed
    assert calls == 1
    assert list(fake.store.values()) == [12]


async def test_no_redis_url_means_none_and_fallback_kept(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "redis_url", None)
    shared.reset_redis_clients()
    with patch("redis.asyncio.from_url") as from_url:
        assert shared.get_redis() is None
        # Quota fallbacks unchanged: allow by default, deny when fail-closed.
        assert (await ai_telemetry.check_and_increment_user_quota(uuid.uuid4(), 5)).allowed
        assert not (await ai_telemetry.check_and_increment_user_quota(
            uuid.uuid4(), 5, fail_closed=True)).allowed
    from_url.assert_not_called()


async def test_client_build_failure_returns_none(redis_url):
    with patch("redis.asyncio.from_url", side_effect=RuntimeError("bad url")):
        assert shared.get_redis() is None
        res = await ai_telemetry.check_and_increment_user_quota(uuid.uuid4(), 5, fail_closed=True)
    assert not res.allowed


async def test_url_change_builds_a_new_client(redis_url, monkeypatch):
    from app.config import settings

    with patch("redis.asyncio.from_url", side_effect=lambda *a, **k: _FakeClient()):
        first = shared.get_redis()
        monkeypatch.setattr(settings, "redis_url", "redis://other:6379/0")
        second = shared.get_redis()
    assert first is not second


async def test_close(redis_url):
    fake = _FakeClient()
    with patch("redis.asyncio.from_url", return_value=fake):
        assert shared.get_redis() is fake
        await shared.close_redis()
    assert fake.closed
