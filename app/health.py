"""Liveness and readiness checks.

``/health`` is liveness: no I/O, always 200 while the process serves.
``/health/ready`` is readiness: Postgres (``SELECT 1``) and, when
configured, Redis (``PING``), each bounded by a short timeout. 200 when all
pass, 503 otherwise. Neither response carries secrets, hostnames or the
environment name; failures report only the exception class.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from sqlalchemy import text

from app.config import settings

logger = logging.getLogger(__name__)

CHECK_TIMEOUT_SECONDS = 2.0


async def check_database() -> None:
    from app.database import engine

    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))


async def check_redis() -> None:
    import redis.asyncio as aioredis

    client = aioredis.from_url(
        settings.redis_url,
        socket_connect_timeout=CHECK_TIMEOUT_SECONDS,
        socket_timeout=CHECK_TIMEOUT_SECONDS,
    )
    try:
        await client.ping()
    finally:
        await client.aclose()


async def _run(name: str, check: Callable[[], Awaitable[None]], timeout: float) -> dict:
    try:
        await asyncio.wait_for(check(), timeout=timeout)
        return {"status": "ok"}
    except TimeoutError:
        logger.warning("Readiness check %s timed out after %.1fs", name, timeout)
        return {"status": "error", "error": "timeout"}
    except Exception as exc:
        logger.warning("Readiness check %s failed: %s", name, type(exc).__name__)
        return {"status": "error", "error": type(exc).__name__}


async def readiness(timeout: float = CHECK_TIMEOUT_SECONDS) -> tuple[int, dict]:
    """Run the checks concurrently. Returns ``(http_status, body)``."""
    names = ["database"]
    coros = [_run("database", check_database, timeout)]
    if settings.redis_url:
        names.append("redis")
        coros.append(_run("redis", check_redis, timeout))
    results = await asyncio.gather(*coros)
    checks = dict(zip(names, results, strict=True))
    ok = all(r["status"] == "ok" for r in checks.values())
    return (200 if ok else 503), {"status": "ready" if ok else "unavailable", "checks": checks}
