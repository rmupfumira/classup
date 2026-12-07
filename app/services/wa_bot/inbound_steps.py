"""Inbound steps shared by the legacy job and the v2 turn pipeline.

Everything here used to live inline in ``app/api/v1/whatsapp.py``
(``_process_one`` / ``_superseded_ids``). Both paths now call the same
functions, so a fix to sender matching, LINK handling, number-change
events, onboarding or the backlog-skip rules applies to both:

- ``dedupe_key`` / ``parsed_message`` — the stored row back to its parsed
  webhook form;
- ``redact_link_code`` / ``handle_link`` — "LINK CLASSUP <code>";
  ``is_link_text`` also knows the redacted form, and
  ``linked_by_message`` answers a re-run of an already redeemed one;
- ``handle_system_event`` — Meta number / identity changes;
- ``find_user_by_regular_phone`` + the onboarding text and its 24 h
  dedupe;
- ``match_sender`` — exact-number matching, picker, staff, STOP/START
  fallback;
- ``is_flow_critical`` — the rule for which backlog messages may never
  be skipped.

None of these send anything. Callers commit.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import User, WhatsAppInboundMessage
from app.services import whatsapp_identity as wa_identity
from app.services import whatsapp_verification as wa_verify
from app.services.whatsapp_service import mask_phone, parse_webhook_messages

logger = logging.getLogger(__name__)

# Neutral greeting: no name. Whoever holds this number (it may be a
# recycled SIM) must not learn who the account belongs to.
ONBOARDING_TEXT = (
    "Hi 👋\n\n"
    "This WhatsApp number is linked to a ClassUp account, but "
    "WhatsApp chat isn't turned on for it yet.\n\n"
    "To use ClassUp on WhatsApp:\n"
    "1. Log in at https://classup.co.za\n"
    "2. Go to *Profile → WhatsApp → Connect*\n"
    "3. Send the code it gives you from this number\n"
    "4. Message us again — I'll be ready to help!"
)
ONBOARDING_DEDUPE_TTL_S = 24 * 60 * 60
# auto_reply_error of an older backlog message skipped because a newer
# one from the same number is answered instead (both pipelines).
SUPERSEDED = "superseded by a newer message"
ONBOARDING_ROUTE = "onboarding"     # whatsapp_bot_turns.route of the prompt
REDACTED_LINK_TEXT = "LINK CLASSUP ******"
_REDACTED_SQUASHED = re.sub(r"\s+", "", REDACTED_LINK_TEXT).upper()


# ---------------------------------------------------------------------------
# Stored row → parsed message
# ---------------------------------------------------------------------------

def dedupe_key(msg: dict) -> str | None:
    """Meta's message id, or — when Meta sent none — a stable hash of
    (sender digits, timestamp, text) so a retry is still recognised."""
    if msg.get("message_id"):
        return str(msg["message_id"])[:128]
    digits = wa_identity.phone_digits(msg.get("from_phone"))
    if not digits:
        return None
    raw = f"{digits}|{msg.get('timestamp') or ''}|{msg.get('text') or ''}"
    return "local:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:48]


def parsed_message(record: WhatsAppInboundMessage) -> dict:
    """The parsed form of a stored message (re-parsed from raw_payload,
    matched on the stored dedupe key); falls back to the stored columns."""
    try:
        for msg in parse_webhook_messages(record.raw_payload or {}):
            if dedupe_key(msg) == record.meta_message_id:
                return msg
    except Exception:
        logger.exception("Could not re-parse stored WhatsApp message %s", record.id)
    return {
        "from_phone": record.from_phone,
        "message_type": record.message_type,
        "text": record.text,
        "message_id": record.meta_message_id,
        "interactive_id": None,
    }


def redacted_link_payload(raw: Any) -> Any:
    """``raw`` (a webhook body) with any LINK CLASSUP code replaced."""
    if not isinstance(raw, dict):
        return raw
    raw = json.loads(json.dumps(raw))
    for entry in raw.get("entry") or []:
        for change in entry.get("changes") or []:
            for m in (change.get("value") or {}).get("messages") or []:
                body = (m.get("text") or {}).get("body")
                if body and wa_verify.parse_link_message(body) is not None:
                    m["text"]["body"] = REDACTED_LINK_TEXT
    return raw


def is_redacted_link(text: str | None) -> bool:
    """True for a stored LINK message whose code was already redacted (a
    re-run of a LINK turn)."""
    return bool(text) and re.sub(r"\s+", "", text).upper() == _REDACTED_SQUASHED


def is_link_text(text: str | None) -> bool:
    """A LINK CLASSUP message, with its code or already redacted."""
    return wa_verify.parse_link_message(text) is not None or is_redacted_link(text)


def redact_link_code(record: WhatsAppInboundMessage) -> None:
    """Drop the LINK CLASSUP code from the stored text and raw payload."""
    record.text = REDACTED_LINK_TEXT
    record.raw_payload = redacted_link_payload(record.raw_payload)


# ---------------------------------------------------------------------------
# Meta system events and LINK codes
# ---------------------------------------------------------------------------

async def handle_system_event(db: AsyncSession, from_phone: str, msg: dict) -> int:
    """Meta number / identity change: every user on the old number loses
    verification and opt-in. Returns how many users changed. The caller
    commits."""
    system = msg.get("system") or {}
    if system.get("type") not in wa_verify.NUMBER_CHANGE_TYPES:
        return 0
    users = await wa_identity.find_users_by_whatsapp_phone(
        db, from_phone, include_inactive=True,
    )
    return await wa_verify.handle_number_change(db, from_phone, system.get("type"), users)


@dataclass(frozen=True)
class LinkOutcome:
    linked: User | None
    reply_text: str


async def handle_link(db: AsyncSession, from_phone: str, code: str) -> LinkOutcome:
    """Redeem a LINK CLASSUP code. The reply is neutral and names nobody.
    The caller redacts the stored message and commits."""
    linked = await wa_verify.redeem(db, from_phone, code)
    return LinkOutcome(
        linked=linked,
        reply_text=(wa_verify.LINK_OK_TEXT if linked
                    else await wa_verify.link_fail_text(db, from_phone)),
    )


async def linked_by_message(db: AsyncSession, from_phone: str, received_at: datetime) -> User | None:
    """For a re-run of a LINK message whose code was already redeemed (or
    rejected) and redacted: the user this number was verified for by that
    message — verified for exactly this number, no earlier than the
    message arrived — else None. Never redeems anything."""
    for user in await wa_identity.find_users_by_whatsapp_phone(db, from_phone):
        verified_at = wa_verify._aware(getattr(user, "whatsapp_verified_at", None))
        if (verified_at is not None and verified_at >= received_at
                and wa_verify.is_verified_for(user, from_phone)):
            return user
    return None


# ---------------------------------------------------------------------------
# Onboarding (regular phone matches, WhatsApp number not set)
# ---------------------------------------------------------------------------

def digits(s: str | None) -> str:
    return "".join(ch for ch in (s or "") if ch.isdigit())


def same_number(a: str | None, b: str | None) -> bool:
    """Loose phone equality (digits + ZA/ZW local-vs-international swap).
    ONLY for the onboarding prompt, which reveals nothing — never used to
    pick whose data the bot serves."""
    da, db_ = digits(a), digits(b)
    if not da or not db_:
        return False
    if da == db_:
        return True
    # ZA
    if da.startswith("0") and db_.startswith("27") and da[1:] == db_[2:]:
        return True
    if db_.startswith("0") and da.startswith("27") and db_[1:] == da[2:]:
        return True
    # ZW
    if da.startswith("0") and db_.startswith("263") and da[1:] == db_[3:]:
        return True
    if db_.startswith("0") and da.startswith("263") and db_[1:] == da[3:]:
        return True
    return False


async def find_user_by_regular_phone(db: AsyncSession, from_phone: str) -> User | None:
    """Onboarding lookup: does this WhatsApp number match ANY user's regular
    ``phone`` field? Loose matching is fine here — the only thing it can
    trigger is the neutral "connect your number" prompt.

    Never returns a user who ALSO has a different whatsapp_phone — that
    would mean they deliberately chose a different number.
    """
    incoming_digits = digits(from_phone)
    if not incoming_digits:
        return None

    # Narrow the scan with a suffix match so unmatched inbound messages
    # don't pull the whole users table into Python.
    suffix = incoming_digits[-9:] if len(incoming_digits) >= 9 else incoming_digits[-7:]
    result = await db.execute(
        select(User).where(
            User.phone.is_not(None),
            User.phone.like(f"%{suffix}%"),
            User.is_active.is_(True),
            User.deleted_at.is_(None),
        )
        .order_by(User.created_at, User.id)
        .limit(20)
    )
    for u in result.scalars().all():
        if not same_number(u.phone, from_phone):
            continue
        # Don't shadow an explicit whatsapp_phone the user picked.
        if u.whatsapp_phone and not same_number(u.whatsapp_phone, from_phone):
            continue
        return u
    return None


def _onboarding_key(from_phone: str) -> str:
    return f"whatsapp:onboard-sent:{digits(from_phone)}"


def _onboarding_redis():
    """A Redis client for the onboarding dedupe, or None without Redis."""
    import redis.asyncio as aioredis

    from app.config import get_settings as _get_settings

    url = _get_settings().redis_url
    if not url:
        return None
    return aioredis.from_url(url, encoding="utf-8", decode_responses=True)


async def onboarding_already_sent(from_phone: str) -> bool:
    """True when the onboarding prompt went to this number in the last
    24 h. Redis down → False (better to double-message than stay silent)."""
    try:
        client = _onboarding_redis()
        if client is None:
            return False
        return bool(await client.get(_onboarding_key(from_phone)))
    except Exception:
        logger.exception("Redis check failed for onboarding dedupe — proceeding")
        return False


async def mark_onboarding_sent(from_phone: str) -> None:
    try:
        client = _onboarding_redis()
        if client is not None:
            await client.set(_onboarding_key(from_phone), "1", ex=ONBOARDING_DEDUPE_TTL_S)
    except Exception:
        logger.exception("Redis write failed for onboarding dedupe")


async def onboarding_planned_recently(db: AsyncSession, from_phone: str, now: datetime) -> bool:
    """v2 onboarding dedupe: True when a committed turn for this number
    planned the onboarding prompt in the last 24 h. Turn rows exist only
    after the fenced plan commit, so a re-run or a fenced-out turn never
    counts as "sent" (unlike marking Redis before the commit)."""
    from app.models.whatsapp_bot_turn import TurnOutcome, WhatsAppBotTurn

    inbound = WhatsAppInboundMessage
    q = select(exists().where(
        WhatsAppBotTurn.inbound_message_id == inbound.id,
        inbound.from_phone == from_phone,
        WhatsAppBotTurn.route == ONBOARDING_ROUTE,
        WhatsAppBotTurn.outcome == TurnOutcome.REPLIED_FLOW.value,
        WhatsAppBotTurn.created_at > now - timedelta(seconds=ONBOARDING_DEDUPE_TTL_S),
    ))
    return bool((await db.execute(q)).scalar())


# The display number this process last saw stored (perf C4): every inbound
# carries it, and it almost never changes, so the check (a savepoint and a
# settings read) runs at most once per BUSINESS_NUMBER_RECHECK_S per worker.
BUSINESS_NUMBER_RECHECK_S = 300.0
_known_business_number: tuple[str, float] | None = None


def _business_number_known(number: str) -> bool:
    known = _known_business_number
    return (known is not None and known[0] == number
            and time.monotonic() - known[1] < BUSINESS_NUMBER_RECHECK_S)


def _remember_business_number(number: str) -> None:
    global _known_business_number
    _known_business_number = (number, time.monotonic())


def forget_business_number() -> None:
    """Drop the memo (tests; a settings change that must be re-checked)."""
    global _known_business_number
    _known_business_number = None


async def remember_business_number(db: AsyncSession, display: str | None) -> None:
    """Store Meta's display number for the business line the first time
    we see it (or when it changes). Best-effort: a failure is logged.

    The write runs in a savepoint on the caller's session (the turn's).
    A failure — typically concurrent first turns all inserting the
    ``whatsapp_config`` row and all but one hitting its unique key — rolls
    back the savepoint only, so the session stays usable and the turn is
    still answered (WA-QA-05). Without the savepoint the whole transaction
    would be left aborted (25P02) and every later statement would fail."""
    if not display or not digits(display):
        return
    if _business_number_known(digits(display)):
        return
    from app.services.whatsapp_service import get_config, save_config

    try:
        async with db.begin_nested():
            cfg = await get_config(db)
            stored = digits(cfg.display_phone_number) == digits(display)
            if not stored:
                await save_config(db, {"display_phone_number": display})
        if stored:
            # Remembered only when already stored (committed by someone):
            # a write made here may still roll back with the turn, so the
            # next turn checks again.
            _remember_business_number(digits(display))
    except Exception as exc:
        # The savepoint is rolled back (begin_nested's exit); the next
        # message stores the number again.
        logger.warning("Could not store the WhatsApp business display number (%s); "
                       "will retry on a later message", type(exc).__name__, exc_info=True)


# ---------------------------------------------------------------------------
# Sender matching
# ---------------------------------------------------------------------------

@dataclass
class SenderMatch:
    """Who an inbound message is for.

    ``kind``: ``user`` (dispatch the bot as ``user``), ``picker`` (send
    ``reply``), ``staff`` (send ``STAFF_TEXT``). ``matched`` is the row
    stored on the inbound message; ``keyword`` is True for STOP / START
    (they work for anyone matched to the number)."""

    kind: str
    user: User | None
    matched: User
    users: list[User]
    keyword: bool
    reply: Any = None
    interactive_id: str | None = None
    # The parent's schools on this number (several verified accounts only)
    # and whether this message just switched school.
    school: Any = None


async def match_sender(
    db: AsyncSession, users: list[User], from_phone: str, *,
    text: str, interactive_id: str | None,
) -> SenderMatch:
    """Resolve the account (``users`` is non-empty, from
    ``find_users_by_whatsapp_phone``)."""
    from app.services.whatsapp_bot import _is_start, _is_stop

    resolution = await wa_identity.resolve_sender(
        db, users, from_phone, text=text, interactive_id=interactive_id,
    )
    user = resolution.user
    keyword = bool(text.strip()) and (_is_stop(text) or _is_start(text))
    kind = resolution.kind
    if user is None and keyword:
        # STOP / START work for anyone matched to the number.
        user = next((u for u in users if wa_identity._is_parent(u)), users[0])
        kind = "user"
    return SenderMatch(
        kind=kind,
        user=user,
        matched=(user or users[0]),
        users=users,
        keyword=keyword,
        reply=resolution.reply,
        interactive_id=resolution.interactive_id,
        school=resolution.school,
    )


# ---------------------------------------------------------------------------
# Backlog rules
# ---------------------------------------------------------------------------

def is_flow_critical(msg: dict, message_type: str | None) -> bool:
    """Messages a backlog catch-up must never skip: system events, link
    codes, STOP/START, photos and files (a Contact-the-school step is
    checked separately — it keeps the whole backlog)."""
    from app.services.whatsapp_bot import _is_start, _is_stop

    text = (msg.get("text") or "").strip()
    message_type = msg.get("message_type") or message_type
    return bool(
        message_type not in ("text", "interactive", "button")
        or msg.get("media")
        or is_link_text(text)
        or (text and (_is_stop(text) or _is_start(text)))
    )


async def sender_in_contact_flow(db: AsyncSession, from_phone: str) -> bool:
    """True when any account on this number is part-way through
    "Contact the school" (nothing may be skipped then)."""
    from app.services import whatsapp_contact_flow as contact

    for user in await wa_identity.find_users_by_whatsapp_phone(db, from_phone):
        if await contact.has_session(user.id):
            return True
    return False


def log_no_match() -> None:
    logger.info(
        "WhatsApp bot dispatch: tenant=- user=- mode=OFF off_reason=no-tenant-match"
    )


def log_staff_number(from_phone: str) -> None:
    logger.info(
        "WhatsApp message from staff number %s — parent-only reply", mask_phone(from_phone),
    )
