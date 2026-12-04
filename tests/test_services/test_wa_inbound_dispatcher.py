"""WS-A: the inbound dispatcher (design §14, §16).

A fake ``turn_runner`` stands in for WS-C's ``pipeline.run_turn``. Covers
the plan commit, heartbeat loss cancelling the turn, the turn deadline,
retry → DEAD, the backlog supersede rule (parity with the legacy
``_superseded_ids``), the stale-backlog rule, provider_ts ordering
through the dispatcher, correlation, and LISTEN-driven wake-up.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from app.api.v1 import whatsapp as legacy
from app.database import get_db_context
from app.models.whatsapp_bot_turn import TurnOutcome
from app.observability import get_request_id
from app.services import whatsapp_identity
from app.services.wa_bot import claims, inbound_dispatcher
from app.services.wa_bot._frozen import freeze
from app.services.wa_bot.errors import CapabilityError, ErrorCode
from app.services.wa_bot.inbound_dispatcher import InboundDispatcher, classify_error
from app.services.wa_bot.notify import WA_WORK, notify
from app.services.wa_bot.plan import PartKind, Plan, PlannedPart, TurnRecord
from app.utils.rls import rls_bypass
from tests.test_services._wa_inbound_support import (  # noqa: F401  (fixtures)
    dead_letters_for,
    execute,
    expire_lease,
    insert_inbound,
    make_due,
    parts_for,
    row,
    turns_for,
)
from tests.test_services._wa_inbound_support import outbound_stub as _outbound_stub_fixture  # noqa: F401,E501
from tests.test_services._wa_inbound_support import phones as _phones_fixture  # noqa: F401


@pytest.fixture(autouse=True)
def _no_redis(monkeypatch):
    async def _none():
        return None

    monkeypatch.setattr(whatsapp_identity, "_redis_client", _none)


def _reply(claim: claims.Claim, body: str = "ok") -> Plan:
    return Plan(
        parts=(PlannedPart(kind=PartKind.TEXT.value, body=body, payload=freeze({}),
                           dedupe_suffix="p0"),),
        turn=TurnRecord(outcome=TurnOutcome.REPLIED_MENU, mode="MENU"),
        conversation=None, tenant_id=None, user_id=None, to_phone=claim.from_phone,
    )


class Recorder:
    """A fake turn runner that records what it saw."""

    def __init__(self, behaviour=None):
        self.calls: list[claims.Claim] = []
        self.context: list[tuple] = []
        self.behaviour = behaviour

    async def __call__(self, claim: claims.Claim) -> Plan:
        self.calls.append(claim)
        self.context.append((claims.current_inbound_id(), claims.current_claim_id(),
                             get_request_id()))
        if self.behaviour is not None:
            return await self.behaviour(claim)
        return _reply(claim)


def _dispatcher(runner, **kw) -> InboundDispatcher:
    kw.setdefault("listen", False)
    return InboundDispatcher(turn_runner=runner, **kw)


async def _drain(d: InboundDispatcher, phone: str, rounds: int = 10) -> None:
    for _ in range(rounds):
        if await d.run_once(only_phones=[phone]) == 0:
            return


class TestTurn:
    async def test_runs_the_turn_and_commits_the_plan(self, phones, outbound_stub):
        p = phones()
        mid = await insert_inbound(p)
        runner = Recorder()
        d = _dispatcher(runner)
        assert await d.run_once(only_phones=[p]) == 1
        assert (await row(mid)).status == "DONE"
        [part] = await parts_for(mid)
        assert part.body_text == "ok"
        assert d.turns_done == 1
        # Correlation inside the turn: inbound id, claim id, request id.
        [(inbound_id, claim_id, request_id)] = runner.context
        assert inbound_id == mid and claim_id == runner.calls[0].claim_id
        assert request_id == str(mid)

    async def test_messages_are_answered_in_provider_ts_order(self, phones, outbound_stub):
        p = phones()
        t0 = datetime.now(UTC) - timedelta(seconds=30)
        # The older message is flow-critical (STOP), so the backlog rule
        # keeps both and only the order is under test.
        late =await insert_inbound(p, text_body="hello", provider_ts=t0 + timedelta(seconds=2))
        early = await insert_inbound(p, text_body="STOP", provider_ts=t0,
                                     created_at=datetime.now(UTC) + timedelta(seconds=1))
        runner = Recorder()
        await _drain(_dispatcher(runner), p)
        assert [c.inbound_id for c in runner.calls] == [early, late]

    async def test_heartbeat_loss_cancels_the_turn(self, phones, outbound_stub):
        p = phones()
        mid = await insert_inbound(p)
        cancelled = asyncio.Event()
        takeover: list[asyncio.Future] = []

        async def _paused(claim):
            # Another worker takes over while this one is "paused"; the
            # heartbeat may notice at any await below.
            async def _takeover():
                await expire_lease(claim.inbound_id)
                return await claims.claim_next(limit=1, only_phones=[p])

            takeover.append(asyncio.ensure_future(_takeover()))
            try:
                await asyncio.shield(takeover[0])
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled.set()
                raise
            return _reply(claim)

        d = _dispatcher(Recorder(_paused), heartbeat_s=0.05)
        started = asyncio.get_running_loop().time()
        assert await d.run_once(only_phones=[p]) == 1
        assert asyncio.get_running_loop().time() - started < 5
        assert cancelled.is_set() and d.claims_lost == 1
        [new_claim] = await takeover[0]
        r = await row(mid)
        assert r.status == "PROCESSING" and r.claim_id == new_claim.claim_id  # the new owner
        assert await parts_for(mid) == [] and await turns_for(mid) == []

    async def test_unconfirmable_heartbeat_cancels_after_the_lease(self, phones, monkeypatch):
        """A blocked heartbeat connection: once a whole lease passes with
        no confirmed renewal, the turn is cancelled."""
        p = phones()
        await insert_inbound(p)

        async def _blocked(claim):
            await asyncio.sleep(60)

        monkeypatch.setattr(claims, "heartbeat", _blocked)
        cancelled = asyncio.Event()

        async def _slow(claim):
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        d = _dispatcher(Recorder(_slow), heartbeat_s=0.05, lease_s=0.3)
        await d.run_once(only_phones=[p])
        assert cancelled.is_set() and d.claims_lost == 1

    async def test_turn_deadline_goes_to_retry_wait(self, phones):
        p = phones()
        mid = await insert_inbound(p)

        async def _hang(claim):
            await asyncio.sleep(10)

        d = _dispatcher(Recorder(_hang), turn_deadline_s=0.2, task_timeout_s=5)
        await d.run_once(only_phones=[p])
        r = await row(mid)
        assert r.status == "RETRY_WAIT" and r.last_error_class == "TURN_DEADLINE"

    async def test_failures_retry_then_die_with_apology(self, phones, outbound_stub):
        p = phones()
        mid = await insert_inbound(p)

        async def _down(claim):
            raise CapabilityError(ErrorCode.DEPENDENCY_UNAVAILABLE, "subscription load")

        d = _dispatcher(Recorder(_down))
        for _ in range(3):
            assert await d.run_once(only_phones=[p]) == 1
            await make_due(mid)
        r = await row(mid)
        assert r.status == "DEAD" and r.last_error_class == "DEPENDENCY_UNAVAILABLE"
        assert len(await dead_letters_for(mid)) == 1
        assert [x.kind for x in await parts_for(mid)] == ["apology"]

    async def test_repeated_internal_error_dies_early(self, phones, outbound_stub):
        p = phones()
        mid = await insert_inbound(p)

        async def _bug(claim):
            raise KeyError("bug")

        d = _dispatcher(Recorder(_bug))
        await d.run_once(only_phones=[p])
        assert (await row(mid)).status == "RETRY_WAIT"
        await make_due(mid)
        await d.run_once(only_phones=[p])
        r = await row(mid)
        assert r.status == "DEAD" and r.attempts == 2

    async def test_reclaim_after_last_attempt_crashed_goes_dead(self, phones, outbound_stub):
        p = phones()
        mid = await insert_inbound(p)
        await execute("UPDATE whatsapp_inbound_messages SET attempts = :n WHERE id = :id",
                      n=3, id=mid)
        runner = Recorder()
        await _dispatcher(runner).run_once(only_phones=[p])
        assert runner.calls == []
        assert (await row(mid)).status == "DEAD"

    async def test_commit_failure_is_logged_once_without_parameters(
        self, phones, outbound_stub, monkeypatch, caplog,
    ):
        import logging

        from sqlalchemy.exc import DataError

        p = phones()
        mid = await insert_inbound(p)

        async def _commit_fails(claim, plan):
            raise DataError("INSERT INTO whatsapp_outbound_messages ...",
                            {"body_text": "Thabo owes R1,250", "to_phone": p},
                            Exception("value too long for Thabo"))

        monkeypatch.setattr(claims, "commit_plan", _commit_fails)
        with caplog.at_level(logging.INFO):
            await _dispatcher(Recorder()).run_once(only_phones=[p])
        # The test database echoes SQL (sqlalchemy.engine); only our logs count.
        ours = [r for r in caplog.records if r.name.startswith("app.")]
        text_logged = "\n".join(
            r.getMessage() + (logging.Formatter().formatException(r.exc_info)
                              if r.exc_info else "")
            for r in ours
        )
        assert "Thabo" not in text_logged and p not in text_logged
        failures = [r for r in ours if "turn failed" in r.getMessage()]
        assert len(failures) == 1 and failures[0].exc_info is None
        assert all(r.exc_info is None for r in ours if r.levelno >= logging.ERROR)
        r = await row(mid)
        assert r.status == "RETRY_WAIT" and r.last_error_class == "DB_ERROR"

    async def test_backlog_check_failure_goes_to_retry_wait(self, phones, monkeypatch):
        p = phones()
        mid = await insert_inbound(p)

        async def _broken(self, claim):
            raise ConnectionRefusedError("db down")

        monkeypatch.setattr(InboundDispatcher, "_backlog_verdict", _broken)
        runner = Recorder()
        await _dispatcher(runner).run_once(only_phones=[p])
        assert runner.calls == []
        r = await row(mid)
        assert r.status == "RETRY_WAIT" and r.last_error_class == "DB_ERROR"
        assert r.next_attempt_at is not None

    async def test_repeated_backlog_bug_dies_early(self, phones, monkeypatch, outbound_stub):
        p = phones()
        mid = await insert_inbound(p)

        async def _bug(self, claim):
            raise KeyError("bug")

        monkeypatch.setattr(InboundDispatcher, "_backlog_verdict", _bug)
        d = _dispatcher(Recorder())
        await d.run_once(only_phones=[p])
        await make_due(mid)
        await d.run_once(only_phones=[p])
        r = await row(mid)
        assert r.status == "DEAD" and r.last_error_class == "INTERNAL"

    def test_error_classes(self):
        assert classify_error(TimeoutError()) == "TURN_DEADLINE"
        assert classify_error(CapabilityError(ErrorCode.TIMEOUT)) == "TIMEOUT"
        assert classify_error(CapabilityError(ErrorCode.NOT_ALLOWED)) == "INTERNAL"
        assert classify_error(ConnectionRefusedError()) == "DB_ERROR"
        assert classify_error(ValueError()) == "INTERNAL"

    def test_timeouts_must_nest(self):
        with pytest.raises(ValueError):
            InboundDispatcher(turn_deadline_s=10, task_timeout_s=10)


class TestBacklog:
    async def _legacy_skip(self, phone: str, ids) -> set:
        with rls_bypass("test: legacy supersede"):
            async with get_db_context() as db:
                return await legacy._superseded_ids(db, phone, list(ids))

    @pytest.mark.parametrize("texts,interactive,expected_skipped", [
        (["hi", "menu", "balance"], None, {0, 1}),
        (["hi", "STOP", "balance"], None, {0}),                 # STOP is never skipped
        (["hi", None, "balance"], "menu:contact", set()),       # a contact step keeps all
        (["LINK CLASSUP 123456", "hello"], None, set()),        # link codes kept
    ])
    async def test_supersede_parity_with_the_legacy_rule(
        self, phones, outbound_stub, texts, interactive, expected_skipped,
    ):
        p = phones()
        now = datetime.now(UTC) - timedelta(minutes=5)
        ids = []
        for i, t in enumerate(texts):
            kw = {"interactive_id": interactive} if t is None else {"text_body": t}
            ids.append(await insert_inbound(p, provider_ts=now + timedelta(seconds=i),
                                            created_at=now + timedelta(seconds=i), **kw))
        legacy_skip = await self._legacy_skip(p, ids)
        assert legacy_skip == {ids[i] for i in expected_skipped}

        runner = Recorder()
        await _drain(_dispatcher(runner), p)
        statuses = {mid: (await row(mid)).status for mid in ids}
        skipped = {mid for mid, s in statuses.items() if s == "SKIPPED"}
        assert skipped == legacy_skip
        assert {c.inbound_id for c in runner.calls} == set(ids) - legacy_skip
        for mid in skipped:
            assert (await row(mid)).auto_reply_error == legacy.SUPERSEDED

    async def test_no_skip_beyond_the_catch_up_window(self, phones, outbound_stub):
        p = phones()
        t0 = datetime.now(UTC) - timedelta(hours=3)
        old = await insert_inbound(p, text_body="hi", provider_ts=t0, created_at=t0)
        await insert_inbound(p, text_body="hi again",
                             provider_ts=t0 + timedelta(hours=2), created_at=t0 + timedelta(hours=2))
        runner = Recorder()
        await _drain(_dispatcher(runner), p)
        assert (await row(old)).status == "DONE"
        assert len(runner.calls) == 2

    async def test_late_older_chitchat_after_an_answered_message_is_skipped(
        self, phones, outbound_stub,
    ):
        p = phones()
        t0 = datetime.now(UTC) - timedelta(minutes=2)
        answered = await insert_inbound(p, text_body="balance", provider_ts=t0)
        runner = Recorder()
        await _drain(_dispatcher(runner), p)
        assert (await row(answered)).status == "DONE"
        late = await insert_inbound(p, text_body="hi", provider_ts=t0 - timedelta(seconds=20))
        await _drain(_dispatcher(runner), p)
        assert (await row(late)).status == "SKIPPED"
        assert len(runner.calls) == 1

    async def test_stale_chitchat_gets_no_reply(self, phones, outbound_stub):
        p = phones()
        old = datetime.now(UTC) - timedelta(hours=7)
        mid = await insert_inbound(p, text_body="hello", provider_ts=old, created_at=old)
        runner = Recorder()
        await _drain(_dispatcher(runner), p)
        assert runner.calls == []
        assert (await row(mid)).status == "DONE"
        [turn] = await turns_for(mid)
        assert turn["outcome"] == "NO_REPLY" and turn["reason"] == inbound_dispatcher.STALE_REASON
        assert await parts_for(mid) == []

    @pytest.mark.parametrize("word", ["STOP", "START"])
    async def test_stale_stop_and_start_still_run(self, phones, outbound_stub, word):
        p = phones()
        old = datetime.now(UTC) - timedelta(hours=7)
        await insert_inbound(p, text_body=word, provider_ts=old, created_at=old)
        runner = Recorder()
        await _drain(_dispatcher(runner), p)
        assert len(runner.calls) == 1

    @pytest.mark.parametrize("kind", ["contact", "image", "link"])
    async def test_stale_flow_critical_messages_get_no_reply(
        self, phones, outbound_stub, kind,
    ):
        """Rows the legacy pipeline abandoned (days old, still RECEIVED)
        are closed with no reply when the flag is turned on, and they do
        not hold up the sender's fresh message."""
        p = phones()
        old = datetime.now(UTC) - timedelta(days=2)
        kw = {"contact": {"interactive_id": "menu:contact"},
              "image": {"msg_type": "image"},
              "link": {"text_body": "LINK CLASSUP 123456"}}[kind]
        stale = await insert_inbound(p, provider_ts=old, created_at=old, **kw)
        fresh = await insert_inbound(p, text_body="balance")
        runner = Recorder()
        await _drain(_dispatcher(runner), p)
        assert [c.inbound_id for c in runner.calls] == [fresh]
        r = await row(stale)
        assert r.status == "DONE"
        [turn] = await turns_for(stale)
        assert turn["outcome"] == "NO_REPLY" and turn["reason"] == inbound_dispatcher.STALE_REASON
        assert await parts_for(stale) == []
        if kind == "link":
            assert "123456" not in (r.text or "")
            assert "123456" not in str(r.raw_payload)


class TestRunForever:
    async def test_listen_wakes_the_dispatcher(self, phones, outbound_stub):
        p = phones()
        runner = Recorder()
        d = InboundDispatcher(turn_runner=runner, only_phones=[p], poll_interval_s=30)
        task = asyncio.create_task(d.run_forever())
        try:
            await asyncio.sleep(1.5)   # listener connected, first poll done
            mid = await insert_inbound(p)
            with rls_bypass("test: notify"):
                async with get_db_context() as db:
                    await notify(db, WA_WORK)
            for _ in range(100):
                if (await row(mid)).status == "DONE":
                    break
                await asyncio.sleep(0.1)
            assert (await row(mid)).status == "DONE"   # well before the 30 s poll
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_poll_finds_work_without_notify(self, phones, outbound_stub):
        p = phones()
        mid = await insert_inbound(p)
        d = InboundDispatcher(turn_runner=Recorder(), only_phones=[p], poll_interval_s=0.2,
                              listen=False)
        task = asyncio.create_task(d.run_forever())
        try:
            for _ in range(100):
                if (await row(mid)).status == "DONE":
                    break
                await asyncio.sleep(0.1)
            assert (await row(mid)).status == "DONE"
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_claim_errors_do_not_kill_the_loop(self, phones, monkeypatch, outbound_stub):
        p = phones()
        real = claims.claim_candidates
        calls = {"n": 0}

        async def _flaky(**kw):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise ConnectionRefusedError("db restarting")
            return await real(**kw)

        monkeypatch.setattr(claims, "claim_candidates", _flaky)
        mid = await insert_inbound(p)
        d = InboundDispatcher(turn_runner=Recorder(), only_phones=[p], poll_interval_s=0.1,
                              listen=False)
        task = asyncio.create_task(d.run_forever())
        try:
            for _ in range(100):
                if (await row(mid)).status == "DONE":
                    break
                await asyncio.sleep(0.1)
            assert (await row(mid)).status == "DONE" and not task.done()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
