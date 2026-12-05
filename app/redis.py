"""One shared async Redis client per process.

Several modules used to call ``redis.asyncio.from_url`` on every use (the
AI quota check did it about 12 times per AI message), each creating a new
connection pool that was never closed. They now share one lazily created
client with a bounded pool.

``get_redis()`` returns ``None`` when Redis isn't configured or the client
can't be built; every caller keeps its own no-Redis fallback (allow, deny,
in-process state...) exactly as before. Errors on individual commands are
still the caller's to handle.

The client is created per event loop: a redis-py asyncio connection is tied
to the loop it was opened on. A server or worker process has one loop, so
in practice this is one client per process. Tests that run each case on a
fresh loop get a fresh client instead of one bound to a closed loop.
"""

from __future__ import annotations

import asyncio
import logging
import weakref
from typing import Any

logger = logging.getLogger(__name__)

# A web worker or the arq worker rarely needs more than a handful of
# concurrent Redis commands; 50 leaves room for bursts without letting a
# leak run away. Short timeouts keep a hung Redis from stalling a request
# (every caller already treats a Redis error as "Redis unavailable").
MAX_CONNECTIONS = 50
SOCKET_TIMEOUT_SECONDS = 5.0
CONNECT_TIMEOUT_SECONDS = 5.0
HEALTH_CHECK_INTERVAL_SECONDS = 30

# loop -> (url, client). Weak keys so a finished test loop doesn't pin
# its client; the no-loop slot covers calls made outside any loop.
_clients: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, tuple[str, Any]]" = (
    weakref.WeakKeyDictionary()
)
_no_loop: dict[str, Any] = {}


def _current_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _redis_url() -> str | None:
    from app.config import settings

    return settings.redis_url or None


def get_redis():
    """The shared ``redis.asyncio.Redis`` client (``decode_responses=True``),
    or ``None`` when Redis isn't configured or the client can't be built.

    Cheap to call on every use: after the first call it's a dict lookup.
    Building the client doesn't connect; the first command does.
    """
    url = _redis_url()
    if not url:
        return None
    loop = _current_loop()
    cached = _clients.get(loop) if loop is not None else _no_loop.get("entry")
    if cached is not None and cached[0] == url:
        return cached[1]
    try:
        import redis.asyncio as aioredis

        client = aioredis.from_url(
            url,
            encoding="utf-8",
            decode_responses=True,
            max_connections=MAX_CONNECTIONS,
            socket_timeout=SOCKET_TIMEOUT_SECONDS,
            socket_connect_timeout=CONNECT_TIMEOUT_SECONDS,
            health_check_interval=HEALTH_CHECK_INTERVAL_SECONDS,
        )
    except Exception:
        logger.exception("Could not create the shared Redis client")
        return None
    if loop is not None:
        _clients[loop] = (url, client)
    else:
        _no_loop["entry"] = (url, client)
    return client


async def close_redis() -> None:
    """Close the current loop's client (app shutdown). Best-effort."""
    loop = _current_loop()
    entry = _clients.pop(loop, None) if loop is not None else _no_loop.pop("entry", None)
    if entry is None:
        return
    try:
        await entry[1].aclose()
    except Exception:
        logger.debug("Closing the shared Redis client failed", exc_info=True)


def reset_redis_clients() -> None:
    """Forget every cached client without closing it (tests)."""
    _clients.clear()
    _no_loop.clear()
