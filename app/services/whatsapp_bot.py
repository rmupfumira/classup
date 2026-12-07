"""WhatsApp bot logic — mode resolution + inbound-message dispatch.

Layered on top of the low-level `whatsapp_service` (which handles the Meta
API). This module owns the *what should the bot do?* question:

  - Look up the sender's tenant + subscription plan
  - Resolve one of three modes: OFF, MENU, AI
  - Dispatch to the mode's handler

The three modes:

  OFF   Plan doesn't include WhatsApp, or tenant hasn't opted in.
        Message is still logged (webhook.py has done that already);
        no reply is sent. Deliberately silent so we don't surprise
        parents who never signed up.

  MENU  Plan includes WhatsApp, tenant opted in, but AI is off (either
        the plan doesn't include AI, or the tenant chose not to enable
        it). Uses the state-machine bot with WhatsApp Interactive
        Messages (menu buttons + lists). Cheap, predictable, zero LLM
        cost — some schools will always prefer it.

  AI    Plan includes AI, tenant opted in. Uses Claude with tool use
        for natural conversation.

Phase 2A ships the plumbing only — MENU and AI both send a placeholder
canned reply, replaced in phases 2B and 2C respectively.
"""

from __future__ import annotations

import logging
import uuid
from enum import Enum
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Tenant

if TYPE_CHECKING:
    from app.models import User
    from app.services.whatsapp_menu_bot import MenuResponse

logger = logging.getLogger(__name__)


class BotMode(str, Enum):  # noqa: UP042 (str() and JSON behaviour relied on)
    """Effective WhatsApp bot mode for one tenant."""

    OFF = "OFF"
    MENU = "MENU"
    AI = "AI"


# Features that follow opt-in semantics: the plan gates AVAILABILITY, but
# the tenant admin must consciously enable them. Never auto-enabled from a
# plan upgrade — this is the "no surprise WhatsApp replies to parents"
# guarantee.
OPTIN_FEATURES: frozenset[str] = frozenset({
    "whatsapp_enabled",
    "whatsapp_ai_enabled",
})

_PLAN_WHATSAPP_KEY = "whatsapp_enabled"
_PLAN_AI_KEY = "whatsapp_ai_enabled"
_TENANT_WHATSAPP_KEY = "whatsapp_enabled"
_TENANT_AI_KEY = "whatsapp_ai_enabled"


def resolve_bot_mode(
    tenant: Tenant | None,
    plan_features: dict | None,
) -> BotMode:
    """Return the effective bot mode for a tenant.

    Args:
        tenant: The tenant whose sender the message is from. ``None`` when the
            sender phone doesn't match any known user — we go silent.
        plan_features: The tenant's subscription plan features dict. ``None``
            or empty when the tenant has no active subscription — also silent.

    Rules (both plan + tenant must agree):
        - OFF  if plan doesn't allow WhatsApp *or* tenant hasn't opted in
        - AI   if plan allows AI *and* tenant enabled AI (implies WhatsApp on)
        - MENU otherwise (WhatsApp on but AI off at either level)

    Design: opt-in at both levels means we never surprise a parent by
    replying to their unrelated WhatsApp message just because the school
    happened to add ClassUp — a school admin must deliberately enable it.
    """
    if tenant is None:
        return BotMode.OFF

    pf = plan_features or {}
    tf = (tenant.settings or {}).get("features") or {}

    plan_allows_whatsapp = bool(pf.get(_PLAN_WHATSAPP_KEY, False))
    tenant_wants_whatsapp = bool(tf.get(_TENANT_WHATSAPP_KEY, False))
    if not (plan_allows_whatsapp and tenant_wants_whatsapp):
        return BotMode.OFF

    plan_allows_ai = bool(pf.get(_PLAN_AI_KEY, False))
    tenant_wants_ai = bool(tf.get(_TENANT_AI_KEY, False))
    if plan_allows_ai and tenant_wants_ai:
        return BotMode.AI

    return BotMode.MENU


async def _load_plan_features(
    db: AsyncSession, tenant_id: uuid.UUID | None
) -> dict | None:
    """Fetch the tenant's plan features, or None if the subscription
    doesn't grant access (same rule as ``SubscriptionMiddleware``: a
    SUSPENDED / CANCELLED / expired-trial / past-grace tenant gets no
    bot service)."""
    if tenant_id is None:
        return None
    try:
        from app.services.wa_bot import tenant_gate

        # Subscription + plan from the school's gate snapshot: one
        # statement, kept up to tenant_gate.TTL_S for a school being served.
        snap = await tenant_gate.get(db, tenant_id)
    except Exception:
        logger.exception("Failed to load subscription for tenant %s", tenant_id)
        return None
    reason = snap.subscription_block_reason()
    if reason:
        logger.info(
            "whatsapp bot gate: tenant %s %s — no bot service",
            tenant_id, reason,
        )
        return None
    return snap.plan_features_dict()


import re  # noqa: E402

# STOP / START fire only when the WHOLE message (trimmed, lower-cased,
# punctuation stripped) is a keyword or one of a few fixed phrases
# (security review 2026-11-27, F-06). Matching anywhere in a sentence
# re-subscribed parents who asked "When does school start?" and
# unsubscribed parents who wrote "please cancel my lunch order" —
# consent has to reflect what the parent meant.
STOP_PHRASES: frozenset[str] = frozenset({
    "stop", "stopall", "stop all", "stop please", "please stop",
    "unsubscribe", "unsubscribe me", "please unsubscribe",
    "please unsubscribe me", "unsub", "cancel", "end", "quit",
    "optout", "opt out", "opt me out",
    "staak",   # Afrikaans
})
START_PHRASES: frozenset[str] = frozenset({
    "start", "start please", "please start", "resubscribe", "resub",
    "subscribe", "optin", "opt in", "opt me in",
})


def _normalise_keyword(text: str | None) -> str:
    """Lower-case, turn punctuation (incl. hyphens) into spaces, collapse
    whitespace. ``"Opt-Out!"`` -> ``"opt out"``, ``"STOP."`` -> ``"stop"``."""
    cleaned = re.sub(r"[^\w\s]|_", " ", (text or "").lower())
    return " ".join(cleaned.split())


OPT_OUT_TEXT = (
    "You've been unsubscribed from ClassUp WhatsApp notifications. "
    "You will not receive any more messages here.\n\n"
    "Changed your mind? Reply *START* to opt back in, or go to "
    "*Profile* on classup.co.za to manage this yourself."
)
OPT_IN_TEXT = (
    "You're subscribed to ClassUp WhatsApp notifications. 👋\n\n"
    "You'll get updates about attendance, reports, invoices and "
    "school announcements here. Reply *STOP* any time to "
    "unsubscribe."
)


def _all_rows(user: User, all_users: list[User] | None) -> list[User]:
    """``user`` plus every other account matched to the same number."""
    rows = [user]
    seen = {user.id}
    for u in all_users or []:
        if u.id not in seen:
            seen.add(u.id)
            rows.append(u)
    return rows


def _is_stop(text: str) -> bool:
    """True only when the whole message is a STOP keyword / phrase."""
    return _normalise_keyword(text) in STOP_PHRASES


def _is_start(text: str) -> bool:
    """True only when the whole message is a START keyword / phrase."""
    return _normalise_keyword(text) in START_PHRASES


async def _handle_opt_out(
    db: AsyncSession, user: User, all_users: list[User] | None = None,
) -> MenuResponse:
    """Flip whatsapp_opted_in=False + confirm.

    Applies to every account on the sending number (``all_users``), not
    just the one the message was matched to (F-04): a parent at two
    schools, or a shared family phone, says STOP once.

    Also clears any Redis AI session so a re-opt-in later starts clean.
    WhatsApp / TCPA-style policies require an immediate confirmation
    and an easy path back — so both STOP and START are supported.
    """
    from app.services.whatsapp_menu_bot import TextReply

    targets = _all_rows(user, all_users)
    for u in targets:
        u.whatsapp_opted_in = False
    from app.utils.rls import rls_bypass

    # One number can belong to accounts at several schools.
    with rls_bypass("whatsapp: STOP/START for every account on the number"):
        await db.commit()

    # Best-effort: clear conversation history so a future re-opt-in
    # doesn't resurface stale tool_use blocks.
    for u in targets:
        try:
            from app.services.bot_session_store import get_bot_session_store
            await get_bot_session_store().clear(u.id)
        except Exception:
            logger.exception("Failed to clear bot session for %s on opt-out", u.id)

    logger.info(
        "User %s opted out of WhatsApp via STOP (%d account(s) on the number)",
        user.id, len(targets),
    )
    return TextReply(body=OPT_OUT_TEXT)


async def _handle_opt_in(
    db: AsyncSession, user: User, all_users: list[User] | None = None,
) -> MenuResponse:
    """Flip whatsapp_opted_in=True + confirm.

    Symmetric to STOP — parents can opt back in without logging into
    the app. Requires their whatsapp_phone to already be set (which it
    must be, since we matched them by it).
    """
    from app.services.whatsapp_menu_bot import TextReply

    was_opted_in = user.whatsapp_opted_in
    targets = _all_rows(user, all_users)
    for u in targets:
        u.whatsapp_opted_in = True
    from app.utils.rls import rls_bypass

    # One number can belong to accounts at several schools.
    with rls_bypass("whatsapp: STOP/START for every account on the number"):
        await db.commit()

    logger.info(
        "User %s opted in via START (was_opted_in=%s, %d account(s) on the number)",
        user.id, was_opted_in, len(targets),
    )
    return TextReply(body=OPT_IN_TEXT)


async def handle_inbound_message(
    db: AsyncSession,
    tenant: Tenant | None,
    user: User | None,
    from_phone: str,
    text: str | None,
    interactive_id: str | None,
    media: dict | None = None,
    all_users: list[User] | None = None,
    school=None,
) -> tuple[BotMode, MenuResponse | None]:
    """Dispatch an inbound WhatsApp message to the right mode handler.

    Returns the resolved mode + the reply to send (a ``TextReply`` /
    ``ButtonReply`` / ``ListReply`` from whatsapp_menu_bot). ``None``
    means "do not send anything" — OFF mode, or an unmatched sender.

    Phase 2B: MENU delegates to the whatsapp_menu_bot state machine.
    Phase 2C: AI will delegate to a Claude tool-use loop; today it still
    returns a placeholder text reply.

    ``school`` (``whatsapp_school_switch.SchoolSession``): the parent's
    schools on this number, from sender matching. Several → the menus
    show the school and a "Switch school" row and the AI gets the
    ``switch_school`` tool; none / one → a typed "switch school" gets the
    short "only linked to <School>" reply (after the gates, like any
    other answer).
    """
    from app.services.whatsapp_menu_bot import current_school

    token = current_school.set(school)
    try:
        return await _handle_inbound_message(
            db, tenant, user, from_phone, text, interactive_id, media, all_users, school,
        )
    finally:
        current_school.reset(token)


async def _handle_inbound_message(
    db: AsyncSession,
    tenant: Tenant | None,
    user: User | None,
    from_phone: str,
    text: str | None,
    interactive_id: str | None,
    media: dict | None,
    all_users: list[User] | None,
    school,
) -> tuple[BotMode, MenuResponse | None]:
    from app.services import whatsapp_school_switch as school_switch
    # The gate chain (tenant block, subscription, mode, cancel-in-flow,
    # STOP/START, OFF, parent only, opted in, verified, Contact the
    # school) lives in wa_bot.guards so the v2 pipeline runs the very
    # same code. STOP / START are honoured before the OFF short-circuit:
    # parents can always turn WhatsApp off (or back on) from WhatsApp.
    from app.services.wa_bot import guards

    gate = await guards.run_gates(
        db, tenant, user, from_phone, text, interactive_id, media, all_users,
    )
    mode = gate.mode
    if not gate.passed:
        return mode, gate.reply
    text = gate.text

    multi = school is not None and school.multi
    if not multi and not interactive_id and school_switch.is_explicit_request(text):
        return mode, school_switch.single_school_reply(tenant.name if tenant else None)

    if mode is BotMode.MENU:
        # Lazy import — whatsapp_menu_bot imports whatsapp_bot_tools which
        # pulls in every model; keep it out of the module-level graph.
        from app.services.whatsapp_menu_bot import handle_menu_message
        reply = await handle_menu_message(
            db=db, user=user, text=text or "", interactive_id=interactive_id,
        )
        return mode, reply

    # AI mode. If Anthropic isn't configured yet (admin hasn't set the
    # API key), silently downgrade to menu mode so the parent still gets
    # a useful reply. If the parent tapped an interactive button, defer
    # to the menu bot for that turn too — button IDs aren't natural-
    # language input, and the AI would have to guess at the intent.
    from app.services.ai_config import get_config as get_ai_config
    from app.services.whatsapp_ai_bot import handle_ai_message
    from app.services.whatsapp_menu_bot import handle_menu_message

    ai_cfg = await get_ai_config(db)
    if not ai_cfg.configured or interactive_id:
        reply = await handle_menu_message(
            db=db, user=user, text=text or "", interactive_id=interactive_id,
        )
        return mode, reply

    extra = {"school": school} if multi else {}
    reply = await handle_ai_message(
        db=db, user=user, tenant_name=tenant.name if tenant else "your school",
        text=text or "", cfg=ai_cfg, **extra,
    )
    return mode, reply


