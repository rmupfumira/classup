"""Background jobs (app.jobs / app.job_definitions / app.worker).

The worker is built from the job registry, each job runs school by school
with tenant context set, a failing school never stops the rest, queued
jobs run in-process when there is no Redis, and the Railway start script
starts the worker instead of the web server when asked.
"""

from __future__ import annotations

import asyncio
import importlib.util
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy.orm.attributes import flag_modified

from app import jobs
from app.models import EventScope, EventType, SchoolEvent, Tenant
from app.utils.tenant_context import get_tenant_id, get_tenant_id_or_none


# ---------------------------------------------------------------------------
# Registry and worker wiring
# ---------------------------------------------------------------------------

def test_worker_schedules_every_registered_job():
    from app.worker import WorkerSettings

    crons = {c.name: (c.hour, c.minute) for c in WorkerSettings.cron_jobs}
    assert crons == {
        "year_end": ({2}, {0}),
        "event_reminders": (None, {0, 15, 30, 45}),
        "billing_overdue": ({4}, {0}),
        "billing_recurring": (None, {5}),
        "billing_reminders": (None, {5}),
        "notifications_archive": ({3}, {30}),
        "whatsapp_retention": ({3}, {15}),
        "knowledge_lifecycle": ({1}, {45}),
        "knowledge_ingest_sweep": (None, {0, 10, 20, 30, 40, 50}),
        "notification_outbox_sweep": (None, set(range(60))),
        "wa_health_check": (None, set(range(0, 60, 5))),
        "automations_plan": (None, {10}),
        "automations_run": (None, set(range(0, 60, 5))),
    }
    assert {j.name for j in jobs.all_jobs() if j.scheduled} == set(crons)
    # Every cron is unique: two workers never run the same tick twice.
    assert all(c.unique for c in WorkerSettings.cron_jobs)


def test_background_jobs_become_worker_functions(monkeypatch):
    from app import worker

    async def ping(ctx, who: str) -> str:
        return f"pong {who}"

    monkeypatch.setitem(jobs._REGISTRY, "test_ping", jobs.Job("test_ping", ping))
    assert "test_ping" in {f.name for f in worker._functions()}
    assert "test_ping" not in {c.name for c in worker._cron_jobs()}


def test_scheduled_job_needs_minutes():
    with pytest.raises(ValueError):
        jobs.scheduled("no_minutes", hour={1})


def test_same_name_twice_is_refused(monkeypatch):
    monkeypatch.setattr(jobs, "_REGISTRY", dict(jobs._REGISTRY))

    @jobs.background("dup_test")
    async def first(ctx): ...

    with pytest.raises(ValueError):
        @jobs.background("dup_test")
        async def second(ctx): ...


def test_unknown_job_names_the_known_ones():
    with pytest.raises(KeyError, match="event_reminders"):
        jobs.get_job("nope")


def test_cli_lists_jobs(capsys):
    assert jobs.main(["list"]) == 0
    out = capsys.readouterr().out
    assert "event_reminders" in out and "billing_overdue" in out and "year_end" in out
    assert jobs.main([]) == 2


# ---------------------------------------------------------------------------
# enqueue
# ---------------------------------------------------------------------------

async def test_enqueue_runs_inline_without_redis(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "redis_url", None)
    done = asyncio.Event()
    seen = {}

    async def job(ctx, n: int):
        seen["n"], seen["ctx"] = n, ctx
        done.set()

    monkeypatch.setitem(jobs._REGISTRY, "test_inline", jobs.Job("test_inline", job))
    assert await jobs.enqueue("test_inline", n=7) == "inline"
    await asyncio.wait_for(done.wait(), 5)
    assert seen == {"n": 7, "ctx": {"job_try": 1}}


async def test_enqueue_falls_back_when_redis_is_down(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "redis_url", "redis://127.0.0.1:1")

    async def broken_pool():
        raise ConnectionError("down")

    monkeypatch.setattr(jobs, "_get_pool", broken_pool)
    done = asyncio.Event()

    async def job(ctx):
        done.set()

    monkeypatch.setitem(jobs._REGISTRY, "test_fallback", jobs.Job("test_fallback", job))
    assert await jobs.enqueue("test_fallback") == "inline"
    await asyncio.wait_for(done.wait(), 5)


async def test_enqueue_uses_the_queue_when_redis_is_up(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "redis_url", "redis://example:6379")
    queued = []

    class Pool:
        async def exists(self, key):
            assert key == "arq:queue:health-check"
            return 1  # a worker is alive

        async def enqueue_job(self, name, **kw):
            queued.append((name, kw))

    async def pool():
        return Pool()

    monkeypatch.setattr(jobs, "_get_pool", pool)

    async def job(ctx, x):
        raise AssertionError("must not run in-process")

    monkeypatch.setitem(jobs._REGISTRY, "test_queued", jobs.Job("test_queued", job))
    assert await jobs.enqueue("test_queued", x=1) == "queued"
    assert queued == [("test_queued", {"x": 1})]


async def test_enqueue_runs_inline_when_no_worker_is_running(monkeypatch):
    """Redis is up but no worker refreshes its health key: queueing would
    leave the job waiting forever, so it runs in-process instead."""
    from app.config import settings

    monkeypatch.setattr(settings, "redis_url", "redis://example:6379")
    queued = []

    class Pool:
        async def exists(self, key):
            return 0

        async def enqueue_job(self, name, **kw):
            queued.append(name)

    async def pool():
        return Pool()

    monkeypatch.setattr(jobs, "_get_pool", pool)
    done = asyncio.Event()

    async def job(ctx, x):
        done.set()

    monkeypatch.setitem(jobs._REGISTRY, "test_noworker", jobs.Job("test_noworker", job))
    assert await jobs.enqueue("test_noworker", x=1) == "inline"
    await asyncio.wait_for(done.wait(), 5)
    assert queued == []


# ---------------------------------------------------------------------------
# for_each_tenant
# ---------------------------------------------------------------------------

async def _second_school(db, billing: bool) -> Tenant:
    tid = uuid.uuid4()
    t = Tenant(id=tid, name=f"Jobs School {tid.hex[:6]}", slug=f"jobs-{tid.hex[:8]}",
               email=f"jobs-{tid.hex[:8]}@example.com", education_type="PRIMARY_SCHOOL",
               settings={"features": {"billing": billing}}, is_active=True,
               onboarding_completed=True)
    db.add(t)
    await db.commit()
    return t


async def test_for_each_tenant_sets_context_and_isolates_failures(db, test_tenant):
    other = await _second_school(db, billing=False)
    ours = {test_tenant.id, other.id}
    seen = {}

    async def fn(session, tenant_id):
        if tenant_id not in ours:
            return None
        assert get_tenant_id() == tenant_id
        seen[tenant_id] = True
        if tenant_id == other.id:
            raise RuntimeError("boom")
        return "ok"

    before = get_tenant_id_or_none()
    results = await jobs.for_each_tenant("test", fn)
    assert seen == {test_tenant.id: True, other.id: True}
    assert results[str(test_tenant.id)] == "ok"
    assert results[str(other.id)] == "failed"
    assert get_tenant_id_or_none() == before  # context put back


async def test_for_each_tenant_feature_filter(db, test_tenant):
    on = await _second_school(db, billing=True)
    off = await _second_school(db, billing=False)
    visited = set()

    async def fn(session, tenant_id):
        visited.add(tenant_id)

    await jobs.for_each_tenant("test", fn, feature="billing")
    assert on.id in visited
    assert off.id not in visited and test_tenant.id not in visited


async def test_for_each_tenant_rolls_back_a_failed_school(db, test_tenant):
    async def fn(session, tenant_id):
        if tenant_id != test_tenant.id:
            return None
        t = await session.get(Tenant, tenant_id)
        t.name = "Renamed by failed job"
        await session.flush()
        raise RuntimeError("after the write")

    await jobs.for_each_tenant("test", fn)
    await db.refresh(test_tenant)
    assert test_tenant.name != "Renamed by failed job"


# ---------------------------------------------------------------------------
# The jobs themselves (side effects stubbed: they must not touch other
# schools' real data in the shared dev database)
# ---------------------------------------------------------------------------

async def test_event_reminders_job_runs_per_school(db, test_tenant, monkeypatch):
    from app.services import event_service

    calls = []

    async def fake(session, tenant_id=None):
        assert tenant_id is not None and get_tenant_id() == tenant_id
        calls.append(tenant_id)
        return {"24h_sent": 1 if tenant_id == test_tenant.id else 0, "1h_sent": 0}

    monkeypatch.setattr(event_service, "send_due_reminders", fake)
    result = await jobs.run_now("event_reminders")
    assert test_tenant.id in calls
    assert result[str(test_tenant.id)] == {"24h_sent": 1, "1h_sent": 0}
    # Schools with nothing sent are left out of the summary.
    assert all(v == {"24h_sent": 1, "1h_sent": 0} for k, v in result.items() if k == str(test_tenant.id))


async def test_billing_overdue_job_only_for_billing_schools(db, test_tenant, monkeypatch):
    from app.services.billing_service import BillingService

    billing = await _second_school(db, billing=True)
    marked = []

    async def fake_check(self, session):
        marked.append(get_tenant_id())
        return 2 if get_tenant_id() == billing.id else 0

    monkeypatch.setattr(BillingService, "check_overdue_invoices", fake_check)
    result = await jobs.run_now("billing_overdue")
    assert billing.id in marked
    assert test_tenant.id not in marked  # billing off
    # Status marking only: reminders are the billing_reminders job.
    assert result[str(billing.id)] == {"marked": 2}


async def test_billing_reminders_job_only_for_billing_schools(db, test_tenant, monkeypatch):
    from app.services import billing_reminder_service
    from app.services import notification_outbox_service as outbox

    billing = await _second_school(db, billing=True)
    seen, kicked = [], []

    async def fake_run(session, tenant_id, now=None):
        assert get_tenant_id() == tenant_id
        seen.append(tenant_id)
        return {"invoices": 1, "email": 1} if tenant_id == billing.id else None

    async def fake_kick(session):
        kicked.append(get_tenant_id())

    monkeypatch.setattr(billing_reminder_service, "run_due_reminders", fake_run)
    monkeypatch.setattr(outbox, "kick_pending", fake_kick)
    result = await jobs.run_now("billing_reminders")
    assert billing.id in seen and test_tenant.id not in seen
    assert result[str(billing.id)] == {"invoices": 1, "email": 1}
    assert kicked.count(billing.id) == 1


async def test_year_end_job_calls_the_daily_run(monkeypatch):
    from app.services import year_end_service

    tid = uuid.uuid4()

    async def fake():
        return {tid: "ran"}

    monkeypatch.setattr(year_end_service, "run_due_year_ends", fake)
    assert await jobs.run_now("year_end") == {str(tid): "ran"}


async def test_reminder_scan_can_be_limited_to_one_school(db, test_tenant, test_admin, monkeypatch):
    import app.api.v1.events as events_api

    other = await _second_school(db, billing=False)
    soon = datetime.now(timezone.utc) + timedelta(hours=24)

    def event(tenant_id):
        return SchoolEvent(id=uuid.uuid4(), tenant_id=tenant_id, created_by=test_admin.id,
                           title="Jobs test event", event_type=EventType.OTHER.value,
                           scope=EventScope.SCHOOL.value, starts_at=soon,
                           timezone="Africa/Harare")

    mine, theirs = event(test_tenant.id), event(other.id)
    db.add_all([mine, theirs])
    await db.commit()
    sent = []

    async def fake_send(session, ev, label):
        sent.append(ev.id)

    monkeypatch.setattr(events_api, "_send_reminders", fake_send)
    from app.services.event_service import send_due_reminders

    stats = await send_due_reminders(db, tenant_id=test_tenant.id)
    await db.commit()
    assert stats["24h_sent"] == 1 and sent == [mine.id]
    await db.refresh(mine)
    await db.refresh(theirs)
    assert mine.reminder_24h_sent_at is not None
    assert theirs.reminder_24h_sent_at is None


# ---------------------------------------------------------------------------
# Railway start script
# ---------------------------------------------------------------------------

def _startup():
    path = Path(__file__).resolve().parents[2] / "scripts" / "startup.py"
    spec = importlib.util.spec_from_file_location("classup_startup_jobs", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("argv,env,expected", [
    (["startup.py"], {}, False),
    (["startup.py", "worker"], {}, True),
    (["startup.py"], {"WORKER_MODE": "true"}, True),
    (["startup.py"], {"WORKER_MODE": "TRUE "}, True),
    (["startup.py"], {"WORKER_MODE": "false"}, False),
])
def test_startup_picks_worker_or_web(argv, env, expected):
    assert _startup().is_worker(argv, env) is expected


def test_worker_start_execs_arq_without_migrations(monkeypatch):
    mod = _startup()
    calls = []
    monkeypatch.setattr(mod.os, "execvp", lambda prog, args: calls.append((prog, args)))
    monkeypatch.setattr(mod, "run_command", lambda *a, **k: calls.append(("run", a)))
    mod.worker_main()
    assert calls == [("arq", ["arq", "app.worker.WorkerSettings"])]


def test_railway_worker_config():
    text = (Path(__file__).resolve().parents[2] / ".railway" / "railway.ts").read_text()
    worker = text[text.index('service("classup-worker"'):]
    worker = worker[:worker.index("});")]
    assert 'start: "python scripts/startup.py worker"' in worker
    assert 'restartPolicyType: "ALWAYS"' in worker
    assert "healthcheck" not in worker


def test_worker_redis_rides_out_slow_dns(monkeypatch):
    """Railway's private DNS can be slow right after boot: a 1 s connect
    timeout crashed the first staging worker. Connects get 5 s and retries."""
    from app import worker

    monkeypatch.setattr(worker.settings, "redis_url", "redis://default:pw@redis.railway.internal:6379")
    rs = worker.redis_settings()
    assert rs.host == "redis.railway.internal" and rs.password == "pw"
    assert rs.conn_timeout >= 5
    assert rs.retry_on_timeout is True
    assert rs.retry is not None and rs.retry._retries >= 3
