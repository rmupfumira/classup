"""WhatsApp: exact sender matching + queued inbound processing.

1. Normalise existing ``users.whatsapp_phone`` values to E.164 where the
   intended number is unambiguous (see ``normalise_stored_phone``).
   Ambiguous values (a local ``0…`` number on a school with no country
   set, or bare digits with no known country code) are logged with a
   masked number and left alone — the parent can reconnect from the
   profile page.
2. ``users.whatsapp_phone_digits`` — a generated column (digits of
   whatsapp_phone) with a partial index. The bot looks senders up on
   it exactly; the old LIKE '%suffix%' + ZA/ZW prefix-swap matcher is gone.
3. ``whatsapp_inbound_messages.processed_at`` — set when the worker
   claims the row, so Meta retries and duplicate jobs reply once.

Revision ID: 20261201_000003
Revises: 20261201_000002
Create Date: 2026-12-01
"""

from __future__ import annotations

import logging
import re

import sqlalchemy as sa
from alembic import op

revision = "20261201_000003"
down_revision = "20261201_000002"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

# Country (tenant.settings.country) -> calling code. Mirrors the
# jurisdiction registry; frozen here so the migration never changes.
COUNTRY_CALLING_CODES = {
    "ZA": "27", "BW": "267", "NA": "264", "ZM": "260", "ZW": "263",
    "MW": "265", "KE": "254", "NG": "234", "GH": "233", "UG": "256",
    "TZ": "255", "GB": "44", "US": "1", "AU": "61", "CA": "1", "IN": "91",
}

# Bare digits (no "+") that are clearly international: Meta's own
# ``from`` format for our two main markets.
_BARE_INTERNATIONAL = (("27", 11), ("263", 12))

_E164 = re.compile(r"^\+[1-9]\d{6,14}$")


def _mask(value: str | None) -> str:
    digits = re.sub(r"\D", "", value or "")
    return f"***{digits[-4:]}" if digits else "-"


def normalise_stored_phone(value: str | None, country: str | None) -> tuple[str | None, str]:
    """Return ``(e164_or_None, reason)`` for a stored WhatsApp number.

    ``e164`` is None when the value is empty or ambiguous; ``reason`` is
    one of ``empty``, ``already``, ``international``, ``local``,
    ``ambiguous``. Pure function so tests can cover every branch.
    """
    if value is None or not str(value).strip():
        return None, "empty"
    raw = str(value).strip()
    cleaned = re.sub(r"[\s()\-\./]", "", raw)
    if cleaned.startswith("+"):
        candidate = "+" + re.sub(r"\D", "", cleaned)
        if not _E164.match(candidate):
            return None, "ambiguous"
        return candidate, ("already" if candidate == raw else "international")
    digits = re.sub(r"\D", "", cleaned)
    if not digits or digits != cleaned:
        return None, "ambiguous"
    if digits.startswith("00"):
        candidate = "+" + digits[2:]
        return (candidate, "international") if _E164.match(candidate) else (None, "ambiguous")
    code = COUNTRY_CALLING_CODES.get((country or "").upper().strip())
    if digits.startswith("0"):
        # National trunk 0: only safe when we know the school's country.
        if not code:
            return None, "ambiguous"
        candidate = f"+{code}{digits[1:]}"
        return (candidate, "local") if _E164.match(candidate) else (None, "ambiguous")
    if code and digits.startswith(code) and len(digits) >= len(code) + 8:
        candidate = "+" + digits
        return (candidate, "international") if _E164.match(candidate) else (None, "ambiguous")
    for prefix, length in _BARE_INTERNATIONAL:
        if digits.startswith(prefix) and len(digits) == length:
            return "+" + digits, "international"
    return None, "ambiguous"


def normalise_existing(conn, *, user_ids=None) -> dict[str, int]:
    """Rewrite unambiguous ``users.whatsapp_phone`` values to E.164.

    Idempotent: E.164 values are left as they are. ``user_ids`` limits
    the pass (tests). Never logs a full number.
    """
    query = (
        "SELECT u.id, u.whatsapp_phone, t.settings->>'country' AS country "
        "FROM users u LEFT JOIN tenants t ON t.id = u.tenant_id "
        "WHERE u.whatsapp_phone IS NOT NULL"
    )
    params: dict = {}
    if user_ids is not None:
        query += " AND u.id = ANY(:ids)"
        params["ids"] = list(user_ids)
    stats = {"changed": 0, "ambiguous": 0, "unchanged": 0}
    for row in conn.execute(sa.text(query), params).mappings():
        e164, reason = normalise_stored_phone(row["whatsapp_phone"], row["country"])
        if reason == "ambiguous":
            stats["ambiguous"] += 1
            logger.warning(
                "whatsapp_phone for user %s (%s) is ambiguous — left as is",
                row["id"], _mask(row["whatsapp_phone"]),
            )
            continue
        if e164 is None or e164 == row["whatsapp_phone"]:
            stats["unchanged"] += 1
            continue
        conn.execute(
            sa.text("UPDATE users SET whatsapp_phone = :p WHERE id = :id"),
            {"p": e164, "id": row["id"]},
        )
        stats["changed"] += 1
    logger.info("whatsapp_phone normalisation: %s", stats)
    return stats


def upgrade() -> None:
    conn = op.get_bind()
    normalise_existing(conn)

    op.execute(
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS whatsapp_phone_digits varchar(50) "
        "GENERATED ALWAYS AS (NULLIF(regexp_replace(whatsapp_phone, '[^0-9]', '', 'g'), '')) STORED"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_users_whatsapp_phone_digits ON users (whatsapp_phone_digits) "
        "WHERE whatsapp_phone_digits IS NOT NULL AND deleted_at IS NULL"
    )
    op.execute(
        "ALTER TABLE whatsapp_inbound_messages "
        "ADD COLUMN IF NOT EXISTS processed_at timestamptz"
    )
    # Rows that arrived before this change were handled inline already.
    op.execute(
        "UPDATE whatsapp_inbound_messages SET processed_at = created_at "
        "WHERE processed_at IS NULL"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE whatsapp_inbound_messages DROP COLUMN IF EXISTS processed_at")
    op.execute("DROP INDEX IF EXISTS idx_users_whatsapp_phone_digits")
    op.execute("ALTER TABLE users DROP COLUMN IF EXISTS whatsapp_phone_digits")
    # The E.164 normalisation is not reversed (the old spellings are gone).
