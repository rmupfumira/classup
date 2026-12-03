"""WS-A: fenced head-of-line claims on inbound messages (design §14).

Covers the claim transaction (head only, one PROCESSING per sender, even
under concurrent claimers), fencing (a stale ``claim_id`` writes nothing),
lease expiry and re-claim, the heartbeat's deadline cap, ``provider_ts``
ordering with out-of-order arrival, the fenced plan commit, the retry and
DEAD policy (dead letter, apology part, FAILED turn) and the admin re-run.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app.models.whatsapp_bot_turn import TurnOutcome
from app.services.wa_bot import claims, timing
from app.services.wa_bot._frozen import freeze
from app.services.wa_bot.plan import PartKind, Plan, PlannedPart, TurnRecord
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


def _plan(phone: str, *texts: str, outcome=TurnOutcome.REPLIED_MENU) -> Plan:
    parts = tuple(
        PlannedPart(kind=PartKind.TEXT.value, body=t, payload=freeze({}), dedupe_suffix=f"p{i}")
        for i, t in enumerate(texts)
    )
    return Plan(parts=parts, turn=TurnRecord(outcome=outcome, mode="MENU", route="menu"),
                conversation=None, tenant_id=None, user_id=None, to_phone=phone)


async def _claim_one(phone: str) -> claims.Claim:
    [c] = await claims.claim_next(limit=5, only_phones=[phone])
    return c


# ---------------------------------------------------------------------------
# Claiming
# ---------------------------------------------------------------------------

class TestClaim:
    async def test_claims_the_head_and_fences_the_sender(self, phones):
        p = phones()
        first = await insert_inbound(p, text_body="one")
        await insert_inbound(p, text_body="two", created_at=datetime.now(UTC) + timedelta(seconds=1))

        c = await _claim_one(p)
        assert c.inbound_id == first and c.attempt == 1 and c.claim_version == 1
        r = await row(first)
        assert r.status == "PROCESSING" and r.claim_id == c.claim_id
        assert r.lease_until > datetime.now(UTC) + timedelta(seconds=timing.INBOUND_LEASE_S - 10)
        # The head is busy: nothing else from this sender is claimable.
        assert await claims.claim_next(limit=5, only_phones=[p]) == []

    async def test_only_phones_scopes_the_claim(self, phones):
        a, b = phones(), phones()
        await insert_inbound(a)
        await insert_inbound(b)
        got = await claims.claim_next(limit=5, only_phones=[a])
        assert [c.from_phone for c in got] == [a]
        assert await claims.claim_next(limit=5, only_phones=[]) == []

    async def test_one_claim_per_sender_per_batch(self, phones):
        a, b = phones(), phones()
        for _ in range(3):
            await insert_inbound(a)
        await insert_inbound(b)
        got = await claims.claim_next(limit=10, only_phones=[a, b])
        assert sorted(c.from_phone for c in got) == sorted([a, b])

    async def test_concurrent_claimers_never_both_process_one_sender(self, phones):
        p = phones()
        ids = [await insert_inbound(p, created_at=datetime.now(UTC) + timedelta(milliseconds=i))
               for i in range(3)]
        for _ in range(25):
            results = await asyncio.gather(
                claims.claim_next(limit=5, only_phones=[p]),
                claims.claim_next(limit=5, only_phones=[p]),
                claims.claim_next(limit=5, only_phones=[p]),
            )
            won = [c for batch in results for c in batch]
            assert len(won) == 1, won
            busy = await execute(
                "SELECT count(*) AS n FROM whatsapp_inbound_messages "
                "WHERE from_phone = :p AND status = 'PROCESSING'", p=p)
            assert busy[0]["n"] == 1
            assert won[0].inbound_id == ids[0]
            await execute("UPDATE whatsapp_inbound_messages SET status = 'RECEIVED', "
                          "lease_until = NULL WHERE from_phone = :p", p=p)

    async def test_late_older_message_waits_for_the_one_in_flight(self, phones):
        """A message that arrives late with an older provider_ts becomes
        head while a newer one is PROCESSING: it is not claimed until that
        one finishes (never two PROCESSING rows for one sender)."""
        p = phones()
        now = datetime.now(UTC)
        newer = await insert_inbound(p, provider_ts=now)
        c = await _claim_one(p)
        assert c.inbound_id == newer
        older = await insert_inbound(p, provider_ts=now - timedelta(seconds=30))
        assert await claims.claim_next(limit=5, only_phones=[p]) == []
        assert await claims.commit_plan(c, _plan(p)) is True
        c2 = await _claim_one(p)
        assert c2.inbound_id == older


    async def test_a_sender_with_a_turn_in_flight_does_not_block_others(self, phones):
        """A late older message from a busy sender is not a candidate, so
        with one free slot another sender is claimed (no head-of-line
        blocking across senders)."""
        a, b = phones(), phones()
        now = datetime.now(UTC)
        await insert_inbound(a, provider_ts=now - timedelta(seconds=5))
        busy = await _claim_one(a)
        await insert_inbound(a, provider_ts=now - timedelta(seconds=60))  # late, older
        other = await insert_inbound(b, provider_ts=now)
        got = await claims.claim_next(limit=1, only_phones=[a, b])
        assert [c.inbound_id for c in got] == [other]
        assert busy.from_phone == a


class TestProviderOrdering:
    async def test_out_of_order_arrival_is_processed_in_provider_ts_order(self, phones, outbound_stub):
        p = phones()
        t0 = datetime.now(UTC) - timedelta(minutes=1)
        # Meta delivered the second message's webhook first.
        second = await insert_inbound(p, text_body="second", provider_ts=t0 + timedelta(seconds=5))
        first = await insert_inbound(p, text_body="first", provider_ts=t0,
                                     created_at=datetime.now(UTC) + timedelta(seconds=1))
        order = []
        for _ in range(2):
            c = await _claim_one(p)
            order.append(c.inbound_id)
            assert await claims.commit_plan(c, _plan(p, "ok")) is True
        assert order == [first, second]

    async def test_ties_break_on_created_at_then_id(self, phones):
        p = phones()
        ts = datetime.now(UTC)
        a = await insert_inbound(p, provider_ts=ts, created_at=ts)
        await insert_inbound(p, provider_ts=ts, created_at=ts + timedelta(seconds=1))
        assert (await _claim_one(p)).inbound_id == a


# ---------------------------------------------------------------------------
# Fencing, lease, heartbeat
# ---------------------------------------------------------------------------

class TestFencing:
    async def test_stale_claim_cannot_write_after_reclaim(self, phones, outbound_stub):
        p = phones()
        mid = await insert_inbound(p)
        old = await _claim_one(p)
        await expire_lease(mid)                       # the old worker paused
        new = await _claim_one(p)                     # another worker took over
        assert new.inbound_id == mid
        assert new.claim_version == old.claim_version + 1 and new.attempt == 2
        assert new.claim_id != old.claim_id

        assert await claims.heartbeat(old) is False
        assert await claims.commit_plan(old, _plan(p, "stale")) is False
        assert await claims.mark_retry(old, "INTERNAL") is False
        assert await claims.mark_skipped(old, "x") is False
        assert await claims.mark_dead(old, "INTERNAL") is False
        assert await parts_for(mid) == [] and await turns_for(mid) == []
        assert await dead_letters_for(mid) == []

        assert await claims.commit_plan(new, _plan(p, "fresh")) is True
        r = await row(mid)
        assert r.status == "DONE" and r.processed_at is not None
        [part] = await parts_for(mid)
        assert part.body_text == "fresh" and part.planned_claim_version == new.claim_version
        [turn] = await turns_for(mid)
        assert turn["claim_id"] == new.claim_id

    async def test_expired_lease_without_reclaim_still_fences(self, phones):
        p = phones()
        mid = await insert_inbound(p)
        c = await _claim_one(p)
        await expire_lease(mid)
        assert await claims.commit_plan(c, _plan(p)) is False
        assert (await row(mid)).status == "PROCESSING"

    async def test_lease_expiry_makes_the_row_claimable_again(self, phones):
        p = phones()
        mid = await insert_inbound(p)
        await _claim_one(p)
        assert await claims.claim_next(limit=5, only_phones=[p]) == []
        await expire_lease(mid)
        again = await _claim_one(p)
        assert again.inbound_id == mid and again.attempt == 2

    async def test_heartbeat_extends_the_lease(self, phones):
        p = phones()
        mid = await insert_inbound(p)
        c = await _claim_one(p)
        await execute("UPDATE whatsapp_inbound_messages SET lease_until = now() + "
                      "interval '5 seconds' WHERE id = :id", id=mid)
        assert await claims.heartbeat(c) is True
        assert (await row(mid)).lease_until > datetime.now(UTC) + timedelta(seconds=50)

    async def test_heartbeat_never_extends_past_the_turn_deadline(self, phones):
        p = phones()
        mid = await insert_inbound(p)
        c = await _claim_one(p)
        await execute("UPDATE whatsapp_inbound_messages SET claimed_at = now() - "
                      "make_interval(secs => :s) WHERE id = :id",
                      id=mid, s=float(timing.TURN_DEADLINE_S + 1))
        assert await claims.heartbeat(c) is False

    async def test_commit_is_one_transaction(self, phones, outbound_stub, monkeypatch):
        """A failure after the DONE update (here: the turn insert) rolls
        everything back: no parts, no DONE."""
        p = phones()
        mid = await insert_inbound(p)
        c = await _claim_one(p)

        def _boom(*a, **k):
            raise RuntimeError("turn insert failed")

        monkeypatch.setattr(claims, "_turn_row", _boom)
        with pytest.raises(RuntimeError):
            await claims.commit_plan(c, _plan(p, "hello"))
        assert (await row(mid)).status == "PROCESSING"
        assert await parts_for(mid) == []

    async def test_commit_records_parts_turn_and_match(self, phones, outbound_stub):
        p = phones()
        mid = await insert_inbound(p)
        c = await _claim_one(p)
        assert await claims.commit_plan(c, _plan(p, "a", "b")) is True
        parts = await parts_for(mid)
        assert [x.body_text for x in parts] == ["a", "b"]
        assert [x.dedupe_key for x in parts] == [f"in:{mid}:p0", f"in:{mid}:p1"]
        assert all(x.state == "PENDING" for x in parts)
        [turn] = await turns_for(mid)
        assert turn["outcome"] == "REPLIED_MENU" and turn["delivery_summary"] == "PENDING"
        assert turn["queue_lag_ms"] is not None and turn["queue_lag_ms"] >= 0

    async def test_commit_refuses_a_plan_for_another_number(self, phones, outbound_stub):
        p, q = phones(), phones()
        mid = await insert_inbound(p)
        c = await _claim_one(p)
        with pytest.raises(claims.PlanRoutingError):
            await claims.commit_plan(c, _plan(q, "child data"))
        assert (await row(mid)).status == "PROCESSING"
        assert await parts_for(mid) == [] and await turns_for(mid) == []
        # The same number spelled with a "+" is the same sender.
        assert await claims.commit_plan(c, _plan("+" + p, "ok")) is True

    async def test_commit_refuses_a_user_outside_the_plans_school(self, phones, outbound_stub):
        p = phones()
        mid = await insert_inbound(p)
        c = await _claim_one(p)

        def _with_user(user_id, tenant_id) -> Plan:
            plan = _plan(p, "hello")
            return Plan(parts=plan.parts, turn=plan.turn, conversation=None,
                        tenant_id=tenant_id, user_id=user_id, to_phone=p)

        with pytest.raises(claims.PlanRoutingError):     # no such user
            await claims.commit_plan(c, _with_user(uuid.uuid4(), uuid.uuid4()))
        users = await execute(
            "SELECT id, tenant_id FROM users WHERE tenant_id IS NOT NULL LIMIT 1")
        if users:
            user_id, tenant_id = users[0]["id"], users[0]["tenant_id"]
            with pytest.raises(claims.PlanRoutingError):  # another school
                await claims.commit_plan(c, _with_user(user_id, uuid.uuid4()))
            assert await parts_for(mid) == []
            assert await claims.commit_plan(c, _with_user(user_id, tenant_id)) is True
            assert (await row(mid)).matched_user_id == user_id
        else:
            assert await parts_for(mid) == []

    def test_log_failure_never_logs_statement_parameters(self, caplog):
        import logging

        from sqlalchemy.exc import DataError

        class _DriverError(Exception):
            sqlstate = "22001"

        exc = DataError("INSERT INTO whatsapp_outbound_messages ...",
                        {"body_text": "Thabo owes R1,250", "to_phone": "27821234567"},
                        _DriverError("value too long: Thabo"))
        assert "Thabo" in str(exc)
        log = logging.getLogger("test.wa.log_failure")
        with caplog.at_level(logging.ERROR, logger="test.wa.log_failure"):
            claims.log_failure(log, "turn failed", exc)
        assert "Thabo" not in caplog.text and "27821234567" not in caplog.text
        [rec] = caplog.records
        assert rec.exc_info is None
        assert "DataError" in rec.getMessage() and "22001" in rec.getMessage()

        caplog.clear()
        with caplog.at_level(logging.ERROR, logger="test.wa.log_failure"):
            claims.log_failure(log, "turn failed", KeyError("bug"))
        [rec] = caplog.records
        assert rec.exc_info is not None           # bugs keep their traceback

    async def test_no_reply_plan_has_no_parts(self, phones, outbound_stub):
        p = phones()
        mid = await insert_inbound(p)
        c = await _claim_one(p)
        plan = Plan(parts=(), turn=TurnRecord(outcome=TurnOutcome.NO_REPLY, reason="OFF"),
                    conversation=None, tenant_id=None, user_id=None, to_phone=p)
        assert await claims.commit_plan(c, plan) is True
        [turn] = await turns_for(mid)
        assert turn["delivery_summary"] == "NONE" and turn["reason"] == "OFF"


# ---------------------------------------------------------------------------
# Retry, DEAD, dead letter, apology
# ---------------------------------------------------------------------------

class TestRetryAndDead:
    async def test_retry_backoff_then_dead_with_dead_letter_and_apology(self, phones, outbound_stub):
        p = phones()
        mid = await insert_inbound(p)

        c1 = await _claim_one(p)
        assert await claims.mark_retry(c1, "DEPENDENCY_UNAVAILABLE") is True
        r = await row(mid)
        assert r.status == "RETRY_WAIT" and r.last_error_class == "DEPENDENCY_UNAVAILABLE"
        delay = (r.next_attempt_at - datetime.now(UTC)).total_seconds()
        assert 30 * 0.8 - 2 <= delay <= 30 * 1.2
        # Not due yet.
        assert await claims.claim_next(limit=5, only_phones=[p]) == []

        await make_due(mid)
        c2 = await _claim_one(p)
        assert c2.attempt == 2 and c2.last_error_class == "DEPENDENCY_UNAVAILABLE"
        assert await claims.mark_retry(c2, "DB_ERROR") is True
        delay = ((await row(mid)).next_attempt_at - datetime.now(UTC)).total_seconds()
        assert 120 * 0.8 - 2 <= delay <= 120 * 1.2

        await make_due(mid)
        c3 = await _claim_one(p)
        assert c3.attempt == timing.INBOUND_MAX_ATTEMPTS
        assert await claims.mark_retry(c3, "DB_ERROR") is True   # → DEAD
        r = await row(mid)
        assert r.status == "DEAD" and r.processed_at is not None
        assert r.last_error_class == "DB_ERROR"

        [dl] = await dead_letters_for(mid)
        assert dl["kwargs"] == {"inbound_id": str(mid)} and dl["attempts"] == 3
        assert dl["resolved_at"] is None
        [apology] = await parts_for(mid)
        assert apology.kind == "apology" and apology.body_text == claims.APOLOGY_TEXT
        assert apology.dedupe_key == f"in:{mid}:apology"
        [turn] = await turns_for(mid)
        assert turn["outcome"] == "FAILED" and turn["reason"] == "DB_ERROR"
        assert turn["delivery_summary"] == "PENDING"
        assert await claims.claim_next(limit=5, only_phones=[p]) == []

    async def test_dead_outside_the_window_plans_no_apology(self, phones, outbound_stub):
        p = phones()
        old = datetime.now(UTC) - timedelta(days=2)
        mid = await insert_inbound(p, provider_ts=old, created_at=old)
        c = await _claim_one(p)
        assert await claims.mark_dead(c, "INTERNAL") is True
        assert await parts_for(mid) == []
        [turn] = await turns_for(mid)
        assert turn["delivery_summary"] == "NONE"
        assert len(await dead_letters_for(mid)) == 1

    async def test_apology_failure_does_not_block_dead(self, phones, outbound_stub, monkeypatch):
        p = phones()
        mid = await insert_inbound(p)
        c = await _claim_one(p)

        def _broken():
            raise ModuleNotFoundError("app.services.wa_bot.outbound.window")

        monkeypatch.setattr(claims, "_outbound_window", _broken)
        assert await claims.mark_dead(c, "INTERNAL") is True
        assert (await row(mid)).status == "DEAD"
        assert len(await dead_letters_for(mid)) == 1

    async def test_requeue_dead_puts_it_back_and_keeps_old_claims_fenced(
        self, phones, outbound_stub,
    ):
        p = phones()
        mid = await insert_inbound(p)
        c = await _claim_one(p)
        assert await claims.mark_dead(c, "INTERNAL") is True
        assert await claims.requeue_dead(mid) is True
        assert await claims.requeue_dead(mid) is False     # only DEAD rows
        r = await row(mid)
        assert r.status == "RECEIVED" and r.attempts == 0 and r.processed_at is None
        again = await _claim_one(p)
        assert again.claim_version == c.claim_version + 1
        assert await claims.commit_plan(c, _plan(p)) is False
        # The apology is not repeated if it dies again.
        assert await claims.mark_dead(again, "INTERNAL") is True
        assert len([x for x in await parts_for(mid) if x.kind == "apology"]) == 1

    async def test_requeue_job_is_registered(self):
        from app import jobs

        job = jobs.get_job(claims.DEAD_LETTER_JOB)
        assert not job.scheduled

    async def test_skip_marks_skipped_with_reason(self, phones):
        p = phones()
        mid = await insert_inbound(p)
        c = await _claim_one(p)
        assert await claims.mark_skipped(c, "superseded by a newer message") is True
        r = await row(mid)
        assert r.status == "SKIPPED" and r.auto_reply_error == "superseded by a newer message"
        assert r.processed_at is not None


class TestCorrelation:
    async def test_scope_sets_contextvars_and_request_id(self):
        from app.observability import get_request_id

        inbound, claim_id = uuid.uuid4(), uuid.uuid4()
        assert claims.current_inbound_id() is None
        with claims.correlation_scope(inbound, claim_id):
            assert claims.current_inbound_id() == inbound
            assert claims.current_claim_id() == claim_id
            assert get_request_id() == str(inbound)
        assert claims.current_inbound_id() is None and claims.current_claim_id() is None

    async def test_tool_call_rows_carry_the_inbound_and_claim(self, phones):
        from app.database import get_db_context
        from app.services import ai_telemetry
        from app.utils.rls import rls_bypass

        p = phones()
        mid = await insert_inbound(p)
        claim_id = uuid.uuid4()
        with claims.correlation_scope(mid, claim_id), rls_bypass("test: tool call"):
            async with get_db_context() as db:
                await ai_telemetry.record_tool_call(
                    db, tenant_id=None, user_id=None, whatsapp_message_id=None,
                    tool_name="get_balance", args_hash="h", outcome="ok",
                )
        [tc] = await execute("SELECT * FROM ai_tool_calls WHERE whatsapp_message_id = :m",
                             m=str(mid))
        assert tc["claim_id"] == claim_id
