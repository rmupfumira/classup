"""The parent portal's invitation to use the school's WhatsApp assistant.

One function, :func:`whatsapp_assistant_invite`, decides whether a parent
sees the invite and which version:

- ``chat``      — the parent's number is connected (verified within 12
                  months) and opted in: a ``wa.me`` deep link to the
                  business number with a generic greeting.
- ``paused``    — connected, but the parent replied STOP: a ``wa.me`` link
                  prefilled with ``START``.
- ``connect``   — not connected yet: the existing opt-in / verification
                  path (Profile → WhatsApp → Connect). No ``wa.me`` link.
- ``reconnect`` — connected more than 12 months ago: same path.

Nothing renders unless the school can use WhatsApp at all
(``whatsapp_verification.whatsapp_available``: tenant feature, plan
feature, subscription in good standing, Meta configured). The ``wa.me``
link is only built when the platform business display number is set;
without it the chat / paused versions are not offered at all.

The URL never carries personal data: only the business number and a
fixed greeting.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import quote

from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# Fixed, generic prefilled text. No names, no child, no account data.
GREETING = "Hi! I'd like some help, please."
RESUME_TEXT = "START"


def wa_me_link(business_digits: str, text: str) -> str | None:
    """``https://wa.me/<digits>?text=<text>`` or None without a number."""
    digits = "".join(ch for ch in str(business_digits or "") if ch.isdigit())
    if not digits:
        return None
    return f"https://wa.me/{digits}?text={quote(text, safe='')}"


async def _bot_is_ai(db: AsyncSession, tenant: Any) -> bool:
    """True when the tenant's WhatsApp bot runs in AI mode (plan and
    school both enabled ``whatsapp_ai_enabled``)."""
    try:
        from app.services.whatsapp_bot import BotMode, _load_plan_features, resolve_bot_mode

        plan_features = await _load_plan_features(db, tenant.id)
        return resolve_bot_mode(tenant, plan_features) == BotMode.AI
    except Exception:
        logger.exception("parent assistant: bot mode check failed for tenant %s", tenant.id)
        return False


async def whatsapp_assistant_invite(db: AsyncSession, user: Any) -> dict | None:
    """The invite to show this parent, or None.

    Returns ``{state, is_ai, school_name, wa_link, connect_url}``.
    Never raises: any failure means no invite.
    """
    if user is None or getattr(user, "role", None) != "PARENT" or not user.tenant_id:
        return None
    try:
        from app.models import Tenant
        from app.services import whatsapp_verification as wa_verify

        if not await wa_verify.whatsapp_available(db, user):
            return None
        tenant = await db.get(Tenant, user.tenant_id)
        if tenant is None:
            return None
        status = wa_verify.verification_status(user)
        invite: dict = {
            "state": None,
            "is_ai": await _bot_is_ai(db, tenant),
            "school_name": tenant.name,
            "wa_link": None,
            "connect_url": "/profile#whatsapp-section",
        }
        if status == wa_verify.Status.CONNECTED:
            business = await wa_verify.business_number_digits(db)
            if not business:
                return None  # no number to chat to: no dead link
            if getattr(user, "whatsapp_opted_in", False):
                invite["state"] = "chat"
                invite["wa_link"] = wa_me_link(business, GREETING)
            else:
                invite["state"] = "paused"
                invite["wa_link"] = wa_me_link(business, RESUME_TEXT)
        elif status == wa_verify.Status.NEEDS_RECONNECT:
            invite["state"] = "reconnect"
        else:
            invite["state"] = "connect"
        return invite
    except Exception:
        logger.exception("parent assistant: invite check failed for user %s", getattr(user, "id", None))
        return None
