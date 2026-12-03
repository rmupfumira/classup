"""Worker process supervisor (design §16).

``python -m app.worker_runtime`` (``scripts/startup.py worker`` with
``WA_PIPELINE_V2`` on) runs three things in one asyncio process:

- the inbound dispatcher (WhatsApp turns, Postgres-driven),
- the outbound dispatcher (WhatsApp part delivery, Postgres-driven),
- the arq worker (scheduled and other queued jobs), created
  programmatically from ``app.worker.WorkerSettings``.

When arq exits (e.g. its poll loop raises on a Redis connection error) the
supervisor logs it, keeps the dispatchers running and restarts arq with
backoff: 5 s doubling to 60 s, ±20 % jitter. WhatsApp keeps working
through a Redis outage because none of its work depends on Redis. If a
dispatcher dies, the process exits non-zero so the platform restarts
everything.

Before the dispatchers start, the database must be at the alembic head the
code expects (the web service runs migrations; the worker never does).

With the flag off this just runs arq, as before.
"""

from __future__ import annotations

import asyncio
import logging
import random
import signal
import sys
import time
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

logger = logging.getLogger(__name__)

ARQ_RESTART_INITIAL_S = 5.0
ARQ_RESTART_MAX_S = 60.0
ARQ_RESTART_JITTER = 0.20
# An arq run this long counts as healthy: the next failure starts the
# backoff from the beginning again.
ARQ_HEALTHY_AFTER_S = 60.0


class Runnable(Protocol):
    async def run_forever(self) -> None: ...


class ArqWorker(Protocol):
    async def main(self) -> None: ...
    async def close(self) -> None: ...


def build_arq_worker() -> Any:
    """An arq ``Worker`` from ``WorkerSettings``, without its own signal
    handling (the supervisor owns the process)."""
    from arq.worker import Worker

    from app.worker import WorkerSettings

    return Worker(
        functions=WorkerSettings.functions,
        cron_jobs=WorkerSettings.cron_jobs,
        redis_settings=WorkerSettings.redis_settings,
        on_startup=WorkerSettings.on_startup,
        max_jobs=WorkerSettings.max_jobs,
        job_timeout=WorkerSettings.job_timeout,
        health_check_interval=WorkerSettings.health_check_interval,
        handle_signals=False,
    )


def restart_delay(failures: int, rng: random.Random | None = None) -> float:
    """Delay before arq restart number ``failures`` (1-based)."""
    if failures < 1:
        raise ValueError("failures is 1-based")
    base = min(ARQ_RESTART_INITIAL_S * (2 ** (failures - 1)), ARQ_RESTART_MAX_S)
    r = rng or random
    return base * (1 + r.uniform(-ARQ_RESTART_JITTER, ARQ_RESTART_JITTER))


class Supervisor:
    def __init__(
        self,
        *,
        dispatchers: dict[str, Runnable],
        arq_factory: Callable[[], ArqWorker] | None = build_arq_worker,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: random.Random | None = None,
        healthy_after_s: float = ARQ_HEALTHY_AFTER_S,
    ) -> None:
        self.dispatchers = dispatchers
        self.arq_factory = arq_factory
        self._sleep = sleep
        self._rng = rng
        self.healthy_after_s = healthy_after_s
        self.arq_restarts = 0
        self._stop = asyncio.Event()

    def request_stop(self) -> None:
        self._stop.set()

    async def _run_arq_forever(self) -> None:
        failures = 0
        while not self._stop.is_set():
            worker = self.arq_factory()
            started = time.monotonic()
            reason = "returned"
            try:
                await worker.main()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Type only: Redis errors can carry the connection URL.
                reason = type(exc).__name__
            finally:
                try:
                    await worker.close()
                except asyncio.CancelledError:
                    raise
                except Exception as close_exc:
                    logger.warning("arq worker close failed (%s)", type(close_exc).__name__)
            if self._stop.is_set():
                return
            if time.monotonic() - started >= self.healthy_after_s:
                failures = 0
            failures += 1
            self.arq_restarts += 1
            delay = restart_delay(failures, self._rng)
            logger.error(
                "arq worker exited (%s); WhatsApp dispatchers keep running; "
                "restart %d in %.1fs", reason, self.arq_restarts, delay,
            )
            await self._sleep(delay)

    async def run(self) -> int:
        """Run until stopped (0) or until a dispatcher dies (1)."""
        tasks: dict[asyncio.Task, str] = {}
        for name, dispatcher in self.dispatchers.items():
            tasks[asyncio.create_task(dispatcher.run_forever(), name=name)] = name
        arq_task = None
        if self.arq_factory is not None:
            arq_task = asyncio.create_task(self._run_arq_forever(), name="arq")
            tasks[arq_task] = "arq"
        stop_task = asyncio.create_task(self._stop.wait(), name="stop")
        code = 0
        try:
            done, _ = await asyncio.wait({*tasks, stop_task}, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                if task is stop_task:
                    logger.info("Worker supervisor stopping")
                    continue
                name = tasks[task]
                exc = task.exception() if not task.cancelled() else None
                if exc is not None:
                    logger.critical("%s stopped with %s; exiting so the worker restarts",
                                    name, type(exc).__name__, exc_info=exc)
                else:
                    logger.critical("%s stopped unexpectedly; exiting so the worker restarts",
                                    name)
                code = 1
        finally:
            self._stop.set()
            for task in [*tasks, stop_task]:
                task.cancel()
            await asyncio.gather(*tasks, stop_task, return_exceptions=True)
        return code


def check_schema_head() -> None:
    """Refuse to run the dispatchers on a database the web service hasn't
    migrated yet (design §22)."""
    from pathlib import Path

    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine, text

    from app.config import settings

    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "alembic"))
    heads = set(ScriptDirectory.from_config(cfg).get_heads())
    engine = create_engine(settings.sync_database_url)
    try:
        with engine.connect() as conn:
            current = {r[0] for r in conn.execute(text("SELECT version_num FROM alembic_version"))}
    finally:
        engine.dispose()
    if current != heads:
        raise RuntimeError(
            f"database revision {sorted(current)} is not the code's head {sorted(heads)}; "
            "the web service must migrate first"
        )


def build_dispatchers() -> dict[str, Runnable]:
    from app.services.wa_bot.inbound_dispatcher import InboundDispatcher
    from app.services.wa_bot.outbound.dispatcher import OutboundDispatcher

    return {"wa-inbound": InboundDispatcher(), "wa-outbound": OutboundDispatcher()}


async def _supervise() -> int:
    from app.services.wa_bot.inbound_dispatcher import wait_for_db

    await wait_for_db()
    supervisor = Supervisor(dispatchers=build_dispatchers())
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, supervisor.request_stop)
        except (NotImplementedError, RuntimeError):
            pass  # Windows: Ctrl+C raises KeyboardInterrupt instead
    return await supervisor.run()


def main() -> int:
    from app.config import settings
    from app.observability import configure_logging, init_sentry

    configure_logging(getattr(logging, settings.app_log_level, logging.INFO), settings.log_format)
    init_sentry(settings.sentry_dsn, settings.app_env, settings.sentry_traces_sample_rate)
    if not settings.wa_pipeline_v2:
        from arq.worker import run_worker

        from app.worker import WorkerSettings

        logger.info("WA_PIPELINE_V2 off: running the arq worker only")
        run_worker(WorkerSettings)
        return 0
    check_schema_head()
    logger.info("Worker supervisor starting (WhatsApp dispatchers + arq)")
    return asyncio.run(_supervise())


if __name__ == "__main__":
    sys.exit(main())
