"""Security utilities for authentication and authorization."""

import hashlib
import hmac
import uuid
from datetime import datetime, timedelta
from typing import Any

import bcrypt
import jwt

from app.config import settings


def hash_password(password: str) -> str:
    """Hash a password using bcrypt.

    Args:
        password: Plain text password to hash

    Returns:
        Bcrypt hash of the password
    """
    # Encode password to bytes and hash with bcrypt
    password_bytes = password.encode('utf-8')
    salt = bcrypt.gensalt()
    hashed = bcrypt.hashpw(password_bytes, salt)
    return hashed.decode('utf-8')


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify a password against a bcrypt hash.

    Args:
        plain_password: Plain text password to verify
        hashed_password: Bcrypt hash to verify against

    Returns:
        True if password matches, False otherwise
    """
    try:
        password_bytes = plain_password.encode('utf-8')
        hashed_bytes = hashed_password.encode('utf-8')
        return bcrypt.checkpw(password_bytes, hashed_bytes)
    except Exception:
        return False


def _encode(payload: dict[str, Any]) -> str:
    payload.setdefault("iss", settings.jwt_issuer)
    payload.setdefault("aud", settings.jwt_audience)
    return jwt.encode(
        payload,
        settings.effective_jwt_secret,
        algorithm=settings.jwt_algorithm,
    )


def password_hash_fingerprint(password_hash: str | None) -> str:
    """Short digest of the current bcrypt hash. Bound into reset tokens so
    a reset link dies the moment the password changes (single use)."""
    digest = hashlib.sha256(
        (settings.effective_jwt_secret + ":" + (password_hash or "")).encode("utf-8")
    ).hexdigest()
    return digest[:24]


def create_access_token(
    user_id: uuid.UUID,
    tenant_id: uuid.UUID | None = None,
    role: str = "",
    name: str = "",
    expires_delta: timedelta | None = None,
    token_version: int | None = None,
    extra_claims: dict[str, Any] | None = None,
) -> str:
    """Create a JWT access token.

    Args:
        user_id: User's UUID
        tenant_id: Tenant's UUID (None for super admin)
        role: User's role
        name: User's display name
        expires_delta: Custom expiration time
        token_version: ``users.token_version`` at issue time (``tv``).
            AuthMiddleware rejects the token once the user's version moves on.
        extra_claims: App sessions only: ``sid`` (device session) and
            ``iid`` (installation). Cannot override the standard claims.

    Returns:
        Encoded JWT token string
    """
    if expires_delta is None:
        expires_delta = timedelta(minutes=settings.jwt_access_token_expire_minutes)

    now = datetime.utcnow()
    expire = now + expires_delta

    payload = {
        **_app_claims(extra_claims),
        "sub": str(user_id),
        "tenant_id": str(tenant_id) if tenant_id else None,
        "role": role,
        "name": name,
        "exp": expire,
        "iat": now,
        "jti": str(uuid.uuid4()),  # Unique token ID
        "type": "access",
    }
    if token_version is not None:
        payload["tv"] = int(token_version)

    return _encode(payload)


_APP_CLAIMS = ("sid", "iid")


def _app_claims(extra: dict[str, Any] | None) -> dict[str, str]:
    """Only the app session claims, as strings."""
    if not extra:
        return {}
    return {k: str(extra[k]) for k in _APP_CLAIMS if extra.get(k)}


def create_refresh_token(
    user_id: uuid.UUID,
    expires_delta: timedelta | None = None,
    token_version: int | None = None,
    remember: bool = True,
    extra_claims: dict[str, Any] | None = None,
) -> str:
    """Create a JWT refresh token.

    Refresh tokens are rotated on every use (``auth_service.refresh_token``);
    presenting a used one again after the grace window revokes all of the
    user's sessions. ``rm`` remembers whether the session was a "remember
    me" login so the rotated token keeps the same lifetime.
    """
    if expires_delta is None:
        expires_delta = (
            timedelta(days=settings.jwt_refresh_token_expire_days)
            if remember
            else timedelta(hours=settings.jwt_session_refresh_hours)
        )

    now = datetime.utcnow()
    expire = now + expires_delta

    payload = {
        # App sessions: ``iid`` makes the token useless without the
        # installation's hardware-bound signing key (mobile_session_service).
        **_app_claims(extra_claims),
        "sub": str(user_id),
        "exp": expire,
        "iat": now,
        "jti": str(uuid.uuid4()),
        "type": "refresh",
        "rm": bool(remember),
    }
    if token_version is not None:
        payload["tv"] = int(token_version)

    return _encode(payload)


def decode_token(token: str) -> dict[str, Any] | None:
    """Decode and validate a JWT token.

    ``iss`` / ``aud`` are checked when present. Tokens issued before the
    claims existed carry neither and are accepted until they expire.

    Returns:
        Token payload dictionary if valid, None if invalid/expired
    """
    if not token:
        return None
    try:
        payload = jwt.decode(
            token,
            settings.effective_jwt_secret,
            algorithms=[settings.jwt_algorithm],
            options={"verify_aud": False, "verify_iss": False},
        )
    except jwt.ExpiredSignatureError:
        return None
    except jwt.InvalidTokenError:
        return None
    if "iss" in payload and payload["iss"] != settings.jwt_issuer:
        return None
    if "aud" in payload:
        aud = payload["aud"]
        auds = aud if isinstance(aud, list) else [aud]
        if settings.jwt_audience not in auds:
            return None
    return payload


def decode_access_token(token: str) -> dict[str, Any] | None:
    """Decode an access token and verify it's an access token type.

    Signature, expiry, iss/aud and type only — the ``tv`` (revocation)
    check needs the user's current version and lives in
    ``app.services.token_version``.
    """
    payload = decode_token(token)
    if payload and payload.get("type") == "access":
        return payload
    return None


def create_mfa_challenge_token(
    user_id: uuid.UUID,
    tenant_id: uuid.UUID | None = None,
    token_version: int | None = None,
    remember: bool = False,
    join: dict | None = None,
    switch_from: uuid.UUID | None = None,
) -> str:
    """Short-lived JWT the client submits with the MFA code to finish
    login. 5-minute lifespan — enough for an authenticator open +
    type, short enough that a leaked challenge is useless by the time
    anyone could try to replay it. Single use: ``auth_service`` burns
    the ``jti`` once the code is accepted."""
    now = datetime.utcnow()
    payload = {
        "sub": str(user_id),
        "tenant_id": str(tenant_id) if tenant_id else None,
        "exp": now + timedelta(minutes=5),
        "iat": now,
        "jti": str(uuid.uuid4()),
        "type": "mfa_challenge",
        "rm": bool(remember),
    }
    if token_version is not None:
        payload["tv"] = int(token_version)
    if join:
        # Join intent (school_join_service): which invitation to accept for
        # this person once the code checks out. Signed and single use with
        # the challenge; nothing is written before MFA succeeds.
        payload["join"] = join
    if switch_from is not None:
        # School switch: the session being left, revoked once MFA succeeds.
        payload["swf"] = str(switch_from)
    return _encode(payload)


def decode_mfa_challenge_token(token: str) -> dict[str, Any] | None:
    """Decode the challenge token and verify it's the right type."""
    payload = decode_token(token)
    if payload and payload.get("type") == "mfa_challenge":
        return payload
    return None


def create_preauth_token(
    email: str, user_ids: list[uuid.UUID], remember: bool = False,
) -> str:
    """Proof that a password was already verified for these accounts.

    Issued when one email + password matched users at several schools; the
    school chooser posts it back instead of the password (F-24). Five
    minutes, single use.
    """
    now = datetime.utcnow()
    return _encode({
        "sub": email,
        "uids": [str(u) for u in user_ids],
        "exp": now + timedelta(minutes=5),
        "iat": now,
        "jti": str(uuid.uuid4()),
        "type": "preauth",
        "rm": bool(remember),
    })


def decode_preauth_token(token: str) -> dict[str, Any] | None:
    payload = decode_token(token)
    if payload and payload.get("type") == "preauth":
        return payload
    return None


def decode_refresh_token(token: str) -> dict[str, Any] | None:
    """Decode a refresh token and verify it's a refresh token type."""
    payload = decode_token(token)
    if payload and payload.get("type") == "refresh":
        return payload
    return None


def get_user_id_from_token(token: str) -> uuid.UUID | None:
    """Extract user ID from a token.

    Args:
        token: JWT token string

    Returns:
        User UUID if token is valid, None otherwise
    """
    payload = decode_token(token)
    if payload and "sub" in payload:
        try:
            return uuid.UUID(payload["sub"])
        except (ValueError, TypeError):
            return None
    return None


def create_password_reset_token(
    user_id: uuid.UUID,
    expires_delta: timedelta | None = None,
    password_hash: str | None = None,
) -> str:
    """Create a JWT token for password reset.

    ``ph`` binds the token to the user's current password hash, so the
    link stops working once it (or any other password change) is used.

    Args:
        user_id: User's UUID
        expires_delta: Custom expiration time (default 24 hours)
        password_hash: The user's current ``password_hash``

    Returns:
        Encoded JWT token string
    """
    if expires_delta is None:
        expires_delta = timedelta(hours=24)

    now = datetime.utcnow()
    expire = now + expires_delta

    payload = {
        "sub": str(user_id),
        "exp": expire,
        "iat": now,
        "jti": str(uuid.uuid4()),
        "type": "password_reset",
        "ph": password_hash_fingerprint(password_hash),
    }

    return _encode(payload)


def decode_password_reset_token(token: str) -> dict[str, Any] | None:
    """Decode a password reset token and verify its type.

    Callers must also check ``reset_token_matches(payload, user)``.
    """
    payload = decode_token(token)
    if payload and payload.get("type") == "password_reset":
        return payload
    return None


def reset_token_matches(payload: dict[str, Any], password_hash: str | None) -> bool:
    """True when the reset token was issued for the user's current
    password. Tokens without ``ph`` (pre-rollout) are refused: a reset
    link must be single use."""
    ph = payload.get("ph")
    if not ph:
        return False
    return hmac.compare_digest(str(ph), password_hash_fingerprint(password_hash))


def get_tenant_id_from_token(token: str) -> uuid.UUID | None:
    """Extract tenant ID from a token.

    Args:
        token: JWT token string

    Returns:
        Tenant UUID if present and valid, None otherwise
    """
    payload = decode_token(token)
    if payload and payload.get("tenant_id"):
        try:
            return uuid.UUID(payload["tenant_id"])
        except (ValueError, TypeError):
            return None
    return None


# ---------------------------------------------------------------------------
# Signed unsubscribe links (List-Unsubscribe)
# ---------------------------------------------------------------------------

_UNSUBSCRIBE_PURPOSE = "unsubscribe"


def sign_unsubscribe_token(user_id: uuid.UUID | str) -> str:
    """HMAC-SHA256 of ``unsubscribe:<user_id>`` with the app secret.

    The signature is the only authorisation on ``/unsubscribe`` (it is a
    public, no-login endpoint), so a link only ever acts on the one user
    it was issued for. Truncated to 32 hex chars (128 bits) for URL size.
    """
    msg = f"{_UNSUBSCRIBE_PURPOSE}:{user_id}".encode("utf-8")
    key = settings.app_secret_key.encode("utf-8")
    return hmac.new(key, msg, hashlib.sha256).hexdigest()[:32]


def verify_unsubscribe_token(user_id: uuid.UUID | str | None, sig: str | None) -> bool:
    """Constant-time check of an unsubscribe signature. False on any
    missing or malformed input."""
    if not user_id or not sig:
        return False
    try:
        expected = sign_unsubscribe_token(user_id)
    except Exception:
        return False
    return hmac.compare_digest(expected, str(sig).strip().lower())


def build_unsubscribe_url(base_url: str, user_id: uuid.UUID | str) -> str:
    """Signed one-click unsubscribe URL for one user. No email in the URL."""
    base = (base_url or "").rstrip("/")
    return f"{base}/unsubscribe?u={user_id}&sig={sign_unsubscribe_token(user_id)}"
