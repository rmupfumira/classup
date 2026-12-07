"""Who sent this WhatsApp message? (security findings F-04 / F-05)

A phone number is matched to users EXACTLY on its digits
(``users.whatsapp_phone_digits``, a generated column), across all
schools. There are no prefix swaps or suffix matches here — those only
survive in the onboarding "connect your number" prompt, which reveals
nothing.

Resolving the sender (``resolve_sender``):

1. Verified PARENT accounts on this number win. One → that account.
   Several (the same parent at two schools) → the parent picks the
   school from a WhatsApp list; the choice is remembered for 24 hours
   (``wa:school:<digits>``). Never picked arbitrarily. Switching later:
   the "Switch school" menu row / quick button, or typed text matched by
   ``whatsapp_school_switch.classify`` — always only among the accounts
   verified for this exact number.
2. No verified parent but at least one unverified PARENT → the
   unverified path (the bot answers with the connect prompt only).
3. Only staff accounts → a neutral "this number is for parents" reply.

STOP / START are applied by the caller to every row matched here.

Also here: the per-sender processing lock (``wa:lock:<digits>``) so two
quick messages from one number are handled one after the other.
Without Redis both fall back to in-process equivalents.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Tenant, User
from app.models.user import Role
from app.services import whatsapp_school_switch as switch
from app.services.whatsapp_service import mask_phone

logger = logging.getLogger(__name__)

STAFF_TEXT = "This number is for parents. Please use the ClassUp app."
PICKER_BODY = switch.PICKER_BODY
PICKER_BUTTON = switch.PICKER_BUTTON
PICK_PREFIX = switch.PICK_PREFIX
# The original exact phrases (still honoured, even mid "Contact the school").
SWITCH_PHRASES = switch.LEGACY_PHRASES

CHOICE_TTL_SECONDS = 24 * 60 * 60
# >= the whatsapp_inbound job timeout (300 s) + margin, so a slow job never
# loses the lock to a second job for the same sender (design Phase 0).
LOCK_TTL_SECONDS = 330
LOCK_WAIT_SECONDS = 90.0


def phone_digits(phone: str | None) -> str:
    return "".join(ch for ch in str(phone or "") if ch.isdigit())


# ---------------------------------------------------------------------------
# Lookup
# ---------------------------------------------------------------------------

async def find_users_by_whatsapp_phone(
    db: AsyncSession, from_phone: str | None, *, include_inactive: bool = False,
) -> list[User]:
    """Every non-deleted user whose WhatsApp number has exactly these
    digits, verified first, then oldest first (deterministic)."""
    digits = phone_digits(from_phone)
    if not digits:
        return []
    query = select(User).where(
        User.whatsapp_phone_digits == digits,
        User.deleted_at.is_(None),
    )
    if not include_inactive:
        query = query.where(User.is_active.is_(True))
    query = query.order_by(
        User.whatsapp_verified_at.desc().nulls_last(), User.created_at, User.id,
    )
    return list((await db.execute(query)).scalars().all())


# ---------------------------------------------------------------------------
# Small Redis helper with an in-process fallback
# ---------------------------------------------------------------------------

_redis = None
_redis_probed_at: float | None = None
_memory: dict[str, tuple[str, float]] = {}
_local_locks: dict[str, asyncio.Lock] = {}


async def _redis_client():
    """Shared Redis client, or None when Redis isn't configured or is down
    (re-probed at most every 30 seconds)."""
    global _redis, _redis_probed_at
    if _redis is not None:
        return _redis
    from app.config import settings

    if not settings.redis_url or (
        _redis_probed_at is not None and time.monotonic() - _redis_probed_at < 30
    ):
        return None
    _redis_probed_at = time.monotonic()
    try:
        import redis.asyncio as aioredis

        client = aioredis.from_url(settings.redis_url, encoding="utf-8", decode_responses=True)
        await client.ping()
        _redis = client
        return client
    except Exception:
        logger.warning("Redis unavailable for WhatsApp sessions; using in-process state")
        return None


async def _kv_get(key: str) -> str | None:
    client = await _redis_client()
    if client is not None:
        try:
            return await client.get(key)
        except Exception:
            logger.exception("Redis read failed (%s)", key.split(":")[1])
    value = _memory.get(key)
    if value and value[1] > time.monotonic():
        return value[0]
    _memory.pop(key, None)
    return None


async def _kv_set(key: str, value: str, ttl: int) -> None:
    client = await _redis_client()
    if client is not None:
        try:
            await client.set(key, value, ex=ttl)
            return
        except Exception:
            logger.exception("Redis write failed (%s)", key.split(":")[1])
    _memory[key] = (value, time.monotonic() + ttl)


async def _kv_delete(key: str) -> None:
    _memory.pop(key, None)
    client = await _redis_client()
    if client is not None:
        try:
            await client.delete(key)
        except Exception:
            logger.exception("Redis delete failed (%s)", key.split(":")[1])


def _choice_key(digits: str) -> str:
    return f"wa:school:{digits}"


async def remember_choice(from_phone: str, user_id: uuid.UUID) -> None:
    await _kv_set(_choice_key(phone_digits(from_phone)), str(user_id), CHOICE_TTL_SECONDS)


async def remembered_choice(from_phone: str) -> str | None:
    return await _kv_get(_choice_key(phone_digits(from_phone)))


async def forget_choice(from_phone: str) -> None:
    await _kv_delete(_choice_key(phone_digits(from_phone)))


# ---------------------------------------------------------------------------
# Per-sender lock
# ---------------------------------------------------------------------------

class SenderBusy(Exception):
    """Another job held this sender's lock for longer than we waited."""


_RELEASE_LUA = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)


@contextlib.asynccontextmanager
async def sender_lock(from_phone: str, *, wait: float = LOCK_WAIT_SECONDS, poll: float = 0.2):
    """Hold ``wa:lock:<digits>`` while one message from this number is
    handled. Waits up to ``wait`` seconds, then raises ``SenderBusy``.
    The lock expires after LOCK_TTL_SECONDS so a crashed job can't
    block the number forever."""
    key = f"wa:lock:{phone_digits(from_phone)}"
    token = uuid.uuid4().hex
    client = await _redis_client()
    if client is not None:
        deadline = time.monotonic() + wait
        acquired = False
        try:
            while True:
                if await client.set(key, token, nx=True, ex=LOCK_TTL_SECONDS):
                    acquired = True
                    break
                if time.monotonic() >= deadline:
                    raise SenderBusy(key)
                await asyncio.sleep(poll)
        except SenderBusy:
            raise
        except Exception:
            logger.exception("Redis lock failed; using an in-process lock")
            client = None
        if acquired:
            try:
                yield
            finally:
                try:
                    await client.eval(_RELEASE_LUA, 1, key, token)
                except Exception:
                    logger.exception("Redis lock release failed")
            return

    lock = _local_locks.setdefault(key, asyncio.Lock())
    try:
        await asyncio.wait_for(lock.acquire(), timeout=wait)
    except asyncio.TimeoutError:
        raise SenderBusy(key) from None
    try:
        yield
    finally:
        lock.release()


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------

@dataclass
class Resolution:
    """``kind``: ``user`` (dispatch to the bot as ``user``), ``picker``
    (send ``reply``: the school picker or the "Switch to another school?"
    question), ``staff`` (send STAFF_TEXT). ``interactive_id`` overrides
    the inbound one (a school pick opens the main menu).

    ``school``: the parent's schools on this number (set only when the
    number is verified for more than one parent account) and whether this
    message just switched school."""

    kind: str
    user: User | None = None
    reply: Any = None
    interactive_id: str | None = None
    choices: list[User] = field(default_factory=list)
    school: switch.SchoolSession | None = None


def _is_parent(user: User) -> bool:
    return str(getattr(user, "role", "") or "").upper() == Role.PARENT.value


async def _school_names(db: AsyncSession, parents: list[User]) -> dict[uuid.UUID, str]:
    tenant_ids = {u.tenant_id for u in parents if u.tenant_id}
    if not tenant_ids:
        return {}
    rows = await db.execute(select(Tenant.id, Tenant.name).where(Tenant.id.in_(tenant_ids)))
    return {tid: name for tid, name in rows.all()}


async def school_options(db: AsyncSession, parents: list[User],
                         current: User | None) -> tuple[switch.SchoolOption, ...]:
    """The picker / menu / AI view of ``parents`` (the verified parent
    accounts of one number only), ``current`` marked."""
    names = await _school_names(db, parents)
    return switch.build_options(
        [(u.id, names.get(u.tenant_id) or "School") for u in parents[:switch.LIST_ROWS_MAX]],
        current.id if current is not None else None,
    )


async def _picker(db: AsyncSession, parents: list[User]):
    return switch.picker_reply(await school_options(db, parents, None))


def _ask_key(digits: str) -> str:
    return f"wa:switchask:{digits}"


async def _in_contact_flow(db: AsyncSession, parents: list[User]) -> bool:
    """Part-way through "Contact the school" on any account: typed text
    belongs to the message being written, never to a school switch."""
    from app.services import whatsapp_contact_flow as contact
    from app.services.wa_bot import conversation as conv_state

    for u in parents:
        if await contact.has_session(u.id):
            return True
    return await conv_state.any_active_flow(db, [u.id for u in parents])


async def resolve_sender(
    db: AsyncSession,
    users: list[User],
    from_phone: str,
    *,
    text: str | None = None,
    interactive_id: str | None = None,
) -> Resolution:
    """Pick the account this message is for. ``users`` comes from
    ``find_users_by_whatsapp_phone`` (non-empty).

    Several verified parent accounts (the same parent at several schools):

    - a picker tap (``school:<id>``, only ids of this number's verified
      accounts) remembers that school and opens its main menu with the
      "You're talking about <School>" line;
    - "Switch school" (menu row, quick button, or the Yes answer) shows
      the picker; the No answer keeps the current school;
    - typed text goes through the forgiving matcher
      (``whatsapp_school_switch.classify``): a school named → switch to it
      directly; "other school" → picker; a bare "switch" → "Switch to
      another school?" [Yes] [No] (pending for ``ASK_TTL_SECONDS``). Not
      while "Contact the school" is part-way (the original exact phrases
      still work);
    - otherwise the remembered school, else the picker."""
    from app.services.whatsapp_verification import is_verified_for

    verified_parents = [u for u in users if _is_parent(u) and is_verified_for(u, from_phone)]
    if len(verified_parents) == 1:
        return Resolution("user", user=verified_parents[0])
    if verified_parents:
        return await _resolve_several(db, verified_parents, from_phone, text=text,
                                      interactive_id=interactive_id)

    parents = [u for u in users if _is_parent(u)]
    if parents:
        # Unverified (one or several): the bot only offers the connect
        # prompt, so which row we pass doesn't expose anything.
        return Resolution("user", user=parents[0])
    return Resolution("staff")


async def _resolve_several(db: AsyncSession, verified: list[User], from_phone: str, *,
                           text: str | None, interactive_id: str | None) -> Resolution:
    digits = phone_digits(from_phone)
    by_id = {str(u.id): u for u in verified}
    key = (interactive_id or "").strip()

    async def as_user(user: User, *, switched: bool = False,
                      interactive: str | None = None) -> Resolution:
        options = await school_options(db, verified, user)
        return Resolution("user", user=user, interactive_id=interactive,
                          school=switch.SchoolSession(options, switched, from_phone))

    async def picker() -> Resolution:
        await forget_choice(from_phone)
        return Resolution("picker", reply=await _picker(db, verified), choices=verified)

    async def switch_to(user: User, how: str) -> Resolution:
        await remember_choice(from_phone, user.id)
        await _kv_delete(_ask_key(digits))
        logger.info("WhatsApp school %s by %s: user %s", how, mask_phone(from_phone), user.id)
        return await as_user(user, switched=True, interactive=switch.MAIN_MENU_ID)

    if key.startswith(PICK_PREFIX):
        picked = by_id.get(key[len(PICK_PREFIX):])
        if picked is not None:
            return await switch_to(picked, "picked")
    if key in (switch.SWITCH_MENU_ID, switch.SWITCH_YES_ID):
        await _kv_delete(_ask_key(digits))
        return await picker()

    chosen_id = await remembered_choice(from_phone)
    chosen = by_id.get(chosen_id) if chosen_id else None

    if key == switch.SWITCH_NO_ID:
        await _kv_delete(_ask_key(digits))
        if chosen is None:
            return await picker()
        return await as_user(chosen, interactive=switch.MAIN_MENU_ID)

    if not key and (text or "").strip():
        if await _kv_get(_ask_key(digits)):
            await _kv_delete(_ask_key(digits))
            answer = switch.yes_no(text)
            if answer is True:
                return await picker()
            if answer is False:
                if chosen is None:
                    return await picker()
                return await as_user(chosen, interactive=switch.MAIN_MENU_ID)
        intent = await _switch_intent(db, verified, text)
        if intent is not None:
            if intent.named:
                return await switch_to(verified[intent.target], "switched by name")
            if intent.kind == switch.PICKER or chosen is None:
                return await picker()
            # A bare "switch" / "change": confirm before leaving the school.
            await _kv_set(_ask_key(digits), "1", switch.ASK_TTL_SECONDS)
            current = switch.current_option(await school_options(db, verified, chosen))
            return Resolution("picker", reply=switch.ask_reply(current.name if current else ""),
                              choices=verified)

    if chosen is not None:
        return await as_user(chosen)
    return Resolution("picker", reply=await _picker(db, verified), choices=verified)


async def _switch_intent(db: AsyncSession, verified: list[User],
                         text: str | None) -> switch.SwitchIntent | None:
    """The matcher's verdict on ``text`` (the original exact phrases
    always mean the picker)."""
    if switch.is_legacy_phrase(text):
        return switch.SwitchIntent(switch.PICKER)
    names = await _school_names(db, verified)
    intent = switch.classify(text, [names.get(u.tenant_id) or "" for u in verified])
    if intent is None or await _in_contact_flow(db, verified):
        return None
    return intent
