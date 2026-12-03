"""arq worker: runs everything registered in ``app.jobs``.

Started by ``scripts/startup.py worker`` (Railway worker service, see
``.railway/railway.ts``) or ``arq app.worker.WorkerSettings`` locally.
With ``WA_PIPELINE_V2`` the worker process is the supervisor in
``app.worker_runtime``, which builds an arq ``Worker`` from these same
settings, runs it beside the WhatsApp dispatchers and restarts it with
backoff when it exits (e.g. Redis is down).
Jobs are declared in ``app.job_definitions``; nothing here needs to change
when one is added.
"""

import functools
import logging
import time

from arq import cron
from arq.connections import RedisSettings
from arq.worker import func
from redis.asyncio.retry import Retry
from redis.backoff import ExponentialBackoff

from app.config import settings
from app.jobs import Job, all_jobs, describe_error, record_dead_letter, run_with_retries
from app.observability import configure_logging, init_sentry

logger = logging.getLogger(__name__)


def redis_settings() -> RedisSettings:
    """Redis for the worker and the job queue.

    arq's 1 s connect timeout is too tight for Railway's private DNS right
    after boot: one slow lookup crashed the worker on its first deploy. 5 s,
    plus retrying a failed connect or command a few times with backoff,
    rides that out instead of restarting the process.
    """
    rs = RedisSettings.from_dsn(settings.redis_url) if settings.redis_url else RedisSettings()
    rs.conn_timeout = 5
    rs.retry_on_timeout = True
    rs.retry = Retry(ExponentialBackoff(cap=2, base=0.2), 3)
    return rs


async def _startup(ctx) -> None:
    configure_logging(
        getattr(logging, settings.app_log_level, logging.INFO), settings.log_format
    )
    init_sentry(settings.sentry_dsn, settings.app_env, settings.sentry_traces_sample_rate)
    names = ", ".join(sorted(j.name for j in all_jobs()))
    logger.info("Worker started; jobs: %s", names)


def _with_heartbeat(job: Job):
    """Wrap a cron job so every tick logs a start and a finish line (the
    worker's heartbeat in the logs) and a crash is logged at ERROR."""

    @functools.wraps(job.func)
    async def run(ctx, *args, **kwargs):
        started = time.monotonic()
        logger.info("Cron tick: %s started", job.name)
        try:
            result = await job.func(ctx, *args, **kwargs)
        except Exception as exc:
            logger.exception("Cron tick: %s crashed after %.1fs", job.name,
                             time.monotonic() - started)
            # The whole tick failed (not one school): dead-letter it too.
            await record_dead_letter(job.name, kind="SCHEDULED", error=describe_error(exc))
            raise
        failed = (
            sum(1 for v in result.values() if v == "failed") if isinstance(result, dict) else 0
        )
        reported = len(result) if isinstance(result, dict) else 0
        logger.info("Cron tick: %s finished in %.1fs (%d school(s) reported, %d failed)",
                    job.name, time.monotonic() - started, reported, failed)
        return result

    return run


def _with_retries(job: Job):
    """Wrap a queued job: retry with backoff (arq ``Retry``), dead-letter
    after the last attempt. See ``app.jobs.run_with_retries``."""

    @functools.wraps(job.func)
    async def run(ctx, **kwargs):
        attempt = int((ctx or {}).get("job_try") or 1)
        return await run_with_retries(job, kwargs, attempt=attempt, ctx=ctx)

    return run


def _functions():
    # The wrapper enforces job.timeout itself (so a timeout counts as a
    # failed attempt); arq's own timeout is a backstop just above it.
    # max_tries leaves one spare try so a job cancelled by a worker
    # shutdown on its last attempt still reaches the dead-letter step.
    return [
        func(_with_retries(j), name=j.name, timeout=j.timeout + 30,
             max_tries=j.max_attempts + 1)
        for j in all_jobs() if not j.scheduled
    ]


def _cron_jobs():
    return [
        cron(_with_heartbeat(j), name=j.name, hour=j.hour, minute=j.minute, unique=True,
             timeout=j.timeout, run_at_startup=False)
        for j in all_jobs() if j.scheduled
    ]


class WorkerSettings:
    functions = _functions()
    cron_jobs = _cron_jobs()
    redis_settings = redis_settings()
    on_startup = _startup
    max_jobs = 10
    job_timeout = 300
    # Lets a health probe check the worker is alive (arq writes this key).
    health_check_interval = 60
