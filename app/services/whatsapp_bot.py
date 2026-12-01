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


class BotMode(str, Enum):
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
        from app.services.subscription_service import (
            get_subscription_service, subscription_block_reason,
        )

        sub = await get_subscription_service().get_tenant_subscription(db, tenant_id)
    except Exception:
        logger.exception("Failed to load subscription for tenant %s", tenant_id)
        return None
    reason = subscription_block_reason(sub)
    if reason:
        logger.info(
            "whatsapp bot gate: tenant %s %s — no bot service",
            tenant_id, reason,
        )
        return None
    if sub and sub.plan and sub.plan.features:
        return sub.plan.features
    return None


import re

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


def _all_rows(user: "User", all_users: "list[User] | None") -> "list[User]":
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
    db: AsyncSession, user: "User", all_users: "list[User] | None" = None,
) -> "MenuResponse":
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
    return TextReply(
        body=(
            "You've been unsubscribed from ClassUp WhatsApp notifications. "
            "You will not receive any more messages here.\n\n"
            "Changed your mind? Reply *START* to opt back in, or go to "
            "*Profile* on classup.co.za to manage this yourself."
        )
    )


async def _handle_opt_in(
    db: AsyncSession, user: "User", all_users: "list[User] | None" = None,
) -> "MenuResponse":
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
    return TextReply(
        body=(
            "You're subscribed to ClassUp WhatsApp notifications. 👋\n\n"
            "You'll get updates about attendance, reports, invoices and "
            "school announcements here. Reply *STOP* any time to "
            "unsubscribe."
        )
    )


async def handle_inbound_message(
    db: AsyncSession,
    tenant: Tenant | None,
    user: "User | None",
    from_phone: str,
    text: str | None,
    interactive_id: str | None,
    media: dict | None = None,
    all_users: "list[User] | None" = None,
) -> "tuple[BotMode, MenuResponse | None]":
    """Dispatch an inbound WhatsApp message to the right mode handler.

    Returns the resolved mode + the reply to send (a ``TextReply`` /
    ``ButtonReply`` / ``ListReply`` from whatsapp_menu_bot). ``None``
    means "do not send anything" — OFF mode, or an unmatched sender.

    Phase 2B: MENU delegates to the whatsapp_menu_bot state machine.
    Phase 2C: AI will delegate to a Claude tool-use loop; today it still
    returns a placeholder text reply.
    """
    tenant_id = tenant.id if tenant else None
    # Inactive / soft-deleted tenants get no bot service at all; a lapsed
    # subscription is caught in _load_plan_features (F-05). STOP and
    # START are still honoured below.
    from app.services.subscription_service import tenant_block_reason

    block_reason = tenant_block_reason(tenant) if tenant is not None else None
    if block_reason:
        plan_features = None
        mode = BotMode.OFF
    else:
        plan_features = await _load_plan_features(db, tenant_id)
        mode = resolve_bot_mode(tenant, plan_features)

    # Explain exactly WHY mode is OFF on each dispatch log line.
    # Without this, "mode=OFF" alone makes diagnosis a Slack ping. The
    # three failure flavours are (in order of likelihood):
    #   1. no tenant match       — sender phone isn't on any user row
    #   2. no plan                — tenant has no active subscription
    #   3. plan gate              — plan.features.whatsapp_enabled false
    #   4. tenant opt-in gate     — tenant.settings.features.whatsapp_enabled false
    off_reason = ""
    if mode is BotMode.OFF:
        if tenant is None:
            off_reason = " off_reason=no-tenant-match"
        elif block_reason:
            off_reason = f" off_reason={block_reason}"
        elif plan_features is None:
            off_reason = " off_reason=no-active-subscription"
        else:
            plan_ok = bool(plan_features.get(_PLAN_WHATSAPP_KEY, False))
            tenant_ok = bool(
                ((tenant.settings or {}).get("features") or {})
                .get(_TENANT_WHATSAPP_KEY, False)
            )
            if not plan_ok and not tenant_ok:
                off_reason = " off_reason=plan+tenant-both-off"
            elif not plan_ok:
                off_reason = " off_reason=plan-whatsapp-disabled"
            elif not tenant_ok:
                off_reason = (
                    " off_reason=tenant-whatsapp-disabled "
                    "(toggle at /admin/tenants/<id>)"
                )

    logger.info(
        "WhatsApp bot dispatch: tenant=%s user=%s mode=%s interactive=%s%s",
        tenant_id, (user.id if user is not None else "-"), mode.value,
        interactive_id, off_reason,
    )

    # STOP / START are honoured BEFORE mode resolution and BEFORE the
    # `mode == OFF` short-circuit — parents can always turn WhatsApp
    # off (or back on) from WhatsApp itself, regardless of feature
    # flags. This is a compliance requirement (WhatsApp policy: 24hr
    # after STOP no more free-form messages) plus a UX must-have (the
    # AI bot's system prompt already tells parents "Reply STOP to opt
    # out" — that promise has to work).
    message_text = (text or "").strip()
    # "cancel" is a STOP phrase, but inside the Contact-the-school flow
    # the bot tells the parent "Send *cancel* to stop" — there it only
    # leaves the flow and never unsubscribes.
    if (
        user is not None
        and _normalise_keyword(message_text) == "cancel"
        and not interactive_id
    ):
        from app.services import whatsapp_contact_flow as contact_flow
        if await contact_flow.has_session(user.id):
            return mode, await contact_flow.cancel(db, user)
    if user is not None and message_text:
        if _is_stop(message_text):
            return mode, await _handle_opt_out(db, user, all_users)
        if _is_start(message_text):
            return mode, await _handle_opt_in(db, user, all_users)

    if mode is BotMode.OFF:
        return mode, None

    # Sender didn't match a User in the tenant — even in an on-mode we
    # can't tell whose data to fetch, so stay silent.
    if user is None:
        return BotMode.OFF, None

    # The bot (children's data, PDFs, photos, Contact the school) is for
    # parents only (F-05). Staff on this number get a neutral pointer.
    if str(getattr(user, "role", "") or "").upper() != "PARENT":
        from app.services.whatsapp_identity import STAFF_TEXT
        from app.services.whatsapp_menu_bot import TextReply
        logger.info("WhatsApp message from staff user %s — parent-only reply", user.id)
        return mode, TextReply(body=STAFF_TEXT)

    # Opt-out gate — added 2026-10-08 (Principal AI review). Before
    # this check, an opted-out parent who texted in still got AI/MENU
    # replies: ``_can_notify_whatsapp`` only gated outbound templates,
    # not bot replies. Honour the opt-out for both directions: send a
    # single-use "reply START to resume" and stop. The STOP/START
    # branches above still fire first, so a parent toggling back on is
    # unaffected.
    if not getattr(user, "whatsapp_opted_in", True):
        from app.services.whatsapp_menu_bot import TextReply
        logger.info(
            "Opted-out user %s texted in — replying with resume instructions",
            user.id,
        )
        return mode, TextReply(
            body=(
                "You've opted out of ClassUp WhatsApp messages. Reply "
                "*START* to resume, or sign in at classup.co.za to "
                "manage this from your profile."
            )
        )

    # Step-up (F-02): everything below returns children's data, PDFs,
    # photos or reaches staff, so the sender must have proved they hold
    # this exact number in the last 12 months. The prompt names nobody
    # and shows no data — a recycled SIM learns nothing.
    from app.services import whatsapp_verification as wa_verify
    if not wa_verify.is_verified_for(user, from_phone):
        from app.services.whatsapp_menu_bot import TextReply
        logger.info(
            "Unverified WhatsApp sender for user %s (%s) — connect prompt",
            user.id, wa_verify.verification_status(user).value,
        )
        return mode, TextReply(body=wa_verify.CONNECT_PROMPT_TEXT)

    # Contact the school: its buttons, its 30-minute states and the Reply
    # button on a staff reply are handled before MENU / AI so a typed
    # message mid-flow is captured, not answered by the bot.
    from app.services import whatsapp_contact_flow as contact_flow
    contact_reply = await contact_flow.handle(
        db, tenant, user, text, interactive_id, media,
    )
    if contact_reply is not None:
        return mode, contact_reply
    if media and not (text or "").strip():
        text = f"[{media.get('kind') or 'media'} message]"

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

    reply = await handle_ai_message(
        db=db, user=user, tenant_name=tenant.name if tenant else "your school",
        text=text or "", cfg=ai_cfg,
    )
    return mode, reply


