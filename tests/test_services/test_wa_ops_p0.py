"""P0 production-enablement operations for the WhatsApp orchestrator.

- Capacity (D-2): ``WA_TURN_CONCURRENCY`` / ``WA_SEND_CONCURRENCY``
  settings, their bounds, the import-time checks and the pool budget.
- Graceful drain (§12.4): the supervisor drains dispatchers before it
  stops arq; a dispatcher that overruns is cancelled; the stop handlers.
- Outbound LISTEN on a dedicated asyncpg connection (L7).
- Correlation fields on log lines and Sentry events, and the ``wa_turn``
  line (§13.1): ids, codes, counts and timings only.
"""

from __future__ import annotations

import asyncio
import json
import logging
import signal
import uuid

import pytest

from app import observability
from app.config import Settings
from app.observability import (
    JsonFormatter,
    RequestContextFilter,
    build_formatter,
    get_log_fields,
    log_context,
    set_log_fields,
)
from app.services.wa_bot import claims, timing
from app.services.wa_bot.notify import PgListener
from app.services.wa_bot.outbound.dispatcher import OutboundDispatcher
from app.worker_runtime import Supervisor, install_stop_handlers
from tests.test_services._wa_inbound_support import (  # noqa: F401
    execute,
    insert_inbound,
    phones,
)
from tests.test_wa_scenarios._support import (  # noqa: F401
    drain_outbound,
    run_inbound,
    send_inbound,
    v2,
    world,
)

GOOD_APP = "x" * 40


def _settings(**kw) -> Settings:
    from cryptography.fernet import Fernet

    return Settings(_env_file=None, database_url="postgresql+asyncpg://u:p@localhost:5432/x",
                    app_secret_key=GOOD_APP, settings_encryption_key=Fernet.generate_key().decode(),
                    **kw)


# ---------------------------------------------------------------------------
# Capacity (D-2)
# ---------------------------------------------------------------------------

class TestCapacity:
    def test_defaults_are_the_d2_decision(self, monkeypatch):
        monkeypatch.delenv("WA_TURN_CONCURRENCY", raising=False)
        monkeypatch.delenv("WA_SEND_CONCURRENCY", raising=False)
        s = _settings()
        assert (s.wa_turn_concurrency, s.wa_send_concurrency) == (8, 10)

    def test_env_overrides(self, monkeypatch):
        monkeypatch.setenv("WA_TURN_CONCURRENCY", "4")
        monkeypatch.setenv("WA_SEND_CONCURRENCY", "12")
        s = _settings()
        assert (s.wa_turn_concurrency, s.wa_send_concurrency) == (4, 12)

    @pytest.mark.parametrize("value", ["0", "21", "-1"])
    def test_out_of_bounds_is_refused(self, monkeypatch, value):
        from pydantic import ValidationError

        monkeypatch.setenv("WA_TURN_CONCURRENCY", value)
        with pytest.raises(ValidationError):
            _settings()

    def test_timing_reads_the_settings(self):
        from app.config import settings

        assert timing.TURN_CONCURRENCY == settings.wa_turn_concurrency
        assert timing.SEND_CONCURRENCY == settings.wa_send_concurrency

    def test_dispatchers_default_to_the_settings(self):
        from app.services.wa_bot.inbound_dispatcher import InboundDispatcher

        assert InboundDispatcher(listen=False).concurrency == timing.TURN_CONCURRENCY
        assert OutboundDispatcher(listen=False)._concurrency == timing.SEND_CONCURRENCY

    def test_import_checks_catch_bad_values(self, monkeypatch):
        monkeypatch.setattr(timing, "TURN_CONCURRENCY", timing.CLAIM_BATCH + 1)
        with pytest.raises(RuntimeError, match="TURN_CONCURRENCY"):
            timing._check()
        monkeypatch.setattr(timing, "TURN_CONCURRENCY", 8)
        monkeypatch.setattr(timing, "DRAIN_GRACE_S", 10)
        with pytest.raises(RuntimeError, match="DRAIN_GRACE_S shorter"):
            timing._check()
        monkeypatch.setattr(timing, "DRAIN_GRACE_S", timing.PLATFORM_STOP_TIMEOUT_S)
        with pytest.raises(RuntimeError, match="stop timeout"):
            timing._check()

    def test_pool_budget(self):
        assert timing.pool_budget_problem(20, 10, turns=8, sends=10) is None
        problem = timing.pool_budget_problem(10, 5, turns=8, sends=10)
        assert problem and "10+5=15" in problem and "30" in problem


# ---------------------------------------------------------------------------
# Supervisor drain (unit)
# ---------------------------------------------------------------------------

class Drainable:
    """A dispatcher with work in flight that takes ``finish_s`` to end
    once draining starts."""

    def __init__(self, name: str, events: list[str], finish_s: float = 0.1):
        self.name, self.events, self.finish_s = name, events, finish_s
        self._drain = asyncio.Event()

    def begin_drain(self):
        self.events.append(f"{self.name}:drain")
        self._drain.set()

    async def run_forever(self):
        try:
            await self._drain.wait()
            await asyncio.sleep(self.finish_s)
            self.events.append(f"{self.name}:finished")
        except asyncio.CancelledError:
            self.events.append(f"{self.name}:cancelled")
            raise


class OrderedArq:
    def __init__(self, events):
        self.events = events

    async def main(self):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.events.append("arq:cancelled")
            raise

    async def close(self):
        self.events.append("arq:closed")


class TestSupervisorDrain:
    async def test_dispatchers_drain_before_arq_stops(self):
        events: list[str] = []
        sup = Supervisor(dispatchers={"in": Drainable("in", events, 0.2),
                                      "out": Drainable("out", events, 0.1)},
                         arq_factory=lambda: OrderedArq(events), drain_timeout_s=5)
        task = asyncio.create_task(sup.run())
        await asyncio.sleep(0.05)
        sup.request_stop()
        assert await asyncio.wait_for(task, 5) == 0
        assert events.index("in:finished") < events.index("arq:cancelled")
        assert events.index("out:finished") < events.index("arq:cancelled")
        assert {"in:drain", "out:drain", "arq:closed"} <= set(events)

    async def test_a_dispatcher_past_the_timeout_is_cancelled(self):
        events: list[str] = []
        sup = Supervisor(dispatchers={"slow": Drainable("slow", events, 30)},
                         arq_factory=None, drain_timeout_s=0.3)
        task = asyncio.create_task(sup.run())
        await asyncio.sleep(0.05)
        sup.request_stop()
        assert await asyncio.wait_for(task, 5) == 0
        assert events == ["slow:drain", "slow:cancelled"]

    def test_default_drain_timeout_fits_the_platform(self):
        sup = Supervisor(dispatchers={}, arq_factory=None)
        assert timing.DRAIN_GRACE_S < sup.drain_timeout_s < timing.PLATFORM_STOP_TIMEOUT_S

    async def test_stop_handlers_request_the_drain(self):
        stopped = asyncio.Event()
        loop = asyncio.get_running_loop()
        sigs = [signal.SIGTERM, signal.SIGINT] + (
            [signal.SIGBREAK] if hasattr(signal, "SIGBREAK") else [])
        saved = {s: signal.getsignal(s) for s in sigs}
        try:
            names = install_stop_handlers(stopped.set)
            assert {"SIGTERM", "SIGINT"} <= set(names)
            signal.raise_signal(signal.SIGTERM)
            await asyncio.wait_for(stopped.wait(), 2)
        finally:
            for s, handler in saved.items():
                try:
                    loop.remove_signal_handler(s)
                except (NotImplementedError, RuntimeError, ValueError):
                    pass
                signal.signal(s, handler)


# ---------------------------------------------------------------------------
# Outbound LISTEN on a dedicated connection (L7)
# ---------------------------------------------------------------------------

async def test_outbound_listen_uses_a_dedicated_connection_and_wakes(phones):
    from app.database import get_db_context
    from app.services.wa_bot.notify import WA_SEND, notify

    p = phones()
    d = OutboundDispatcher(listen=True, only_phones=[p], poll_interval_s=30)
    calls = 0
    original = d._claim

    async def counting(*a, **kw):
        nonlocal calls
        calls += 1
        return await original(*a, **kw)

    d._claim = counting
    task = asyncio.create_task(d.run_forever())
    try:
        for _ in range(100):
            if d._listener is not None and d._listener.connected.is_set():
                break
            await asyncio.sleep(0.05)
        assert isinstance(d._listener, PgListener) and d._listener.connected.is_set()
        assert not hasattr(d, "_listen_loop")      # the pooled LISTEN loop is gone
        await asyncio.sleep(0.3)
        before = calls
        async with get_db_context() as db:
            await notify(db, WA_SEND)
        for _ in range(40):
            if calls > before:
                break
            await asyncio.sleep(0.05)
        assert calls > before                      # woken well before the 30 s poll
        d.begin_drain()
        await asyncio.wait_for(task, 5)
        assert not d._listener.connected.is_set()  # LISTEN stopped on drain
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


# ---------------------------------------------------------------------------
# Correlation fields
# ---------------------------------------------------------------------------

def _record(msg="hello") -> logging.LogRecord:
    rec = logging.LogRecord("app.test", logging.INFO, __file__, 1, msg, (), None)
    RequestContextFilter().filter(rec)
    return rec


class TestLogContext:
    def test_fields_show_in_text_and_json_lines(self):
        inbound_id, claim_id = uuid.uuid4(), uuid.uuid4()
        with log_context(inbound_id=inbound_id, claim_id=claim_id, tenant_id="t-1"):
            set_log_fields(route="menu")
            rec = _record()
        line = build_formatter("text").format(rec)
        assert f"inbound_id={inbound_id}" in line and f"claim_id={claim_id}" in line
        assert "route=menu" in line and "tenant_id=t-1" in line
        payload = json.loads(JsonFormatter().format(rec))
        assert payload["inbound_id"] == str(inbound_id) and payload["route"] == "menu"
        assert get_log_fields() == {}
        assert " - hello" in build_formatter("text").format(_record())  # no context

    def test_only_known_keys(self):
        with pytest.raises(ValueError):
            with log_context(message_text="hi"):
                pass

    async def test_child_task_updates_are_seen_by_the_parent(self):
        with log_context(inbound_id="i-1"):
            async def child():
                set_log_fields(tenant_id="t-9", route="ai")

            await asyncio.create_task(child())
            assert get_log_fields() == {"inbound_id": "i-1", "tenant_id": "t-9", "route": "ai"}

    def test_sentry_tags(self):
        with log_context(inbound_id="i-2", part_id="p-2", attempt_id="a-2"):
            event = observability.before_send({"message": "x"})
        assert {"inbound_id": "i-2", "part_id": "p-2", "attempt_id": "a-2"}.items() \
            <= event["tags"].items()


# ---------------------------------------------------------------------------
# The wa_turn line and correlated lines from a real turn and send
# ---------------------------------------------------------------------------

@pytest.fixture
def ctx_caplog(caplog):
    caplog.set_level(logging.INFO)
    f = RequestContextFilter()
    caplog.handler.addFilter(f)
    yield caplog
    caplog.handler.removeFilter(f)


def _wa_turn_records(caplog):
    return [r for r in caplog.records if r.name == "app.services.wa_bot.turns"]


async def test_wa_turn_line_for_an_unknown_sender(phones, v2, ctx_caplog):
    p = phones()
    inbound_id = await insert_inbound(p, text_body="what is my balance R1234?")
    assert await run_inbound([p]) == 1
    [rec] = [r for r in _wa_turn_records(ctx_caplog)
             if r.event_fields["inbound_id"] == str(inbound_id)]
    fields = rec.event_fields
    assert fields["event"] == "wa_turn"
    assert set(claims.WA_TURN_FIELDS) <= set(fields)
    assert fields["outcome"] == "NO_REPLY" and fields["reason"] == "NO_MATCH"
    assert fields["queue_lag_ms"] is not None and fields["total_ms"] is not None
    msg = rec.getMessage()
    assert msg.startswith("wa_turn ") and f"inbound_id={inbound_id}" in msg
    digits = p.lstrip("+")
    assert digits not in msg and digits[-4:] in fields["phone"]
    assert "balance" not in msg and "1234?" not in msg
    # Lines inside the turn carry the correlation fields.
    done = [r for r in ctx_caplog.records
            if "DONE (claim" in r.getMessage() and str(inbound_id) in r.getMessage()]
    assert done and f"inbound_id={inbound_id}" in done[0].ctx and "claim_id=" in done[0].ctx
    assert "route=" in done[0].ctx


async def test_turn_and_send_lines_carry_school_route_part_and_attempt(world, v2, ctx_caplog):
    school = await world.school()
    inbound_id = await send_inbound(school.phone, text="hello")
    assert await run_inbound([school.phone]) == 1
    [rec] = [r for r in _wa_turn_records(ctx_caplog)
             if r.event_fields["inbound_id"] == str(inbound_id)]
    f = rec.event_fields
    assert f["tenant_id"] == str(school.tenant_id) and f["outcome"] == "REPLIED_MENU"
    assert f["route"] and f["mode"] and f["parts"] == 1
    done = [r for r in ctx_caplog.records
            if "DONE (claim" in r.getMessage() and str(inbound_id) in r.getMessage()]
    assert done[0].tenant_id == str(school.tenant_id) and f"route={f['route']}" in done[0].ctx

    await drain_outbound(school)
    sent = [r for r in ctx_caplog.records
            if r.getMessage().startswith("wa-out: part ") and "-> ACCEPTED" in r.getMessage()]
    assert sent
    ctx = sent[-1].ctx
    assert f"inbound_id={inbound_id}" in ctx and "part_id=" in ctx and "attempt_id=" in ctx
    assert school.phone.lstrip("+") not in sent[-1].getMessage()
