"""Background jobs: one place to declare scheduled and queued work.

Adding a job
------------
Scheduled (runs on the worker's clock)::

    @scheduled("billing_overdue", hour={4}, minute={0},
               description="Mark overdue invoices, send reminders")
    async def billing_overdue(ctx) -> dict:
        return await for_each_tenant("billing_overdue", _one_school,
                                     feature="billing")

Queued (fire-and-forget from a request)::

    @background("send_report_pdf")
    async def send_report_pdf(ctx, report_id: str) -> None: ...

    await enqueue("send_report_pdf", report_id=str(report.id))

``app.worker.WorkerSettings`` picks up everything registered here, so a new
job needs no worker changes. ``enqueue`` falls back to running the job in
this process when there is no Redis/worker, so callers never need to care.

Running one by hand (also how to test a job on staging)::

    python -m app.jobs list
    python -m app.jobs run event_reminders

Rules for job functions
-----------------------
* Take ``ctx`` (arq's context dict; ``{}`` when run inline) first.
* Be idempotent: the worker may retry, and the page-load safety nets
  (dashboard year end, /events reminders, /billing overdue) can run the
  same work. Guard with "already done" columns, as the existing jobs do.
* Work per school through ``for_each_tenant`` so tenant context is set and
  one school's failure never stops the rest.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

JobFunc = Callable[..., Awaitable[Any]]


@dataclass(frozen=True)
class Job:
    name: str
    func: JobFunc
    description: str = ""
    # arq cron fields (sets of ints); None = every value. Only for scheduled jobs.
    hour: set[int] | None = None
    minute: set[int] | None = None
    scheduled: bool = False
    timeout: int = 300
    extra: dict = field(default_factory=dict)


_REGISTRY: dict[str, Job] = {}


def _register(job: Job) -> None:
    existing = _REGISTRY.get(job.name)
    if existing is not None and existing.func is not job.func:
        raise ValueError(f"Job {job.name!r} is already registered")
    _REGISTRY[job.name] = job


def scheduled(
    name: str,
    *,
    hour: set[int] | None = None,
    minute: set[int] | None = None,
    description: str = "",
    timeout: int = 300,
) -> Callable[[JobFunc], JobFunc]:
    """Register a periodic job. Times are the worker's clock (UTC on Railway)."""
    if minute is None:
        raise ValueError("Scheduled jobs need explicit minutes (e.g. minute={0})")

    def deco(func: JobFunc) -> JobFunc:
        _register(Job(name, func, description, hour=hour, minute=minute,
                      scheduled=True, timeout=timeout))
        return func

    return deco


def background(name: str, *, description: str = "", timeout: int = 300) -> Callable[[JobFunc], JobFunc]:
    """Register a job that requests can queue with ``enqueue``."""

    def deco(func: JobFunc) -> JobFunc:
        _register(Job(name, func, description, timeout=timeout))
        return func

    return deco


def all_jobs() -> list[Job]:
    _load_definitions()
    return list(_REGISTRY.values())


def get_job(name: str) -> Job:
    _load_definitions()
    try:
        return _REGISTRY[name]
    except KeyError:
        raise KeyError(f"Unknown job {name!r}; known: {', '.join(sorted(_REGISTRY))}") from None


def _load_definitions() -> None:
    # Job definitions live in app.job_definitions so importing this module
    # (e.g. from a service) never drags in every service.
    import app.job_definitions  # noqa: F401


# ---------------------------------------------------------------------------
# Per-school helper
# ---------------------------------------------------------------------------

async def for_each_tenant(
    job_name: str,
    fn: Callable[..., Awaitable[Any]],
    *,
    feature: str | None = None,
    session_factory=None,
) -> dict[str, Any]:
    """Run ``fn(db, tenant_id)`` once per active school, each in its own
    session and transaction, with tenant context set (no user).

    ``feature`` limits it to schools with ``settings.features[feature]`` on,
    the same flag ``require_feature`` checks. A school that raises is
    rolled back, logged and reported as ``"failed"``; the rest still run.
    Returns ``{tenant_id: fn's result or "failed"}`` for schools where
    ``fn`` returned something truthy or failed.
    """
    from sqlalchemy import select

    from app.database import async_session_factory
    from app.models import Tenant
    from app.utils.tenant_context import _current_user_id, _current_user_role, _tenant_id

    factory = session_factory or async_session_factory
    async with factory() as db:
        query = select(Tenant.id).where(Tenant.is_active.is_(True), Tenant.deleted_at.is_(None))
        if feature:
            query = query.where(Tenant.settings["features"][feature].astext == "true")
        tenant_ids: list[uuid.UUID] = list((await db.execute(query)).scalars().all())

    results: dict[str, Any] = {}
    for tenant_id in tenant_ids:
        tokens = (_tenant_id.set(tenant_id), _current_user_id.set(None), _current_user_role.set(None))
        try:
            async with factory() as db:
                try:
                    outcome = await fn(db, tenant_id)
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise
            if outcome:
                results[str(tenant_id)] = outcome
        except Exception:
            logger.exception("Job %s failed for tenant %s", job_name, tenant_id)
            results[str(tenant_id)] = "failed"
        finally:
            _tenant_id.reset(tokens[0])
            _current_user_id.reset(tokens[1])
            _current_user_role.reset(tokens[2])
    return results


# ---------------------------------------------------------------------------
# Queueing
# ---------------------------------------------------------------------------

_pool = None
_inline_tasks: set[asyncio.Task] = set()


async def _get_pool():
    global _pool
    if _pool is None:
        from arq import create_pool

        from app.worker import redis_settings

        _pool = await create_pool(redis_settings())
    return _pool


async def _worker_alive(pool) -> bool:
    """True when an arq worker is running against this Redis.

    A live worker refreshes ``<queue>:health-check`` every
    ``health_check_interval`` seconds (see app/worker.py) and the key
    expires shortly after, so a missing key means nobody would pick the
    job up — e.g. the worker service hasn't been created on Railway yet.
    """
    from arq.constants import default_queue_name, health_check_key_suffix

    return bool(await pool.exists(default_queue_name + health_check_key_suffix))


async def enqueue(name: str, *, _defer_seconds: float | None = None, **kwargs: Any) -> str:
    """Queue a registered job for the worker. Returns "queued" or "inline".

    Without Redis, or if Redis can't be reached, the job runs in this
    process as a background task instead, so nothing is lost; that path
    only fits short jobs. ``_defer_seconds`` delays the start either way.
    """
    from app.config import settings

    job = get_job(name)
    if settings.redis_url:
        try:
            pool = await _get_pool()
            if await _worker_alive(pool):
                if _defer_seconds:
                    await pool.enqueue_job(name, _defer_by=_defer_seconds, **kwargs)
                else:
                    await pool.enqueue_job(name, **kwargs)
                return "queued"
            logger.warning("No background worker is running; running job %s in-process", name)
        except Exception:
            logger.exception("Could not queue job %s; running it in-process", name)

    async def _run_inline() -> None:
        try:
            if _defer_seconds:
                await asyncio.sleep(_defer_seconds)
            await job.func({}, **kwargs)
        except Exception:
            logger.exception("Inline job %s failed", name)

    task = asyncio.get_running_loop().create_task(_run_inline())
    _inline_tasks.add(task)  # keep a reference until done
    task.add_done_callback(_inline_tasks.discard)
    return "inline"


async def drain_inline(timeout: float = 30.0) -> None:
    """Wait for jobs running in-process (no Redis) to finish — tests and
    scripts that need the result of an ``enqueue``."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while _inline_tasks:
        pending = [t for t in _inline_tasks if t.get_loop() is loop and not t.done()]
        if not pending:
            return
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise TimeoutError("inline jobs still running")
        await asyncio.wait(pending, timeout=remaining)


async def run_now(name: str, **kwargs: Any) -> Any:
    """Run a job in this process and wait for it (CLI, tests)."""
    return await get_job(name).func({}, **kwargs)


# ---------------------------------------------------------------------------
# CLI: python -m app.jobs list | run <name>
# ---------------------------------------------------------------------------

def _describe(job: Job) -> str:
    if not job.scheduled:
        when = "queued on demand"
    else:
        hours = "every hour" if job.hour is None else "at " + ",".join(f"{h:02d}" for h in sorted(job.hour)) + "h"
        when = f"{hours}, minute {','.join(str(m) for m in sorted(job.minute or []))} (UTC)"
    return f"{job.name:20} {when:40} {job.description}"


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in {"list", "run"} or (argv[0] == "run" and len(argv) != 2):
        print("usage: python -m app.jobs list | run <job-name>")
        return 2
    if argv[0] == "list":
        for job in sorted(all_jobs(), key=lambda j: j.name):
            print(_describe(job))
        return 0
    result = asyncio.run(run_now(argv[1]))
    print(result)
    return 0


if __name__ == "__main__":
    # Run through the imported module: under ``-m`` this file is __main__,
    # and the job definitions register into ``app.jobs``, not here.
    from app.jobs import main as _main

    sys.exit(_main(sys.argv[1:]))
