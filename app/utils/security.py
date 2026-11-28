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


def create_access_token(
    user_id: uuid.UUID,
    tenant_id: uuid.UUID | None = None,
    role: str = "",
    name: str = "",
    expires_delta: timedelta | None = None,
) -> str:
    """Create a JWT access token.

    Args:
        user_id: User's UUID
        tenant_id: Tenant's UUID (None for super admin)
        role: User's role
        name: User's display name
        expires_delta: Custom expiration time

    Returns:
        Encoded JWT token string
    """
    if expires_delta is None:
        expires_delta = timedelta(minutes=settings.jwt_access_token_expire_minutes)

    now = datetime.utcnow()
    expire = now + expires_delta

    payload = {
        "sub": str(user_id),
        "tenant_id": str(tenant_id) if tenant_id else None,
        "role": role,
        "name": name,
        "exp": expire,
        "iat": now,
        "jti": str(uuid.uuid4()),  # Unique token ID
        "type": "access",
    }

    return jwt.encode(
        payload,
        settings.effective_jwt_secret,
        algorithm=settings.jwt_algorithm,
    )


def create_refresh_token(
    user_id: uuid.UUID,
    expires_delta: timedelta | None = None,
) -> str:
    """Create a JWT refresh token.

    Args:
        user_id: User's UUID
        expires_delta: Custom expiration time

    Returns:
        Encoded JWT refresh token string
    """
    if expires_delta is None:
        expires_delta = timedelta(days=settings.jwt_refresh_token_expire_days)

    now = datetime.utcnow()
    expire = now + expires_delta

    payload = {
        "sub": str(user_id),
        "exp": expire,
        "iat": now,
        "jti": str(uuid.uuid4()),
        "type": "refresh",
    }

    return jwt.encode(
        payload,
        settings.effective_jwt_secret,
        algorithm=settings.jwt_algorithm,
    )


def decode_token(token: str) -> dict[str, Any] | None:
    """Decode and validate a JWT token.

    Args:
        token: JWT token string to decode

    Returns:
        Token payload dictionary if valid, None if invalid/expired
    """
    try:
        payload = jwt.decode(
            token,
            settings.effective_jwt_secret,
            algorithms=[settings.jwt_algorithm],
        )
        return payload
    except jwt.ExpiredSignatureError:
        return None
    except jwt.InvalidTokenError:
        return None


def decode_access_token(token: str) -> dict[str, Any] | None:
    """Decode an access token and verify it's an access token type.

    Args:
        token: JWT token string to decode

    Returns:
        Token payload dictionary if valid access token, None otherwise
    """
    payload = decode_token(token)
    if payload and payload.get("type") == "access":
        return payload
    return None


def create_mfa_challenge_token(
    user_id: uuid.UUID, tenant_id: uuid.UUID | None = None,
) -> str:
    """Short-lived JWT the client submits with the MFA code to finish
    login. 5-minute lifespan — enough for an authenticator open +
    type, short enough that a leaked challenge is useless by the time
    anyone could try to replay it."""
    now = datetime.utcnow()
    payload = {
        "sub": str(user_id),
        "tenant_id": str(tenant_id) if tenant_id else None,
        "exp": now + timedelta(minutes=5),
        "iat": now,
        "jti": str(uuid.uuid4()),
        "type": "mfa_challenge",
    }
    return jwt.encode(
        payload,
        settings.effective_jwt_secret,
        algorithm=settings.jwt_algorithm,
    )


def decode_mfa_challenge_token(token: str) -> dict[str, Any] | None:
    """Decode the challenge token and verify it's the right type."""
    payload = decode_token(token)
    if payload and payload.get("type") == "mfa_challenge":
        return payload
    return None


def decode_refresh_token(token: str) -> dict[str, Any] | None:
    """Decode a refresh token and verify it's a refresh token type.

    Args:
        token: JWT token string to decode

    Returns:
        Token payload dictionary if valid refresh token, None otherwise
    """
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
) -> str:
    """Create a JWT token for password reset.

    Args:
        user_id: User's UUID
        expires_delta: Custom expiration time (default 24 hours)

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
    }

    return jwt.encode(
        payload,
        settings.effective_jwt_secret,
        algorithm=settings.jwt_algorithm,
    )


def decode_password_reset_token(token: str) -> dict[str, Any] | None:
    """Decode a password reset token and verify its type.

    Args:
        token: JWT token string to decode

    Returns:
        Token payload dictionary if valid password reset token, None otherwise
    """
    payload = decode_token(token)
    if payload and payload.get("type") == "password_reset":
        return payload
    return None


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
