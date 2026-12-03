"""WS-A: worker runtime (design §16).

- the supervisor restarts arq with backoff after a (simulated) Redis
  failure while the WhatsApp dispatchers keep running, and exits when a
  dispatcher dies;
- ``startup.py worker`` starts the supervisor only with WA_PIPELINE_V2;
- the LISTEN connection reconnects after it is killed and still delivers;
- the dev-only lifespan dispatchers start and stop cleanly.
"""

from __future__ import annotations

import asyncio
import importlib.util
import random
import sys
import types
from pathlib import Path

import asyncpg
import pytest

from app import worker_runtime
from app.database import get_db_context
from app.services.wa_bot.notify import WA_SEND, WA_WORK, PgListener, listen_dsn, notify
from app.utils.rls import rls_bypass
from app.worker_runtime import Supervisor, restart_delay

ROOT = Path(__file__).resolve().parents[2]


class FakeDispatcher:
    def __init__(self, fail_after: int | None = None):
        self.ticks = 0
        self.fail_after = fail_after

    async def run_forever(self):
        while True:
            self.ticks += 1
            if self.fail_after is not None and self.ticks > self.fail_after:
                raise RuntimeError("dispatcher bug")
            await asyncio.sleep(0.01)


class FakeArq:
    """arq whose poll loop dies on the first ``failures`` runs (Redis
    down), then runs until closed."""

    instances: list[FakeArq] = []

    def __init__(self, plan: list[bool]):
        self.plan = plan
        self.closed = False
        self.ran = asyncio.Event()
        FakeArq.instances.append(self)

    async def main(self):
        self.ran.set()
        if self.plan.pop(0):
            raise ConnectionError("Error 111 connecting to redis:6379")
        await asyncio.Event().wait()

    async def close(self):
        self.closed = True


async def _until(cond, timeout=5.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not cond():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.01)


class TestSupervisor:
    async def test_arq_restarts_after_redis_failure_while_dispatchers_run(self, caplog):
        FakeArq.instances = []
        plan = [True, True, False]           # Redis down twice, then back
        delays: list[float] = []

        async def _sleep(d):
            delays.append(d)
            await asyncio.sleep(0)

        inbound, outbound = FakeDispatcher(), FakeDispatcher()
        sup = Supervisor(dispatchers={"wa-inbound": inbound, "wa-outbound": outbound},
                         arq_factory=lambda: FakeArq(plan), sleep=_sleep,
                         rng=random.Random(1))
        task = asyncio.create_task(sup.run())
        await _until(lambda: len(FakeArq.instances) == 3 and FakeArq.instances[2].ran.is_set())
        ticks = inbound.ticks
        await _until(lambda: inbound.ticks > ticks + 5 and outbound.ticks > 5)
        assert sup.arq_restarts == 2
        assert FakeArq.instances[0].closed and FakeArq.instances[1].closed
        assert 4.0 <= delays[0] <= 6.0 and 8.0 <= delays[1] <= 12.0
        assert not task.done()
        log = caplog.text
        assert "arq worker exited (ConnectionError)" in log
        assert "redis:6379" not in log       # no connection details in logs

        sup.request_stop()
        assert await asyncio.wait_for(task, 5) == 0
        assert FakeArq.instances[2].closed

    async def test_dispatcher_death_exits_nonzero(self):
        FakeArq.instances = []
        sup = Supervisor(dispatchers={"wa-inbound": FakeDispatcher(fail_after=3)},
                         arq_factory=lambda: FakeArq([False]))
        assert await asyncio.wait_for(sup.run(), 5) == 1
        assert FakeArq.instances[0].closed

    async def test_arq_returning_is_restarted_too(self):
        FakeArq.instances = []

        class Returns(FakeArq):
            async def main(self):
                self.ran.set()
                if self.plan.pop(0):
                    return
                await asyncio.Event().wait()

        async def _sleep(d):
            await asyncio.sleep(0)

        plan = [True, False]
        sup = Supervisor(dispatchers={"d": FakeDispatcher()},
                         arq_factory=lambda: Returns(plan), sleep=_sleep)
        task = asyncio.create_task(sup.run())
        await _until(lambda: len(FakeArq.instances) == 2)
        assert sup.arq_restarts == 1
        sup.request_stop()
        assert await asyncio.wait_for(task, 5) == 0

    def test_restart_delay_backoff_and_cap(self):
        rng = random.Random(7)
        for n, base in [(1, 5), (2, 10), (3, 20), (4, 40), (5, 60), (9, 60)]:
            d = restart_delay(n, rng)
            assert base * 0.8 <= d <= base * 1.2
        with pytest.raises(ValueError):
            restart_delay(0)

    async def test_build_arq_worker_has_no_signal_handlers(self):
        w = worker_runtime.build_arq_worker()
        assert w._handle_signals is False
        assert set(w.functions) >= {"whatsapp_inbound", "whatsapp_inbound_requeue"}

    def test_schema_head_check_passes_on_the_migrated_db(self):
        worker_runtime.check_schema_head()


def _startup():
    path = ROOT / "scripts" / "startup.py"
    spec = importlib.util.spec_from_file_location("classup_startup_wsa", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestStartup:
    def test_worker_with_flag_runs_the_supervisor(self, monkeypatch):
        mod = _startup()
        calls = []
        monkeypatch.setattr(mod.os, "execvp", lambda prog, args: calls.append((prog, args)))
        monkeypatch.setenv("CLASSUP_PROCESS", "")
        mod.worker_main(pipeline_v2=True)
        assert calls == [(sys.executable, [sys.executable, "-m", "app.worker_runtime"])]
        assert mod.os.environ["CLASSUP_PROCESS"] == "worker"

    def test_worker_without_flag_runs_arq_as_before(self, monkeypatch):
        mod = _startup()
        calls = []
        monkeypatch.setattr(mod.os, "execvp", lambda prog, args: calls.append((prog, args)))
        mod.worker_main(pipeline_v2=False)
        assert calls == [("arq", ["arq", "app.worker.WorkerSettings"])]

    def test_healthcheck_knows_the_supervisor(self, monkeypatch):
        spec = importlib.util.spec_from_file_location("classup_hc_wsa",
                                                      ROOT / "scripts" / "healthcheck.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        monkeypatch.delenv("WORKER_MODE", raising=False)
        monkeypatch.setattr(mod, "_pid1_cmdline",
                            lambda: "/opt/venv/bin/python -m app.worker_runtime")
        assert mod.is_worker_container() is True


class TestListener:
    async def test_notifications_arrive_and_survive_a_killed_connection(self):
        seen: list[str] = []
        backend_pids: list[int] = []

        async def _connect(dsn):
            conn = await asyncpg.connect(dsn)
            backend_pids.append(conn.get_server_pid())
            return conn

        listener = PgListener([WA_WORK, WA_SEND], seen.append, connect=_connect,
                              ping_interval_s=0.2, reconnect_initial_s=0.05)
        task = asyncio.create_task(listener.run_forever())
        try:
            await asyncio.wait_for(listener.connected.wait(), 10)
            seen.clear()
            with rls_bypass("test: notify"):
                async with get_db_context() as db:
                    await notify(db, WA_SEND)
            await _until(lambda: WA_SEND in seen)

            # Kill the LISTEN backend: the listener reconnects by itself.
            admin = await asyncpg.connect(listen_dsn())
            try:
                await admin.execute("SELECT pg_terminate_backend($1)", backend_pids[0])
            finally:
                await admin.close()
            await _until(lambda: listener.reconnects >= 1 and len(backend_pids) >= 2, 10)
            await asyncio.wait_for(listener.connected.wait(), 10)
            seen.clear()
            with rls_bypass("test: notify"):
                async with get_db_context() as db:
                    await notify(db, WA_WORK)
            await _until(lambda: WA_WORK in seen)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_unknown_channel_is_refused(self):
        with pytest.raises(ValueError):
            PgListener(["other"], lambda c: None)
        with pytest.raises(ValueError):
            with rls_bypass("test: notify"):
                async with get_db_context() as db:
                    await notify(db, "other")


class TestDevLifespan:
    async def test_dev_dispatchers_start_and_stop(self, monkeypatch):
        from app import main
        from app.services.wa_bot import inbound_dispatcher

        started = asyncio.Event()
        outbound_started = asyncio.Event()

        async def _fake_run(self):
            started.set()
            await asyncio.Event().wait()

        # Never start a real (unscoped) outbound dispatcher against the
        # shared test database: replace the module whether or not WS-B's
        # real one is importable.
        class _FakeOutbound:
            async def run_forever(self):
                outbound_started.set()
                await asyncio.Event().wait()

        fake = types.ModuleType("app.services.wa_bot.outbound.dispatcher")
        fake.OutboundDispatcher = _FakeOutbound
        try:
            import app.services.wa_bot.outbound as outbound_pkg
        except ModuleNotFoundError:
            outbound_pkg = types.ModuleType("app.services.wa_bot.outbound")
            outbound_pkg.__path__ = []
            monkeypatch.setitem(sys.modules, "app.services.wa_bot.outbound", outbound_pkg)
        monkeypatch.setitem(sys.modules, "app.services.wa_bot.outbound.dispatcher", fake)
        monkeypatch.setattr(outbound_pkg, "dispatcher", fake, raising=False)

        monkeypatch.setattr(inbound_dispatcher.InboundDispatcher, "run_forever", _fake_run)
        tasks = main.start_dev_dispatchers()
        await asyncio.wait_for(started.wait(), 5)
        await asyncio.wait_for(outbound_started.wait(), 5)
        assert len(tasks) == 2 and all(not t.done() for t in tasks)
        await main.stop_dev_dispatchers(tasks)
        assert all(t.done() for t in tasks)

    def test_production_refuses_dispatch_in_web(self):
        from app.config import check_wa_flags

        assert check_wa_flags("production", True)
        assert check_wa_flags("development", True) == []
