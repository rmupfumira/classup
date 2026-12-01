"""Encryption at rest for secret fields in ``system_settings`` (F-15).

Secret values (SMTP password, Resend key, WhatsApp token / app secret /
verify token, Anthropic key, payment gateway secrets, the VAPID private
key) are stored as ``enc:v1:<Fernet token>`` strings inside the JSONB
config rows. Fernet is AES-128-CBC + HMAC-SHA256 (authenticated): a
tampered or wrong-key value fails to decrypt instead of returning junk.

Keys
----
``SETTINGS_ENCRYPTION_KEY``       current key (encrypts and decrypts).
``SETTINGS_ENCRYPTION_OLD_KEYS``  comma-separated retired keys, decrypt only.

Generate a key with::

    python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"

Rotation: put the new key in SETTINGS_ENCRYPTION_KEY, move the old one to
SETTINGS_ENCRYPTION_OLD_KEYS, deploy, then run
``python -m app.utils.settings_crypto rotate`` to re-encrypt every stored
secret with the new key. After that the old key can be dropped.

Deployed instances (APP_ENV staging/production, or Railway) refuse to
start without a key (``app.config``). Local development falls back to a
key derived from APP_SECRET_KEY, with a warning.

Values without the ``enc:v1:`` prefix are read as legacy plaintext, so
reads keep working before the data migration has run; the next save
encrypts them.
"""

from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import logging
import sys
from typing import Any

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

logger = logging.getLogger(__name__)

PREFIX = "enc:v1:"

# system_settings key -> secret field paths (dots = nested dicts).
# Keep in step with the 20261202_000301 data migration (frozen copy there).
# Every ``"type": "password"`` credential field of a payment provider
# must be listed under payment_gateway_config (a test checks this).
SECRET_FIELDS: dict[str, tuple[str, ...]] = {
    "email_config": ("smtp_password", "resend_api_key"),
    "whatsapp_config": ("access_token", "app_secret", "verify_token"),
    "ai_config": ("api_key",),
    "payment_gateway_config": (
        "credentials.secret_key",
        "credentials.webhook_secret",
        "credentials.integration_key",
    ),
    "vapid_config": ("private_pem",),
}


class SettingsKeyError(ValueError):
    """A configured encryption key is not a valid Fernet key. The message
    names the variable, never the value."""


def validate_key(value: str, name: str) -> None:
    try:
        raw = base64.urlsafe_b64decode(value.strip().encode("ascii"))
    except (binascii.Error, ValueError, UnicodeEncodeError):
        raise SettingsKeyError(f"{name} is not a valid Fernet key") from None
    if len(raw) != 32:
        raise SettingsKeyError(f"{name} is not a valid Fernet key (must decode to 32 bytes)")


def parse_old_keys(raw: str | None) -> list[str]:
    return [k.strip() for k in (raw or "").split(",") if k.strip()]


def dev_fallback_key(app_secret_key: str) -> str:
    """Deterministic development-only key, derived from APP_SECRET_KEY so
    values survive restarts. Never used on a deployed instance."""
    digest = hashlib.sha256(b"classup-settings-encryption:" + app_secret_key.encode()).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii")


_fernet: MultiFernet | None = None
_fernet_source: tuple | None = None
_warned_fallback = False


def _get_fernet() -> MultiFernet:
    global _fernet, _fernet_source, _warned_fallback
    from app.config import settings

    source = (
        settings.settings_encryption_key,
        settings.settings_encryption_old_keys,
        settings.app_secret_key,
    )
    if _fernet is not None and _fernet_source == source:
        return _fernet

    current = (settings.settings_encryption_key or "").strip()
    if not current:
        if settings.is_deployed:  # config refuses this; belt and braces
            raise SettingsKeyError("SETTINGS_ENCRYPTION_KEY is missing")
        if not _warned_fallback:
            logger.warning(
                "SETTINGS_ENCRYPTION_KEY is not set: using a development key derived "
                "from APP_SECRET_KEY. Set SETTINGS_ENCRYPTION_KEY before deploying."
            )
            _warned_fallback = True
        current = dev_fallback_key(settings.app_secret_key)
    keys = [current, *parse_old_keys(settings.settings_encryption_old_keys)]
    if not settings.is_deployed:
        # Local values written before a key was set stay readable.
        fallback = dev_fallback_key(settings.app_secret_key)
        if fallback not in keys:
            keys.append(fallback)
    _fernet = MultiFernet([Fernet(k.encode("ascii")) for k in keys])
    _fernet_source = source
    return _fernet


def reset_cache() -> None:
    """Forget the built key set (tests that change the keys)."""
    global _fernet, _fernet_source
    _fernet = None
    _fernet_source = None


def is_encrypted(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


def encrypt_str(value: str) -> str:
    if is_encrypted(value):
        return value
    token = _get_fernet().encrypt(value.encode("utf-8")).decode("ascii")
    return PREFIX + token


def decrypt_str(value: str) -> str:
    """Decrypt an ``enc:v1:`` value; plaintext passes through. Raises
    ``InvalidToken`` when no configured key opens it."""
    if not is_encrypted(value):
        return value
    return _get_fernet().decrypt(value[len(PREFIX):].encode("ascii")).decode("utf-8")


def _walk(container: dict, path: str):
    """Yield (parent_dict, leaf_key) for a dotted path that exists."""
    parts = path.split(".")
    node: Any = container
    for part in parts[:-1]:
        node = node.get(part) if isinstance(node, dict) else None
        if not isinstance(node, dict):
            return None
    if isinstance(node, dict) and parts[-1] in node:
        return node, parts[-1]
    return None


def encrypt_settings(key: str, value: dict | None) -> dict:
    """Copy of ``value`` with this key's secret fields encrypted. Empty
    values stay empty (so "is it set?" checks keep working); values that
    are already encrypted are left alone."""
    out = copy.deepcopy(value or {})
    for path in SECRET_FIELDS.get(key, ()):
        hit = _walk(out, path)
        if hit is None:
            continue
        parent, leaf = hit
        v = parent[leaf]
        if isinstance(v, str) and v:
            parent[leaf] = encrypt_str(v)
    return out


def decrypt_settings(key: str, value: dict | None) -> dict:
    """Copy of ``value`` with this key's secret fields decrypted. A value
    no configured key can open is logged (field name only) and read as
    empty, so the feature reports "not configured" instead of crashing."""
    out = copy.deepcopy(value or {})
    for path in SECRET_FIELDS.get(key, ()):
        hit = _walk(out, path)
        if hit is None:
            continue
        parent, leaf = hit
        v = parent[leaf]
        if not is_encrypted(v):
            continue
        try:
            parent[leaf] = decrypt_str(v)
        except InvalidToken:
            logger.error(
                "Cannot decrypt system_settings.%s field %s: no configured "
                "SETTINGS_ENCRYPTION_KEY / SETTINGS_ENCRYPTION_OLD_KEYS opens it",
                key, path,
            )
            parent[leaf] = ""
    return out


async def rotate_all(db) -> dict[str, int]:
    """Re-encrypt every stored secret with the current key (after a key
    change). Plaintext leftovers are encrypted too. Returns fields
    rewritten per settings key. Raises if a value can't be decrypted, so
    a rotation never silently drops a secret."""
    from sqlalchemy import select

    from app.models import SystemSettings

    fernet = _get_fernet()
    counts: dict[str, int] = {}
    rows = (await db.execute(
        select(SystemSettings).where(SystemSettings.key.in_(list(SECRET_FIELDS)))
    )).scalars().all()
    for row in rows:
        new_value = copy.deepcopy(row.value or {})
        changed = 0
        for path in SECRET_FIELDS[row.key]:
            hit = _walk(new_value, path)
            if hit is None:
                continue
            parent, leaf = hit
            v = parent[leaf]
            if not isinstance(v, str) or not v:
                continue
            if is_encrypted(v):
                token = fernet.rotate(v[len(PREFIX):].encode("ascii")).decode("ascii")
                parent[leaf] = PREFIX + token
            else:
                parent[leaf] = encrypt_str(v)
            changed += 1
        if changed:
            row.value = new_value
            counts[row.key] = changed
    await db.flush()
    return counts


def main(argv: list[str]) -> int:
    if argv != ["rotate"]:
        print("usage: python -m app.utils.settings_crypto rotate")
        return 2
    import asyncio

    from app.database import get_db_context

    async def _run() -> dict[str, int]:
        async with get_db_context() as db:
            counts = await rotate_all(db)
            await db.commit()
            return counts

    counts = asyncio.run(_run())
    print("Re-encrypted:", ", ".join(f"{k}={n}" for k, n in counts.items()) or "nothing")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
