"""The current request's school (Tenant) without reading it again.

``TenantMiddleware`` loads the Tenant for every web page (its own short
session) and leaves it on ``request.state.tenant``. Pages used to read it
again with ``db.get(Tenant, ...)``, often several times. ``current_tenant``
attaches the middleware's copy to the page's session instead
(``merge(load=False)``: no SQL), so it and every later ``db.get(Tenant, id)``
on that session are answered from the identity map.

Use it for READ-ONLY needs (features, settings, name, timezone). Code that
writes tenant settings keeps ``db.get`` (or a locking read) so it saves
against a fresh row.
"""

from __future__ import annotations

import logging

from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.util import identity_key

from app.models.tenant import Tenant
from app.utils.tenant_context import get_tenant_id_or_none

logger = logging.getLogger(__name__)

_PIN = "classup_current_tenant"


def _usable(candidate: object, tenant_id) -> bool:
    """A detached, fully loaded Tenant for exactly this request's tenant."""
    if not isinstance(candidate, Tenant):
        return False
    state = inspect(candidate)
    if state.identity is None or state.identity[0] != tenant_id:
        if state.identity is not None:
            # Never hand one school's record to another school's request.
            logger.warning(
                "request.state.tenant %s does not match the request tenant %s; ignored",
                state.identity[0], tenant_id,
            )
        return False
    # Pending changes or expired columns would need SQL (or be lost).
    return not state.modified and not state.expired_attributes


async def current_tenant(request, db: AsyncSession) -> Tenant | None:
    """The request's Tenant attached to ``db``; reads it only if the
    middleware didn't load it (API routes) or its copy can't be used."""
    tenant_id = get_tenant_id_or_none()
    if tenant_id is None:
        return None

    # Already in this session (an earlier call or db.get): reuse it,
    # reloading it first if a rollback / expire_all left it expired.
    existing = db.sync_session.identity_map.get(identity_key(Tenant, tenant_id))
    if existing is not None:
        if inspect(existing).expired_attributes:
            await db.refresh(existing)
        db.info[_PIN] = existing
        return existing

    state = getattr(request, "state", None) if request is not None else None
    loaded = getattr(state, "tenant", None) if state is not None else None
    if loaded is not None and _usable(loaded, tenant_id):
        tenant = await db.merge(loaded, load=False)
    else:
        tenant = await db.get(Tenant, tenant_id)
    # The identity map holds objects weakly: pin the tenant for the life of
    # the session so later db.get(Tenant, id) calls keep finding it.
    if tenant is not None:
        db.info[_PIN] = tenant
    return tenant
