"""AI telemetry — tool-call logging + daily usage caps.

Added 2026-10-08 as part of the Principal AI review hardening.

Two separate concerns:

- ``record_tool_call`` writes one :class:`AIToolCall` row per tool
  invocation (success, dedupe, or error). Best-effort — a logging
  failure must never break the bot.
- ``check_and_increment_user_quota`` / ``check_and_increment_tenant_quota``
  enforce the per-user and per-tenant daily caps that were previously
  defined on ``AIConfig`` but never actually read. INCR-first-then-check
  so a race between parallel inbound messages can at most exceed the
  cap by the number of concurrent workers (acceptable for a soft
  cost control).

Why Redis for the quota counter: counting against the DB on every
inbound would double DB load for a decision we only make once per
message. Counters survive worker restarts; TTL expires them at the
end of the day so there's no sweep job to run.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import AIToolCall

logger = logging.getLogger(__name__)
settings = get_settings()


# ---------------------------------------------------------------------------
# Tool-call telemetry
# ---------------------------------------------------------------------------

async def record_tool_call(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID | None,
    user_id: uuid.UUID | None,
    whatsapp_message_id: str | None,
    tool_name: str,
    args_hash: str,
    outcome: str,
    model: str | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    latency_ms: int | None = None,
) -> None:
    """Insert one AIToolCall row. Never raises.

    The caller holds the session; we don't commit here — the AI loop
    commits once at the end of its turn (same pattern as the outbound
    log writer). On any exception, log and swallow so a telemetry
    failure can't take down the bot.
    """
    try:
        # Correlation (design Phase 0): a caller that doesn't know the
        # inbound message still gets it from the turn's context.
        from app.services.wa_bot.claims import current_claim_id, current_inbound_id

        if whatsapp_message_id is None and current_inbound_id() is not None:
            whatsapp_message_id = str(current_inbound_id())
        row = AIToolCall(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            user_id=user_id,
            claim_id=current_claim_id(),
            whatsapp_message_id=whatsapp_message_id,
            tool_name=tool_name[:64],
            args_hash=args_hash[:64],
            outcome=outcome[:32],
            model=model[:64] if model else None,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=latency_ms,
            created_at=datetime.now(timezone.utc),
        )
        db.add(row)
    except Exception:
        logger.exception(
            "Failed to persist ai_tool_calls row for tool=%s user=%s",
            tool_name, user_id,
        )


# ---------------------------------------------------------------------------
# Daily caps (Redis counters)
# ---------------------------------------------------------------------------

# Soft cost-control: once a parent or tenant hits their daily cap, the
# dispatcher falls back to MENU mode for the rest of the day. Resets at
# UTC midnight (the TTL naturally expires the key).

# Cap-key TTL: give an extra 2h past end-of-day so a message sent at
# 23:59 UTC doesn't lose its counter at 00:00 (the day-key for a late
# message would still be "today" at increment time; TTL covers any
# clock skew between app and Redis).
_CAP_KEY_TTL_SECONDS = 26 * 60 * 60


class _QuotaResult:
    """Lightweight namespace for the (allowed, current, cap) tuple."""

    __slots__ = ("allowed", "current", "cap", "scope")

    def __init__(self, allowed: bool, current: int, cap: int, scope: str) -> None:
        self.allowed = allowed
        self.current = current
        self.cap = cap
        self.scope = scope


async def _redis_client():
    """Return a shared Redis client or ``None`` when Redis isn't available.

    Mirrors the fallback stance of :mod:`bot_session_store`: a missing
    Redis makes the quota check a no-op (allow). Operators can see
    this in the logs if they wonder why caps aren't firing.
    """
    try:
        import redis.asyncio as aioredis  # type: ignore
        if not settings.redis_url:
            return None
        # Cheap — same Redis cluster the session store uses; the client
        # lib pools connections internally.
        return aioredis.from_url(
            settings.redis_url, encoding="utf-8", decode_responses=True,
        )
    except Exception:
        logger.exception("Failed to initialise Redis for quota checks")
        return None


def _today_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d")


async def _incr_and_check(
    key: str, cap: int, scope: str, *, fail_closed: bool = False,
) -> _QuotaResult:
    """INCR a Redis counter and compare against cap.

    - ``cap <= 0``: cap disabled → always allow.
    - Redis unavailable or erroring → allow, unless ``fail_closed``.
      The AI bot passes ``fail_closed=True``: without Redis there is no
      way to enforce its cost caps, so it drops to MENU mode instead of
      running Claude uncapped.
    """
    if cap is None or cap <= 0:
        return _QuotaResult(allowed=True, current=0, cap=cap or 0, scope=scope)

    client = await _redis_client()
    if client is None:
        if fail_closed:
            logger.warning(
                "AI quota (%s): Redis unavailable — failing closed", scope,
            )
        return _QuotaResult(
            allowed=not fail_closed, current=0, cap=cap, scope=scope,
        )

    try:
        current = int(await client.incr(key))
        # Set TTL only on the first increment to avoid resetting it
        # every message (the key starts at 1 after a fresh INCR).
        if current == 1:
            await client.expire(key, _CAP_KEY_TTL_SECONDS)
        return _QuotaResult(
            allowed=(current <= cap),
            current=current,
            cap=cap,
            scope=scope,
        )
    except Exception:
        logger.exception("Redis quota check failed for key=%s", key)
        return _QuotaResult(
            allowed=not fail_closed, current=0, cap=cap, scope=scope,
        )


async def check_and_increment_user_quota(
    user_id: uuid.UUID, cap: int, *, fail_closed: bool = False,
) -> _QuotaResult:
    """Allow or deny one more AI message for this user today."""
    key = f"ai:cap:user:{user_id}:{_today_utc()}"
    return await _incr_and_check(key, cap, scope="user", fail_closed=fail_closed)


async def check_and_increment_tenant_quota(
    tenant_id: uuid.UUID, cap: int, *, fail_closed: bool = False,
) -> _QuotaResult:
    """Allow or deny one more AI message on this tenant today."""
    key = f"ai:cap:tenant:{tenant_id}:{_today_utc()}"
    return await _incr_and_check(key, cap, scope="tenant", fail_closed=fail_closed)


# ---------------------------------------------------------------------------
# Platform-wide daily AI budget (F-14)
# ---------------------------------------------------------------------------

class AIBudgetExceeded(Exception):
    """The platform's daily AI budget is used up — answer from MENU."""


def _global_key(kind: str) -> str:
    return f"ai:global:{kind}:{_today_utc()}"


async def check_and_increment_global_messages(cap: int) -> _QuotaResult:
    """One more AI-answered message across the whole platform today.
    Always fails closed: without Redis the budget can't be enforced."""
    return await _incr_and_check(
        _global_key("messages"), cap, scope="global", fail_closed=True,
    )


async def check_model_call_budget(call_cap: int, token_cap: int) -> bool:
    """Count one more Claude API call against today's platform budget and
    check the token budget. False (stop, fall back to MENU) when either
    is used up or Redis is unavailable."""
    calls = await _incr_and_check(
        _global_key("calls"), call_cap, scope="global-calls", fail_closed=True,
    )
    if not calls.allowed:
        logger.warning(
            "AI platform model-call budget reached (%d/%d)", calls.current, calls.cap,
        )
        return False
    if token_cap and token_cap > 0:
        client = await _redis_client()
        if client is None:
            return False
        try:
            used = int(await client.get(_global_key("tokens")) or 0)
        except Exception:
            logger.exception("Redis read failed for the AI token budget")
            return False
        if used >= token_cap:
            logger.warning("AI platform token budget reached (%d/%d)", used, token_cap)
            return False
    return True


async def record_model_tokens(input_tokens: int, output_tokens: int) -> None:
    """Add one Claude call's tokens to today's platform total. Never raises."""
    total = int(input_tokens or 0) + int(output_tokens or 0)
    if total <= 0:
        return
    client = await _redis_client()
    if client is None:
        return
    try:
        key = _global_key("tokens")
        current = int(await client.incrby(key, total))
        if current == total:
            await client.expire(key, _CAP_KEY_TTL_SECONDS)
    except Exception:
        logger.exception("Redis write failed for the AI token budget")


# ---------------------------------------------------------------------------
# Per-phone webhook rate limit
# ---------------------------------------------------------------------------

# Belt-and-braces against a parent (or a probe) spamming the inbound
# webhook. 30/min is generous for human interaction and still keeps the
# cost of a loop-smashing attacker finite. One phone over the cap gets
# silently dropped (we still 200 to Meta so retries don't fire).

_PHONE_RATE_WINDOW_SECONDS = 60
_PHONE_RATE_KEY_TTL = 90   # window + grace


def phone_rate_key(from_phone: str, window: int) -> str:
    """Rate-limit key on the digits only, so ``27…`` and ``+27…`` (or a
    number with spaces) share one bucket."""
    digits = "".join(ch for ch in str(from_phone or "") if ch.isdigit())
    return f"wa:rate:{digits}:{window}"


def user_rate_key(user_id: uuid.UUID, window: int) -> str:
    return f"wa:rate:user:{user_id}:{window}"


async def _check_rate(key: str, max_per_minute: int, fallback=None) -> bool:
    """Redis fixed-window counter. Without Redis: the Postgres count
    ``fallback`` (with WA_PIPELINE_V2), else allow."""
    client = await _redis_client()
    if client is None:
        return await _fallback_allows(fallback, max_per_minute)
    try:
        current = int(await client.incr(key))
        if current == 1:
            await client.expire(key, _PHONE_RATE_KEY_TTL)
        return current <= max_per_minute
    except Exception:
        logger.exception("Inbound rate-limit check failed")
        return await _fallback_allows(fallback, max_per_minute)


async def _fallback_allows(count_recent, max_per_minute: int) -> bool:
    """Design §16: with the orchestrator pipeline the per-phone and
    per-user limits fall back to counting stored inbound messages over
    the last minute (indexed on ``from_phone`` / ``created_at``) instead
    of failing open. ``count_recent`` counts the *other* messages, so the
    current one is allowed while fewer than the cap came before it. A
    failing count allows (logged): Postgres being down stops the bot
    anyway."""
    if count_recent is None or not settings.wa_pipeline_v2:
        return True
    try:
        recent = int(await count_recent())
    except Exception:
        logger.exception("Inbound rate-limit Postgres fallback failed; allowing")
        return True
    if recent >= max_per_minute:
        logger.warning("Inbound rate limit (Postgres fallback): %d in the last minute", recent)
        return False
    return True


async def _count_recent_inbound(*, phone_digits: str | None = None,
                                user_id: uuid.UUID | None = None) -> int:
    """Stored inbound messages from this phone (or matched to this user)
    in the last ``_PHONE_RATE_WINDOW_SECONDS``, not counting the message
    the current turn is answering."""
    from datetime import timedelta

    from sqlalchemy import func, or_, select

    from app.database import get_db_context
    from app.models import WhatsAppInboundMessage as M
    from app.services.wa_bot.claims import current_inbound_id
    from app.utils.rls import rls_bypass

    since = datetime.now(timezone.utc) - timedelta(seconds=_PHONE_RATE_WINDOW_SECONDS)
    query = select(func.count()).select_from(M).where(M.created_at > since)
    if phone_digits is not None:
        query = query.where(or_(M.from_phone == phone_digits, M.from_phone == "+" + phone_digits))
    else:
        query = query.where(M.matched_user_id == user_id)
    current = current_inbound_id()
    if current is not None:
        query = query.where(M.id != current)
    # The message log is platform-level (the sender's school is not known yet).
    with rls_bypass("whatsapp: inbound rate-limit fallback count"):
        async with get_db_context() as db:
            return int((await db.execute(query)).scalar_one())


def _current_window() -> int:
    import time as _time
    return int(_time.time()) // _PHONE_RATE_WINDOW_SECONDS


async def check_phone_rate_limit(
    from_phone: str, max_per_minute: int = 30,
) -> bool:
    """Return True if this phone is UNDER the per-minute cap.

    - Redis unavailable or erroring → with WA_PIPELINE_V2, a Postgres
      count of the last minute's stored messages decides (design §16);
      without it, fail-open (True). The AI caps fail closed on their
      own, so this only bounds MENU traffic.
    - ``max_per_minute <= 0`` → allow (feature disabled).
    """
    if not from_phone or max_per_minute <= 0:
        return True
    if not any(ch.isdigit() for ch in str(from_phone)):
        return True
    digits = "".join(ch for ch in str(from_phone) if ch.isdigit())

    async def _count() -> int:
        return await _count_recent_inbound(phone_digits=digits)

    return await _check_rate(
        phone_rate_key(from_phone, _current_window()), max_per_minute, fallback=_count,
    )


async def check_user_rate_limit(
    user_id: uuid.UUID | None, max_per_minute: int = 30,
) -> bool:
    """Per matched-user twin of :func:`check_phone_rate_limit`."""
    if user_id is None or max_per_minute <= 0:
        return True
    async def _count() -> int:
        return await _count_recent_inbound(user_id=user_id)

    return await _check_rate(
        user_rate_key(user_id, _current_window()), max_per_minute, fallback=_count,
    )
