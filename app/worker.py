"""arq worker: background and periodic jobs.

Started by ``scripts/start.sh`` when ``WORKER_MODE=true``
(``arq app.worker.WorkerSettings``).
"""

import logging

from arq import cron
from arq.connections import RedisSettings

from app.config import settings

logger = logging.getLogger(__name__)


async def year_end_daily(ctx) -> dict:
    """Move up every school on automatic year end whose new year has started."""
    from app.services.year_end_service import run_due_year_ends

    results = await run_due_year_ends()
    if results:
        logger.info("Automatic year end: %s", {str(k): v for k, v in results.items()})
    return {str(k): v for k, v in results.items()}


def _redis_settings() -> RedisSettings:
    return RedisSettings.from_dsn(settings.redis_url) if settings.redis_url else RedisSettings()


class WorkerSettings:
    functions = [year_end_daily]
    # Early morning server time, before anyone takes attendance. Daily, so
    # a school whose first day passed while the worker was down still runs.
    cron_jobs = [cron(year_end_daily, hour={2}, minute={0}, unique=True)]
    redis_settings = _redis_settings()
    max_jobs = 10
    job_timeout = 300
