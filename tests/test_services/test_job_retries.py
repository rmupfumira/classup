"""Retries with backoff and the dead-letter store for jobs (audit F-21).

* a failing @background job is retried up to max_attempts, with the
  configured backoff, on the worker (arq Retry) and in-process;
* after the last attempt it lands in job_dead_letters, once per
  job + kwargs + school while open (repeats bump failure_count);
* scheduled per-school failures are recorded and closed again when a
  later run succeeds for that school;
* super admins can list, re-run and dismiss dead letters.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from arq.worker import Retry
from sqlalchemy import delete, select

from app import jobs
from app.database import get_db_context
from app.models import JobDeadLetter, Tenant


def _job_name() -> str:
    return f"test_dl_{uuid.uuid4().hex[:10]}"


async def _rows(name: str) -> list[JobDeadLetter]:
    async with get_db_context() as db:
        return list((await db.execute(
            select(JobDeadLetter).where(JobDeadLetter.job_name == name)
            .order_by(JobDeadLetter.created_at)
        )).scalars().all())


async def _drop(names):
    async with get_db_context() as db:
        await db.execute(delete(JobDeadLetter).where(JobDeadLetter.job_name.in_(names)))
        await db.commit()


# ---------------------------------------------------------------------------
# Job definition
# ---------------------------------------------------------------------------

def test_background_defaults_and_per_job_config(monkeypatch):
    jobs.all_jobs()  # register the real jobs before copying the registry
    monkeypatch.setattr(jobs, "_REGISTRY", dict(jobs._REGISTRY))

    @jobs.background("retry_cfg_default")
    async def a(ctx): ...

    @jobs.background("retry_cfg_custom", max_attempts=5, retry_delays=(1, 2))
    async def b(ctx): ...

    default, custom = jobs.get_job("retry_cfg_default"), jobs.get_job("retry_cfg_custom")
    assert default.max_attempts == jobs.DEFAULT_MAX_ATTEMPTS == 3
    assert default.retry_delays == jobs.DEFAULT_RETRY_DELAYS
    assert custom.max_attempts == 5
    # The last delay repeats.
    assert [custom.retry_delay(n) for n in (1, 2, 3, 4)] == [1, 2, 2, 2]

    with pytest.raises(ValueError):
        jobs.background("retry_cfg_bad", max_attempts=0)


def test_worker_function_gives_arq_one_spare_try(monkeypatch):
    from app import worker

    async def f(ctx): ...

    monkeypatch.setitem(jobs._REGISTRY, "retry_spare",
                        jobs.Job("retry_spare", f, max_attempts=3, timeout=60))
    fn = {f.name: f for f in worker._functions()}["retry_spare"]
    assert fn.max_tries == 4
    assert fn.timeout_s == 90  # backstop above the wrapper's own timeout


def test_whatsapp_inbound_is_retried():
    job = jobs.get_job("whatsapp_inbound")
    assert job.max_attempts >= 2 and job.retry_delays


# ---------------------------------------------------------------------------
# Worker path (arq Retry)
# ---------------------------------------------------------------------------

async def test_worker_attempt_asks_arq_to_retry_with_backoff():
    name = _job_name()

    async def boom(ctx, x):
        raise RuntimeError("transient")

    job = jobs.Job(name, boom, max_attempts=3, retry_delays=(7, 40))
    with pytest.raises(Retry) as exc:
        await jobs.run_with_retries(job, {"x": 1}, attempt=1)
    assert exc.value.defer_score == 7000
    with pytest.raises(Retry) as exc:
        await jobs.run_with_retries(job, {"x": 1}, attempt=2)
    assert exc.value.defer_score == 40000
    assert await _rows(name) == []  # nothing dead-lettered yet


async def test_worker_last_attempt_is_dead_lettered(test_tenant):
    name = _job_name()

    async def boom(ctx, report_id):
        raise ValueError("still broken")

    job = jobs.Job(name, boom, max_attempts=2, retry_delays=(1,))
    try:
        with pytest.raises(ValueError):
            await jobs.run_with_retries(job, {"report_id": "r-1"}, attempt=2)
        rows = await _rows(name)
        assert len(rows) == 1
        row = rows[0]
        assert row.kind == "BACKGROUND"
        assert row.kwargs == {"report_id": "r-1"}
        assert row.attempts == 2 and row.failure_count == 1
        assert "ValueError: still broken" in row.error
        # Tenant taken from the job's tenant context.
        assert row.tenant_id == test_tenant.id
        assert row.resolved_at is None

        # Same job + kwargs failing again: the open row is bumped.
        with pytest.raises(ValueError):
            await jobs.run_with_retries(job, {"report_id": "r-1"}, attempt=2)
        rows = await _rows(name)
        assert len(rows) == 1 and rows[0].failure_count == 2
    finally:
        await _drop([name])


async def test_worker_success_after_retry_records_nothing():
    name = _job_name()

    async def ok(ctx):
        return ctx["job_try"]

    job = jobs.Job(name, ok, max_attempts=3, retry_delays=(1,))
    assert await jobs.run_with_retries(job, {}, attempt=2, ctx={"redis": None}) == 2
    assert await _rows(name) == []


async def test_timeout_counts_as_a_failed_attempt():
    name = _job_name()

    async def slow(ctx):
        await asyncio.sleep(5)

    job = jobs.Job(name, slow, max_attempts=1, timeout=0.05)
    try:
        with pytest.raises(asyncio.TimeoutError):
            await jobs.run_with_retries(job, {}, attempt=1)
        rows = await _rows(name)
        assert len(rows) == 1 and "Timed out" in rows[0].error
    finally:
        await _drop([name])


# ---------------------------------------------------------------------------
# In-process fallback (no Redis)
# ---------------------------------------------------------------------------

async def test_inline_fallback_retries_then_succeeds(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "redis_url", None)
    name = _job_name()
    tries = []

    async def flaky(ctx, n):
        tries.append(ctx["job_try"])
        if len(tries) < 3:
            raise RuntimeError("flaky")

    monkeypatch.setitem(jobs._REGISTRY, name,
                        jobs.Job(name, flaky, max_attempts=3, retry_delays=(0.01,)))
    assert await jobs.enqueue(name, n=1) == "inline"
    await jobs.drain_inline(10)
    assert tries == [1, 2, 3]
    assert await _rows(name) == []


async def test_inline_fallback_dead_letters_after_last_attempt(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "redis_url", None)
    name = _job_name()
    tries = []

    async def broken(ctx, inbound_id):
        tries.append(ctx["job_try"])
        raise RuntimeError("db down")

    monkeypatch.setitem(jobs._REGISTRY, name,
                        jobs.Job(name, broken, max_attempts=2, retry_delays=(0.01,)))
    try:
        assert await jobs.enqueue(name, inbound_id="abc") == "inline"
        await jobs.drain_inline(10)
        assert tries == [1, 2]
        rows = await _rows(name)
        assert len(rows) == 1 and rows[0].attempts == 2
        assert rows[0].kwargs == {"inbound_id": "abc"}
    finally:
        await _drop([name])


async def test_enqueue_accepts_a_kwarg_called_name(monkeypatch):
    # Dead-letter re-runs pass stored kwargs straight back to enqueue.
    from app.config import settings

    monkeypatch.setattr(settings, "redis_url", None)
    got = {}

    async def j(ctx, name):
        got["name"] = name

    monkeypatch.setitem(jobs._REGISTRY, "kw_name_test", jobs.Job("kw_name_test", j))
    assert await jobs.enqueue("kw_name_test", name="x") == "inline"
    await jobs.drain_inline(5)
    assert got == {"name": "x"}


async def test_inline_retry_waits_are_capped(monkeypatch):
    slept = []

    async def fake_sleep(s):
        slept.append(s)

    async def broken(ctx):
        raise RuntimeError("x")

    monkeypatch.setattr(jobs.asyncio, "sleep", fake_sleep)

    async def no_record(*a, **k):
        return None

    monkeypatch.setattr(jobs, "record_dead_letter", no_record)
    job = jobs.Job("cap_test", broken, max_attempts=2, retry_delays=(600,))
    assert await jobs.run_with_retries(job, {}, inline=True) is None
    assert slept == [jobs.INLINE_MAX_RETRY_DELAY]


async def test_dead_letter_store_down_never_raises(monkeypatch):
    def broken_factory():
        raise ConnectionError("no db")

    # Must only log.
    await jobs.record_dead_letter("x", error="e", session_factory=broken_factory)


# ---------------------------------------------------------------------------
# Scheduled jobs
# ---------------------------------------------------------------------------

async def _school(db) -> Tenant:
    tid = uuid.uuid4()
    t = Tenant(id=tid, name=f"DL School {tid.hex[:6]}", slug=f"dl-{tid.hex[:8]}",
               email=f"dl-{tid.hex[:8]}@example.com", education_type="PRIMARY_SCHOOL",
               settings={"features": {}}, is_active=True, onboarding_completed=True)
    db.add(t)
    await db.commit()
    return t


async def test_scheduled_school_failure_recorded_then_recovered(db, test_tenant):
    name = _job_name()
    fail = {"on": True}

    async def fn(session, tenant_id):
        if tenant_id != test_tenant.id:
            return None
        if fail["on"]:
            raise RuntimeError("school broke")
        return "ok"

    try:
        await jobs.for_each_tenant(name, fn)
        rows = await _rows(name)
        assert len(rows) == 1
        assert rows[0].kind == "SCHEDULED" and rows[0].tenant_id == test_tenant.id
        assert "school broke" in rows[0].error

        await jobs.for_each_tenant(name, fn)  # fails again: same row
        rows = await _rows(name)
        assert len(rows) == 1 and rows[0].failure_count == 2

        fail["on"] = False
        await jobs.for_each_tenant(name, fn)
        rows = await _rows(name)
        assert rows[0].resolved_at is not None and rows[0].resolution == "RECOVERED"
    finally:
        await _drop([name])


async def test_only_tenant_limits_a_rerun(db, test_tenant):
    other = await _school(db)
    visited = []

    async def fn(session, tenant_id):
        visited.append(tenant_id)

    token = jobs._only_tenant.set(other.id)
    try:
        await jobs.for_each_tenant("only_test", fn)
    finally:
        jobs._only_tenant.reset(token)
    assert visited == [other.id]
    await db.delete(await db.get(Tenant, other.id))
    await db.commit()


async def test_crashed_cron_tick_is_dead_lettered(monkeypatch):
    from app import worker

    name = _job_name()

    async def crash(ctx):
        raise RuntimeError("whole tick")

    job = jobs.Job(name, crash, scheduled=True, minute={0})
    try:
        with pytest.raises(RuntimeError):
            await worker._with_heartbeat(job)({})
        rows = await _rows(name)
        assert len(rows) == 1 and rows[0].kind == "SCHEDULED" and rows[0].tenant_id is None
    finally:
        await _drop([name])


# ---------------------------------------------------------------------------
# Super admin: list / re-run / dismiss
# ---------------------------------------------------------------------------

async def test_rerun_requeues_background_job_and_closes_row(monkeypatch):
    from app.services import job_dead_letter_service as svc

    name = _job_name()

    async def j(ctx, inbound_id):
        return None

    monkeypatch.setitem(jobs._REGISTRY, name, jobs.Job(name, j))
    queued = []

    async def fake_enqueue(job_name, /, **kw):
        queued.append((job_name, kw))
        return "queued"

    monkeypatch.setattr(jobs, "enqueue", fake_enqueue)
    await jobs.record_dead_letter(name, kwargs={"inbound_id": "i-1"}, error="E")
    try:
        async with get_db_context() as db:
            listed = await svc.list_dead_letters(db)
            mine = [r for r in listed if r["job_name"] == name]
            assert len(mine) == 1 and mine[0]["kwargs"] == {"inbound_id": "i-1"}
            assert await svc.count_open(db) >= 1

            data = await svc.rerun(db, uuid.UUID(mine[0]["id"]), user_id=None)
            await db.commit()
        assert queued == [(name, {"inbound_id": "i-1"})]
        assert data["resolution"] == "RERUN" and data["queued"] == "queued"
        rows = await _rows(name)
        assert rows[0].resolved_at is not None and rows[0].rerun_count == 1

        # Closed rows are hidden by default and can't be re-run twice.
        async with get_db_context() as db:
            assert name not in {r["job_name"] for r in await svc.list_dead_letters(db)}
            assert name in {r["job_name"] for r in await svc.list_dead_letters(db, include_resolved=True)}
            from app.exceptions import ValidationException

            with pytest.raises(ValidationException):
                await svc.rerun(db, rows[0].id, user_id=None)
    finally:
        await _drop([name])


async def test_rerun_of_a_scheduled_failure_queues_scheduled_rerun(monkeypatch, test_tenant):
    from app.services import job_dead_letter_service as svc

    queued = []

    async def fake_enqueue(job_name, /, **kw):
        queued.append((job_name, kw))
        return "queued"

    monkeypatch.setattr(jobs, "enqueue", fake_enqueue)
    await jobs.record_dead_letter("event_reminders", kind="SCHEDULED",
                                  tenant_id=test_tenant.id, error="E")
    try:
        async with get_db_context() as db:
            row = (await db.execute(select(JobDeadLetter).where(
                JobDeadLetter.job_name == "event_reminders",
                JobDeadLetter.tenant_id == test_tenant.id,
                JobDeadLetter.resolved_at.is_(None),
            ))).scalar_one()
            await svc.rerun(db, row.id, user_id=None)
            await db.commit()
        assert queued == [("scheduled_rerun",
                           {"job_name": "event_reminders", "tenant_id": str(test_tenant.id)})]
    finally:
        async with get_db_context() as db:
            await db.execute(delete(JobDeadLetter).where(
                JobDeadLetter.job_name == "event_reminders",
                JobDeadLetter.tenant_id == test_tenant.id,
            ))
            await db.commit()


async def test_scheduled_rerun_job_runs_one_school(monkeypatch, test_tenant):
    from app.services import event_service

    calls = []

    async def fake(session, tenant_id=None):
        calls.append(tenant_id)
        return {"24h_sent": 0, "1h_sent": 0}

    monkeypatch.setattr(event_service, "send_due_reminders", fake)
    await jobs.run_now("scheduled_rerun", job_name="event_reminders",
                       tenant_id=str(test_tenant.id))
    assert calls == [test_tenant.id]

    with pytest.raises(ValueError):
        await jobs.run_now("scheduled_rerun", job_name="whatsapp_inbound")


async def test_dismiss_closes_without_rerun():
    from app.services import job_dead_letter_service as svc

    name = _job_name()
    await jobs.record_dead_letter(name, error="E")
    try:
        row = (await _rows(name))[0]
        async with get_db_context() as db:
            data = await svc.dismiss(db, row.id, user_id=None)
            await db.commit()
        assert data["resolution"] == "DISMISSED"
    finally:
        await _drop([name])


async def test_admin_api_is_super_admin_only(test_tenant, test_admin):
    from fastapi import HTTPException

    from app.api.v1 import admin as admin_api

    async with get_db_context() as db:
        with pytest.raises(HTTPException) as exc:
            await admin_api.list_job_dead_letters(include_resolved=False, limit=10, db=db)
    assert exc.value.status_code == 403


async def test_admin_jobs_page_renders_for_super_admin(db):
    import httpx

    from app.main import app
    from app.models import User
    from app.models.user import Role
    from app.utils.security import create_access_token, hash_password

    name = _job_name()
    await jobs.record_dead_letter(name, kwargs={"inbound_id": "<b>x</b>"}, error="Boom <script>")
    sa = User(id=uuid.uuid4(), tenant_id=None, email=f"sa-{uuid.uuid4().hex[:8]}@t.test",
              password_hash=hash_password("x"), first_name="Sa", last_name="Admin",
              role=Role.SUPER_ADMIN.value, is_active=True)
    db.add(sa)
    await db.commit()
    try:
        token = create_access_token(sa.id, None, sa.role, sa.first_name)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://testserver",
                                     cookies={"access_token": token}) as c:
            r = await c.get("/admin/jobs")
        assert r.status_code == 200
        assert name in r.text and "Re-run" in r.text
        assert "<script>" not in r.text.split("Boom", 1)[1][:40]  # escaped
    finally:
        await _drop([name])
        await db.delete(sa)
        await db.commit()


async def test_admin_api_lists_for_super_admin():
    from app.api.v1 import admin as admin_api
    from app.utils.tenant_context import _current_user_id, _current_user_role

    name = _job_name()
    await jobs.record_dead_letter(name, error="E")
    t_role = _current_user_role.set("SUPER_ADMIN")
    t_user = _current_user_id.set(uuid.uuid4())
    try:
        async with get_db_context() as db:
            resp = await admin_api.list_job_dead_letters(include_resolved=False, limit=500, db=db)
        assert name in {r["job_name"] for r in resp.data}
    finally:
        _current_user_role.reset(t_role)
        _current_user_id.reset(t_user)
        await _drop([name])
