"""Subscription enforcement middleware.

Checks if a tenant's subscription is active and redirects/blocks
if it's expired, suspended, or past due.

Speed notes:
- The subscription row is normally loaded by ``TenantMiddleware`` in the
  same DB session as the Tenant, and the verdict is left on
  ``request.state.subscription_active``. This middleware only opens its own
  session when that verdict is missing (e.g. an app built without
  TenantMiddleware).
- Only an "access granted" verdict is cached, in-process, for
  ``ACTIVE_CACHE_TTL_SECONDS`` per tenant. A blocked verdict is never cached,
  so a payment / reactivation unlocks the app on the very next request.
- Any ORM write to a ``TenantSubscription`` row in this process drops that
  tenant's cached verdict (on flush and again on commit), so a suspension
  or cancellation made here blocks on the next request too. Writes made in
  another process (a second Uvicorn worker, the arq worker) are picked up
  within the TTL.
"""

import logging
import time
import uuid
from typing import Callable

from fastapi import Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from starlette.middleware.base import BaseHTTPMiddleware

from app.utils.tenant_context import get_tenant_id_or_none, get_current_user_role

logger = logging.getLogger(__name__)

ACTIVE_CACHE_TTL_SECONDS = 60.0

# tenant_id -> monotonic expiry of a cached "access granted" verdict
_active_cache: dict[uuid.UUID, float] = {}

# Paths that bypass subscription checks
EXEMPT_PATHS = {
    "/",
    "/login",
    "/register",
    "/logout",
    "/forgot-password",
    "/reset-password",
    "/profile",
    "/health",
    "/health/ready",
    "/subscription",
    "/api/docs",
    "/api/redoc",
    "/api/openapi.json",
    "/api/v1/auth/login",
    "/api/v1/auth/register",
    "/api/v1/auth/logout",
    "/api/v1/auth/logout-all",
    "/api/v1/auth/refresh",
    "/login/mfa",
    "/api/v1/auth/login/mfa",
    "/api/v1/auth/forgot-password",
    "/api/v1/auth/reset-password",
    "/api/v1/invitations/verify",
    "/api/v1/whatsapp/webhook",
    "/api/v1/paystack/webhook",
    "/unsubscribe",
}

EXEMPT_PREFIXES = (
    "/static/",
    "/favicon",
    "/admin",           # Super admin pages always accessible
    "/api/v1/admin",    # Super admin API always accessible
    "/api/v1/auth/me",  # Profile + change-password — always accessible
    "/api/v1/subscription",  # Subscription management endpoints
    "/api/v1/plans",    # Public plans listing
    "/api/v1/paystack", # Paystack webhooks
    "/help",            # User guides — always accessible
    "/design-showcase", # Design prototypes — always accessible
)


# ---------------------------------------------------------------------------
# "Access granted" cache
# ---------------------------------------------------------------------------


def cached_access_granted(tenant_id: uuid.UUID) -> bool:
    """True if a recent check granted access to this tenant."""
    expires = _active_cache.get(tenant_id)
    if expires is None:
        return False
    if expires <= time.monotonic():
        _active_cache.pop(tenant_id, None)
        return False
    return True


def remember_access_granted(tenant_id: uuid.UUID) -> None:
    _active_cache[tenant_id] = time.monotonic() + ACTIVE_CACHE_TTL_SECONDS


def invalidate_subscription_cache(tenant_id: uuid.UUID | None = None) -> None:
    """Forget the cached verdict for one tenant, or for all tenants."""
    if tenant_id is None:
        _active_cache.clear()
    else:
        _active_cache.pop(tenant_id, None)


_PENDING_KEY = "classup_subscription_tenants_touched"


def _on_after_flush(session: Session, flush_context) -> None:
    from app.models.subscription import TenantSubscription

    touched = session.info.setdefault(_PENDING_KEY, set())
    for obj in (*session.new, *session.dirty, *session.deleted):
        if isinstance(obj, TenantSubscription) and obj.tenant_id is not None:
            touched.add(obj.tenant_id)
            invalidate_subscription_cache(obj.tenant_id)


def _on_after_commit(session: Session) -> None:
    # Drop again after commit: a request that ran between our flush and our
    # commit could have re-cached the old (still committed) "active" row.
    for tenant_id in session.info.pop(_PENDING_KEY, set()):
        invalidate_subscription_cache(tenant_id)


def _on_after_rollback(session: Session) -> None:
    session.info.pop(_PENDING_KEY, None)


def _on_orm_execute(orm_execute_state) -> None:
    # Bulk ``update(TenantSubscription)`` / ``delete(...)`` statements skip
    # the flush hooks; we can't tell which tenants they hit, so drop all.
    if not (orm_execute_state.is_update or orm_execute_state.is_delete):
        return
    try:
        from app.models.subscription import TenantSubscription

        mapper = orm_execute_state.bind_mapper
        if mapper is not None and mapper.class_ is TenantSubscription:
            invalidate_subscription_cache()
    except Exception:  # pragma: no cover - never break a write over a cache
        invalidate_subscription_cache()


if not event.contains(Session, "after_flush", _on_after_flush):
    event.listen(Session, "after_flush", _on_after_flush)
    event.listen(Session, "after_commit", _on_after_commit)
    event.listen(Session, "after_rollback", _on_after_rollback)
    event.listen(Session, "do_orm_execute", _on_orm_execute)


# ---------------------------------------------------------------------------
# The check itself
# ---------------------------------------------------------------------------


def needs_subscription_check(path: str) -> bool:
    """Whether this path, for the current user, is subject to the gate."""
    if path in EXEMPT_PATHS or any(path.startswith(p) for p in EXEMPT_PREFIXES):
        return False
    role = get_current_user_role()
    tenant_id = get_tenant_id_or_none()
    return bool(tenant_id and role and role != "SUPER_ADMIN")


async def evaluate_subscription(db: AsyncSession, tenant_id: uuid.UUID) -> bool:
    """Load the tenant's subscription once and decide whether to let it in.

    Fails open (returns True, uncached) if the lookup or the trial
    auto-enrolment errors, matching the previous behaviour.
    """
    if cached_access_granted(tenant_id):
        return True

    from app.services.subscription_service import get_subscription_service

    service = get_subscription_service()
    try:
        sub = await service.get_tenant_subscription(db, tenant_id)
        # No subscription record → auto-enroll in free trial
        if sub is None:
            try:
                sub = await service.auto_enroll_trial(db, tenant_id)
                await db.commit()
            except Exception:
                logger.exception("Failed to auto-enroll tenant in trial")
                await db.rollback()
                return True
        granted = service.subscription_grants_access(sub)
    except Exception:
        # If we can't check, let the request through (fail open)
        logger.exception("Failed to check subscription status")
        return True

    if granted:
        remember_access_granted(tenant_id)
    return granted


class SubscriptionMiddleware(BaseHTTPMiddleware):
    """Middleware that enforces active subscription for tenant-scoped requests."""

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        path = request.url.path

        if not needs_subscription_check(path):
            return await call_next(request)

        tenant_id = get_tenant_id_or_none()

        # Verdict computed by TenantMiddleware in its shared session.
        is_active = getattr(request.state, "subscription_active", None)
        if is_active is None:
            from app.database import get_db_context

            try:
                async with get_db_context() as db:
                    is_active = await evaluate_subscription(db, tenant_id)
            except Exception:
                logger.exception("Failed to check subscription status")
                is_active = True

        if is_active:
            return await call_next(request)

        # Subscription not active — block access
        if path.startswith("/api/"):
            return JSONResponse(
                status_code=402,
                content={
                    "status": "error",
                    "message": "Your subscription is inactive. Please update your payment method.",
                    "data": {"redirect_url": "/subscription"},
                },
            )
        else:
            # Web request — redirect to subscription page
            return RedirectResponse(url="/subscription", status_code=302)


