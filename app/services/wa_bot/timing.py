"""Every orchestrator timing constant, in one place (design §14.4).

Relationships the values must keep (checked at import):

- lease ≥ 4 × heartbeat (up to 3 heartbeats can be missed);
- dispatcher task timeout > turn deadline (our own deadline fires first);
- maximum ownership before recovery = turn deadline + one lease;
- text part lease ≥ HTTP call timeout + commit + margin;
- 1 ≤ turn / send concurrency ≤ ``CLAIM_BATCH`` (a pass never claims more);
- the drain grace covers one whole send call, and fits inside the
  platform's stop timeout (``PLATFORM_STOP_TIMEOUT_S``, ASSUMPTION A10).

``TURN_CONCURRENCY`` / ``SEND_CONCURRENCY`` come from settings
(``WA_TURN_CONCURRENCY`` / ``WA_SEND_CONCURRENCY``, decision D-2);
everything else is a constant. ``pool_budget_problem`` compares them with
the database pool (logged by the worker at start, not fatal: a small pool
only costs latency).

Jitter: full jitter for parts, ±20 % for inbound retries.
"""

from __future__ import annotations

import random
from typing import Final

from app.config import settings

# --- Inbound (turns) ---
INBOUND_LEASE_S: Final[int] = 60
HEARTBEAT_S: Final[int] = 15
TURN_DEADLINE_S: Final[int] = 90
DISPATCH_TASK_TIMEOUT_S: Final[int] = 120
INBOUND_MAX_ATTEMPTS: Final[int] = 3
INBOUND_RETRY_DELAYS_S: Final[tuple[int, ...]] = (30, 120)
INBOUND_JITTER: Final[float] = 0.20
MAX_OWNERSHIP_S: Final[int] = TURN_DEADLINE_S + INBOUND_LEASE_S  # 150

# --- Outbound (parts) ---
PART_LEASE_TEXT_S: Final[int] = 45
PART_LEASE_MEDIA_S: Final[int] = 120
SEND_HTTP_TIMEOUT_S: Final[int] = 15
PRE_CALL_MARGIN_S: Final[int] = 10
UNKNOWN_RECONCILE_S: Final[int] = 120
PART_MAX_ATTEMPTS: Final[int] = 3
PART_RETRY_DELAYS_S: Final[tuple[int, ...]] = (5, 30)
# Minimum wait after a 429 / throughput error without Retry-After.
RATE_LIMIT_MIN_DELAY_S: Final[int] = 6
RECEIPT_SETTLE_S: Final[int] = 60
UNMATCHED_EVENT_RETRY_S: Final[int] = 600
UNMATCHED_EVENT_KEEP_S: Final[int] = 7 * 24 * 3600
MAX_CORRECTIONS_PER_INBOUND: Final[int] = 2

# --- Dispatchers ---
POLL_INTERVAL_S: Final[int] = 5
CLAIM_BATCH: Final[int] = 20
# Per worker process (decision D-2: 8 turns, 10 sends; env-overridable).
TURN_CONCURRENCY: Final[int] = int(settings.wa_turn_concurrency)
SEND_CONCURRENCY: Final[int] = int(settings.wa_send_concurrency)

# --- Graceful drain on SIGTERM (design §12.4) ---
# In-flight turns and sends get this long to finish after SIGTERM; then
# they are cancelled (recovered by their leases).
DRAIN_GRACE_S: Final[int] = 25
# Railway's default stop timeout before SIGKILL (ASSUMPTION A10).
PLATFORM_STOP_TIMEOUT_S: Final[int] = 30

# --- Product windows ---
CATCH_UP_WINDOW_S: Final[int] = 3600
STALE_REPLY_S: Final[int] = 6 * 3600
WINDOW_S: Final[int] = 24 * 3600

# --- Conversation state (design §11.3, §12, §15.7) ---
# A clarification the parent has not answered is dropped after this.
CLARIFY_PENDING_TTL_S: Final[int] = 30 * 60
# Contact the school: the same 30 minutes as the legacy Redis session.
CONTACT_FLOW_TTL_S: Final[int] = 30 * 60
# "Reply *invoice* to try again" after a correction (never past the window).
RETRY_SHORTCUT_TTL_S: Final[int] = 24 * 3600
# Conversation rows untouched this long are purged (retention job).
CONVERSATION_IDLE_PURGE_S: Final[int] = 30 * 24 * 3600
# A turn whose state changed under it (version conflict, LINK outcome
# changed) is re-run after this (±20 %), not after the failure backoff.
STATE_CONFLICT_RETRY_S: Final[float] = 2.0


def state_conflict_retry_delay(rng: random.Random | None = None) -> float:
    """Delay before re-running a turn that lost a state race (±20 %)."""
    r = rng or random
    return STATE_CONFLICT_RETRY_S * (1 + r.uniform(-INBOUND_JITTER, INBOUND_JITTER))


def inbound_retry_delay(attempt: int, rng: random.Random | None = None) -> float:
    """Delay before re-claiming after failed ``attempt`` (1-based), ±20 %.

    Attempt 1 → ~30 s, attempt 2 → ~120 s; later attempts reuse the last
    delay (the caller marks DEAD at ``INBOUND_MAX_ATTEMPTS``).
    """
    if attempt < 1:
        raise ValueError("attempt is 1-based")
    base = INBOUND_RETRY_DELAYS_S[min(attempt, len(INBOUND_RETRY_DELAYS_S)) - 1]
    r = rng or random
    return base * (1 + r.uniform(-INBOUND_JITTER, INBOUND_JITTER))


def part_retry_delay(attempt: int, rng: random.Random | None = None,
                     *, min_delay: float = 0.0) -> float:
    """Full-jitter delay before retrying a part after failed ``attempt``
    (1-based): uniform in [0, base], never below ``min_delay`` (e.g. a
    ``Retry-After``)."""
    if attempt < 1:
        raise ValueError("attempt is 1-based")
    base = PART_RETRY_DELAYS_S[min(attempt, len(PART_RETRY_DELAYS_S)) - 1]
    r = rng or random
    return max(float(min_delay), r.uniform(0, base))


def part_lease_s(is_media: bool) -> int:
    return PART_LEASE_MEDIA_S if is_media else PART_LEASE_TEXT_S


def pool_budget_problem(pool_size: int, max_overflow: int, *,
                        turns: int | None = None, sends: int | None = None) -> str | None:
    """A message when the DB pool is smaller than one worker process can
    use at full concurrency, else None. Each turn holds its session plus
    short heartbeat / audit connections (2), each send one, plus the claim
    transactions, receipt matching and arq jobs (``_POOL_RESERVE``)."""
    turns = TURN_CONCURRENCY if turns is None else turns
    sends = SEND_CONCURRENCY if sends is None else sends
    need = 2 * turns + sends + _POOL_RESERVE
    have = pool_size + max_overflow
    if have < need:
        return (f"database pool {pool_size}+{max_overflow}={have} is below the "
                f"{need} connections {turns} turns + {sends} sends can use; "
                "raise DATABASE_POOL_SIZE / DATABASE_MAX_OVERFLOW on the worker")
    return None


_POOL_RESERVE: Final[int] = 4


def _check() -> None:
    problems = []
    for name, value in (("TURN_CONCURRENCY", TURN_CONCURRENCY),
                        ("SEND_CONCURRENCY", SEND_CONCURRENCY)):
        if not 1 <= value <= CLAIM_BATCH:
            problems.append(f"{name} must be between 1 and CLAIM_BATCH ({CLAIM_BATCH})")
    if DRAIN_GRACE_S < SEND_HTTP_TIMEOUT_S + PRE_CALL_MARGIN_S:
        problems.append("DRAIN_GRACE_S shorter than one send call's bound")
    if DRAIN_GRACE_S >= PLATFORM_STOP_TIMEOUT_S:
        problems.append("DRAIN_GRACE_S must end before the platform's stop timeout")
    if INBOUND_LEASE_S < 4 * HEARTBEAT_S:
        problems.append("INBOUND_LEASE_S < 4 x HEARTBEAT_S")
    if DISPATCH_TASK_TIMEOUT_S <= TURN_DEADLINE_S:
        problems.append("DISPATCH_TASK_TIMEOUT_S <= TURN_DEADLINE_S")
    if PART_LEASE_TEXT_S < SEND_HTTP_TIMEOUT_S + PRE_CALL_MARGIN_S:
        problems.append("PART_LEASE_TEXT_S too short for one call")
    if len(INBOUND_RETRY_DELAYS_S) != INBOUND_MAX_ATTEMPTS - 1:
        problems.append("INBOUND_RETRY_DELAYS_S must have INBOUND_MAX_ATTEMPTS - 1 entries")
    if len(PART_RETRY_DELAYS_S) != PART_MAX_ATTEMPTS - 1:
        problems.append("PART_RETRY_DELAYS_S must have PART_MAX_ATTEMPTS - 1 entries")
    if problems:
        raise RuntimeError("wa_bot.timing: " + "; ".join(problems))


_check()
