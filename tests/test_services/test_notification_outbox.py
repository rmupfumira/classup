# ruff: noqa: F811  (pytest fixtures imported from test_attendance_events)
"""Notification outbox delivery (app/services/notification_outbox_service.py).

Providers are faked; the database is real. Covers: success, email and
WhatsApp outages (retry with backoff), permanent errors, opted-out
parents, max attempts → DEAD, a worker that dies after the provider
accepted (at-least-once re-send), competing workers (no double send),
backlog draining, the sweep's work list, and that attendance itself
succeeds while every provider is down.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import aiosmtplib
import pytest
from sqlalchemy import select, update

from app.database import async_session_factory
from app.models import NotificationOutbox
from app.services import notification_outbox_service as outbox
from app.services.attendance_events_service import SyncStatus
from tests.test_services.test_attendance_events import (  # noqa: F401  (fixtures)
    DAY,
    NOW,
    _As,
    cmd,
    count,
    fresh,
    pinned,
    run,
    school,
)

REAL_NOW = datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Fake providers
# ---------------------------------------------------------------------------

class FakeEmail:
    def __init__(self, fail: BaseException | None = None, delay: float = 0.0):
        self.fail, self.delay, self.sent = fail, delay, []

    async def send_attendance_alert(self, **kw):
        return await self._send("alert", kw)

    async def send_pickup_alert(self, **kw):
        return await self._send("pickup", kw)

    async def _send(self, kind, kw):
        assert kw.get("raise_errors") is True
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail is not None:
            raise self.fail
        self.sent.append((kind, kw["to"], kw.get("status")))
        return f"msg-{len(self.sent)}"


class FakeWhatsApp:
    is_configured = True

    def __init__(self, ok=True, retryable=False, error="HTTP 503: down"):
        self.ok, self.last_send_retryable, self.error, self.sent = ok, retryable, error, []
        self.last_send_error = None

    async def send_attendance_alert(self, phone, name, status, school, language="en"):
        return self._send(("alert", phone, status))

    async def send_announcement(self, phone, school, subject, language="en"):
        return self._send(("pickup", phone, subject))

    def _send(self, what):
        if not self.ok:
            self.last_send_error = self.error
            return None
        self.sent.append(what)
        return {"messages": [{"id": f"wamid.{len(self.sent)}"}]}


@pytest.fixture
def providers(monkeypatch):
    state = SimpleNamespace(email=FakeEmail(), wa=FakeWhatsApp(), wa_gate=True)
    monkeypatch.setattr("app.services.email_service.get_email_service", lambda: state.email)

    async def gate(db, user, event=None):
        return state.wa_gate

    async def wa_from_db(db):
        return state.wa

    monkeypatch.setattr("app.services.parent_notifier._can_notify_whatsapp", gate)
    monkeypatch.setattr("app.services.whatsapp_service.get_whatsapp_service_from_db", wa_from_db)
    recorded = []

    async def record_outbound(db, **kw):
        recorded.append(kw)

    monkeypatch.setattr("app.services.whatsapp_log.record_outbound", record_outbound)
    state.logged = recorded
    return state


async def _absent(school, kid_index=0):
    teacher, cls = school["teachers"][0], school["classes"][0]
    kid = school["kids"][0][kid_index]
    [res] = await run(teacher, [cmd(kid, cls, status="ABSENT")])
    assert res.status == SyncStatus.ACCEPTED
    return kid


async def _rows(db, school, channel=None):
    q = select(NotificationOutbox).where(NotificationOutbox.tenant_id == school["tenant_id"])
    if channel:
        q = q.where(NotificationOutbox.channel == channel)
    return await fresh(db, q.order_by(NotificationOutbox.created_at))


async def _make_due(db, school):
    """Retries are scheduled from the real clock; pull them to now."""
    await db.commit()
    await db.execute(update(NotificationOutbox)
                     .where(NotificationOutbox.tenant_id == school["tenant_id"],
                            NotificationOutbox.status == "PENDING")
                     .values(next_attempt_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
    await db.commit()


# ---------------------------------------------------------------------------
# Delivery outcomes
# ---------------------------------------------------------------------------

async def test_email_and_whatsapp_are_sent_and_marked(db, school, providers):
    kid = await _absent(school)
    parent = school["parents"][kid.id]
    tid = school["tenant_id"]
    e = await outbox.dispatch(tid, "EMAIL")
    w = await outbox.dispatch(tid, "WHATSAPP")
    assert e == {"claimed": 1, "SENT": 1} and w == {"claimed": 1, "SENT": 1}
    assert providers.email.sent == [("alert", parent.email, "ABSENT")]
    assert providers.wa.sent == [("alert", parent.whatsapp_phone, "ABSENT")]
    rows = await _rows(db, school)
    assert {r.status for r in rows} == {"SENT"}
    assert all(r.sent_at and r.attempts == 1 and r.delivered_at is None for r in rows)
    assert {r.provider_message_id for r in rows} == {"msg-1", "wamid.1"}
    # WhatsApp sends still land in the super admin's conversation log.
    assert providers.logged and providers.logged[0]["template_name"] == "attendance_alert"
    # Nothing left to do.
    assert await outbox.dispatch(tid, "EMAIL") == {"claimed": 0}


@pytest.mark.parametrize("error", [
    aiosmtplib.SMTPConnectError("connection refused"),
    aiosmtplib.SMTPResponseException(451, "try again later"),
    TimeoutError("timed out"),
])
async def test_email_outage_is_retried_with_backoff(db, school, providers, error):
    await _absent(school)
    providers.email = FakeEmail(fail=error)
    before = datetime.now(timezone.utc)
    assert await outbox.dispatch(school["tenant_id"], "EMAIL") == {"claimed": 1, "PENDING": 1}
    [row] = await _rows(db, school, "EMAIL")
    assert row.status == "PENDING" and row.attempts == 1 and row.last_error
    wait = (row.next_attempt_at - before).total_seconds()
    assert 15 <= wait <= 46  # 30s with 0.5-1.5 jitter
    # Not due yet: a second run leaves it alone.
    assert await outbox.dispatch(school["tenant_id"], "EMAIL") == {"claimed": 0}
    # Provider back: the retry goes through.
    providers.email = FakeEmail()
    await _make_due(db, school)
    assert await outbox.dispatch(school["tenant_id"], "EMAIL") == {"claimed": 1, "SENT": 1}
    [row] = await _rows(db, school, "EMAIL")
    assert row.attempts == 2 and row.last_error is None


@pytest.mark.parametrize("error", [
    aiosmtplib.SMTPRecipientsRefused({"x@y": (550, b"no such user")}),
    aiosmtplib.SMTPResponseException(554, "rejected"),
])
async def test_permanent_email_error_is_not_retried(db, school, providers, error):
    await _absent(school)
    providers.email = FakeEmail(fail=error)
    assert await outbox.dispatch(school["tenant_id"], "EMAIL") == {"claimed": 1, "FAILED": 1}


async def test_email_switched_off_is_skipped(db, school, providers):
    from app.services.email_service import EmailNotConfigured

    await _absent(school)
    providers.email = FakeEmail(fail=EmailNotConfigured("off"))
    assert await outbox.dispatch(school["tenant_id"], "EMAIL") == {"claimed": 1, "SKIPPED": 1}


async def test_whatsapp_unavailable_is_retried_and_4xx_is_final(db, school, providers):
    await _absent(school, 0)
    providers.wa = FakeWhatsApp(ok=False, retryable=True)
    assert await outbox.dispatch(school["tenant_id"], "WHATSAPP") == {"claimed": 1, "PENDING": 1}
    [row] = await _rows(db, school, "WHATSAPP")
    assert "503" in row.last_error

    await _absent(school, 1)
    providers.wa = FakeWhatsApp(ok=False, retryable=False, error="HTTP 400: bad template")
    await _make_due(db, school)
    res = await outbox.dispatch(school["tenant_id"], "WHATSAPP")
    assert res == {"claimed": 2, "FAILED": 2}


async def test_whatsapp_gate_closed_is_skipped(db, school, providers):
    await _absent(school)
    providers.wa_gate = False
    assert await outbox.dispatch(school["tenant_id"], "WHATSAPP") == {"claimed": 1, "SKIPPED": 1}
    assert providers.wa.sent == []


async def test_parent_who_opted_out_of_email_is_skipped(db, school, providers):
    kid = await _absent(school)
    parent = school["parents"][kid.id]
    await db.commit()
    from app.models import User

    await db.execute(update(User).where(User.id == parent.id).values(email_opted_in=False))
    await db.commit()
    assert await outbox.dispatch(school["tenant_id"], "EMAIL") == {"claimed": 1, "SKIPPED": 1}


async def test_retries_stop_at_max_attempts_and_the_row_is_dead(db, school, providers):
    await _absent(school)
    providers.email = FakeEmail(fail=aiosmtplib.SMTPConnectError("down"))
    for attempt in range(1, outbox.MAX_ATTEMPTS + 1):
        await _make_due(db, school)
        res = await outbox.dispatch(school["tenant_id"], "EMAIL")
        expected = "DEAD" if attempt == outbox.MAX_ATTEMPTS else "PENDING"
        assert res == {"claimed": 1, expected: 1}, attempt
    await _make_due(db, school)
    assert await outbox.dispatch(school["tenant_id"], "EMAIL") == {"claimed": 0}
    [row] = await _rows(db, school, "EMAIL")
    assert row.status == "DEAD" and row.attempts == outbox.MAX_ATTEMPTS


def test_backoff_grows_and_is_capped_with_jitter():
    assert outbox.backoff_seconds(1, rng=lambda: 0.5) == 30
    assert outbox.backoff_seconds(3, rng=lambda: 0.5) == 120
    assert outbox.backoff_seconds(20, rng=lambda: 0.5) == outbox.MAX_DELAY_SECONDS
    assert outbox.backoff_seconds(1, rng=lambda: 0.0) == 15
    assert outbox.backoff_seconds(1, rng=lambda: 0.999) < 45


# ---------------------------------------------------------------------------
# Crashes, concurrency, backlog
# ---------------------------------------------------------------------------

async def test_worker_dies_after_the_provider_accepted(db, school, providers):
    """At-least-once: the claim expires and the message is sent again."""
    await _absent(school)
    tid = school["tenant_id"]
    claimed = await outbox._claim(tid, "EMAIL", 10, async_session_factory)
    assert len(claimed) == 1
    await outbox._send_email(claimed[0], SimpleNamespace(email="p@x.test", first_name="P"))
    # ...the worker dies here: the row is still SENDING and locked.
    assert providers.email.sent and (await _rows(db, school, "EMAIL"))[0].status == "SENDING"
    assert await outbox.dispatch(tid, "EMAIL") == {"claimed": 0}  # lock still held

    await db.execute(update(NotificationOutbox).where(NotificationOutbox.tenant_id == tid)
                     .values(locked_until=datetime.now(timezone.utc) - timedelta(seconds=1)))
    await db.commit()
    assert await outbox.dispatch(tid, "EMAIL") == {"claimed": 1, "SENT": 1}
    assert len(providers.email.sent) == 2
    [row] = await _rows(db, school, "EMAIL")
    assert row.status == "SENT" and row.attempts == 2


async def test_a_late_result_from_a_lost_claim_does_not_overwrite(db, school, providers):
    await _absent(school)
    tid = school["tenant_id"]
    [stale] = await outbox._claim(tid, "EMAIL", 10, async_session_factory)
    await db.execute(update(NotificationOutbox).where(NotificationOutbox.tenant_id == tid)
                     .values(locked_until=datetime.now(timezone.utc) - timedelta(seconds=1)))
    await db.commit()
    assert await outbox.dispatch(tid, "EMAIL") == {"claimed": 1, "SENT": 1}
    # The first worker wakes up and reports a failure: ignored.
    await outbox._record(stale, outbox.SendOutcome(False, retryable=True, error="late"), None,
                         async_session_factory)
    [row] = await _rows(db, school, "EMAIL")
    assert row.status == "SENT"


async def test_competing_workers_never_double_send(db, school, providers):
    for i in range(3):
        await _absent(school, i)
    providers.email = FakeEmail(delay=0.05)
    tid = school["tenant_id"]
    results = await asyncio.gather(*(outbox.dispatch(tid, "EMAIL", batch=2) for _ in range(4)))
    assert sum(r["claimed"] for r in results) == 3
    assert len(providers.email.sent) == 3


async def test_backlog_is_drained_in_batches(db, school, providers):
    teacher, cls = school["teachers"][0], school["classes"][0]
    kids = school["kids"][0]
    # 3 children x 40 school days of absences = 120 email rows.
    from app.utils import tenant_dates

    days = []
    d = DAY
    while len(days) < 40:
        if d.weekday() < 5:
            days.append(d)
        d -= timedelta(days=1)
    for day in days:
        res = await run(teacher, [cmd(k, cls, status="ABSENT", day=day) for k in kids])
        assert {r.status for r in res} == {SyncStatus.ACCEPTED}
    assert tenant_dates  # (pinned "now" keeps all 40 days in the past)
    totals = await outbox.dispatch_until_idle(school["tenant_id"], "EMAIL")
    assert totals["claimed"] == 120 and totals["SENT"] == 120
    assert len(providers.email.sent) == 120


async def test_sweep_finds_due_schools_and_next_retry(db, school, providers):
    await _absent(school)
    pairs = await outbox.schools_with_due()
    assert (school["tenant_id"], "EMAIL") in pairs and (school["tenant_id"], "WHATSAPP") in pairs
    providers.email = FakeEmail(fail=aiosmtplib.SMTPConnectError("down"))
    await outbox.dispatch(school["tenant_id"], "EMAIL")
    wait = await outbox.next_due_in(school["tenant_id"], "EMAIL")
    assert wait is not None and 0 < wait <= 46
    assert (school["tenant_id"], "EMAIL") not in await outbox.schools_with_due()


async def test_sweep_job_sends_everything_due(db, school, providers, monkeypatch):
    from app.job_definitions import notification_outbox_sweep

    # The sweep covers every school in the database; tests share one dev
    # database, so keep it to this test's school (never send another
    # test run's rows with these fakes).
    real = outbox.schools_with_due

    async def only_ours(session_factory=None):
        return [p for p in await real(session_factory) if p[0] == school["tenant_id"]]

    monkeypatch.setattr(outbox, "schools_with_due", only_ours)
    await _absent(school)
    result = await notification_outbox_sweep({})
    assert result[f"{school['tenant_id']}:EMAIL"]["SENT"] == 1
    assert result[f"{school['tenant_id']}:WHATSAPP"]["SENT"] == 1


async def test_attendance_succeeds_while_every_provider_is_down(db, school, providers, monkeypatch):
    """The register save never waits on, or fails because of, providers."""
    providers.email = FakeEmail(fail=aiosmtplib.SMTPConnectError("down"))
    providers.wa = FakeWhatsApp(ok=False, retryable=True)
    teacher, cls, kid = school["teachers"][0], school["classes"][0], school["kids"][0][0]
    [res] = await run(teacher, [cmd(kid, cls, status="ABSENT")])
    assert res.status == SyncStatus.ACCEPTED
    # The job the endpoint queues after commit runs and fails softly.
    from app.job_definitions import notification_outbox as job

    async def no_followup(*a, **k):
        return "inline"

    monkeypatch.setattr("app.jobs.enqueue", no_followup)
    for channel in ("EMAIL", "WHATSAPP"):
        counts = await job({}, tenant_id=str(school["tenant_id"]), channel=channel)
        assert counts == {"claimed": 1, "PENDING": 1}
    assert {r.status for r in await _rows(db, school)} == {"PENDING"}


async def test_inline_mode_schedules_one_follow_up_per_school_and_channel(db, school, providers, monkeypatch):
    import app.job_definitions as jd

    providers.email = FakeEmail(fail=aiosmtplib.SMTPConnectError("down"))
    await _absent(school)
    queued = []

    async def fake_enqueue(name, /, *, _defer_seconds=None, **kw):
        queued.append((name, round(_defer_seconds or 0), kw["channel"]))
        return "inline"

    monkeypatch.setattr("app.jobs.enqueue", fake_enqueue)
    jd._outbox_followups.clear()
    tid = str(school["tenant_id"])
    await jd.notification_outbox({}, tenant_id=tid, channel="EMAIL")
    await jd.notification_outbox({}, tenant_id=tid, channel="EMAIL")  # another kick
    assert [q[0] for q in queued] == ["notification_outbox_followup"]
    assert 15 <= queued[0][1] <= 47
    # On the worker (ctx has redis) the sweep does it instead.
    queued.clear()
    jd._outbox_followups.clear()
    await jd.notification_outbox({"redis": object()}, tenant_id=tid, channel="EMAIL")
    assert queued == []
    jd._outbox_followups.clear()


async def test_rows_of_one_school_are_invisible_to_another(db, school, providers):
    from tests.test_services.test_attendance_events import _make_school
    from sqlalchemy import delete
    from app.models import Tenant

    await _absent(school)
    other = await _make_school(db, kids_per_class=1, classes=1)
    try:
        assert await outbox.dispatch(other["tenant_id"], "EMAIL") == {"claimed": 0}
        assert providers.email.sent == []
    finally:
        await db.rollback()
        await db.execute(delete(Tenant).where(Tenant.id == other["tenant_id"]))
        await db.commit()


class _ProviderError(Exception):
    def __init__(self, code):
        super().__init__(f"provider said {code}")
        self.code = code


@pytest.mark.parametrize("exc, retryable", [
    (_ProviderError(401), True),     # our key is wrong: fixed in settings, keep trying
    (_ProviderError(403), True),
    (_ProviderError("429"), True),
    (_ProviderError(503), True),
    (_ProviderError(422), False),    # bad recipient / payload
    (ValueError("bad template data"), False),
    (ConnectionResetError("reset"), True),
])
def test_email_error_classification(exc, retryable):
    outcome = outbox.classify_email_error(exc)
    assert outcome.retryable is retryable and not outcome.ok and outcome.error
