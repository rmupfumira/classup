"""WS-A: the webhook gateway and the legacy path, with and without
``WA_PIPELINE_V2``, plus the Phase 0 / §16 fixes it carries:

- flag on: the message row carries ``provider_ts``, ``NOTIFY wa_work`` is
  sent in the insert's transaction, nothing is queued, duplicates are
  dropped, delivery receipts go to the outbound side;
- flag off: queued as before, and the legacy job now also sets
  ``status`` DONE / SKIPPED with ``processed_at``, and correlates its
  log lines with the inbound id;
- the per-phone / per-user rate limits fall back to Postgres counts
  when Redis is unavailable (flag on);
- the Redis sender-lock TTL covers the job timeout.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import sys
import types
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import asyncpg
import httpx
import pytest

from app import jobs
from app.config import settings
from app.models.user import Role
from app.services import ai_telemetry, whatsapp_identity
from app.services.wa_bot import claims
from app.services.wa_bot.notify import WA_WORK, listen_dsn
from app.services.whatsapp_bot import BotMode
from app.services.whatsapp_menu_bot import TextReply
from app.services.whatsapp_service import WhatsAppConfig, WhatsAppService
from tests.test_services._wa_inbound_support import (  # noqa: F401  (fixtures)
    NUMBER_ID,
    execute,
    insert_inbound,
    meta_body,
    row,
)
from tests.test_services._wa_inbound_support import outbound_stub as _outbound_stub_fixture  # noqa: F401,E501
from tests.test_services._wa_inbound_support import phones as _phones_fixture  # noqa: F401

APP_SECRET = "meta-app-secret-ws-a"
WEBHOOK = "/api/v1/whatsapp/webhook"


class QuietWhatsApp(WhatsAppService):
    """Real signature check and parser; sends are recorded, never made."""

    def __init__(self):
        super().__init__(WhatsAppConfig(
            phone_number_id=NUMBER_ID, business_account_id="999",
            access_token="EAAG-test", verify_token="vt", app_secret=APP_SECRET,
        ))
        self.sent: list = []

    async def send_text_message(self, to_phone, body, preview_url=False):
        self.sent.append(body)
        self.last_send_error = None
        return {"messages": [{"id": f"wamid.out{uuid.uuid4().hex[:8]}"}]}


@pytest.fixture
def svc():
    service = QuietWhatsApp()

    async def _get(_db):
        return service

    with patch("app.api.v1.whatsapp.get_whatsapp_service_from_db", new=_get):
        yield service


@pytest.fixture
def no_redis(monkeypatch):
    async def _none():
        return None

    monkeypatch.setattr(ai_telemetry, "_redis_client", _none)
    monkeypatch.setattr(whatsapp_identity, "_redis_client", _none)
    monkeypatch.setattr(settings, "redis_url", None)


@pytest.fixture
def v2(monkeypatch):
    monkeypatch.setattr(settings, "wa_pipeline_v2", True)


@pytest.fixture
def queued(monkeypatch):
    calls = []

    async def _enqueue(name, /, **kw):
        calls.append((name, kw))
        return "queued"

    monkeypatch.setattr(jobs, "enqueue", _enqueue)
    return calls


async def _post(body: dict) -> httpx.Response:
    from app.main import app

    raw = json.dumps(body).encode()
    sig = "sha256=" + hmac.new(APP_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://testserver") as c:
        return await c.post(WEBHOOK, content=raw, headers={"X-Hub-Signature-256": sig})


async def _rows(phone: str) -> list:
    return await execute("SELECT * FROM whatsapp_inbound_messages WHERE from_phone = :p "
                         "ORDER BY created_at", p=phone)


def _status_body(meta_id: str) -> dict:
    return {"object": "whatsapp_business_account", "entry": [{"id": "waba", "changes": [{
        "field": "messages", "value": {
            "messaging_product": "whatsapp",
            "metadata": {"phone_number_id": NUMBER_ID},
            "statuses": [{"id": meta_id, "status": "delivered", "timestamp": "1700000100",
                          "recipient_id": "27820000000"}],
        }}]}]}


@pytest.fixture
def receipts(monkeypatch):
    """WS-B's receipts module, replaced so the gateway's hand-off is seen."""
    seen: list[dict] = []
    mod = types.ModuleType("app.services.wa_bot.outbound.receipts")

    async def ingest_status_payload(body):
        seen.append(body)
        return 1

    mod.ingest_status_payload = ingest_status_payload
    if "app.services.wa_bot.outbound" not in sys.modules:
        try:
            import app.services.wa_bot.outbound  # noqa: F401
        except ModuleNotFoundError:
            pkg = types.ModuleType("app.services.wa_bot.outbound")
            pkg.__path__ = []
            monkeypatch.setitem(sys.modules, "app.services.wa_bot.outbound", pkg)
    monkeypatch.setitem(sys.modules, "app.services.wa_bot.outbound.receipts", mod)
    monkeypatch.setattr(sys.modules["app.services.wa_bot.outbound"], "receipts", mod,
                        raising=False)
    return seen


# ---------------------------------------------------------------------------
# Flag on
# ---------------------------------------------------------------------------

class TestGatewayV2:
    async def test_stores_provider_ts_notifies_and_does_not_enqueue(
        self, phones, svc, v2, queued, no_redis,
    ):
        p = phones()
        conn = await asyncpg.connect(listen_dsn())
        got = asyncio.Event()
        await conn.add_listener(WA_WORK, lambda *a: got.set())
        try:
            r = await _post(meta_body(p, ts=1700000123))
            assert r.status_code == 200
            await asyncio.wait_for(got.wait(), timeout=5)
        finally:
            await conn.close()
        [stored] = await _rows(p)
        assert stored["status"] == "RECEIVED" and stored["processed_at"] is None
        assert stored["provider_ts"] == datetime.fromtimestamp(1700000123, tz=UTC)
        assert queued == []          # no Redis job: the dispatcher claims it
        assert svc.sent == []        # the web never answers

    async def test_duplicate_webhook_is_stored_once(self, phones, svc, v2, queued, no_redis):
        p = phones()
        body = meta_body(p, msg_id=f"wamid.DUP{uuid.uuid4().hex}")
        assert (await _post(body)).status_code == 200
        assert (await _post(body)).status_code == 200
        assert len(await _rows(p)) == 1
        assert queued == []

    async def test_receipts_are_handed_to_the_outbound_side(self, svc, v2, receipts):
        body = _status_body(f"wamid.S{uuid.uuid4().hex}")
        r = await _post(body)
        assert r.status_code == 200 and receipts == [body]

    async def test_receipts_for_another_number_are_dropped(self, svc, v2, receipts):
        ours = f"wamid.S{uuid.uuid4().hex}"
        theirs = f"wamid.S{uuid.uuid4().hex}"
        body = _status_body(ours)
        other = _status_body(theirs)["entry"][0]["changes"][0]
        other["value"]["metadata"]["phone_number_id"] = "someone-else"
        body["entry"][0]["changes"].append(other)
        body["entry"].append({"id": "waba2", "changes": [_status_body(theirs)["entry"][0]
                                                         ["changes"][0]]})
        body["entry"][1]["changes"][0]["value"]["metadata"]["phone_number_id"] = "staging"
        r = await _post(body)
        assert r.status_code == 200
        [handed] = receipts
        ids = [s["id"] for e in handed["entry"] for c in e["changes"]
               for s in c["value"]["statuses"]]
        assert ids == [ours]

        receipts.clear()
        only_theirs = _status_body(theirs)
        only_theirs["entry"][0]["changes"][0]["value"]["metadata"]["phone_number_id"] = "x"
        assert (await _post(only_theirs)).status_code == 200
        assert receipts == []

    async def test_receipt_storage_failure_asks_meta_to_retry(self, svc, v2, monkeypatch, receipts):
        mod = sys.modules["app.services.wa_bot.outbound.receipts"]

        async def _fail(body):
            raise ConnectionRefusedError("db down")

        monkeypatch.setattr(mod, "ingest_status_payload", _fail)
        r = await _post(_status_body(f"wamid.S{uuid.uuid4().hex}"))
        assert r.status_code == 503

    async def test_legacy_job_defers_to_the_dispatcher(self, phones, v2, no_redis):
        from app.api.v1 import whatsapp as wa_api

        p = phones()
        mid = await insert_inbound(p)
        called = []

        async def _bot(**kw):
            called.append(kw)
            return BotMode.MENU, TextReply(body="x")

        with patch("app.api.v1.whatsapp.handle_inbound_message", new=_bot):
            await wa_api.process_stored_inbound(mid)
        assert called == []
        assert (await row(mid)).status == "RECEIVED"


# ---------------------------------------------------------------------------
# Flag off: legacy path, with status kept in step
# ---------------------------------------------------------------------------

class TestLegacyPath:
    async def test_receipts_still_ignored_and_message_still_queued(
        self, phones, svc, queued, no_redis, monkeypatch,
    ):
        monkeypatch.setattr(settings, "wa_pipeline_v2", False)
        p = phones()
        r = await _post(_status_body("wamid.whatever"))
        assert r.status_code == 200
        r = await _post(meta_body(p, ts=1700000500))
        assert r.status_code == 200
        [stored] = await _rows(p)
        assert queued == [("whatsapp_inbound", {"inbound_id": str(stored["id"])})]
        assert stored["provider_ts"] == datetime.fromtimestamp(1700000500, tz=UTC)

    async def test_legacy_job_sets_done_and_skipped(self, phones, svc, no_redis, monkeypatch, db):
        from app.api.v1 import whatsapp as wa_api
        from app.models import Tenant, User
        from app.utils.security import hash_password

        monkeypatch.setattr(settings, "wa_pipeline_v2", False)
        p = phones()
        tid = uuid.uuid4()
        db.add(Tenant(id=tid, name="WS-A school", slug=f"wsa-{tid.hex[:8]}",
                      email=f"a@{tid.hex[:6]}.test", education_type="PRIMARY_SCHOOL",
                      settings={"features": {"whatsapp_enabled": True}},
                      is_active=True, onboarding_completed=True))
        await db.commit()
        db.add(User(id=uuid.uuid4(), tenant_id=tid, email=f"p-{uuid.uuid4().hex[:8]}@wsa.test",
                    password_hash=hash_password("x"), first_name="T", last_name="N",
                    role=Role.PARENT.value, is_active=True, phone=p, whatsapp_phone=p,
                    whatsapp_opted_in=True, whatsapp_verified_at=datetime.now(UTC)))
        await db.commit()
        try:
            t0 = datetime.now(UTC) - timedelta(minutes=3)
            first = await insert_inbound(p, text_body="hi", created_at=t0)
            second = await insert_inbound(p, text_body="balance",
                                          created_at=t0 + timedelta(seconds=5))
            seen_request_ids = []

            async def _bot(**kw):
                from app.observability import get_request_id

                seen_request_ids.append((get_request_id(), claims.current_inbound_id()))
                return BotMode.MENU, TextReply(body="ok")

            async def _allow(*a, **k):
                return True

            monkeypatch.setattr(ai_telemetry, "check_user_rate_limit", _allow)
            with patch("app.api.v1.whatsapp.handle_inbound_message", new=_bot):
                await wa_api.process_stored_inbound(second)
            a, b = await row(first), await row(second)
            assert a.status == "SKIPPED" and a.auto_reply_error == wa_api.SUPERSEDED
            assert b.status == "DONE" and b.processed_at is not None and b.auto_replied
            assert seen_request_ids == [(str(second), second)]
        finally:
            await execute("DELETE FROM tenants WHERE id = :t", t=tid)


# ---------------------------------------------------------------------------
# Rate limits without Redis (design §16)
# ---------------------------------------------------------------------------

class TestRateLimitFallback:
    async def test_phone_limit_counts_postgres_rows_when_redis_is_down(self, phones, no_redis, v2):
        p = phones()
        for _ in range(3):
            await insert_inbound(p)
        assert await ai_telemetry.check_phone_rate_limit(p, max_per_minute=3) is False
        assert await ai_telemetry.check_phone_rate_limit("+" + p, max_per_minute=3) is False
        assert await ai_telemetry.check_phone_rate_limit(p, max_per_minute=4) is True

    async def test_old_messages_do_not_count(self, phones, no_redis, v2):
        p = phones()
        old = datetime.now(UTC) - timedelta(minutes=5)
        for _ in range(3):
            await insert_inbound(p, created_at=old)
        assert await ai_telemetry.check_phone_rate_limit(p, max_per_minute=1) is True

    async def test_redis_errors_also_fall_back(self, phones, monkeypatch, v2):
        class Broken:
            async def incr(self, key):
                raise ConnectionError("redis down")

        async def _broken():
            return Broken()

        monkeypatch.setattr(ai_telemetry, "_redis_client", _broken)
        p = phones()
        await insert_inbound(p)
        assert await ai_telemetry.check_phone_rate_limit(p, max_per_minute=1) is False

    async def test_flag_off_still_fails_open(self, phones, no_redis, monkeypatch):
        monkeypatch.setattr(settings, "wa_pipeline_v2", False)
        p = phones()
        for _ in range(3):
            await insert_inbound(p)
        assert await ai_telemetry.check_phone_rate_limit(p, max_per_minute=1) is True

    async def test_user_limit_excludes_the_current_message(self, phones, no_redis, v2, db):
        from app.models import Tenant, User
        from app.utils.security import hash_password

        p = phones()
        tid, uid = uuid.uuid4(), uuid.uuid4()
        db.add(Tenant(id=tid, name="WS-A rate", slug=f"wsar-{tid.hex[:8]}",
                      email=f"r@{tid.hex[:6]}.test", education_type="PRIMARY_SCHOOL",
                      settings={}, is_active=True, onboarding_completed=True))
        await db.commit()
        db.add(User(id=uid, tenant_id=tid, email=f"r-{uid.hex[:8]}@wsa.test",
                    password_hash=hash_password("x"), first_name="R", last_name="L",
                    role=Role.PARENT.value, is_active=True))
        await db.commit()
        try:
            ids = [await insert_inbound(p, matched_user_id=uid) for _ in range(2)]
            assert await ai_telemetry.check_user_rate_limit(uid, max_per_minute=2) is False
            # Inside the turn for one of them, only the other counts.
            with claims.correlation_scope(ids[1]):
                assert await ai_telemetry.check_user_rate_limit(uid, max_per_minute=2) is True
        finally:
            await execute("DELETE FROM whatsapp_inbound_messages WHERE from_phone = :p", p=p)
            await execute("DELETE FROM tenants WHERE id = :t", t=tid)


def test_sender_lock_ttl_covers_the_job_timeout():
    job = jobs.get_job("whatsapp_inbound")
    assert whatsapp_identity.LOCK_TTL_SECONDS >= job.timeout + 30


def test_provider_timestamp_parsing():
    from app.api.v1.whatsapp import provider_timestamp

    assert provider_timestamp({"timestamp": "1700000000"}) == datetime.fromtimestamp(
        1700000000, tz=UTC)
    assert provider_timestamp({"timestamp": "nope"}) is None
    assert provider_timestamp({"timestamp": "-5"}) is None
    assert provider_timestamp({}) is None
