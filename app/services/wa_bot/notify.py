"""Postgres LISTEN / NOTIFY for the WhatsApp work queues (design §16).

Two channels, empty payloads (a notification only says "look again"):

- ``wa_work``: an inbound message was stored, or a claim finished and the
  sender's next message may be claimable. The inbound dispatcher listens.
- ``wa_send``: outbound parts were committed. The outbound dispatcher
  listens.

``notify`` runs inside the caller's transaction, so the notification is
delivered only if that transaction commits.

``PgListener`` holds one dedicated ``asyncpg`` connection outside the
SQLAlchemy pool. If it drops, it reconnects with backoff; the
dispatchers' poll loop (``POLL_INTERVAL_S``) covers the gap, so a missed
notification only costs latency, never work.
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Final

from sqlalchemy import text

logger = logging.getLogger(__name__)

WA_WORK: Final[str] = "wa_work"
WA_SEND: Final[str] = "wa_send"
CHANNELS: Final[frozenset[str]] = frozenset({WA_WORK, WA_SEND})

# How often the listener checks its connection is still alive.
LISTENER_PING_S: Final[float] = 30.0
LISTENER_PING_TIMEOUT_S: Final[float] = 10.0
RECONNECT_INITIAL_S: Final[float] = 1.0
RECONNECT_MAX_S: Final[float] = 30.0


async def notify(conn: Any, channel: str) -> None:
    """``pg_notify(channel, '')`` on an ``AsyncSession`` or
    ``AsyncConnection``: delivered when its transaction commits."""
    if channel not in CHANNELS:
        raise ValueError(f"unknown channel {channel!r}")
    await conn.execute(text("SELECT pg_notify(:channel, '')"), {"channel": channel})


def listen_dsn() -> str:
    """A plain ``postgresql://`` DSN for asyncpg from the app's URL."""
    from app.config import settings

    url = settings.async_database_url
    return url.replace("postgresql+asyncpg://", "postgresql://", 1)


async def _asyncpg_connect(dsn: str):
    import asyncpg

    return await asyncpg.connect(dsn, server_settings={"application_name": "classup-listen"})


class PgListener:
    """LISTEN on ``channels`` and call ``on_notify(channel)`` for each
    notification, reconnecting forever. ``on_notify`` is also called
    once after every (re)connect, so work notified while disconnected is
    picked up straight away."""

    def __init__(
        self,
        channels: Sequence[str],
        on_notify: Callable[[str], None],
        *,
        dsn: str | None = None,
        connect: Callable[[str], Awaitable[Any]] | None = None,
        ping_interval_s: float = LISTENER_PING_S,
        reconnect_initial_s: float = RECONNECT_INITIAL_S,
        reconnect_max_s: float = RECONNECT_MAX_S,
    ) -> None:
        unknown = set(channels) - CHANNELS
        if unknown:
            raise ValueError(f"unknown channels {sorted(unknown)}")
        self.channels = tuple(channels)
        self.on_notify = on_notify
        self._dsn = dsn
        self._connect = connect or _asyncpg_connect
        self.ping_interval_s = ping_interval_s
        self.reconnect_initial_s = reconnect_initial_s
        self.reconnect_max_s = reconnect_max_s
        self.reconnects = 0
        self.connected = asyncio.Event()
        self._was_connected = False

    def _callback(self, _conn, _pid, channel, _payload) -> None:
        try:
            self.on_notify(channel)
        except Exception:
            logger.exception("WhatsApp LISTEN callback failed (channel %s)", channel)

    async def _session(self) -> None:
        conn = await self._connect(self._dsn or listen_dsn())
        closed = asyncio.Event()
        try:
            conn.add_termination_listener(lambda _c: closed.set())
            for channel in self.channels:
                await conn.add_listener(channel, self._callback)
            self.connected.set()
            self._was_connected = True
            logger.info("WhatsApp LISTEN connected (%s)", ", ".join(self.channels))
            # Anything notified while we were away: look now.
            for channel in self.channels:
                self._callback(conn, 0, channel, "")
            while not closed.is_set():
                try:
                    await asyncio.wait_for(closed.wait(), timeout=self.ping_interval_s)
                except TimeoutError:
                    # A silently dead TCP connection never fires the
                    # termination listener: ping it.
                    await asyncio.wait_for(
                        conn.fetchval("SELECT 1"), timeout=LISTENER_PING_TIMEOUT_S,
                    )
            raise ConnectionError("LISTEN connection closed")
        finally:
            self.connected.clear()
            if not conn.is_closed():
                try:
                    await asyncio.wait_for(conn.close(), timeout=5)
                except Exception:
                    logger.warning("Closing the LISTEN connection failed; terminating it")
                    conn.terminate()

    async def run_forever(self) -> None:
        delay = self.reconnect_initial_s
        while True:
            self._was_connected = False
            try:
                await self._session()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self._was_connected:
                    delay = self.reconnect_initial_s  # it worked for a while
                self.reconnects += 1
                wait = delay * (1 + random.uniform(-0.2, 0.2))
                # Type only: driver messages can include connection details.
                logger.warning(
                    "WhatsApp LISTEN connection lost (%s); reconnect %d in %.1fs "
                    "(polling covers the gap)",
                    type(exc).__name__, self.reconnects, wait,
                )
                await asyncio.sleep(wait)
                delay = min(delay * 2, self.reconnect_max_s)
