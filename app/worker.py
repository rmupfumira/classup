"""arq worker: runs everything registered in ``app.jobs``.

Started by ``scripts/startup.py worker`` (Railway worker service, see
``railway.worker.toml``) or ``arq app.worker.WorkerSettings`` locally.
Jobs are declared in ``app.job_definitions``; nothing here needs to change
when one is added.
"""

import functools
import logging
import time

from arq import cron
from arq.connections import RedisSettings
from arq.worker import func

from app.config import settings
from app.jobs import Job, all_jobs
from app.observability import configure_logging, init_sentry

logger = logging.getLogger(__name__)


def redis_settings() -> RedisSettings:
    return RedisSettings.from_dsn(settings.redis_url) if settings.redis_url else RedisSettings()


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
        except Exception:
            logger.exception("Cron tick: %s crashed after %.1fs", job.name,
                             time.monotonic() - started)
            raise
        failed = (
            sum(1 for v in result.values() if v == "failed") if isinstance(result, dict) else 0
        )
        reported = len(result) if isinstance(result, dict) else 0
        logger.info("Cron tick: %s finished in %.1fs (%d school(s) reported, %d failed)",
                    job.name, time.monotonic() - started, reported, failed)
        return result

    return run


def _functions():
    return [func(j.func, name=j.name, timeout=j.timeout) for j in all_jobs() if not j.scheduled]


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
