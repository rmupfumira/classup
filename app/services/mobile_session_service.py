"""Android / iOS app sessions (docs/mobile-architecture-assessment.md §4).

The app's native layer is the only holder of the refresh token; the web
view it shows only ever gets a short-lived access cookie through a one-time
exchange code. Three pieces live here:

* **Installation signatures.** Every app request that uses or creates a
  refresh token is signed with the installation's P-256 key (Android
  Keystore / iOS Secure Enclave). A copied refresh token is useless
  without that key. Headers::

      X-ClassUp-Installation: <installation id>
      X-ClassUp-Timestamp:    <unix seconds>
      X-ClassUp-Nonce:        <random, 16-64 url-safe chars>
      X-ClassUp-Signature:    base64(DER ECDSA-P256-SHA256(message))

  where ``message`` is the UTF-8 of these lines joined by ``\\n``::

      <installation id>
      <timestamp>
      <nonce>
      <HTTP METHOD>
      <path, no query string>
      <hex sha256 of the raw body>

  The timestamp must be within ``mobile_signature_skew_seconds``; a nonce
  works once.

* **Device sessions.** One ``device_sessions`` row per sign-in on an
  installation; its id is the ``sid`` claim. AuthMiddleware refuses tokens
  whose session was revoked (sign out, "sign out this device", switching
  school), with a short cache like ``token_version``.

* **Exchange codes.** 256-bit, single use, ``mobile_exchange_code_ttl_seconds``,
  stored only as a hash, never in a URL.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import re
import secrets
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import Request
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.exceptions import ForbiddenException, NotFoundException, UnauthorizedException
from app.models.mobile_app import PLATFORMS, AppInstallation, DeviceSession
from app.services.security_store import store
from app.utils.rls import account_scope, rls_bypass

logger = logging.getLogger(__name__)

H_INSTALLATION = "X-ClassUp-Installation"
H_TIMESTAMP = "X-ClassUp-Timestamp"
H_NONCE = "X-ClassUp-Nonce"
H_SIGNATURE = "X-ClassUp-Signature"
H_CAPABILITIES = "X-ClassUp-Capabilities"

_NONCE_RE = re.compile(r"^[A-Za-z0-9_\-]{16,64}$")
_VERSION_RE = re.compile(r"^[A-Za-z0-9 ._\-()]{0,40}$")
_BAD_SIGNATURE = "This app couldn't be verified. Please sign in again."


def ensure_enabled() -> None:
    """The app endpoints don't exist while the feature is off."""
    if not settings.mobile_app_enabled:
        raise NotFoundException("Not found")


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Installations
# ---------------------------------------------------------------------------


def _load_public_key(public_key_b64: str) -> ec.EllipticCurvePublicKey:
    try:
        der = base64.b64decode(public_key_b64, validate=True)
        key = serialization.load_der_public_key(der)
    except (binascii.Error, ValueError, TypeError):
        raise UnauthorizedException("Invalid app key") from None
    if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
        raise UnauthorizedException("Invalid app key")
    return key


def _clean_version(value: str | None) -> str | None:
    value = (value or "").strip()
    if not value:
        return None
    if not _VERSION_RE.match(value):
        raise UnauthorizedException("Invalid version string")
    return value


async def register_installation(
    db: AsyncSession, *, platform: str, public_key: str,
    app_version: str | None = None, os_version: str | None = None,
) -> AppInstallation:
    """A new app install. No user, no personal data: just its public key."""
    platform = (platform or "").upper()
    if platform not in PLATFORMS:
        raise UnauthorizedException("Unknown platform")
    _load_public_key(public_key)  # refuse anything but a P-256 SPKI key
    inst = AppInstallation(
        id=uuid.uuid4(),
        platform=platform,
        public_key=public_key,
        app_version=_clean_version(app_version),
        os_version=_clean_version(os_version),
    )
    db.add(inst)
    await db.commit()
    await db.refresh(inst)
    return inst


# ---------------------------------------------------------------------------
# Signatures
# ---------------------------------------------------------------------------


def signing_message(installation_id: str, timestamp: str, nonce: str,
                    method: str, path: str, body: bytes) -> bytes:
    return "\n".join((
        installation_id, timestamp, nonce, method.upper(), path,
        hashlib.sha256(body or b"").hexdigest(),
    )).encode("utf-8")


def has_signature_headers(request: Request) -> bool:
    return bool(request.headers.get(H_INSTALLATION))


async def verify_request(db: AsyncSession, request: Request) -> AppInstallation:
    """Check the installation signature on ``request``; return the installation.

    Raises UnauthorizedException on anything wrong (unknown or revoked
    installation, stale timestamp, reused nonce, bad signature).
    """
    ensure_enabled()
    raw_id = request.headers.get(H_INSTALLATION, "")
    ts = request.headers.get(H_TIMESTAMP, "")
    nonce = request.headers.get(H_NONCE, "")
    sig_b64 = request.headers.get(H_SIGNATURE, "")
    try:
        iid = uuid.UUID(raw_id)
        ts_int = int(ts)
        signature = base64.b64decode(sig_b64, validate=True)
    except (ValueError, TypeError, binascii.Error):
        raise UnauthorizedException(_BAD_SIGNATURE) from None
    if not _NONCE_RE.match(nonce) or not signature:
        raise UnauthorizedException(_BAD_SIGNATURE)
    skew = settings.mobile_signature_skew_seconds
    if abs(time.time() - ts_int) > skew:
        raise UnauthorizedException("Your phone's clock looks wrong. Check the date and time, then try again.")

    inst = await db.get(AppInstallation, iid)
    if inst is None or inst.revoked_at is not None:
        raise UnauthorizedException(_BAD_SIGNATURE)

    body = await request.body()
    message = signing_message(str(iid), ts, nonce, request.method, request.url.path, body)
    try:
        _load_public_key(inst.public_key).verify(signature, message, ec.ECDSA(hashes.SHA256()))
    except InvalidSignature:
        raise UnauthorizedException(_BAD_SIGNATURE) from None

    # Only a correctly signed request may burn a nonce.
    if not await store.set(f"appnonce:{iid}:{nonce}", "1", ttl=2 * skew, nx=True):
        raise UnauthorizedException(_BAD_SIGNATURE)

    inst.last_seen_at = _now()
    await db.commit()
    return inst


async def binding_for(db: AsyncSession, request: Request) -> AppInstallation | None:
    """The signed installation behind an auth request, or None for a browser.

    A request that carries the installation header must be correctly
    signed; there is no silent fallback to a browser login.
    """
    if not has_signature_headers(request):
        return None
    return await verify_request(db, request)


def capabilities_from(request: Request) -> dict | None:
    raw = (request.headers.get(H_CAPABILITIES) or "").strip()
    if not raw:
        return None
    caps = [c for c in (p.strip() for p in raw.split(",")) if re.match(r"^[a-z0-9_.\-]{1,40}$", c)]
    return {"capabilities": caps[:50]} if caps else None


# ---------------------------------------------------------------------------
# Device sessions
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AppBinding:
    """An installation (and, once created, the session) a login is bound to."""

    installation: AppInstallation
    capabilities: dict | None = None


async def create_session(db: AsyncSession, user, binding: AppBinding,
                         expires_at: datetime | None = None) -> DeviceSession:
    """A new signed-in session for ``user`` on the bound installation."""
    if user.tenant_id is None:
        # Super admins use the browser (assessment §1, D-5).
        raise ForbiddenException("Platform administrators sign in on the web.")
    sess = DeviceSession(
        id=uuid.uuid4(),
        tenant_id=user.tenant_id,
        user_id=user.id,
        installation_id=binding.installation.id,
        capabilities=binding.capabilities,
        last_refreshed_at=_now(),
        expires_at=expires_at,
    )
    with account_scope(user.tenant_id, "app: start device session"):
        db.add(sess)
        await db.commit()
    await store.set(_session_key(sess.id), "1", ttl=settings.mobile_session_cache_seconds)
    return sess


def _session_key(sid) -> str:
    return f"dsess:{sid}"


async def _load_session(sid: uuid.UUID) -> DeviceSession | None:
    from app.database import get_db_context

    # AuthMiddleware: runs before the tenant is known (one row by id).
    with rls_bypass("app: device session check"):
        async with get_db_context() as db:
            return await db.get(DeviceSession, sid)


async def session_is_active(sid) -> bool:
    """False once the device session was revoked. Cached briefly, so a
    revocation from another server takes at most
    ``mobile_session_cache_seconds`` to apply (immediate on this one)."""
    try:
        sid = uuid.UUID(str(sid))
    except (TypeError, ValueError):
        return False
    cached = await store.get(_session_key(sid))
    if cached is not None:
        return cached == "1"
    sess = await _load_session(sid)
    active = sess is not None and sess.is_active
    await store.set(_session_key(sid), "1" if active else "0",
                    ttl=settings.mobile_session_cache_seconds)
    return active


async def get_active_session(db: AsyncSession, sid, *, user_id=None,
                             installation_id=None) -> DeviceSession:
    """The live session ``sid``, checked against the expected user /
    installation. UnauthorizedException otherwise."""
    try:
        sid = uuid.UUID(str(sid))
    except (TypeError, ValueError):
        raise UnauthorizedException("Your session has ended. Please sign in again.") from None
    with rls_bypass("app: load device session by id"):
        sess = await db.get(DeviceSession, sid)
    if (
        sess is None or not sess.is_active
        or (user_id is not None and str(sess.user_id) != str(user_id))
        or (installation_id is not None and str(sess.installation_id) != str(installation_id))
    ):
        raise UnauthorizedException("Your session has ended. Please sign in again.")
    return sess


async def touch_session(db: AsyncSession, sess: DeviceSession,
                        expires_at: datetime | None = None) -> None:
    with account_scope(sess.tenant_id, "app: device session refreshed"):
        sess.last_refreshed_at = _now()
        if expires_at is not None:
            sess.expires_at = expires_at
        await db.commit()


async def revoke_session(db: AsyncSession, sid, reason: str) -> bool:
    """End one device session. True if it was live."""
    try:
        sid = uuid.UUID(str(sid))
    except (TypeError, ValueError):
        return False
    with rls_bypass("app: revoke device session by id"):
        result = await db.execute(
            update(DeviceSession)
            .where(DeviceSession.id == sid, DeviceSession.revoked_at.is_(None))
            .values(revoked_at=_now(), revoked_reason=reason[:40])
        )
        await db.commit()
    await store.set(_session_key(sid), "0", ttl=settings.mobile_session_cache_seconds)
    return bool(result.rowcount)


async def list_sessions(db: AsyncSession, user) -> list[tuple[DeviceSession, AppInstallation]]:
    """The user's live app sessions (newest first) for "My devices"."""
    with account_scope(user.tenant_id, "app: list my devices"):
        rows = await db.execute(
            select(DeviceSession, AppInstallation)
            .join(AppInstallation, AppInstallation.id == DeviceSession.installation_id)
            .where(
                DeviceSession.tenant_id == user.tenant_id,
                DeviceSession.user_id == user.id,
                DeviceSession.revoked_at.is_(None),
                DeviceSession.deleted_at.is_(None),
            )
            .order_by(DeviceSession.created_at.desc())
        )
    return [(s, i) for s, i in rows.all()]


# ---------------------------------------------------------------------------
# Exchange codes
# ---------------------------------------------------------------------------


def _code_key(code: str) -> str:
    return "appx:" + hashlib.sha256(code.encode("utf-8")).hexdigest()


async def create_exchange_code(sess: DeviceSession, token_version: int) -> str:
    code = secrets.token_urlsafe(32)
    await store.set(
        _code_key(code),
        json.dumps({
            "sid": str(sess.id),
            "uid": str(sess.user_id),
            "tid": str(sess.tenant_id),
            "iid": str(sess.installation_id),
            "tv": int(token_version),
        }),
        ttl=settings.mobile_exchange_code_ttl_seconds,
    )
    return code


async def consume_exchange_code(code: str) -> dict:
    """Use up a code (atomic). UnauthorizedException if unknown/used/expired."""
    if not code or len(code) > 128:
        raise UnauthorizedException("This sign-in link has expired.")
    raw = await store.getdel(_code_key(code))
    if not raw:
        raise UnauthorizedException("This sign-in link has expired.")
    return json.loads(raw)
