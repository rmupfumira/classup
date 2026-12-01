"""Per-account login throttling and temporary lockout (F-10).

``login_lockout_threshold`` failures (default 10) within
``login_lockout_window_seconds`` (15 min) lock the account for
``login_lockout_seconds`` (15 min). Counted per normalised email + school:

* ``login:<email>|<slug>`` when the login names a school, and always
* ``login:<email>|*`` — so hopping between school slugs cannot multiply
  the attempts an attacker gets.

MFA codes have their own counter per user (``mfa:<user_id>``).

Counters live in Redis (shared by all workers) and fall back to
per-process memory if Redis is down — never "unlimited".
Keys are hashed so raw emails never sit in Redis.
"""

from __future__ import annotations

import hashlib

from app.config import settings
from app.exceptions import ClassUpException
from app.services.security_store import store


class AccountLockedException(ClassUpException):
    """Too many failed attempts for this account (HTTP 429)."""

    def __init__(self, retry_after: int):
        minutes = max(1, (retry_after + 59) // 60)
        super().__init__(
            message=(
                "Too many failed sign-in attempts. For your security this account "
                f"is locked for {minutes} minute{'s' if minutes != 1 else ''}. "
                "Try again later or reset your password."
            ),
            status_code=429,
        )
        self.retry_after = retry_after


def _norm_email(email: str) -> str:
    return (email or "").strip().lower()


def _h(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def login_keys(email: str, tenant_slug: str | None) -> list[str]:
    e = _norm_email(email)
    keys = [f"login:{_h(e + '|*')}"]
    slug = (tenant_slug or "").strip().lower()
    if slug:
        keys.append(f"login:{_h(e + '|' + slug)}")
    return keys


def mfa_keys(user_id) -> list[str]:
    return [f"mfa:{user_id}"]


async def check(keys: list[str]) -> None:
    """Raise AccountLockedException if any key is locked."""
    for key in keys:
        ttl = await store.ttl(f"lock:{key}")
        if ttl and ttl > 0:
            raise AccountLockedException(ttl)
        if ttl == -1:  # lock without expiry should never happen; treat as full lock
            raise AccountLockedException(settings.login_lockout_seconds)


async def record_failure(keys: list[str]) -> None:
    """Count a failure; lock every key that reaches the threshold.

    The attempt that hits the threshold is itself refused — callers raise
    their own "invalid" error afterwards; the next attempt sees the lock.
    """
    for key in keys:
        count = await store.incr(f"fail:{key}", ttl=settings.login_lockout_window_seconds)
        if count >= settings.login_lockout_threshold:
            await store.set(f"lock:{key}", "1", ttl=settings.login_lockout_seconds)
            await store.delete(f"fail:{key}")


async def record_success(keys: list[str]) -> None:
    await store.delete(*[f"fail:{k}" for k in keys])
