"""WhatsApp number verification (security finding F-02).

A phone number alone is not proof of who is messaging: SIMs are recycled
and admins mistype numbers. A parent proves they hold their WhatsApp
number by sending ``LINK CLASSUP <code>`` from it, where the code came
from Profile → WhatsApp → Connect while signed in.

What this module owns:

- issuing link codes (6 digits, 15 minutes, single use, hashed at rest,
  at most 5 per user per hour, burned after 5 wrong guesses);
- redeeming a code from the webhook (exact sending number only);
- the verification predicate the bot and reply delivery use (verified,
  from that number, within the last 12 months);
- clearing verification when a number changes (admin edit, profile
  edit, Meta number-change events) and recording consent.

What it gates (callers): the bot's data replies, PDFs and photos and
Contact the school (``whatsapp_bot.handle_inbound_message``), and
full-text staff replies (``contact_service.deliver_whatsapp``).
Outbound notification templates are NOT gated here — they carry minimal
data and a login link, and keep working for admin-entered numbers.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.exceptions import ClassUpException
from app.models import Tenant, User
from app.models.whatsapp_link_code import WhatsAppLinkCode
from app.services.whatsapp_service import mask_phone

logger = logging.getLogger(__name__)

CODE_TTL = timedelta(minutes=15)
MAX_CODES_PER_HOUR = 5
MAX_FAILED_ATTEMPTS = 5
VERIFICATION_MAX_AGE = timedelta(days=365)

# Version of the words the parent agreed to when connecting. Bump it when
# CONSENT_WORDING changes so old consents stay attributable.
CONSENT_VERSION = "wa-link-v1"
CONSENT_WORDING = (
    "By connecting, you agree that your school can send you WhatsApp "
    "messages through ClassUp about your children (attendance, reports, "
    "fees, events and replies to your messages) and that ClassUp can "
    "answer your questions on WhatsApp. Reply STOP at any time to turn "
    "WhatsApp messages off."
)

# Parent-facing wording (WhatsApp). Neutral: no names, no account data.
LINK_OK_TEXT = "✅ WhatsApp connected to your ClassUp account."
LINK_FAIL_TEXT = "That code didn't work — get a new one in the ClassUp app."
# The sender's number has no account and no open code: almost always the
# parent typed a different number in the app than the one they message from.
LINK_UNKNOWN_NUMBER_TEXT = (
    "This WhatsApp number isn't registered on ClassUp. In the ClassUp app, "
    "open Profile → WhatsApp, enter the number you're messaging from, and "
    "get a new code."
)
CONNECT_PROMPT_TEXT = (
    "To keep your children's information safe, connect this number in "
    "the ClassUp app first: Profile → WhatsApp → Connect."
)

# Meta ``system`` message types that mean the number's owner changed
# (or WhatsApp re-registered the identity). Any of them ends the link.
NUMBER_CHANGE_TYPES = frozenset({
    "user_changed_number",
    "customer_changed_number",
    "customer_identity_changed",
    "user_identity_changed",
})

_LINK_RE = re.compile(r"^LINKCLASSUP(\d{6})$")


class ConsentSource(str, Enum):
    PARENT_VERIFIED = "PARENT_VERIFIED"
    # The parent ticked "message me on WhatsApp" themselves, number not
    # (yet) proven by a LINK code — e.g. the contact choice after joining
    # a second school.
    PARENT_OPTED_IN = "PARENT_OPTED_IN"
    ADMIN_ENTERED = "ADMIN_ENTERED"
    LEGACY = "LEGACY"


class LinkCodeError(ClassUpException):
    """Issuing a code was refused (bad number, rate limit, not available)."""


def phone_digits(phone: str | None) -> str:
    return "".join(ch for ch in str(phone or "") if ch.isdigit())


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Status / gate
# ---------------------------------------------------------------------------

class Status(str, Enum):
    CONNECTED = "connected"
    NEEDS_RECONNECT = "needs_reconnect"   # verified > 12 months ago
    NOT_CONNECTED = "not_connected"


def verification_status(user: Any, now: datetime | None = None) -> Status:
    verified_at = _aware(getattr(user, "whatsapp_verified_at", None))
    if verified_at is None or not getattr(user, "whatsapp_phone", None):
        return Status.NOT_CONNECTED
    if (now or _now()) - verified_at > VERIFICATION_MAX_AGE:
        return Status.NEEDS_RECONNECT
    return Status.CONNECTED


def is_verified_for(user: Any, from_phone: str | None = None, now: datetime | None = None) -> bool:
    """True when ``user`` proved they hold their WhatsApp number in the
    last 12 months and (when given) ``from_phone`` is exactly that number.

    Fails closed on anything missing (stand-in objects without the
    attribute count as unverified)."""
    if user is None:
        return False
    if verification_status(user, now) is not Status.CONNECTED:
        return False
    if from_phone is not None:
        stored = phone_digits(getattr(user, "whatsapp_phone", None))
        if not stored or stored != phone_digits(from_phone):
            return False
    return True


# ---------------------------------------------------------------------------
# Number changes and consent
# ---------------------------------------------------------------------------

def clear_verification(user: User) -> None:
    user.whatsapp_verified_at = None


def admin_set_whatsapp_phone(user: User, new_phone: str | None) -> bool:
    """Record an admin-entered WhatsApp number. Any change clears the
    verification (the parent has to connect it themselves) and records
    the consent source as ADMIN_ENTERED. Re-saving the same number (any
    spelling) keeps a parent's verification. Returns True when it changed."""
    new_phone = (new_phone or "").strip() or None
    if phone_digits(new_phone) == phone_digits(user.whatsapp_phone):
        user.whatsapp_phone = new_phone
        return False
    user.whatsapp_phone = new_phone
    clear_verification(user)
    if new_phone:
        user.whatsapp_consent_source = ConsentSource.ADMIN_ENTERED.value
        user.whatsapp_consent_at = _now()
        user.whatsapp_consent_version = None
    return True


def self_set_whatsapp_phone(user: User, new_phone: str | None) -> bool:
    """A user changing their own number on the profile: the new number is
    not proven until they connect it, so verification is cleared."""
    new_phone = (new_phone or "").strip() or None
    if phone_digits(new_phone) == phone_digits(user.whatsapp_phone):
        user.whatsapp_phone = new_phone
        return False
    user.whatsapp_phone = new_phone
    clear_verification(user)
    return True


def disconnect(user: User) -> None:
    """Parent pressed Disconnect: opt out and forget the proof."""
    user.whatsapp_opted_in = False
    clear_verification(user)


# ---------------------------------------------------------------------------
# Availability (school has WhatsApp on)
# ---------------------------------------------------------------------------

async def whatsapp_available(db: AsyncSession, user: User) -> bool:
    """True when the user's school can use WhatsApp at all: tenant active
    with the feature on, subscription in good standing with a plan that
    includes WhatsApp, and Meta configured. Same rules as
    ``parent_notifier._can_notify_whatsapp`` minus the per-user checks."""
    if not user or not user.tenant_id:
        return False
    tenant = await db.get(Tenant, user.tenant_id)
    from app.services.subscription_service import (
        get_subscription_service, subscription_block_reason, tenant_block_reason,
    )
    if tenant is None or tenant_block_reason(tenant):
        return False
    if not ((tenant.settings or {}).get("features") or {}).get("whatsapp_enabled", False):
        return False
    try:
        sub = await get_subscription_service().get_access_snapshot(db, tenant.id)
    except Exception:
        logger.exception("wa-verify: failed to load subscription for tenant %s", tenant.id)
        return False
    if subscription_block_reason(sub):
        return False
    if not ((sub.plan.features if sub and sub.plan else None) or {}).get("whatsapp_enabled", False):
        return False
    from app.services.whatsapp_service import get_whatsapp_service_from_db
    svc = await get_whatsapp_service_from_db(db)
    return bool(svc.is_configured)


async def business_number_digits(db: AsyncSession) -> str:
    """Digits of the school-facing WhatsApp business number, or ''."""
    from app.services.whatsapp_service import get_config
    cfg = await get_config(db)
    return phone_digits(getattr(cfg, "display_phone_number", ""))


# ---------------------------------------------------------------------------
# Codes
# ---------------------------------------------------------------------------

def _hash(user_id: uuid.UUID, digits: str, code: str) -> str:
    key = get_settings().app_secret_key.encode()
    msg = f"wa-link:{user_id}:{digits}:{code}".encode()
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def link_message(code: str) -> str:
    return f"LINK CLASSUP {code}"


def parse_link_message(text: str | None) -> str | None:
    """The 6-digit code when the WHOLE message is ``LINK CLASSUP <code>``
    (any case, any spacing), else None."""
    if not text:
        return None
    squashed = re.sub(r"\s+", "", text).upper()
    m = _LINK_RE.match(squashed)
    return m.group(1) if m else None


@dataclass
class IssuedCode:
    code: str
    phone: str
    expires_at: datetime
    message: str
    wa_link: str | None


async def issue_code(db: AsyncSession, user: User, phone: str) -> IssuedCode:
    """Create a code for ``user`` to send from ``phone`` (E.164).

    Earlier open codes for this user stop working. Raises
    ``LinkCodeError`` past 5 codes in an hour."""
    from app.utils.phone import PhoneValidationError, normalise_phone

    try:
        e164 = normalise_phone(phone)
    except PhoneValidationError as e:
        raise LinkCodeError(str(e), 422)
    if not e164:
        raise LinkCodeError("Enter your WhatsApp number.", 422)
    if not user.tenant_id:
        raise LinkCodeError("WhatsApp isn't available for this account.", 400)

    now = _now()
    recent = (await db.execute(
        select(func.count(WhatsAppLinkCode.id)).where(
            WhatsAppLinkCode.tenant_id == user.tenant_id,
            WhatsAppLinkCode.user_id == user.id,
            WhatsAppLinkCode.created_at >= now - timedelta(hours=1),
        )
    )).scalar_one()
    if recent >= MAX_CODES_PER_HOUR:
        raise LinkCodeError(
            "You've asked for a lot of codes. Please wait an hour and try again.", 429,
        )

    # One open code per user: older ones stop working.
    await db.execute(
        update(WhatsAppLinkCode)
        .where(
            WhatsAppLinkCode.tenant_id == user.tenant_id,
            WhatsAppLinkCode.user_id == user.id,
            WhatsAppLinkCode.used_at.is_(None),
            WhatsAppLinkCode.expires_at > now,
        )
        .values(expires_at=now)
    )

    digits = phone_digits(e164)
    code = f"{secrets.randbelow(1_000_000):06d}"
    row = WhatsAppLinkCode(
        tenant_id=user.tenant_id,
        user_id=user.id,
        phone_digits=digits,
        code_hash=_hash(user.id, digits, code),
        expires_at=now + CODE_TTL,
        created_at=now,
    )
    db.add(row)
    await db.flush()
    logger.info("wa-verify: code issued for user %s to %s", user.id, mask_phone(digits))

    business = await business_number_digits(db)
    msg = link_message(code)
    wa_link = f"https://wa.me/{business}?text={msg.replace(' ', '%20')}" if business else None
    return IssuedCode(code=code, phone=e164, expires_at=row.expires_at,
                      message=msg, wa_link=wa_link)


async def _find_code(db: AsyncSession, digits: str, code: str,
                     now: datetime) -> tuple[list[WhatsAppLinkCode], WhatsAppLinkCode | None]:
    """The open codes for ``digits`` and the one ``code`` matches (if any)."""
    rows = list((await db.execute(
        select(WhatsAppLinkCode).where(
            WhatsAppLinkCode.phone_digits == digits,
            WhatsAppLinkCode.used_at.is_(None),
            WhatsAppLinkCode.expires_at > now,
            WhatsAppLinkCode.failed_attempts < MAX_FAILED_ATTEMPTS,
        ).order_by(WhatsAppLinkCode.created_at.desc())
    )).scalars())
    for row in rows:
        if hmac.compare_digest(row.code_hash, _hash(row.user_id, digits, code)):
            return rows, row
    return rows, None


async def _linkable_user(db: AsyncSession, match: WhatsAppLinkCode) -> User | None:
    user = await db.get(User, match.user_id)
    if (
        user is None
        or user.tenant_id != match.tenant_id
        or not user.is_active
        or user.deleted_at is not None
    ):
        return None
    return user


async def link_fail_text(db: AsyncSession, from_phone: str) -> str:
    """The reply for a code that didn't link. A number ClassUp doesn't know
    (no user has it, no code was issued for it) gets the plain "not
    registered" reply; anything else gets the neutral one. Names nobody."""
    digits = phone_digits(from_phone)
    if digits:
        has_code = (await db.execute(
            select(WhatsAppLinkCode.id).where(
                WhatsAppLinkCode.phone_digits == digits,
                WhatsAppLinkCode.used_at.is_(None),
                WhatsAppLinkCode.expires_at > _now(),
            ).limit(1)
        )).first() is not None
        if has_code:
            return LINK_FAIL_TEXT
        has_user = (await db.execute(
            select(User.id).where(
                User.whatsapp_phone_digits == digits,
                User.deleted_at.is_(None),
            ).limit(1)
        )).first() is not None
        if has_user:
            return LINK_FAIL_TEXT
    return LINK_UNKNOWN_NUMBER_TEXT


async def preview_redeem(db: AsyncSession, from_phone: str, code: str) -> User | None:
    """The user ``redeem`` would link for this code right now, without
    changing anything (no code is used, no wrong guess is counted). The v2
    pipeline plans its reply with it; the redemption itself runs in the
    fenced plan commit, which re-checks the outcome."""
    digits = phone_digits(from_phone)
    if not digits or not code:
        return None
    _rows, match = await _find_code(db, digits, code, _now())
    if match is None:
        return None
    return await _linkable_user(db, match)


async def redeem(db: AsyncSession, from_phone: str, code: str) -> User | None:
    """Try ``code`` sent from ``from_phone``. On success the user is
    linked (number, verified_at, opted in, consent) and returned; on any
    failure returns None and counts a wrong guess against every open code
    for that number. The caller commits."""
    digits = phone_digits(from_phone)
    if not digits or not code:
        return None
    now = _now()
    rows, match = await _find_code(db, digits, code, now)
    if match is None:
        for row in rows:
            row.failed_attempts = (row.failed_attempts or 0) + 1
        logger.info("wa-verify: link attempt failed from %s (%d open code(s))",
                    mask_phone(digits), len(rows))
        return None

    match.used_at = now
    user = await _linkable_user(db, match)
    if user is None:
        logger.info("wa-verify: code for unavailable user %s from %s",
                    match.user_id, mask_phone(digits))
        return None

    user.whatsapp_phone = f"+{digits}"
    user.whatsapp_verified_at = now
    user.whatsapp_opted_in = True
    user.whatsapp_consent_at = now
    user.whatsapp_consent_source = ConsentSource.PARENT_VERIFIED.value
    user.whatsapp_consent_version = CONSENT_VERSION
    logger.info("wa-verify: user %s connected WhatsApp %s", user.id, mask_phone(digits))
    return user


async def handle_number_change(
    db: AsyncSession, old_phone: str, change_type: str, users: list[User],
) -> int:
    """Meta says the holder of ``old_phone`` changed number (or WhatsApp
    identity): every user on it loses verification and the opt-in. The
    caller commits. Returns how many users were changed."""
    for u in users:
        u.whatsapp_verified_at = None
        u.whatsapp_opted_in = False
    logger.info(
        "wa-verify: %s from %s — cleared verification + opt-in for %d user(s)",
        change_type, mask_phone(old_phone), len(users),
    )
    return len(users)
