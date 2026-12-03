"""The bot's gate chain, shared by the legacy path and the v2 pipeline.

Extracted unchanged from ``whatsapp_bot.handle_inbound_message`` (design
§3.1 "Gates", §7): same order, same texts, same log lines.

    tenant block → subscription → plan + tenant opt-in (mode)
    → "cancel" inside Contact the school → STOP / START → OFF
    → no user → parent only → opted in → verified → Contact the school
    → (media placeholder) → the bot

``run_gates`` returns a ``GateResult``. When ``passed`` is False the chain
decided the outcome itself (``reply`` may be None: stay silent). STOP /
START and the contact-flow steps act exactly as before (they commit their
own state); every other gate only reads. The v2 pipeline passes
``defer_effects=True``: STOP / START then return the change as a plan
effect (applied by the fenced plan commit) instead of committing it.

Module attributes are looked up at call time (``whatsapp_bot._load_plan_features``,
``contact_flow.handle``) so existing test patches keep working.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncSession

if TYPE_CHECKING:
    from app.models import Tenant, User
    from app.services.wa_bot.plan import OptInChange
    from app.services.whatsapp_bot import BotMode
    from app.services.whatsapp_menu_bot import MenuResponse

logger = logging.getLogger(__name__)

PASS = "pass"
GATE_CANCEL_FLOW = "cancel_flow"
GATE_STOP = "stop"
GATE_START = "start"
GATE_OFF = "off"
GATE_NO_USER = "no_user"
GATE_STAFF = "staff"
GATE_OPTED_OUT = "opted_out"
GATE_UNVERIFIED = "unverified"
GATE_CONTACT_FLOW = "contact_flow"

OPTED_OUT_TEXT = (
    "You've opted out of ClassUp WhatsApp messages. Reply "
    "*START* to resume, or sign in at classup.co.za to "
    "manage this from your profile."
)


@dataclass(frozen=True)
class GateResult:
    """``gate`` is ``PASS`` or the name of the gate that decided.

    ``text`` is the text the bot should see (a media message with no
    caption becomes ``"[image message]"``). ``plan_features`` is the
    tenant's plan features (None when blocked or without a plan)."""

    mode: BotMode
    gate: str
    reply: MenuResponse | None = None
    text: str | None = None
    plan_features: dict[str, Any] | None = None
    block_reason: str | None = None
    # v2 (``defer_effects``): the STOP / START change, for the plan commit.
    opt_in: OptInChange | None = None

    @property
    def passed(self) -> bool:
        return self.gate == PASS


async def _before(before_effect: Callable[[], Awaitable[None]] | None) -> None:
    if before_effect is not None:
        await before_effect()


def _off_reason(tenant, block_reason, plan_features) -> str:
    """Explain exactly WHY mode is OFF on each dispatch log line."""
    from app.services import whatsapp_bot

    if tenant is None:
        return " off_reason=no-tenant-match"
    if block_reason:
        return f" off_reason={block_reason}"
    if plan_features is None:
        return " off_reason=no-active-subscription"
    plan_ok = bool(plan_features.get(whatsapp_bot._PLAN_WHATSAPP_KEY, False))
    tenant_ok = bool(
        ((tenant.settings or {}).get("features") or {})
        .get(whatsapp_bot._TENANT_WHATSAPP_KEY, False)
    )
    if not plan_ok and not tenant_ok:
        return " off_reason=plan+tenant-both-off"
    if not plan_ok:
        return " off_reason=plan-whatsapp-disabled"
    if not tenant_ok:
        return (
            " off_reason=tenant-whatsapp-disabled "
            "(toggle at /admin/tenants/<id>)"
        )
    return ""


def opt_in_change(user: User, all_users: list[User] | None, *, opted_in: bool) -> OptInChange:
    """STOP / START for every account on the sending number (F-04), as a
    plan effect."""
    from app.services import whatsapp_bot
    from app.services.wa_bot.plan import OptInChange

    return OptInChange(
        user_ids=tuple(u.id for u in whatsapp_bot._all_rows(user, all_users)),
        opted_in=opted_in,
    )


def _deferred_opt_in(base: GateResult, user: User, all_users: list[User] | None, *,
                     opted_in: bool) -> GateResult:
    from dataclasses import replace

    from app.services import whatsapp_bot
    from app.services.whatsapp_menu_bot import TextReply

    change = opt_in_change(user, all_users, opted_in=opted_in)
    logger.info("User %s sent %s (%d account(s) on the number); applied with the plan",
                user.id, "START" if opted_in else "STOP", len(change.user_ids))
    text = whatsapp_bot.OPT_IN_TEXT if opted_in else whatsapp_bot.OPT_OUT_TEXT
    return replace(base, reply=TextReply(body=text), opt_in=change)


async def resolve_mode(db: AsyncSession, tenant: Tenant | None):
    """(mode, plan_features, block_reason) for ``tenant``. Inactive /
    soft-deleted tenants get no bot service at all; a lapsed subscription
    is caught in ``_load_plan_features`` (F-05)."""
    from app.services import whatsapp_bot
    from app.services.subscription_service import tenant_block_reason

    block_reason = tenant_block_reason(tenant) if tenant is not None else None
    if block_reason:
        return whatsapp_bot.BotMode.OFF, None, block_reason
    plan_features = await whatsapp_bot._load_plan_features(db, tenant.id if tenant else None)
    return whatsapp_bot.resolve_bot_mode(tenant, plan_features), plan_features, None


async def run_gates(
    db: AsyncSession,
    tenant: Tenant | None,
    user: User | None,
    from_phone: str,
    text: str | None,
    interactive_id: str | None,
    media: dict | None = None,
    all_users: list[User] | None = None,
    *,
    before_effect: Callable[[], Awaitable[None]] | None = None,
    idempotency_key: str | None = None,
    defer_effects: bool = False,
) -> GateResult:
    """Run the gate chain for one inbound message (see module docstring).

    ``before_effect`` (v2 pipeline) is awaited right before each gate
    that changes state (Contact-the-school cancel and steps); it raises
    to stop the turn when the claim is lost. ``idempotency_key`` is
    passed to the contact flow so a replayed Send never starts a second
    thread. ``defer_effects`` (v2 pipeline): STOP / START change nothing
    here; the result carries the change (``opt_in``) for the fenced plan
    commit, with the same reply."""
    from app.services import whatsapp_bot
    from app.services import whatsapp_contact_flow as contact_flow

    bot_mode = whatsapp_bot.BotMode
    tenant_id = tenant.id if tenant else None
    mode, plan_features, block_reason = await resolve_mode(db, tenant)

    off_reason = ""
    if mode is bot_mode.OFF:
        off_reason = _off_reason(tenant, block_reason, plan_features)
    logger.info(
        "WhatsApp bot dispatch: tenant=%s user=%s mode=%s interactive=%s%s",
        tenant_id, (user.id if user is not None else "-"), mode.value,
        interactive_id, off_reason,
    )

    def result(gate: str, reply=None, *, mode_=None, text_=None) -> GateResult:
        return GateResult(
            mode=mode_ or mode, gate=gate, reply=reply, text=text_,
            plan_features=plan_features, block_reason=block_reason,
        )

    # STOP / START are honoured BEFORE the OFF short-circuit — parents can
    # always turn WhatsApp off (or back on) from WhatsApp itself. "cancel"
    # is a STOP phrase, but inside Contact the school it only leaves the
    # flow and never unsubscribes.
    message_text = (text or "").strip()
    if (
        user is not None
        and whatsapp_bot._normalise_keyword(message_text) == "cancel"
        and not interactive_id
    ):
        if await contact_flow.has_session(user.id):
            await _before(before_effect)
            return result(GATE_CANCEL_FLOW, await contact_flow.cancel(db, user))
    if user is not None and message_text:
        if whatsapp_bot._is_stop(message_text):
            if defer_effects:
                return _deferred_opt_in(result(GATE_STOP), user, all_users, opted_in=False)
            await _before(before_effect)
            return result(GATE_STOP, await whatsapp_bot._handle_opt_out(db, user, all_users))
        if whatsapp_bot._is_start(message_text):
            if defer_effects:
                return _deferred_opt_in(result(GATE_START), user, all_users, opted_in=True)
            await _before(before_effect)
            return result(GATE_START, await whatsapp_bot._handle_opt_in(db, user, all_users))

    if mode is bot_mode.OFF:
        return result(GATE_OFF)

    # Sender didn't match a User in the tenant — even in an on-mode we
    # can't tell whose data to fetch, so stay silent.
    if user is None:
        return result(GATE_NO_USER, mode_=bot_mode.OFF)

    # The bot is for parents only (F-05). Staff get a neutral pointer.
    if str(getattr(user, "role", "") or "").upper() != "PARENT":
        from app.services.whatsapp_identity import STAFF_TEXT
        from app.services.whatsapp_menu_bot import TextReply
        logger.info("WhatsApp message from staff user %s — parent-only reply", user.id)
        return result(GATE_STAFF, TextReply(body=STAFF_TEXT))

    # Opt-out gate: honour the opt-out for bot replies too.
    if not getattr(user, "whatsapp_opted_in", True):
        from app.services.whatsapp_menu_bot import TextReply
        logger.info(
            "Opted-out user %s texted in — replying with resume instructions",
            user.id,
        )
        return result(GATE_OPTED_OUT, TextReply(body=OPTED_OUT_TEXT))

    # Step-up (F-02): everything below returns children's data, PDFs,
    # photos or reaches staff, so the sender must have proved they hold
    # this exact number in the last 12 months.
    from app.services import whatsapp_verification as wa_verify
    if not wa_verify.is_verified_for(user, from_phone):
        from app.services.whatsapp_menu_bot import TextReply
        logger.info(
            "Unverified WhatsApp sender for user %s (%s) — connect prompt",
            user.id, wa_verify.verification_status(user).value,
        )
        return result(GATE_UNVERIFIED, TextReply(body=wa_verify.CONNECT_PROMPT_TEXT))

    # Contact the school: its buttons, its 30-minute states and the Reply
    # button on a staff reply come before MENU / AI so a typed message
    # mid-flow is captured, not answered by the bot.
    await _before(before_effect)
    if idempotency_key is None:
        contact_reply = await contact_flow.handle(db, tenant, user, text, interactive_id, media)
    else:
        contact_reply = await contact_flow.handle(db, tenant, user, text, interactive_id, media,
                                                  idempotency_key=idempotency_key)
    if contact_reply is not None:
        return result(GATE_CONTACT_FLOW, contact_reply)
    if media and not (text or "").strip():
        text = f"[{media.get('kind') or 'media'} message]"
    return result(PASS, text_=text)
