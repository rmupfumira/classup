"""Per-user token version (F-09): revocation without a DB hit per request.

Every access / refresh token carries ``tv`` = ``users.token_version`` at
issue time. A token is valid only while the user's current version still
equals its ``tv``. The current version is read from a short-lived cache
(``user:{id}:tv`` in Redis, per-process memory when Redis is down) with a
DB fallback, so AuthMiddleware costs at most one indexed lookup per user
per ``token_version_cache_seconds``.

Tokens issued before this existed have no ``tv`` and are accepted until
they expire (≤ the old 24 h lifetime).

Bumps happen automatically: an ORM ``before_flush`` hook bumps the version
whenever a User's ``password_hash``, ``role``, ``is_active`` or
``deleted_at`` changes, and an ``after_commit`` hook refreshes the cache.
``bump()`` is the explicit path ("sign out everywhere", refresh reuse).
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

from sqlalchemy import event, inspect, select
from sqlalchemy.orm import Session

from app.config import settings
from app.services.security_store import store

logger = logging.getLogger(__name__)

# Sentinel: the user is gone / inactive — every token is invalid.
REVOKED = -1

_WATCHED = ("password_hash", "role", "is_active", "deleted_at")


def _key(user_id: uuid.UUID | str) -> str:
    return f"user:{user_id}:tv"


async def _load_from_db(user_id: uuid.UUID) -> int:
    from app.database import get_db_context
    from app.models.user import User
    from app.utils.rls import rls_bypass

    # Runs in AuthMiddleware before the tenant is known (one row by id).
    with rls_bypass("auth: token version check"):
        async with get_db_context() as db:
            row = (
                await db.execute(
                    select(User.token_version, User.is_active, User.deleted_at).where(
                        User.id == user_id
                    )
                )
            ).first()
    if row is None or not row.is_active or row.deleted_at is not None:
        return REVOKED
    return int(row.token_version or 0)


async def current_version(user_id: uuid.UUID | str) -> int:
    """The user's live token version (``REVOKED`` when inactive/deleted)."""
    uid = uuid.UUID(str(user_id))
    cached = await store.get(_key(uid))
    if cached is not None:
        try:
            return int(cached)
        except ValueError:
            pass
    version = await _load_from_db(uid)
    await store.set(_key(uid), str(version), ttl=settings.token_version_cache_seconds)
    return version


async def token_is_current(payload: dict[str, Any]) -> bool:
    """False when the token's ``tv`` is stale or the user is revoked.

    Legacy tokens without ``tv`` are accepted (rollout), except that a
    revoked (inactive / deleted) user is refused once a lookup happens —
    which only costs a lookup for tokens that carry ``tv``; legacy tokens
    simply expire.
    """
    if "tv" not in payload:
        return True
    try:
        tv = int(payload["tv"])
        version = await current_version(payload["sub"])
    except (KeyError, TypeError, ValueError):
        return False
    return version != REVOKED and version == tv


async def remember(user_id: uuid.UUID | str, version: int) -> None:
    """Put a freshly known version in the cache (after a bump/commit)."""
    await store.set(_key(user_id), str(version), ttl=settings.token_version_cache_seconds)


async def forget(user_id: uuid.UUID | str) -> None:
    await store.delete(_key(user_id))


async def bump(db, user) -> int:
    """Revoke every token of ``user``. Commits."""
    user.token_version = int(user.token_version or 0) + 1
    # Tell the flush hook not to bump a second time.
    db.sync_session.info.setdefault("_tv_explicit", set()).add(user.id)
    await db.commit()
    version = REVOKED if (not user.is_active or user.deleted_at is not None) else user.token_version
    await remember(user.id, version)
    return user.token_version


# ---------------------------------------------------------------------------
# ORM hooks — every code path that changes credentials or access revokes.
# ---------------------------------------------------------------------------


@event.listens_for(Session, "before_flush")
def _bump_on_sensitive_change(session: Session, flush_context, instances) -> None:
    from app.models.user import User

    explicit = session.info.get("_tv_explicit", set())
    for obj in list(session.dirty):
        if not isinstance(obj, User):
            continue
        state = inspect(obj)
        if obj.id in explicit:
            session.info.setdefault("_tv_touched", {})[obj.id] = obj
            continue
        changed = [
            name for name in _WATCHED
            if state.attrs[name].history.has_changes()
        ]
        if not changed:
            continue
        tv_hist = state.attrs.token_version.history
        if tv_hist.has_changes():
            # Someone already set it this flush.
            session.info.setdefault("_tv_touched", {})[obj.id] = obj
            continue
        obj.token_version = int(obj.token_version or 0) + 1
        session.info.setdefault("_tv_touched", {})[obj.id] = obj
        logger.info(
            "token_version bumped for user %s (changed: %s)", obj.id, ", ".join(changed)
        )


@event.listens_for(Session, "after_commit")
def _refresh_cache_after_commit(session: Session) -> None:
    touched = session.info.pop("_tv_touched", None)
    session.info.pop("_tv_explicit", None)
    if not touched:
        return
    ids = list(touched)
    # Drop any stale in-process copy right away …
    for uid in ids:
        store.memory.delete(store.PREFIX + _key(uid))
    # … and the shared cache (async, best effort; TTL bounds the lag).
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    loop.create_task(_forget_many(ids))


@event.listens_for(Session, "after_rollback")
def _clear_on_rollback(session: Session) -> None:
    session.info.pop("_tv_touched", None)
    session.info.pop("_tv_explicit", None)


async def _forget_many(ids: list[uuid.UUID]) -> None:
    for uid in ids:
        try:
            await forget(uid)
        except Exception:  # noqa: BLE001
            logger.warning("token_version: cache invalidation failed for %s", uid)
