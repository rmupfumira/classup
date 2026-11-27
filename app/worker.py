"""arq worker: runs everything registered in ``app.jobs``.

Started by ``scripts/startup.py worker`` (Railway worker service, see
``railway.worker.toml``) or ``arq app.worker.WorkerSettings`` locally.
Jobs are declared in ``app.job_definitions``; nothing here needs to change
when one is added.
"""

import logging

from arq import cron
from arq.connections import RedisSettings
from arq.worker import func

from app.config import settings
from app.jobs import all_jobs

logger = logging.getLogger(__name__)


def redis_settings() -> RedisSettings:
    return RedisSettings.from_dsn(settings.redis_url) if settings.redis_url else RedisSettings()


async def _startup(ctx) -> None:
    names = ", ".join(sorted(j.name for j in all_jobs()))
    logger.info("Worker started; jobs: %s", names)


def _functions():
    return [func(j.func, name=j.name, timeout=j.timeout) for j in all_jobs() if not j.scheduled]


def _cron_jobs():
    return [
        cron(j.func, name=j.name, hour=j.hour, minute=j.minute, unique=True, timeout=j.timeout,
             run_at_startup=False)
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
