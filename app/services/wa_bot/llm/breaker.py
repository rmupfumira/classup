"""LLM circuit breaker (design §20).

5 dependency failures (RETRYABLE / TIMEOUT / RATE_LIMIT / AUTH — not
business errors or bad requests) within 60 s open the breaker for 120 s;
while it is open AI-mode turns go straight to MENU.

State lives in Redis (shared by every worker process) and falls back to
per-process state when Redis is unavailable.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections import deque
from typing import Final

logger = logging.getLogger(__name__)

FAILURE_THRESHOLD: Final = 5
WINDOW_S: Final = 60
OPEN_S: Final = 120

_FAILS_KEY: Final = "wa:llm:breaker:fails"
_OPEN_KEY: Final = "wa:llm:breaker:open"


class CircuitBreaker:
    def __init__(self, *, threshold: int = FAILURE_THRESHOLD, window_s: float = WINDOW_S,
                 open_s: float = OPEN_S, use_redis: bool = True,
                 clock=time.time) -> None:
        self.threshold = threshold
        self.window_s = window_s
        self.open_s = open_s
        self.use_redis = use_redis
        self._clock = clock
        self._fails: deque[float] = deque()
        self._open_until = 0.0

    async def _redis(self):
        if not self.use_redis:
            return None
        from app.services.ai_telemetry import _redis_client

        return await _redis_client()

    async def is_open(self) -> bool:
        now = self._clock()
        client = await self._redis()
        if client is not None:
            try:
                return bool(await client.exists(_OPEN_KEY))
            except Exception:
                logger.warning("LLM breaker: Redis read failed; using process state")
        return now < self._open_until

    async def record_failure(self) -> bool:
        """Count one dependency failure. Returns True when this opened it."""
        now = self._clock()
        client = await self._redis()
        if client is not None:
            try:
                await client.zadd(_FAILS_KEY, {f"{now}:{uuid.uuid4().hex}": now})
                await client.zremrangebyscore(_FAILS_KEY, 0, now - self.window_s)
                await client.expire(_FAILS_KEY, int(self.window_s) + 10)
                count = int(await client.zcard(_FAILS_KEY))
                if count >= self.threshold:
                    opened = bool(await client.set(_OPEN_KEY, "1", ex=int(self.open_s), nx=True))
                    await client.delete(_FAILS_KEY)
                    if opened:
                        logger.warning("LLM circuit breaker opened for %ss", self.open_s)
                    return opened
                return False
            except Exception:
                logger.warning("LLM breaker: Redis write failed; using process state")
        self._fails.append(now)
        while self._fails and self._fails[0] < now - self.window_s:
            self._fails.popleft()
        if len(self._fails) >= self.threshold and now >= self._open_until:
            self._open_until = now + self.open_s
            self._fails.clear()
            logger.warning("LLM circuit breaker opened for %ss (process state)", self.open_s)
            return True
        return False


_breaker: CircuitBreaker | None = None


def get_breaker() -> CircuitBreaker:
    global _breaker
    if _breaker is None:
        _breaker = CircuitBreaker()
    return _breaker
