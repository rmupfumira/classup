"""Send-time re-checks (design §15.9).

Minutes can pass between plan and send, so before each attempt the
dispatcher re-reads the recipient's state:

- ``user_active``  — the account is active and not deleted;
- ``opted_in``     — ``whatsapp_opted_in`` (STOP since planning → CANCELLED);
- ``verified``     — the user proved they hold *this* number
  (``whatsapp_verification.is_verified_for``);
- ``tenant_ok``    — the school is active, its subscription grants access and
  both the plan and the school have WhatsApp on (the bot's own rule:
  ``resolve_bot_mode`` is not OFF).

Some replies are *meant* for a recipient who fails a gate: the STOP
confirmation (already opted out), "reply START to resume", the connect
prompt for an unverified sender, the parent-only pointer for staff. So the
plan commit stores a snapshot of the gates in the part payload
(``payload["_gate"]``) and a text part is cancelled only when a gate that
held at planning **no longer holds**. Media parts (recipes: children's
documents and photos) always need every gate to hold at send time.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Tenant, User
from app.services.wa_bot import tenant_gate
from app.services.wa_bot._frozen import thaw

GATE_KEY: Final[str] = "_gate"

# failure_reason per gate, in the order they are reported.
_REASONS: Final[tuple[tuple[str, str], ...]] = (
    ("user_active", "USER_INACTIVE"),
    ("opted_in", "OPTED_OUT"),
    ("verified", "NOT_VERIFIED"),
    ("tenant_ok", "TENANT_BLOCKED"),
)
# A media part planned with no recipient user: nobody to authorise it for.
REASON_NO_RECIPIENT: Final[str] = "NO_RECIPIENT"


@dataclass(frozen=True)
class GateState:
    user_active: bool
    opted_in: bool
    verified: bool
    tenant_ok: bool

    def as_json(self) -> dict[str, bool]:
        return asdict(self)

    @classmethod
    def from_json(cls, data: Mapping[str, Any] | None) -> GateState | None:
        if not isinstance(data, Mapping):
            return None
        try:
            return cls(**{name: bool(data[name]) for name, _ in _REASONS})
        except KeyError:
            return None


async def tenant_serves_whatsapp(session: AsyncSession, tenant: Tenant | None) -> bool:
    """The bot's own gate: tenant row OK, subscription grants access, plan and
    school both have WhatsApp on. Database errors propagate (the caller
    treats them as transient, never as "blocked"). The subscription and
    plan come from the school's gate snapshot (``tenant_gate``, ≤ 45 s)."""
    from app.services.subscription_service import tenant_block_reason
    from app.services.whatsapp_bot import BotMode, resolve_bot_mode

    if tenant is None or tenant_block_reason(tenant):
        return False
    snap = await tenant_gate.get(session, tenant.id)
    if snap.subscription_block_reason():
        return False
    plan_features = thaw(snap.plan_features) if snap.plan_features else {}
    return resolve_bot_mode(tenant, plan_features) is not BotMode.OFF


async def evaluate(
    session: AsyncSession,
    *,
    user_id: uuid.UUID | None,
    tenant_id: uuid.UUID | None,
    phone: str,
) -> GateState | None:
    """The recipient's gates right now, or None when the part has no
    recipient user (an unknown sender: only the window applies).

    The user row is read fresh (``populate_existing``) so a STOP committed
    by another session since this one loaded the user is seen. The school
    side (``tenant_ok``) comes from the school's gate snapshot
    (``tenant_gate``): up to ``tenant_gate.TTL_S`` old for a school that
    was being served, read now for any other.
    """
    from app.services import whatsapp_verification as wa_verify

    if user_id is None:
        return None
    user = await session.get(User, user_id, populate_existing=True)
    if user is None:
        return GateState(user_active=False, opted_in=False, verified=False, tenant_ok=False)
    tid = tenant_id or user.tenant_id
    tenant_ok = (await tenant_gate.get(session, tid)).serves_whatsapp() if tid else False
    return GateState(
        user_active=bool(user.is_active) and user.deleted_at is None,
        opted_in=bool(user.whatsapp_opted_in),
        verified=wa_verify.is_verified_for(user, phone),
        tenant_ok=tenant_ok,
    )


def send_block_reason(
    planned: GateState | None, now: GateState | None, *, strict: bool,
) -> str | None:
    """The ``failure_reason`` that cancels the part, or None to send.

    ``strict`` (media parts): every gate must hold now. Otherwise only a
    gate that held at planning and has since failed cancels the part; with
    no snapshot (a part planned outside insert_planned_parts) every gate
    counts as having held. With no recipient user (``now`` is None) a text
    part may go (an unknown sender's reply); a strict part never does.
    """
    if now is None:
        return REASON_NO_RECIPIENT if strict else None
    for name, reason in _REASONS:
        if getattr(now, name):
            continue
        if strict or planned is None or getattr(planned, name):
            return reason
    return None
