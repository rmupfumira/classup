"""Process-wide caches for platform-wide settings (never tenant data).

Some platform settings are read on almost every page or notification but
change a few times a year: the WhatsApp credentials (read and decrypted on
every use), platform defaults, school calendars, the subscription plan
catalogue. ``ConfigCache`` keeps immutable snapshots of them in process
memory for a short TTL.

Freshness:

* **Same process** — any flush that inserts, updates or deletes a watched
  row (ORM objects, or ``update()`` / ``delete()`` statements on the table)
  drops the cache at once and again when the session commits or rolls
  back, so a save is visible to the next read.
* **Other processes** (the other web workers, the arq worker) — a commit
  that changed a watched row INCRs a Redis version key. When a local entry
  expires the cache compares that version with the one it loaded under: the
  same version just renews the entry (no database read); a new one reloads.
  Without Redis an entry simply reloads after its TTL.
* A session that has changed a watched table reads straight through (no
  cache read or write) until it commits, so an uncommitted value never
  leaks to other requests.

Rules (see docs/perf/caching-and-data-access-2026-12-05.md §3): cache only
immutable snapshots (frozen dataclasses, tuples, read-only mappings), never
ORM objects; never cache user rows or "access blocked" verdicts; never put
tenant data in these caches.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, TypeVar

from sqlalchemy import event
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

T = TypeVar("T")

_CHANGED_KEY = "classup_config_cache_changed"

REDIS_TIMEOUT_SECONDS = 0.5
REDIS_RETRY_AFTER_SECONDS = 30.0
_redis_skip_until = 0.0

# Every cache, by the table it watches.
_by_table: dict[str, list["ConfigCache"]] = {}
# Strong refs to in-flight version bumps so they aren't garbage collected.
_pending_bumps: set[asyncio.Task] = set()


@dataclass(slots=True)
class _Entry:
    value: Any
    version: str | None
    expires: float


class ConfigCache:
    """TTL cache of immutable snapshots for rows of one platform table."""

    def __init__(self, name: str, *, table: str, ttl_seconds: float, version_key: str):
        self.name = name
        self.table = table
        self.ttl = float(ttl_seconds)
        self.version_key = version_key
        self._entries: dict[str, _Entry] = {}
        # Bumped on every invalidation; a load that started before an
        # invalidation doesn't store its (possibly stale) result.
        self._generation = 0
        _by_table.setdefault(table, []).append(self)

    # -- reads -------------------------------------------------------------

    async def get(
        self,
        key: str,
        loader: Callable[[], Awaitable[T]],
        db: Any = None,
    ) -> T:
        """Cached value for ``key``, calling ``loader()`` on a miss.

        Pass the caller's session as ``db``: if that session has changed
        this table and not committed yet, the cache is bypassed.
        """
        if db is not None and (not _is_session(db) or self._session_changed_table(db)):
            # A stand-in session (tests) or one with uncommitted changes to
            # this table: never read from or write to the shared cache.
            return await loader()

        now = time.monotonic()
        entry = self._entries.get(key)
        if entry is not None and entry.expires > now:
            return entry.value

        generation = self._generation
        remote = await self._remote_version()
        if entry is not None and remote is not None and remote == entry.version:
            # Nobody changed it anywhere: keep it without a database read.
            if generation == self._generation:
                entry.expires = time.monotonic() + self.ttl
            return entry.value

        value = await loader()
        if generation == self._generation:
            self._entries[key] = _Entry(value, remote, time.monotonic() + self.ttl)
        return value

    def _session_changed_table(self, db: Any) -> bool:
        session = getattr(db, "sync_session", db)
        info = getattr(session, "info", None)
        if not isinstance(info, dict):
            return False
        return self.table in info.get(_CHANGED_KEY, ())

    # -- invalidation --------------------------------------------------------

    def invalidate(self) -> None:
        """Drop every entry in this process."""
        self._generation += 1
        self._entries.clear()

    async def _remote_version(self) -> str | None:
        """The shared version, or None without Redis (then entries just
        reload after their TTL). After a failure Redis is skipped for a
        while so a Redis outage can't add a timeout to every reload."""
        global _redis_skip_until
        if time.monotonic() < _redis_skip_until:
            return None
        from app.redis import get_redis

        client = get_redis()
        if client is None:
            return None
        try:
            value = await asyncio.wait_for(client.get(self.version_key), REDIS_TIMEOUT_SECONDS)
        except Exception:
            _redis_skip_until = time.monotonic() + REDIS_RETRY_AFTER_SECONDS
            logger.warning("config cache %s: Redis version read failed", self.name, exc_info=True)
            return None
        return str(value) if value is not None else "0"

    async def bump_version(self) -> None:
        """Tell other processes their copies are stale. Best-effort."""
        from app.redis import get_redis

        client = get_redis()
        if client is None:
            return
        try:
            await client.incr(self.version_key)
        except Exception:
            logger.warning("config cache %s: Redis version bump failed", self.name, exc_info=True)


def _is_session(db: Any) -> bool:
    from sqlalchemy.ext.asyncio import AsyncSession

    return isinstance(db, (AsyncSession, Session))


def invalidate_all() -> None:
    """Drop every config cache in this process (tests, emergencies)."""
    for caches in _by_table.values():
        for cache in caches:
            cache.invalidate()


# ---------------------------------------------------------------------------
# Session hooks: notice writes to watched tables
# ---------------------------------------------------------------------------


def _mark(session: Session, table: str) -> None:
    session.info.setdefault(_CHANGED_KEY, set()).add(table)
    for cache in _by_table.get(table, ()):
        cache.invalidate()


def _table_of(obj: Any) -> str | None:
    table = getattr(type(obj), "__table__", None)
    return getattr(table, "name", None)


def _after_flush(session: Session, _flush_context) -> None:
    if not _by_table:
        return
    for obj in (*session.new, *session.dirty, *session.deleted):
        name = _table_of(obj)
        if name in _by_table:
            _mark(session, name)


def _do_orm_execute(state) -> None:
    if not _by_table or not (state.is_update or state.is_delete or state.is_insert):
        return
    table = getattr(state.statement, "table", None)
    name = getattr(table, "name", None)
    if name in _by_table:
        _mark(state.session, name)


def _after_commit(session: Session) -> None:
    changed = session.info.pop(_CHANGED_KEY, None)
    if not changed:
        return
    for name in changed:
        for cache in _by_table.get(name, ()):
            cache.invalidate()
            _schedule(cache.bump_version())


def _after_rollback(session: Session) -> None:
    changed = session.info.pop(_CHANGED_KEY, None)
    for name in changed or ():
        for cache in _by_table.get(name, ()):
            cache.invalidate()


def _schedule(coro) -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        coro.close()  # no loop (sync script): other processes catch up by TTL
        return
    task = loop.create_task(coro)
    _pending_bumps.add(task)
    task.add_done_callback(_pending_bumps.discard)


if not event.contains(Session, "after_flush", _after_flush):
    event.listen(Session, "after_flush", _after_flush)
    event.listen(Session, "do_orm_execute", _do_orm_execute)
    event.listen(Session, "after_commit", _after_commit)
    event.listen(Session, "after_rollback", _after_rollback)


# ---------------------------------------------------------------------------
# The caches
# ---------------------------------------------------------------------------

# Rows of system_settings (WhatsApp config, platform defaults, school
# calendars...), keyed by the setting's key. Platform-wide: never tenant data.
system_settings_cache = ConfigCache(
    "system_settings", table="system_settings", ttl_seconds=60,
    version_key="cfg:system_settings:v",
)

# The subscription plan catalogue, keyed by plan id. Platform-wide.
plan_cache = ConfigCache(
    "subscription_plans", table="subscription_plans", ttl_seconds=300,
    version_key="cfg:plans:v",
)
