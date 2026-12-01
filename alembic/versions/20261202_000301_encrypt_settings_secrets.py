"""Encrypt secret fields in system_settings at rest (F-15).

Rewrites the secret fields of the platform config rows (email, WhatsApp,
AI, payment gateway, VAPID) from plaintext to ``enc:v1:<Fernet token>``
using SETTINGS_ENCRYPTION_KEY (see ``app/utils/settings_crypto.py``).

Idempotent: values that already carry the prefix are skipped, so a
re-run (or a run after the app has saved some configs encrypted) changes
nothing. Downgrade decrypts back to plaintext and needs a key that opens
the values (current or one of SETTINGS_ENCRYPTION_OLD_KEYS).

Revision ID: 20261202_000301
Revises: 20261201_000003
Create Date: 2026-12-02
"""

from __future__ import annotations

import copy
import json
import logging

import sqlalchemy as sa

from alembic import op

revision = "20261202_000301"
down_revision = "20261202_000102"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

# Frozen copy of settings_crypto.SECRET_FIELDS at the time of writing.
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
PREFIX = "enc:v1:"


def _leaf(container: dict, path: str):
    parts = path.split(".")
    node = container
    for part in parts[:-1]:
        node = node.get(part) if isinstance(node, dict) else None
        if not isinstance(node, dict):
            return None
    if isinstance(node, dict) and parts[-1] in node:
        return node, parts[-1]
    return None


def _rewrite(transform) -> int:
    """Apply ``transform(str) -> str | None`` to every secret field; None
    means "leave it". Returns the number of fields changed."""
    bind = op.get_bind()
    rows = bind.execute(
        sa.text("SELECT id, key, value FROM system_settings WHERE key = ANY(:keys)"),
        {"keys": list(SECRET_FIELDS)},
    ).fetchall()
    changed_total = 0
    for row_id, key, value in rows:
        if isinstance(value, str):
            value = json.loads(value)
        if not isinstance(value, dict):
            continue
        new_value = copy.deepcopy(value)
        changed = 0
        for path in SECRET_FIELDS[key]:
            hit = _leaf(new_value, path)
            if hit is None:
                continue
            parent, leaf = hit
            current = parent[leaf]
            if not isinstance(current, str) or not current:
                continue
            replacement = transform(current)
            if replacement is not None and replacement != current:
                parent[leaf] = replacement
                changed += 1
        if changed:
            bind.execute(
                sa.text("UPDATE system_settings SET value = CAST(:v AS JSONB), "
                        "updated_at = now() WHERE id = :id"),
                {"v": json.dumps(new_value), "id": row_id},
            )
            # Field count only; never the values.
            logger.info("system_settings.%s: %d secret field(s) rewritten", key, changed)
            changed_total += changed
    return changed_total


def upgrade() -> None:
    from app.utils.settings_crypto import encrypt_str, reset_cache

    reset_cache()

    def enc(v: str) -> str | None:
        return None if v.startswith(PREFIX) else encrypt_str(v)

    _rewrite(enc)


def downgrade() -> None:
    from app.utils.settings_crypto import decrypt_str, reset_cache

    reset_cache()

    def dec(v: str) -> str | None:
        # Raises InvalidToken if no configured key opens it: better to
        # stop the downgrade than to write a secret away.
        return decrypt_str(v) if v.startswith(PREFIX) else None

    _rewrite(dec)
