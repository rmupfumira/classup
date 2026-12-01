"""Postgres row-level security plumbing (F-08, defence in depth).

The app still filters every query by ``tenant_id`` by hand. RLS is the
backstop for the query that forgets: migration ``20261202_000101`` puts a
``tenant_isolation`` policy on every table with a ``tenant_id`` column (and
on ``tenants`` keyed on ``id``):

    current_setting('app.bypass_rls', true) = 'on'
    OR tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid

With ``DB_RLS_ENFORCE=true`` a cursor hook sets both values with
``set_config(..., true)`` (transaction-local, like ``SET LOCAL``) before the
first statement of every transaction, and again whenever the context
changes inside a transaction:

* ``app.tenant_id`` — the tenant contextvar (``tenant_context``), set by
  AuthMiddleware for requests and by ``for_each_tenant`` for jobs.
  No tenant means ``''``, which matches no row: fail closed.
* ``app.bypass_rls`` — ``'on'`` only while

  - the request is a SUPER_ADMIN's (the platform console is cross-tenant
    by design), or
  - code is inside ``with rls_bypass("<reason>"):``. That is the one
    named, greppable, logged door for the few paths that must look across
    schools before a tenant is known (login by email, invitation codes,
    webhooks, signed links, job fan-out). ``tests/test_rls.py`` pins the
    full list of call sites, so a new one needs a reviewed test change.

Policies only bind a role that is neither the table owner nor a superuser
(nor BYPASSRLS), so nothing changes until the app connects as the
restricted ``classup_app`` role — see ``docs/deploy-checklist.md``.
"""

from __future__ import annotations

import contextvars
import logging
import uuid
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import event
from sqlalchemy.engine import Engine

logger = logging.getLogger(__name__)

_bypass_reason: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "rls_bypass_reason", default=None
)

# Key in Connection.info holding the (tenant, bypass) pair already applied
# in the current transaction.
_APPLIED = "classup_rls_applied"


def enforcement_enabled() -> bool:
    from app.config import settings

    return bool(getattr(settings, "db_rls_enforce", False))


@contextmanager
def rls_bypass(reason: str) -> Iterator[None]:
    """Let the statements inside the block see every tenant's rows.

    Only for lookups that must resolve *which* tenant before one is known
    (or that are cross-tenant by design). Resolve, leave the block, and do
    the rest inside ``tenant_scope(tid)``. Changes the setting from the next
    statement on, even mid-transaction; flush pending writes inside the
    block if they need it. Call sites are pinned in tests/test_rls.py.
    """
    if not reason or not reason.strip():
        raise ValueError("rls_bypass needs a reason")
    token = _bypass_reason.set(reason)
    if enforcement_enabled():
        logger.debug("RLS bypass: %s", reason)
    try:
        yield
    finally:
        _bypass_reason.reset(token)


@contextmanager
def without_bypass() -> Iterator[None]:
    """Switch an enclosing ``rls_bypass`` off for the block (e.g. run the
    WhatsApp bot for a resolved parent inside the bypassed pipeline)."""
    token = _bypass_reason.set(None)
    try:
        yield
    finally:
        _bypass_reason.reset(token)


@contextmanager
def tenant_scope(tenant_id: uuid.UUID | None) -> Iterator[None]:
    """Run the block as ``tenant_id`` (tenant contextvar, so services and
    RLS both see it), restoring the previous tenant afterwards.

    The usual follow-up to an ``rls_bypass`` lookup: once an invitation
    code, webhook or signed link has told us which school this is, do
    the rest of the work scoped to it.
    """
    from app.utils.tenant_context import _tenant_id

    token = _tenant_id.set(tenant_id)
    try:
        yield
    finally:
        _tenant_id.reset(token)


@contextmanager
def account_scope(tenant_id: uuid.UUID | None, reason: str) -> Iterator[None]:
    """Work on one user's own row(s): scoped to their school, or — for a
    super admin, whose row has no tenant — an ``rls_bypass(reason)``."""
    if tenant_id is not None:
        with tenant_scope(tenant_id):
            yield
    else:
        with tenant_scope(None), rls_bypass(reason):
            yield


def current_bypass_reason() -> str | None:
    """Why RLS is bypassed right now (None when it is not)."""
    reason = _bypass_reason.get()
    if reason:
        return reason
    from app.utils.tenant_context import get_current_user_role

    if get_current_user_role() == "SUPER_ADMIN":
        return "super_admin"
    return None


def desired_state() -> tuple[str, str]:
    """The (app.tenant_id, app.bypass_rls) values for the current context."""
    from app.utils.tenant_context import get_tenant_id_or_none

    tid = get_tenant_id_or_none()
    tenant = str(uuid.UUID(str(tid))) if tid else ""
    return tenant, ("on" if current_bypass_reason() else "off")


def set_config_sql(tenant: str, bypass: str) -> str:
    # Both values are generated here (a canonical UUID string and on/off),
    # never user input, so inlining them is safe and saves a bind.
    if tenant:
        tenant = str(uuid.UUID(tenant))
    if bypass not in ("on", "off"):
        raise ValueError(bypass)
    return (
        f"SELECT set_config('app.tenant_id', '{tenant}', true), "
        f"set_config('app.bypass_rls', '{bypass}', true)"
    )


def _before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
    if not enforcement_enabled():
        return
    state = desired_state()
    if conn.info.get(_APPLIED) == state:
        return
    # A separate DBAPI cursor on the same connection, so the statement's
    # own cursor (maybe server-side) is untouched. Same transaction: the
    # asyncpg adapter has one per connection.
    aux = conn.connection.cursor()
    try:
        aux.execute(set_config_sql(*state))
    finally:
        aux.close()
    conn.info[_APPLIED] = state


def _forget(conn, *args) -> None:
    conn.info.pop(_APPLIED, None)


async def role_status(engine) -> dict:
    """Whether the connected role is bound by the policies."""
    from sqlalchemy import text

    async with engine.connect() as conn:
        row = (await conn.execute(text(
            "SELECT current_user AS role, r.rolsuper, r.rolbypassrls, "
            "pg_get_userbyid(c.relowner) = current_user AS owns_tables "
            "FROM pg_roles r, pg_class c "
            "WHERE r.rolname = current_user AND c.oid = 'public.students'::regclass"
        ))).mappings().first()
    bound = not (row["rolsuper"] or row["rolbypassrls"] or row["owns_tables"])
    return {"role": row["role"], "bound_by_rls": bound, "enforce": enforcement_enabled()}


async def log_role_status(engine) -> dict:
    status = await role_status(engine)
    if status["enforce"] and not status["bound_by_rls"]:
        logger.warning(
            "DB_RLS_ENFORCE is on but role %s is the table owner, a superuser or "
            "BYPASSRLS, so row-level security is not applied. Connect as the "
            "classup_app role (docs/deploy-checklist.md).", status["role"],
        )
    elif not status["enforce"] and status["bound_by_rls"]:
        logger.error(
            "Role %s is bound by row-level security but DB_RLS_ENFORCE is off: "
            "every tenant table will look empty. Set DB_RLS_ENFORCE=true.",
            status["role"],
        )
    else:
        logger.info("Row-level security: role=%s enforce=%s bound=%s",
                    status["role"], status["enforce"], status["bound_by_rls"])
    return status


_installed: set[int] = set()


def install(engine) -> None:
    """Attach the hooks to an (async or sync) engine. Idempotent."""
    sync_engine: Engine = getattr(engine, "sync_engine", engine)
    if id(sync_engine) in _installed:
        return
    event.listen(sync_engine, "before_cursor_execute", _before_cursor_execute)
    # set_config(..., true) lives for one transaction (and a rolled-back
    # savepoint undoes it), so forget what was applied at each boundary.
    for name in ("begin", "commit", "rollback", "rollback_savepoint"):
        event.listen(sync_engine, name, _forget)
    _installed.add(id(sync_engine))
