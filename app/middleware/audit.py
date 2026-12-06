"""Audit middleware — records state-changing user actions per the
configured audit level. Reads (GET / HEAD / OPTIONS) are never audited.

Runs after the auth middleware so tenant_id / user_id / role context is
already set. Writes an AuditLog row for each qualifying request, after the
response has been sent.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Callable

from fastapi import Request, Response
from starlette.background import BackgroundTask, BackgroundTasks
from starlette.middleware.base import BaseHTTPMiddleware

from app.models import AuditLevel
from app.utils.tenant_context import (
    get_current_user_id_or_none,
    get_current_user_role,
    get_tenant_id_or_none,
)

logger = logging.getLogger(__name__)

# Paths we never audit (too noisy / static / healthchecks)
NEVER_AUDIT_EXACT = {
    "/health",
    "/health/ready",
    "/favicon.ico",
    "/robots.txt",
}
NEVER_AUDIT_PREFIXES = (
    "/static/",
    "/favicon",
    # Polling endpoints used by the audit viewer itself — would cause recursion
    # of events-for-loading-events.
    "/api/v1/admin/audit-events",
    "/api/v1/admin/online-users",
)

# Auth endpoints always audited at MINIMAL
AUTH_PATHS = {
    "/api/v1/auth/login",
    "/api/v1/auth/login/mfa",
    "/api/v1/auth/logout",
    "/api/v1/auth/logout-all",
    "/login/mfa",
    "/api/v1/auth/register",
    "/api/v1/auth/forgot-password",
    "/api/v1/auth/reset-password",
    "/api/v1/auth/me/password",
    "/login",
    "/logout",
    "/register",
    "/register/teacher",
    "/forgot-password",
    "/reset-password",
    "/register/join",
    "/register/join/password",
    "/switch-school",
    "/api/v1/auth/switch-school",
}

# Writes whose SUCCESS the service records itself, with the right school,
# user and details (school_join_service: auth.join_school /
# auth.switch_school). The middleware still records their failures.
SELF_AUDITED_ON_SUCCESS = {
    "/register/join",
    "/register/join/password",
    "/switch-school",
    "/api/v1/auth/switch-school",
}

WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

# Safe methods never change data, so they are never audited, at any level
# (owner decision 2026-12-05: "only log actions that change the state of
# the data"). That includes page views of the auth screens and reads
# refused with 401/403.
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}

# The one GET that changes state: signing out revokes the refresh token.
# It stays audited, like the API's POST /auth/logout.
STATE_CHANGING_GETS = {"/logout"}


def is_prefetch_request(headers) -> bool:
    """True for browser speculative fetches (Speculation Rules / <link
    rel=prefetch>). Chrome sends ``Sec-Purpose: prefetch`` (optionally
    ``;prerender``); older engines send ``Purpose: prefetch``."""
    for name in ("sec-purpose", "purpose"):
        value = headers.get(name)
        if value and "prefetch" in value.lower():
            return True
    return False


def prefetch_declined_response() -> Response:
    """Answer a prefetch of a side-effecting GET without running it.

    Browsers discard a prefetch that comes back non-2xx and fetch the page
    normally when the user actually navigates, so the side effect (marking
    messages read, logging out, recording an RSVP) only happens on a real
    visit. ``no-store`` keeps it out of every cache.
    """
    return Response(
        status_code=503,
        headers={"Cache-Control": "no-store", "Retry-After": "0"},
    )


@dataclass(slots=True)
class _AuditSnapshot:
    """Everything the post-response audit writer needs, captured while the
    request context (contextvars, request.state) is still populated."""

    path: str
    method: str
    status_code: int
    user_id: uuid.UUID | None
    tenant_id: uuid.UUID | None
    role: str | None
    ip: str | None
    user_agent: str | None
    query: str | None
    tenant_name: str | None


class AuditMiddleware(BaseHTTPMiddleware):
    """Write an audit event for each qualifying request.

    The row is written in a background task that runs after the response
    has been sent (owner decision 6): a crash at that instant can lose one
    row, but no request waits on audit I/O any more.
    """

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        path = request.url.path
        method = request.method

        # Pre-filter obvious no-ops before doing any DB work. Prefetches are
        # speculative — the user hasn't navigated — so they are never audited;
        # nor are reads, which change nothing.
        if (
            path in NEVER_AUDIT_EXACT
            or any(path.startswith(p) for p in NEVER_AUDIT_PREFIXES)
            or is_prefetch_request(request.headers)
            or (method in SAFE_METHODS and path not in STATE_CHANGING_GETS)
        ):
            return await call_next(request)

        # Financial writes record their own row, with before/after
        # (app/services/finance_audit.py). On success that row stands for
        # the request and this generic one is skipped; failures (and a
        # write whose own row could not be written) still get this row.
        from app.services import finance_audit

        marker, token = finance_audit.start_request()
        try:
            response = await call_next(request)
        finally:
            finance_audit.end_request(token)

        ok = getattr(response, "status_code", 500) < 400
        if ok and (path in SELF_AUDITED_ON_SUCCESS or finance_audit.wrote_row(marker)):
            return response

        try:
            snapshot = self._snapshot(request, response, path, method)
            _add_background(response, self._record_safely, snapshot)
        except Exception:
            # Audit must never break the response
            logger.exception("Audit middleware failed to schedule event")

        return response

    def _snapshot(
        self, request: Request, response: Response, path: str, method: str
    ) -> _AuditSnapshot:
        try:
            tenant_name = getattr(getattr(request.state, "tenant", None), "name", None)
        except Exception:  # detached/expired row — look it up later instead
            tenant_name = None
        return _AuditSnapshot(
            path=path,
            method=method,
            status_code=getattr(response, "status_code", 0),
            user_id=get_current_user_id_or_none(),
            tenant_id=get_tenant_id_or_none(),
            role=get_current_user_role(),
            ip=self._client_ip(request),
            user_agent=request.headers.get("user-agent"),
            query=str(request.url.query) if request.url.query else None,
            tenant_name=tenant_name,
        )

    async def _record_safely(self, snap: _AuditSnapshot) -> None:
        try:
            await self._maybe_audit(snap)
        except Exception:
            # Audit must never break anything — it runs after the response.
            logger.exception("Audit middleware failed to record event")

    @staticmethod
    def should_log(config: dict, path: str, method: str, status_code: int) -> bool:
        """Apply the configured audit level to one request.

        Only state-changing requests are logged: GET / HEAD / OPTIONS are
        skipped whatever the level (signing out is the one exception, see
        ``STATE_CHANGING_GETS``). Levels:

        * MINIMAL: auth actions, permission denials and admin writes.
        * STANDARD: every write. The retired VERBOSE level used to add
          reads; a stored VERBOSE now behaves as STANDARD.
        """
        if not config.get("enabled", True):
            return False

        if method in SAFE_METHODS and path not in STATE_CHANGING_GETS:
            return False

        level = config.get("level", AuditLevel.STANDARD.value)

        is_auth_event = path in AUTH_PATHS
        is_admin_path = path.startswith("/api/v1/admin") or path.startswith("/admin")
        is_permission_denied = status_code in {401, 402, 403, 429}
        is_write = method in WRITE_METHODS

        # MINIMAL: auth + permission-denied + all super admin writes
        if is_auth_event or is_permission_denied:
            return True
        if is_admin_path and is_write:
            return True

        if level in (AuditLevel.STANDARD.value, AuditLevel.VERBOSE.value) and is_write:
            return True

        return False

    async def _maybe_audit(self, snap: _AuditSnapshot) -> None:
        """Decide whether to log this request and, if so, do it."""
        # Lazy imports to avoid circular dependencies at app boot
        from app.database import get_db_context
        from app.services.audit_service import get_audit_service

        service = get_audit_service()

        # Cached for 60 s; opens a session only on a cache miss.
        config = await service.get_config_cached()

        if not self.should_log(config, snap.path, snap.method, snap.status_code):
            return

        is_auth_event = snap.path in AUTH_PATHS
        action = self._action_for(snap.path, snap.method, snap.status_code, is_auth_event)

        details: dict = {}
        if snap.query:
            details["query"] = snap.query[:500]

        # One session: denormalised name lookups (best-effort) + the write.
        # Scoped to the request's school; requests with no school (sign-in
        # attempts, super admin) write a platform-level row.
        from app.utils.rls import account_scope

        with account_scope(snap.tenant_id, "audit: platform-level audit row"):
            await self._write(db_factory=get_db_context, service=service, snap=snap,
                              action=action, details=details)

    async def _write(self, db_factory, service, snap: _AuditSnapshot, action, details) -> None:
        async with db_factory() as db:
            user_email = user_name = None
            tenant_name = snap.tenant_name
            try:
                from app.models import Tenant, User

                if snap.user_id:
                    u = await db.get(User, snap.user_id)
                    if u:
                        user_email = u.email
                        user_name = f"{u.first_name} {u.last_name}".strip()
                if snap.tenant_id and tenant_name is None:
                    t = await db.get(Tenant, snap.tenant_id)
                    if t:
                        tenant_name = t.name
            except Exception:
                logger.debug("Audit: failed to load user/tenant for context", exc_info=True)
                await db.rollback()

            await service.log_event(
                db,
                action=action,
                user_id=snap.user_id,
                user_email=user_email,
                user_name=user_name,
                user_role=snap.role,
                tenant_id=snap.tenant_id,
                tenant_name=tenant_name,
                method=snap.method,
                path=snap.path[:500],
                status_code=snap.status_code,
                ip_address=snap.ip,
                user_agent=snap.user_agent,
                details=details or None,
            )
            await db.commit()

    @staticmethod
    def _client_ip(request: Request) -> str | None:
        # Trust X-Forwarded-For first (Railway proxies)
        xff = request.headers.get("x-forwarded-for")
        if xff:
            return xff.split(",")[0].strip()[:45]
        if request.client:
            return request.client.host[:45]
        return None

    @staticmethod
    def _action_for(path: str, method: str, status: int, is_auth: bool) -> str:
        """Produce a short, normalised action key from method + path."""
        if is_auth:
            if "switch-school" in path:
                return "auth.switch_school.failed" if status >= 400 else "auth.switch_school"
            if path.startswith("/register/join"):
                return "auth.join_school.failed" if status >= 400 else "auth.join_school"
            if "login" in path:
                return "auth.login.failed" if status >= 400 else "auth.login"
            if "logout" in path:
                return "auth.logout"
            if "register" in path:
                return "auth.register"
            if "forgot-password" in path:
                return "auth.forgot_password"
            if "reset-password" in path:
                return "auth.reset_password"
            if "/me/password" in path:
                return "auth.change_password"

        # Map /api/v1/students/{id}/edit -> students, /api/v1/admin/tenants -> admin.tenants
        segments = [s for s in path.strip("/").split("/") if s and s not in ("api", "v1")]
        if not segments:
            segments = ["root"]
        # Replace UUID-like segments with ":id"
        cleaned = []
        import re
        uuid_re = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
        for s in segments:
            if uuid_re.match(s):
                cleaned.append(":id")
                break  # don't go past the first ID
            else:
                cleaned.append(s.replace("-", "_"))

        verb_map = {
            "GET": "view",
            "POST": "create",
            "PUT": "update",
            "PATCH": "update",
            "DELETE": "delete",
        }
        verb = verb_map.get(method, method.lower())
        base = ".".join(cleaned[:3])
        suffix = "" if status < 400 else ".denied"
        return f"{base}.{verb}{suffix}"[:80]


def _add_background(response: Response, func, *args) -> None:
    """Run ``func(*args)`` after ``response`` is sent, keeping any background
    work the response already carries."""
    task = BackgroundTask(func, *args)
    existing = getattr(response, "background", None)
    if existing is None:
        response.background = task
    else:
        tasks = BackgroundTasks()
        tasks.tasks.append(existing)
        tasks.tasks.append(task)
        response.background = tasks
