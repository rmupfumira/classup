"""Scenario 21: the worker is told to stop (deploy / restart) mid-work.

Design §12.4. On SIGTERM the supervisor drains: both dispatchers stop
claiming and stop LISTEN; turns and sends in flight get the grace period
to commit / record their outcome while their heartbeats keep renewing the
lease; what is left is cancelled and recovered by its lease exactly as
after a crash; arq stops; the process exits 0.

- SIGTERM during a slow model call: the turn commits (DONE, one turn row,
  lease renewed during the drain), nothing new is claimed, and the reply
  is sent exactly once afterwards.
- SIGTERM during a slow Meta call: the send records ACCEPTED, no
  duplicate later.
- Grace exceeded: the turn is cancelled and re-run once by the next
  worker; a cancelled send goes UNKNOWN and is resolved with one copy.
- A claim not started when the drain begins is handed back unsent.
- A real worker process stopped by the OS signal drains and exits 0; a
  hard-killed one is recovered by the lease (QA-R-06).
- A turn whose database connection is killed (``pg_terminate_backend``)
  goes RETRY_WAIT / DB_ERROR and is answered once on retry (QA-R-06).
"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import text

from app.services.wa_bot import timing
from app.services.wa_bot.inbound_dispatcher import InboundDispatcher
from app.worker_runtime import Supervisor
from tests import wa_fakes as wf
from tests.test_wa_scenarios._support import (
    Clock,
    attempts_for,
    drain_outbound,
    expire_inbound_lease,
    inbound,
    make_inbound_due,
    parts_for,
    run_inbound,
    runner_with,
    send_inbound,
    sql,
    turns_for,
)

ROOT = Path(__file__).resolve().parents[2]
GREETING = "Hello! How can I help you today?"


async def _until(cond, timeout: float = 10.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        value = cond()
        if asyncio.iscoroutine(value):
            value = await value
        if value:
            return
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.05)


def _inbound_dispatcher(phone: str, llm, **kw) -> InboundDispatcher:
    kw.setdefault("drain_grace_s", 10.0)
    return InboundDispatcher(turn_runner=runner_with(llm), only_phones=[phone], listen=False,
                             poll_interval_s=0.1, heartbeat_s=0.3, **kw)


async def test_sigterm_during_a_slow_model_call_commits_the_turn(world, v2, ai_runtime):
    school = await world.school(ai=True)
    stranger = world.phone()
    llm = wf.FakeLLM([wf.Sleep(4.0, wf.respond(message=GREETING))])
    inbound_id = await send_inbound(school.phone, text="Hi there")
    inbound_d = _inbound_dispatcher(school.phone, llm)
    outbound_d = school.outbound(only_phones=[school.phone], poll_interval_s=0.1)
    sup = Supervisor(dispatchers={"wa-inbound": inbound_d, "wa-outbound": outbound_d},
                     arq_factory=None)
    task = asyncio.create_task(sup.run())

    await _until(lambda: llm.requests)          # the model call is in flight
    lease_at_stop = (await inbound(inbound_id)).lease_until
    sup.request_stop()                          # what the SIGTERM handler does
    await _until(lambda: inbound_d.draining and outbound_d.draining)
    await asyncio.sleep(1.0)
    row = await inbound(inbound_id)
    assert row.status == "PROCESSING" and row.lease_until > lease_at_stop  # heartbeat ran
    # Nothing new is claimed while draining.
    late_id = await send_inbound(stranger, text="hello")

    assert await asyncio.wait_for(task, 20) == 0
    row = await inbound(inbound_id)
    assert row.status == "DONE" and row.attempts == 1
    [turn] = await turns_for(inbound_id)
    assert turn.outcome == "REPLIED_AI" and turn.claim_id == row.claim_id
    assert inbound_d.turns_done == 1 and inbound_d.cancelled_on_drain == 0
    assert (await inbound(late_id)).status == "RECEIVED"

    # The next worker sends the committed reply exactly once.
    await drain_outbound(school)
    assert school.meta.texts_to(school.phone) == [GREETING]
    assert await run_inbound([school.phone]) == 0


async def test_sigterm_during_a_slow_meta_call_records_the_send(world, v2):
    school = await world.school()
    inbound_id = await send_inbound(school.phone, text="hello")
    assert await run_inbound([school.phone]) == 1
    school.meta.script = [wf.slow(wf.OK, 1.5)]
    outbound_d = school.outbound(only_phones=[school.phone], poll_interval_s=0.1,
                                 drain_grace_s=10.0)
    sup = Supervisor(dispatchers={"wa-outbound": outbound_d}, arq_factory=None)
    task = asyncio.create_task(sup.run())

    await _until(lambda: school.meta.requests)  # the call is in flight
    sup.request_stop()
    assert await asyncio.wait_for(task, 20) == 0

    [part] = await parts_for(inbound_id)
    assert part.state == "ACCEPTED" and part.claim_id is None
    [attempt] = await attempts_for(part.id)
    assert attempt.outcome == "ACCEPTED"
    assert outbound_d.cancelled_on_drain == 0
    await drain_outbound(school)
    assert len(school.meta.accepted_to(school.phone)) == 1


async def test_turn_past_the_grace_is_rerun_once(world, v2, ai_runtime):
    school = await world.school(ai=True)
    hang = wf.FakeLLM([wf.Sleep(30, wf.respond(message="late"))])
    inbound_id = await send_inbound(school.phone, text="Hi there")
    inbound_d = _inbound_dispatcher(school.phone, hang, drain_grace_s=0.5)
    sup = Supervisor(dispatchers={"wa-inbound": inbound_d}, arq_factory=None)
    task = asyncio.create_task(sup.run())
    await _until(lambda: hang.requests)
    sup.request_stop()
    assert await asyncio.wait_for(task, 10) == 0
    assert inbound_d.cancelled_on_drain == 1
    row = await inbound(inbound_id)
    assert row.status == "PROCESSING"            # left to its lease
    assert await turns_for(inbound_id) == [] and await parts_for(inbound_id) == []

    await expire_inbound_lease(inbound_id)
    ok = wf.FakeLLM([wf.respond(message=GREETING)])
    assert await run_inbound([school.phone], llm=ok) == 1
    row = await inbound(inbound_id)
    assert row.status == "DONE" and row.attempts == 2
    assert len(await turns_for(inbound_id)) == 1
    await drain_outbound(school)
    assert school.meta.texts_to(school.phone) == [GREETING]


async def test_send_past_the_grace_is_resolved_with_one_copy(world, v2):
    school = await world.school()
    inbound_id = await send_inbound(school.phone, text="hello")
    await run_inbound([school.phone])
    clock = Clock()
    school.meta.script = [wf.slow(wf.OK, 5.0)]
    outbound_d = school.outbound(only_phones=[school.phone], poll_interval_s=0.1,
                                 drain_grace_s=0.5, clock=clock)
    sup = Supervisor(dispatchers={"wa-outbound": outbound_d}, arq_factory=None)
    task = asyncio.create_task(sup.run())
    await _until(lambda: school.meta.requests)
    sup.request_stop()
    assert await asyncio.wait_for(task, 10) == 0
    assert outbound_d.cancelled_on_drain == 1
    assert school.meta.accepted == []            # cancelled before Meta created it
    [part] = await parts_for(inbound_id)
    assert part.state == "SENDING"
    [attempt] = await attempts_for(part.id)
    assert attempt.outcome == "PENDING"          # the call may have happened

    # The next worker: lease recovery -> UNKNOWN -> no receipt -> one retry.
    nxt = school.outbound(clock=clock)
    clock.advance(timing.PART_LEASE_TEXT_S + 1)
    await nxt.run_once(only_phones=[school.phone])
    assert (await parts_for(inbound_id))[0].state == "UNKNOWN"
    clock.advance(timing.UNKNOWN_RECONCILE_S + 1)
    await nxt.run_once(only_phones=[school.phone])          # no receipt → one retry
    clock.advance(max(timing.PART_RETRY_DELAYS_S) + 1)
    for _ in range(3):
        await nxt.run_once(only_phones=[school.phone])
    [part] = await parts_for(inbound_id)
    assert part.state == "ACCEPTED"
    assert [a.outcome for a in await attempts_for(part.id)] == ["AMBIGUOUS", "ACCEPTED"]
    assert len(school.meta.accepted_to(school.phone)) == 1


async def test_unstarted_claim_is_handed_back_unsent(world, v2):
    a, b = await world.school(), await world.school()
    for school in (a, b):
        await send_inbound(school.phone, text="hello")
        await run_inbound([school.phone])
    meta = wf.MetaMock()
    meta.script = [wf.slow(wf.OK, 1.0)]
    d = a.outbound(concurrency=1)
    d._service_factory = wf.service_factory(meta)
    pass_task = asyncio.create_task(d.run_once(only_phones=[a.phone, b.phone]))
    await _until(lambda: meta.requests)
    d.begin_drain()
    await asyncio.wait_for(pass_task, 10)
    assert d.released_on_drain == 1
    states = sorted([(await parts_for_phone_state(a.phone)), (await parts_for_phone_state(b.phone))])
    assert states == ["ACCEPTED", "PENDING"]
    pending_phone = a.phone if await parts_for_phone_state(a.phone) == "PENDING" else b.phone
    rows = await sql("SELECT count(*) AS n FROM whatsapp_outbound_attempts t "
                     "JOIN whatsapp_outbound_messages m ON m.id = t.part_id "
                     "WHERE m.to_phone = :p", p=pending_phone)
    assert rows[0]["n"] == 0                     # no attempt used
    assert len(meta.accepted) == 1


async def parts_for_phone_state(phone: str) -> str:
    from tests.test_wa_scenarios._support import parts_for_phone

    [part] = await parts_for_phone(phone)
    return part.state


# ---------------------------------------------------------------------------
# Real process termination (QA-R-06)
# ---------------------------------------------------------------------------

def _spawn_child(phone: str, ready: Path, turn_s: float) -> subprocess.Popen:
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    log_path = ready.with_suffix(".log")
    # Output goes to a file: an unread pipe fills up and blocks the child.
    with open(log_path, "w", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [sys.executable, "-m", "tests.wa_worker_child", phone, str(ready), str(turn_s)],
            cwd=str(ROOT), env=dict(os.environ), creationflags=flags,
            stdout=log, stderr=subprocess.STDOUT,
        )
    proc.log_path = log_path
    return proc


def _child_output(proc) -> str:
    return proc.log_path.read_text(encoding="utf-8", errors="replace")


async def _wait_ready(proc: subprocess.Popen, ready: Path, timeout: float = 60.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not ready.exists():
        if proc.poll() is not None:
            raise AssertionError(f"child exited early:\n{_child_output(proc)[-3000:]}")
        if asyncio.get_running_loop().time() > deadline:
            proc.kill()
            raise AssertionError(f"child never started:\n{_child_output(proc)[-3000:]}")
        await asyncio.sleep(0.1)


async def _wait_exit(proc: subprocess.Popen, timeout: float) -> int:
    deadline = asyncio.get_running_loop().time() + timeout
    while proc.poll() is None:
        if asyncio.get_running_loop().time() > deadline:
            proc.kill()
            raise AssertionError("child did not exit in time")
        await asyncio.sleep(0.1)
    return proc.returncode


async def test_real_worker_process_drains_on_the_stop_signal(world, v2, tmp_path):
    phone = world.phone()
    inbound_id = await send_inbound(phone, text="hello")
    ready = tmp_path / "ready"
    proc = _spawn_child(phone, ready, turn_s=3.0)
    await _wait_ready(proc, ready)
    if os.name == "nt":
        proc.send_signal(signal.CTRL_BREAK_EVENT)
    else:
        proc.send_signal(signal.SIGTERM)
    code = await _wait_exit(proc, 30)
    out = _child_output(proc)
    assert code == 0, out
    assert "turns_done=1 cancelled=0" in out
    row = await inbound(inbound_id)
    assert row.status == "DONE" and row.attempts == 1
    [turn] = await turns_for(inbound_id)
    assert turn.reason == "DRAIN_TEST"


async def test_hard_killed_worker_process_is_recovered_by_the_lease(world, v2, tmp_path):
    phone = world.phone()
    inbound_id = await send_inbound(phone, text="hello")
    ready = tmp_path / "ready"
    proc = _spawn_child(phone, ready, turn_s=30.0)
    await _wait_ready(proc, ready)
    proc.kill()                                  # no drain, no cleanup
    await _wait_exit(proc, 15)
    row = await inbound(inbound_id)
    assert row.status == "PROCESSING" and row.attempts == 1
    assert await turns_for(inbound_id) == []

    await expire_inbound_lease(inbound_id)
    assert await run_inbound([phone]) == 1       # the real pipeline: unknown sender
    row = await inbound(inbound_id)
    assert row.status == "DONE" and row.attempts == 2
    assert len(await turns_for(inbound_id)) == 1


async def test_killed_db_connection_mid_turn_is_retried(world, v2, monkeypatch):
    """QA-R-06: the turn session's backend is terminated for real
    (``pg_terminate_backend``) before ``remember_business_number``'s
    savepoint runs. The turn fails as a DB error (RETRY_WAIT / DB_ERROR,
    nothing committed), the pool discards the dead connection, and the
    retry answers once."""
    from app.database import engine
    from app.services.wa_bot import inbound_steps as steps

    school = await world.school()
    inbound_id = await send_inbound(school.phone, text="hello")
    original = steps.remember_business_number
    killed: list[int] = []

    async def kill_then_remember(session, display):
        if not killed:
            pid = (await session.execute(text("SELECT pg_backend_pid()"))).scalar()
            async with engine.connect() as other:
                await other.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
                await other.commit()
            killed.append(pid)
        return await original(session, display)

    monkeypatch.setattr(steps, "remember_business_number", kill_then_remember)
    assert await run_inbound([school.phone]) == 1
    row = await inbound(inbound_id)
    assert killed and row.status == "RETRY_WAIT" and row.last_error_class == "DB_ERROR"
    assert await turns_for(inbound_id) == [] and await parts_for(inbound_id) == []

    await make_inbound_due(inbound_id)
    assert await run_inbound([school.phone]) == 1
    row = await inbound(inbound_id)
    assert row.status == "DONE" and len(await turns_for(inbound_id)) == 1
    await drain_outbound(school)
    assert len(school.meta.accepted_to(school.phone)) == 1


pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")
