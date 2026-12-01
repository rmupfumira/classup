"""Small key/value store for auth state: Redis when REDIS_URL is set,
per-process memory otherwise (or while Redis is unreachable).

Used by login lockout, the token-version cache, refresh-token rotation,
WebSocket tickets and single-use pre-auth / MFA challenge tokens.

Fail-safe rule: a Redis error never means "no limit" or "no state" — every
operation falls back to the in-process store, which still enforces limits
for that worker. The fallback is per process, so with several workers an
attacker gets at most ``workers × limit`` while Redis is down.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from app.config import settings

logger = logging.getLogger(__name__)

_RETRY_AFTER_SECONDS = 30.0


class _MemoryStore:
    """TTL dict with the handful of Redis verbs we need."""

    def __init__(self) -> None:
        self._data: dict[str, tuple[Any, float | None]] = {}

    def _alive(self, key: str) -> Any:
        item = self._data.get(key)
        if item is None:
            return None
        value, expires = item
        if expires is not None and expires <= time.monotonic():
            self._data.pop(key, None)
            return None
        return value

    def _sweep(self) -> None:
        if len(self._data) < 10_000:
            return
        now = time.monotonic()
        for k in [k for k, (_, e) in self._data.items() if e is not None and e <= now]:
            self._data.pop(k, None)

    def get(self, key: str) -> Any:
        return self._alive(key)

    def set(self, key: str, value: Any, ttl: float | None, nx: bool = False) -> bool:
        if nx and self._alive(key) is not None:
            return False
        self._sweep()
        self._data[key] = (value, time.monotonic() + ttl if ttl else None)
        return True

    def incr(self, key: str, ttl: float) -> int:
        current = self._alive(key)
        if current is None:
            self._data[key] = (1, time.monotonic() + ttl)
            return 1
        value, expires = self._data[key]
        self._data[key] = (int(value) + 1, expires)
        return int(value) + 1

    def delete(self, *keys: str) -> None:
        for k in keys:
            self._data.pop(k, None)

    def getdel(self, key: str) -> Any:
        value = self._alive(key)
        self._data.pop(key, None)
        return value

    def ttl(self, key: str) -> int:
        item = self._data.get(key)
        if item is None or self._alive(key) is None:
            return -2
        _, expires = item
        return -1 if expires is None else max(1, int(expires - time.monotonic()))

    def clear(self) -> None:
        self._data.clear()


class SecurityStore:
    PREFIX = "classup:auth:"

    def __init__(self) -> None:
        self.memory = _MemoryStore()
        self._clients: dict[int, Any] = {}
        self._down_until = 0.0
        # Tests flip this to simulate an outage without a real Redis.
        self.force_memory = False

    def _client(self):
        if self.force_memory or not settings.redis_url:
            return None
        if time.monotonic() < self._down_until:
            return None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        client = self._clients.get(id(loop))
        if client is None:
            try:
                import redis.asyncio as aioredis

                client = aioredis.from_url(
                    settings.redis_url,
                    encoding="utf-8",
                    decode_responses=True,
                    socket_connect_timeout=1,
                    socket_timeout=1,
                )
            except Exception:  # noqa: BLE001
                logger.warning("security_store: Redis client could not be created")
                self._down_until = time.monotonic() + _RETRY_AFTER_SECONDS
                return None
            self._clients[id(loop)] = client
        return client

    def _failed(self, exc: Exception) -> None:
        logger.warning(
            "security_store: Redis unavailable (%s); using per-process memory for %ss",
            type(exc).__name__, int(_RETRY_AFTER_SECONDS),
        )
        self._down_until = time.monotonic() + _RETRY_AFTER_SECONDS

    @property
    def using_redis(self) -> bool:
        return self._client() is not None

    async def get(self, key: str) -> str | None:
        key = self.PREFIX + key
        client = self._client()
        if client is not None:
            try:
                return await client.get(key)
            except Exception as exc:  # noqa: BLE001
                self._failed(exc)
        value = self.memory.get(key)
        return None if value is None else str(value)

    async def set(self, key: str, value: str, ttl: float | None = None, nx: bool = False) -> bool:
        key = self.PREFIX + key
        client = self._client()
        if client is not None:
            try:
                ex = max(1, int(ttl)) if ttl else None
                return bool(await client.set(key, value, ex=ex, nx=nx))
            except Exception as exc:  # noqa: BLE001
                self._failed(exc)
        return self.memory.set(key, value, ttl, nx=nx)

    async def incr(self, key: str, ttl: float) -> int:
        """Increment a counter; the TTL is set when the key is created."""
        key = self.PREFIX + key
        client = self._client()
        if client is not None:
            try:
                pipe = client.pipeline()
                pipe.incr(key)
                pipe.expire(key, max(1, int(ttl)), nx=True)
                count, _ = await pipe.execute()
                return int(count)
            except Exception as exc:  # noqa: BLE001
                self._failed(exc)
        return self.memory.incr(key, ttl)

    async def delete(self, *keys: str) -> None:
        full = [self.PREFIX + k for k in keys]
        self.memory.delete(*full)
        client = self._client()
        if client is not None:
            try:
                await client.delete(*full)
            except Exception as exc:  # noqa: BLE001
                self._failed(exc)

    async def getdel(self, key: str) -> str | None:
        """Atomically read and remove (single-use tokens)."""
        key = self.PREFIX + key
        client = self._client()
        if client is not None:
            try:
                return await client.getdel(key)
            except Exception as exc:  # noqa: BLE001
                self._failed(exc)
        value = self.memory.getdel(key)
        return None if value is None else str(value)

    async def ttl(self, key: str) -> int:
        key = self.PREFIX + key
        client = self._client()
        if client is not None:
            try:
                return int(await client.ttl(key))
            except Exception as exc:  # noqa: BLE001
                self._failed(exc)
        return self.memory.ttl(key)

    def reset(self) -> None:
        """Forget in-process state (tests)."""
        self.memory.clear()
        self._down_until = 0.0


store = SecurityStore()
