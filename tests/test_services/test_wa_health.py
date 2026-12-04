"""WhatsApp health page, alerts and the ``wa_health_check`` job (design §13.3).

- ``evaluate`` turns a snapshot into the §13.3 alerts (unit);
- ``due_alerts`` sends each alert at most once an hour while it persists
  and forgets cleared ones (unit);
- ``snapshot`` reads the real tables (integration, own phones; the
  database is shared, so assertions are lower bounds);
- ``check_and_notify`` emails once, de-duplicates under a row lock and
  retries after a failed send (integration);
- the job is registered, platform-scoped and off with the flag off;
- ``/admin/whatsapp-health`` renders for a super admin only.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.config import settings
from app.database import get_db_context
from app.models import WhatsAppOutboundAttempt, WhatsAppOutboundMessage
from app.services.wa_bot import health
from app.services.wa_bot.health import Alert, Snapshot, due_alerts, evaluate
from app.utils.rls import rls_bypass
from tests.test_services._wa_inbound_support import (  # noqa: F401
    execute,
    insert_inbound,
    phones,
)


def _snap(**kw) -> Snapshot:
    return Snapshot(taken_at=datetime.now(UTC), **kw)


# ---------------------------------------------------------------------------
# evaluate (unit)
# ---------------------------------------------------------------------------

class TestEvaluate:
    def test_quiet_snapshot_has_no_alerts(self):
        assert evaluate(_snap()) == []

    def test_thresholds_are_exclusive(self):
        snap = _snap(oldest_received_s=120, oldest_pending_part_s=120, unknown_open=5,
                     parts_1h=100, parts_failed_1h=10)
        assert evaluate(snap) == []

    def test_every_queue_alert(self):
        snap = _snap(oldest_received_s=121, dead_15m=1, open_dead_letters=2,
                     oldest_pending_part_s=300, unknown_open=4, uncertain_1h=2,
                     duplicates_1h=1, parts_1h=50, parts_failed_1h=6)
        keys = {a.key for a in evaluate(snap)}
        assert keys == {"oldest_received", "dead_inbound", "pending_part_age", "unknown_parts",
                        "duplicate_confirmed", "failed_parts"}

    def test_failure_share_needs_enough_parts(self):
        assert evaluate(_snap(parts_1h=5, parts_failed_1h=5)) == []
        assert [a.key for a in evaluate(_snap(parts_1h=10, parts_failed_1h=2))] == ["failed_parts"]

    def test_fallback_share_doubling_vs_baseline(self):
        base = dict(turns_total_1h=50, fallback_1h=10, fallback_share_1h=0.2)
        assert [a.key for a in evaluate(_snap(**base, fallback_share_7d=0.1))] == ["fallback_menu"]
        assert evaluate(_snap(**base, fallback_share_7d=0.11)) == []
        # Too few fallbacks to call it a trend.
        assert evaluate(_snap(turns_total_1h=4, fallback_1h=4, fallback_share_1h=1.0,
                              fallback_share_7d=0.1)) == []
        # No baseline: an absolute share applies.
        assert [a.key for a in evaluate(_snap(**base, fallback_share_7d=None))] == ["fallback_menu"]
        assert evaluate(_snap(turns_total_1h=100, fallback_1h=10, fallback_share_1h=0.1,
                              fallback_share_7d=0.0)) == []

    def test_no_claims_while_messages_arrive(self):
        assert [a.key for a in evaluate(_snap(inbound_last_5m=3, last_claim_age_s=301))] == [
            "no_claims"]
        assert [a.key for a in evaluate(_snap(inbound_last_5m=3, last_claim_age_s=None))] == [
            "no_claims"]
        assert evaluate(_snap(inbound_last_5m=3, last_claim_age_s=10)) == []
        assert evaluate(_snap(inbound_last_5m=0, last_claim_age_s=9999)) == []

    def test_alert_text_holds_counts_only(self):
        snap = _snap(oldest_received_s=4000, dead_15m=2, duplicates_1h=3)
        text = " ".join(a.title + a.detail for a in evaluate(snap))
        assert "66m 40s" in text and "2 inbound" in text and "3 send attempt" in text
        assert "+27" not in text and "R " not in text


# ---------------------------------------------------------------------------
# due_alerts (unit)
# ---------------------------------------------------------------------------

class TestDueAlerts:
    A = Alert("a", "A", "a")
    B = Alert("b", "B", "b")

    def test_first_time_is_due(self):
        now = datetime.now(UTC)
        due, state = due_alerts([self.A], {}, now)
        assert due == [self.A]
        assert state == {"a": {"last_sent": now.isoformat(), "first_seen": now.isoformat()}}

    def test_once_per_hour_while_it_persists(self):
        t0 = datetime.now(UTC)
        _, state = due_alerts([self.A], {}, t0)
        due, state2 = due_alerts([self.A], state, t0 + timedelta(minutes=59))
        assert due == [] and state2 == state
        due, state3 = due_alerts([self.A], state2, t0 + timedelta(minutes=60))
        assert due == [self.A]
        assert state3["a"]["first_seen"] == t0.isoformat()

    def test_cleared_alert_is_forgotten_and_fires_again(self):
        t0 = datetime.now(UTC)
        _, state = due_alerts([self.A, self.B], {}, t0)
        due, state = due_alerts([self.B], state, t0 + timedelta(minutes=5))
        assert due == [] and set(state) == {"b"}
        due, _ = due_alerts([self.A, self.B], state, t0 + timedelta(minutes=10))
        assert due == [self.A]

    def test_bad_stored_time_counts_as_never_sent(self):
        due, _ = due_alerts([self.A], {"a": {"last_sent": "garbage"}}, datetime.now(UTC))
        assert due == [self.A]


# ---------------------------------------------------------------------------
# snapshot (integration)
# ---------------------------------------------------------------------------

async def _part(phone: str, *, state: str, age_s: float, failure_reason: str | None = None,
                tenant_id=None) -> uuid.UUID:
    part_id = uuid.uuid4()
    with rls_bypass("test: insert part"):
        async with get_db_context() as db:
            db.add(WhatsAppOutboundMessage(
                id=part_id, to_phone=phone, message_type="text", kind="text", state=state,
                failure_reason=failure_reason, tenant_id=tenant_id, body_text="x",
                created_at=datetime.now(UTC) - timedelta(seconds=age_s),
            ))
    return part_id


async def _attempt(part_id: uuid.UUID, *, duplicate: bool) -> None:
    with rls_bypass("test: insert attempt"):
        async with get_db_context() as db:
            db.add(WhatsAppOutboundAttempt(
                part_id=part_id, attempt_no=1, attempt_id=uuid.uuid4(),
                started_at=datetime.now(UTC), outcome="ACCEPTED", duplicate_confirmed=duplicate,
            ))


async def _snapshot() -> Snapshot:
    with rls_bypass(health.BYPASS_REASON):
        async with get_db_context() as db:
            return await health.snapshot(db)


async def test_snapshot_reads_every_signal(phones):
    p = phones()
    before = await _snapshot()
    old = datetime.now(UTC) - timedelta(minutes=10)
    await insert_inbound(p, created_at=old)                           # waiting 10 min
    dead = await insert_inbound(p, status="DEAD")
    await execute("UPDATE whatsapp_inbound_messages SET processed_at = now() WHERE id = :id",
                  id=dead)
    await _part(p, state="PENDING", age_s=400)
    await _part(p, state="UNKNOWN", age_s=30)
    await _part(p, state="FAILED", age_s=60, failure_reason="UNCERTAIN")
    ok = await _part(p, state="ACCEPTED", age_s=60)
    await _attempt(ok, duplicate=True)

    snap = await _snapshot()
    assert snap.oldest_received_s >= 590
    assert snap.dead_15m >= before.dead_15m + 1
    assert snap.oldest_pending_part_s >= 390
    assert snap.unknown_open >= before.unknown_open + 1
    assert snap.uncertain_1h >= before.uncertain_1h + 1
    assert snap.duplicates_1h >= before.duplicates_1h + 1
    assert snap.parts_1h >= before.parts_1h + 4
    assert snap.parts_failed_1h >= before.parts_failed_1h + 1
    assert snap.inbound_last_5m >= before.inbound_last_5m + 1
    assert {r["status"] for r in snap.inbound_queue} >= {"RECEIVED"}
    assert {r["state"] for r in snap.parts_open} >= {"PENDING", "UNKNOWN"}
    keys = {a.key for a in evaluate(snap)}
    assert {"oldest_received", "dead_inbound", "pending_part_age",
            "duplicate_confirmed"} <= keys
    await execute("DELETE FROM whatsapp_outbound_attempts WHERE part_id = :id", id=ok)


async def test_snapshot_counts_turns_and_school_failures(db, phones):

    p = phones()
    inbound_id = await insert_inbound(p, status="DONE")
    tenant = (await execute("SELECT id FROM tenants WHERE deleted_at IS NULL LIMIT 1"))
    if not tenant:
        pytest.skip("no tenant in the database")
    tid = tenant[0]["id"]
    for outcome, reason in [("FAILED", "INTERNAL"), ("FALLBACK_MENU", "BREAKER_OPEN"),
                            ("REPLIED_MENU", None)]:
        await execute(
            "INSERT INTO whatsapp_bot_turns (id, inbound_message_id, claim_id, tenant_id, mode, "
            "route, outcome, reason, delivery_summary, intents, queue_lag_ms, total_ms, "
            "iterations, input_tokens, output_tokens, cache_read_tokens, capability_calls, "
            "capability_errors, respond_rejections, prose_check_failed, knowledge_hits, "
            "knowledge_no_answer, created_at) VALUES (gen_random_uuid(), :i, gen_random_uuid(), "
            ":t, 'MENU', 'menu', :o, :r, 'NONE', '[]'::jsonb, 1500, 2500, 0, 0, 0, 0, 0, 0, 0, "
            "false, 0, false, now())", i=inbound_id, t=tid, o=outcome, r=reason)
    await _part(p, state="EXPIRED", age_s=10, failure_reason="WINDOW_CLOSED", tenant_id=tid)
    snap = await _snapshot()
    assert snap.turns_total_1h >= 3
    assert snap.fallback_1h >= 1 and snap.breaker_open_1h >= 1
    assert snap.p95_total_ms is not None and snap.p95_queue_lag_ms is not None
    assert {"FAILED", "FALLBACK_MENU", "REPLIED_MENU"} <= {r["outcome"] for r in snap.turns_1h}
    row = next(r for r in snap.schools if r["tenant_id"] == tid)
    assert row["failed_turns"] >= 1 and row["failed_parts"] >= 1


# ---------------------------------------------------------------------------
# check_and_notify (integration)
# ---------------------------------------------------------------------------

@pytest.fixture
def state_key(monkeypatch):
    key = f"wa_health_alerts_test_{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(health, "STATE_KEY", key)
    yield key


@pytest.fixture
def fixed_alerts(monkeypatch):
    current = [Alert("dead_inbound", "Inbound messages DEAD", "1 inbound message(s) ...")]

    async def _fixed_snapshot(_db):
        return Snapshot(taken_at=datetime.now(UTC))

    monkeypatch.setattr(health, "snapshot", _fixed_snapshot)
    monkeypatch.setattr(health, "evaluate", lambda _s: list(current))
    return current


async def _run(sender, now=None):
    with rls_bypass(health.BYPASS_REASON):
        async with get_db_context() as db:
            return await health.check_and_notify(db, sender=sender, now=now)


async def _cleanup_state(key: str) -> None:
    await execute("DELETE FROM system_settings WHERE key = :k", k=key)


async def test_alert_is_sent_once_per_hour(state_key, fixed_alerts, caplog):
    sent: list[list[str]] = []

    async def sender(_db, alerts):
        sent.append([a.key for a in alerts])
        return 1

    try:
        t0 = datetime.now(UTC)
        first = await _run(sender, t0)
        assert first["sent"] == ["dead_inbound"] and first["emails"] == 1
        again = await _run(sender, t0 + timedelta(minutes=5))
        assert again["sent"] == [] and again["alerts"] == ["dead_inbound"]
        later = await _run(sender, t0 + timedelta(minutes=61))
        assert later["sent"] == ["dead_inbound"]
        assert sent == [["dead_inbound"], ["dead_inbound"]]
        assert "WhatsApp health alert dead_inbound" in caplog.text
        # Cleared: forgotten, so it fires again when it returns.
        fixed_alerts.clear()
        assert (await _run(sender, t0 + timedelta(minutes=62)))["alerts"] == []
        state = await execute("SELECT value FROM system_settings WHERE key = :k", k=state_key)
        assert state[0]["value"] == {}
    finally:
        await _cleanup_state(state_key)


async def test_failed_send_is_retried_next_run(state_key, fixed_alerts):
    calls = 0

    async def flaky(_db, alerts):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("smtp down")
        return 1

    try:
        assert (await _run(flaky))["error"] is True
        assert (await _run(flaky))["sent"] == ["dead_inbound"]
        assert calls == 2
    finally:
        await _cleanup_state(state_key)


async def test_overlapping_runs_send_once(state_key, fixed_alerts):
    import asyncio

    sent = 0

    async def slow(_db, alerts):
        nonlocal sent
        sent += 1
        await asyncio.sleep(0.3)
        return 1

    try:
        results = await asyncio.gather(_run(slow), _run(slow))
        assert sent == 1
        assert sorted(len(r["sent"]) for r in results) == [0, 1]
    finally:
        await _cleanup_state(state_key)


async def test_email_goes_to_active_super_admins(db, monkeypatch):
    from app.models import User
    from app.models.user import Role
    from app.services import email_service
    from app.utils.security import hash_password

    sa = User(id=uuid.uuid4(), tenant_id=None, email=f"sa-{uuid.uuid4().hex[:8]}@t.test",
              password_hash=hash_password("x"), first_name="Ops", last_name="Admin",
              role=Role.SUPER_ADMIN.value, is_active=True)
    db.add(sa)
    await db.commit()
    calls: list[dict] = []

    class FakeEmail:
        async def send_admin_notification(self, **kw):
            calls.append(kw)
            return "id-1"

    monkeypatch.setattr(email_service, "get_email_service", lambda: FakeEmail())
    try:
        with rls_bypass(health.BYPASS_REASON):
            async with get_db_context() as s:
                n = await health.send_alert_email(s, [
                    Alert("dead_inbound", "Inbound messages DEAD", "2 inbound message(s)"),
                    Alert("no_claims", "No claims", "3 inbound message(s)")])
        mine = [c for c in calls if c["to"] == sa.email]
        assert n >= 1 and len(mine) == 1
        assert mine[0]["title"] == "2 WhatsApp health alerts"
        assert mine[0]["action_url"].endswith("/admin/whatsapp-health")
        assert "2 inbound message(s)" in mine[0]["body"]
    finally:
        await db.delete(sa)
        await db.commit()


# ---------------------------------------------------------------------------
# The job
# ---------------------------------------------------------------------------

def test_job_is_registered_every_5_minutes():
    from app import jobs

    job = jobs.get_job("wa_health_check")
    assert job.scheduled and job.minute == set(range(0, 60, 5)) and job.hour is None


async def test_job_is_off_without_the_flag(monkeypatch):
    from app import job_definitions

    monkeypatch.setattr(settings, "wa_pipeline_v2", False)
    assert await job_definitions.wa_health_check({}) == {"skipped": "WA_PIPELINE_V2 off"}


async def test_job_runs_platform_wide_with_the_flag(monkeypatch):
    from app import job_definitions
    from app.utils.rls import current_bypass_reason

    seen = {}

    async def fake(db):
        seen["bypass"] = current_bypass_reason()
        return {"alerts": [], "sent": [], "emails": 0}

    monkeypatch.setattr(settings, "wa_pipeline_v2", True)
    monkeypatch.setattr(health, "check_and_notify", fake)
    assert (await job_definitions.wa_health_check({}))["sent"] == []
    assert seen["bypass"] == "jobs: WhatsApp health check (platform-wide)"


# ---------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------

async def _client(token: str | None):
    from app.main import app

    cookies = {"access_token": token} if token else {}
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                             base_url="http://testserver", cookies=cookies)


async def test_page_renders_for_super_admin(db, phones, monkeypatch):
    from app.models import User
    from app.models.user import Role
    from app.utils.security import create_access_token, hash_password

    monkeypatch.setattr(settings, "wa_pipeline_v2", True)
    p = phones()
    await insert_inbound(p, created_at=datetime.now(UTC) - timedelta(minutes=10))
    sa = User(id=uuid.uuid4(), tenant_id=None, email=f"sa-{uuid.uuid4().hex[:8]}@t.test",
              password_hash=hash_password("x"), first_name="Sa", last_name="Admin",
              role=Role.SUPER_ADMIN.value, is_active=True)
    db.add(sa)
    await db.commit()
    try:
        token = create_access_token(sa.id, None, sa.role, sa.first_name)
        async with await _client(token) as c:
            r = await c.get("/admin/whatsapp-health")
        assert r.status_code == 200
        for heading in ("Inbound queue", "Open outbound parts", "Delivery outcomes, last hour",
                        "Turn outcomes, last hour", "Failures per school, last hour",
                        "Alerts now"):
            assert heading in r.text
        assert "Inbound messages waiting" in r.text       # the 10-minute-old message
        assert p not in r.text and p.lstrip("+") not in r.text
    finally:
        await db.delete(sa)
        await db.commit()


async def test_page_needs_login_and_super_admin(db, test_tenant, test_admin):
    from app.utils.security import create_access_token

    async with await _client(None) as c:
        r = await c.get("/admin/whatsapp-health", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "/login?next=/admin/whatsapp-health"

    token = create_access_token(test_admin.id, test_tenant.id, test_admin.role,
                                test_admin.first_name)
    async with await _client(token) as c:
        r = await c.get("/admin/whatsapp-health", follow_redirects=False)
    assert r.status_code == 403


# ---------------------------------------------------------------------------
# Knowledge ingestion stuck (design §13.3)
# ---------------------------------------------------------------------------

class TestKnowledgeStuckAlert:
    def test_stuck_versions_alert(self):
        alerts = evaluate(_snap(knowledge_stuck=2, knowledge_oldest_stuck_s=1500,
                                knowledge_failed_1h=1))
        [alert] = [a for a in alerts if a.key == "knowledge_stuck"]
        assert "2 knowledge version(s)" in alert.detail and "25m" in alert.detail
        assert "1 failed" in alert.detail

    def test_failures_alone_do_not_alert(self):
        # A failed read is shown to the school's admin with a Retry button;
        # only stuck processing (worker not running) pages the platform.
        assert evaluate(_snap(knowledge_failed_1h=3)) == []


async def test_snapshot_counts_stuck_and_failed_knowledge_versions(db, test_tenant, test_admin,
                                                                   monkeypatch):
    from sqlalchemy import update

    from app.models.knowledge import KnowledgeDocumentVersion
    from app.services.knowledge_service import KnowledgeService, get_knowledge_service
    from tests.knowledge_helpers import FakeR2, make_pdf

    FakeR2().install(monkeypatch)

    async def no_enqueue(self, version):
        return "skipped"

    monkeypatch.setattr(KnowledgeService, "enqueue_ingest", no_enqueue)
    svc = get_knowledge_service()
    before = await _snapshot()
    fresh = await svc.upload(db, content=make_pdf(["Fresh upload, still waiting."]),
                             filename="fresh.pdf", language="en", title="Fresh")
    stuck = await svc.upload(db, content=make_pdf(["Stuck upload, never read."]),
                             filename="stuck.pdf", language="en", title="Stuck")
    failed = await svc.upload(db, content=make_pdf(["Failed upload."]),
                              filename="failed.pdf", language="en", title="Failed")
    old = datetime.now(UTC) - timedelta(minutes=20)
    await db.execute(update(KnowledgeDocumentVersion)
                     .where(KnowledgeDocumentVersion.id == stuck.id)
                     .values(status="EXTRACTING", updated_at=old))
    await db.execute(update(KnowledgeDocumentVersion)
                     .where(KnowledgeDocumentVersion.id == failed.id)
                     .values(status="EXTRACTION_FAILED"))
    await db.commit()

    snap = await _snapshot()
    assert snap.knowledge_stuck == before.knowledge_stuck + 1      # the fresh one is not stuck
    assert snap.knowledge_oldest_stuck_s >= 19 * 60
    assert snap.knowledge_failed_1h >= before.knowledge_failed_1h + 1
    assert "knowledge_stuck" in {a.key for a in evaluate(snap)}
    assert fresh.status == "UPLOADED"


# ---------------------------------------------------------------------------
# Reply speed (D-2: watch real traffic before scaling)
# ---------------------------------------------------------------------------

class TestReplySpeedAlert:
    def test_slow_hour_alerts(self):
        alerts = evaluate(_snap(replies_1h=40, reply_p95_1h_s=48.0))
        assert [a.key for a in alerts] == ["reply_slow"]
        assert "48s" in alerts[0].detail and "second worker" in alerts[0].detail

    @pytest.mark.parametrize("n, p95", [(40, 30.0), (19, 120.0), (40, None)])
    def test_no_alert_at_target_or_on_a_small_sample(self, n, p95):
        assert evaluate(_snap(replies_1h=n, reply_p95_1h_s=p95)) == []


async def test_snapshot_measures_reply_time_from_receipt_to_accepted(phones):
    p = phones()
    before = await _snapshot()
    inbound_id = await insert_inbound(p, status="DONE",
                                      created_at=datetime.now(UTC) - timedelta(seconds=50))
    part_id = uuid.uuid4()
    with rls_bypass("test: insert part"):
        async with get_db_context() as db:
            db.add(WhatsAppOutboundMessage(
                id=part_id, to_phone=p, message_type="text", kind="text", state="ACCEPTED",
                body_text="x", inbound_message_id=inbound_id))
            await db.flush()
            now = datetime.now(UTC)
            for n, (outcome, finished) in enumerate((("NOT_SENT", now - timedelta(seconds=45)),
                                                     ("ACCEPTED", now - timedelta(seconds=8)))):
                db.add(WhatsAppOutboundAttempt(
                    part_id=part_id, attempt_no=n + 1, attempt_id=uuid.uuid4(),
                    started_at=finished, finished_at=finished, outcome=outcome))
    snap = await _snapshot()
    hour, day, week = snap.reply_windows
    assert [w["label"] for w in snap.reply_windows] == ["Last hour", "Last 24 hours", "Last 7 days"]
    assert hour["n"] >= before.reply_windows[0]["n"] + 1
    assert week["n"] >= hour["n"] and hour["max_s"] >= 41          # 50 s − 8 s, the ACCEPTED one
    assert snap.peak_per_minute_7d >= snap.peak_per_minute_24h >= 1
    today = snap.reply_days[0]
    assert today["n"] >= 1 and "peak_per_minute" in today
    await execute("DELETE FROM whatsapp_outbound_attempts WHERE part_id = :id", id=part_id)
    await execute("DELETE FROM whatsapp_outbound_messages WHERE id = :id", id=part_id)


async def test_health_page_shows_reply_speed():
    from app.main import app
    from app.models import User
    from app.utils.security import create_access_token

    with rls_bypass("test: find a super admin"):
        async with get_db_context() as db:
            from sqlalchemy import select

            admin = (await db.execute(select(User).where(User.role == "SUPER_ADMIN")
                                      .limit(1))).scalar_one_or_none()
    if admin is None:
        pytest.skip("no super admin in the database")
    token = create_access_token(admin.id, None, admin.role, admin.first_name)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t",
                                 cookies={"access_token": token}) as c:
        r = await c.get("/admin/whatsapp-health")
    assert r.status_code == 200
    assert 'data-testid="wa-reply-speed"' in r.text and "Busiest minute" in r.text
