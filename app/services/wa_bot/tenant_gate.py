"""Per-school gate snapshots for the WhatsApp worker (perf Wave C2).

Every turn and every outbound part asks the same per-school questions:
is the school row usable, does its subscription grant access, which plan
features does it have, is WhatsApp on (``tenant_serves_whatsapp``). They
used to cost a tenant read plus three subscription reads (subscription,
tenant again, plan) each time. ``get`` answers them from one statement
and keeps the answer, per school, in this process for ``TTL_S`` seconds.

What is cached is plain, immutable data (``TenantSnapshot``): never an
ORM object, never shared across schools (the key is the school id).

Staleness (accepted, design §12.5): a school that is suspended, loses its
subscription or has WhatsApp switched off keeps being served by a worker
that cached it for up to ``TTL_S`` seconds. Only snapshots that *grant*
service are kept; a blocked or switched-off school is re-read every time,
so turning a school on (or a payment) takes effect at once. Recipient
gates (user active, opted in, verified number) are never cached:
``outbound.gates.evaluate`` reads the user row fresh every time, so STOP
takes effect on the very next turn and the next part sent.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any, Final

from sqlalchemy import select, true
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.wa_bot._frozen import freeze, thaw

logger = logging.getLogger(__name__)

TTL_S: Final[float] = 45.0
MAX_ENTRIES: Final[int] = 4096


@dataclass(frozen=True)
class SubscriptionView:
    """The subscription fields ``subscription_block_reason`` reads."""

    status: str | None
    trial_end: date | None
    grace_period_end: date | None


@dataclass(frozen=True)
class TenantView:
    """What ``resolve_bot_mode`` and ``tenant_block_reason`` read from a
    school row (``settings`` is a read-only mapping)."""

    id: uuid.UUID
    is_active: bool
    deleted_at: Any
    settings: Mapping[str, Any]


@dataclass(frozen=True)
class TenantSnapshot:
    tenant_id: uuid.UUID
    tenant: TenantView | None                 # None: no such school
    subscription: SubscriptionView | None     # None: no subscription
    plan_features: Mapping[str, Any] | None   # None: no plan on the subscription
    loaded_at: float = field(compare=False)
    # Filled on first use (jurisdiction languages) by replacing the entry.
    languages: tuple[str, ...] | None = None

    def tenant_block_reason(self) -> str | None:
        from app.services.subscription_service import tenant_block_reason

        return tenant_block_reason(self.tenant)

    def subscription_block_reason(self) -> str | None:
        """Evaluated on every use (trial and grace end dates move with the
        calendar, not with the cache)."""
        from app.services.subscription_service import subscription_block_reason

        return subscription_block_reason(self.subscription)

    def plan_features_dict(self) -> dict | None:
        """A private plain copy of the plan features (callers may mutate
        it), or None when the subscription grants no service or the plan
        has no features: ``whatsapp_bot._load_plan_features``' answer."""
        if self.subscription_block_reason() is not None or not self.plan_features:
            return None
        return thaw(self.plan_features)

    def serves_whatsapp(self) -> bool:
        """``gates.tenant_serves_whatsapp``: school row OK, subscription
        grants access, plan and school both have WhatsApp on."""
        from app.services.whatsapp_bot import BotMode, resolve_bot_mode

        if self.tenant is None or self.tenant_block_reason():
            return False
        if self.subscription_block_reason():
            return False
        features = thaw(self.plan_features) if self.plan_features else {}
        return resolve_bot_mode(self.tenant, features) is not BotMode.OFF


class _Cache:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self._entries: OrderedDict[uuid.UUID, TenantSnapshot] = OrderedDict()
        self.loads = 0

    def get(self, tenant_id: uuid.UUID) -> TenantSnapshot | None:
        snap = self._entries.get(tenant_id)
        if snap is None:
            return None
        if self.clock() - snap.loaded_at >= TTL_S:
            del self._entries[tenant_id]
            return None
        self._entries.move_to_end(tenant_id)
        return snap

    def put(self, snap: TenantSnapshot) -> None:
        self._entries[snap.tenant_id] = snap
        self._entries.move_to_end(snap.tenant_id)
        while len(self._entries) > MAX_ENTRIES:
            self._entries.popitem(last=False)

    def clear(self, tenant_id: uuid.UUID | None = None) -> None:
        if tenant_id is None:
            self._entries.clear()
        else:
            self._entries.pop(tenant_id, None)

    def __len__(self) -> int:
        return len(self._entries)


_cache = _Cache()


def clear(tenant_id: uuid.UUID | None = None) -> None:
    """Forget one school's snapshot (or all). Tests, and any in-process
    change that must take effect before the TTL."""
    _cache.clear(tenant_id)


async def _load(session: AsyncSession, tenant_id: uuid.UUID) -> TenantSnapshot:
    """School row, its latest subscription and that plan's features in
    one statement (the subscription query used to re-load the school
    through its relationship, then the plan)."""
    from app.models import SubscriptionPlan, Tenant, TenantSubscription

    sub = (
        select(TenantSubscription.status, TenantSubscription.trial_end,
               TenantSubscription.grace_period_end, TenantSubscription.plan_id)
        .where(TenantSubscription.tenant_id == Tenant.id)
        .order_by(TenantSubscription.created_at.desc())
        .limit(1)
        .lateral("sub")
    )
    row = (await session.execute(
        select(Tenant.id, Tenant.is_active, Tenant.deleted_at, Tenant.settings,
               sub.c.status, sub.c.trial_end, sub.c.grace_period_end, sub.c.plan_id,
               SubscriptionPlan.id.label("plan_row"), SubscriptionPlan.features)
        .select_from(Tenant)
        .outerjoin(sub, true())
        .outerjoin(SubscriptionPlan, SubscriptionPlan.id == sub.c.plan_id)
        .where(Tenant.id == tenant_id)
    )).first()
    _cache.loads += 1
    now = _cache.clock()
    if row is None:
        return TenantSnapshot(tenant_id, None, None, None, loaded_at=now)
    tenant = TenantView(id=row.id, is_active=bool(row.is_active), deleted_at=row.deleted_at,
                        settings=freeze(row.settings or {}))
    subscription = None
    if row.status is not None or row.plan_id is not None:
        subscription = SubscriptionView(row.status, row.trial_end, row.grace_period_end)
    features = freeze(row.features) if row.plan_row is not None and row.features else None
    return TenantSnapshot(tenant_id, tenant, subscription, features, loaded_at=now)


async def get(session: AsyncSession, tenant_id: uuid.UUID) -> TenantSnapshot:
    """The school's snapshot: cached (≤ ``TTL_S`` old) or loaded now.
    Database errors propagate (callers treat them as transient, never as
    "blocked"). Only a snapshot that grants WhatsApp service is kept."""
    snap = _cache.get(tenant_id)
    if snap is not None:
        return snap
    snap = await _load(session, tenant_id)
    if snap.serves_whatsapp():
        _cache.put(snap)
    return snap


def cached(tenant_id: uuid.UUID | None) -> TenantSnapshot | None:
    """The school's live cached snapshot, if any (no database access)."""
    return _cache.get(tenant_id) if tenant_id is not None else None


async def languages(session: AsyncSession, tenant) -> tuple[str, ...]:
    """``jurisdiction_service.tenant_languages`` for the turn's school,
    kept with the school's cached snapshot (it reads the platform
    defaults); computed every time for a school with no snapshot."""
    from app.services.jurisdiction_service import tenant_languages

    snap = cached(getattr(tenant, "id", None))
    if snap is not None and snap.languages is not None:
        return snap.languages
    langs = tuple(await tenant_languages(session, tenant))
    if snap is not None and _cache.get(snap.tenant_id) is snap:
        # Same entry, same expiry (loaded_at is kept).
        _cache.put(replace(snap, languages=langs))
    return langs
