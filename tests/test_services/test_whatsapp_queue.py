"""WhatsApp inbound queue, exact sender matching, AI budget, retention.

Production-readiness audit findings F-05 (remainder), F-13, F-14
(remainder) and F-15 / assessment F-04, F-08, F-16:

- the webhook ignores messages to another business number;
- it stores + commits the message, queues ``whatsapp_inbound`` and
  returns (inline when Redis is down);
- duplicates (Meta retries, even mid-processing) are answered once;
- one sender's messages are handled one at a time;
- senders are matched on exact digits; staff get a parent-only reply;
  several verified parents on one number get a school picker; STOP /
  START reach every account on the number;
- send failures are recorded (auto_replied False + error), transient
  failures retried, 4xx not;
- the platform-wide AI budget and SDK retries;
- the phone normalisation migration and the retention job.

Nothing here reaches Meta, Anthropic or Redis.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import importlib.util
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy import text as sql_text
from sqlalchemy.ext.asyncio import AsyncSession

from app import jobs
from app.api.v1 import whatsapp as wa_api
from app.database import engine, get_db_context
from app.models import Tenant, User, WhatsAppInboundMessage, WhatsAppOutboundMessage
from app.models.user import Role
from app.services import ai_telemetry, whatsapp_ai_bot, whatsapp_identity
from app.services.ai_config import AIConfig
from app.services.whatsapp_bot import BotMode
from app.services.whatsapp_log import purge_old_messages
from app.services.whatsapp_menu_bot import ListReply, TextReply
from app.services.whatsapp_service import WhatsAppConfig, WhatsAppService
from app.utils.security import hash_password

APP_SECRET = "meta-app-secret-queue-tests"
NUMBER_ID = "1555000"
WEBHOOK = "/api/v1/whatsapp/webhook"
MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / \
    "20261201_000003_whatsapp_queue_exact_phone.py"


# ---------------------------------------------------------------------------
# Helpers + fixtures
# ---------------------------------------------------------------------------

def _phone() -> str:
    return "+2784" + str(uuid.uuid4().int)[:7]


def _digits(p: str) -> str:
    return "".join(ch for ch in p if ch.isdigit())


class RecordingWhatsApp(WhatsAppService):
    """Real signature check + parser; sends are recorded, never made."""

    def __init__(self, fail: bool = False):
        super().__init__(WhatsAppConfig(
            phone_number_id=NUMBER_ID, business_account_id="999",
            access_token="EAAG-test", verify_token="vt", app_secret=APP_SECRET,
        ))
        self.sent: list[tuple[str, object]] = []
        self.fail = fail

    def _result(self):
        if self.fail:
            self.last_send_error = "HTTP 500: meta down"
            return None
        self.last_send_error = None
        return {"messages": [{"id": f"wamid.out{uuid.uuid4().hex[:8]}"}]}

    async def send_text_message(self, to_phone, body, preview_url=False):
        self.sent.append(("text", body))
        return self._result()

    async def send_interactive_list(self, to_phone, body, button_text, sections,
                                    header=None, footer=None):
        self.sent.append(("list", sections))
        return self._result()

    async def send_interactive_buttons(self, to_phone, body, buttons, header=None, footer=None):
        self.sent.append(("buttons", body))
        return self._result()


@pytest.fixture
def wa_svc():
    holder = {"svc": RecordingWhatsApp()}

    async def _get(_db):
        return holder["svc"]

    with patch("app.api.v1.whatsapp.get_whatsapp_service_from_db", new=_get):
        yield holder


@pytest.fixture(autouse=True)
def _no_redis(monkeypatch):
    """Rate limits allow, sessions / locks use the in-process fallback."""
    async def _allow(*a, **k):
        return True

    async def _none():
        return None

    monkeypatch.setattr(ai_telemetry, "check_phone_rate_limit", _allow)
    monkeypatch.setattr(ai_telemetry, "check_user_rate_limit", _allow)
    monkeypatch.setattr(whatsapp_identity, "_redis_client", _none)


class World:
    """Tenants / users made by a test; everything is removed afterwards."""

    def __init__(self, db: AsyncSession):
        self.db = db
        self.tenant_ids: list[uuid.UUID] = []
        self.phones: set[str] = set()

    async def tenant(self, name: str | None = None, **settings) -> Tenant:
        tid = uuid.uuid4()
        slug = f"waq-{tid.hex[:8]}"
        t = Tenant(
            id=tid, name=name or f"School {tid.hex[:6]}", slug=slug,
            email=f"a@{slug}.test", education_type="PRIMARY_SCHOOL",
            settings={"features": {"whatsapp_enabled": True}, **settings},
            is_active=True, onboarding_completed=True,
        )
        self.db.add(t)
        await self.db.commit()
        self.tenant_ids.append(tid)
        return t

    async def user(self, tenant: Tenant, phone: str, *, role=Role.PARENT,
                   verified: bool = True, created_at=None, **kw) -> User:
        u = User(
            id=uuid.uuid4(), tenant_id=tenant.id,
            email=f"u-{uuid.uuid4().hex[:8]}@waq.test",
            password_hash=hash_password("x"), first_name="Thandi", last_name="Nkosi",
            role=role.value, is_active=True, phone=phone,
            whatsapp_phone=phone, whatsapp_opted_in=True,
            whatsapp_verified_at=datetime.now(timezone.utc) if verified else None,
            **kw,
        )
        if created_at is not None:
            u.created_at = created_at
        self.db.add(u)
        await self.db.commit()
        self.phones.add(_digits(phone))
        return u

    async def cleanup(self):
        await self.db.rollback()
        async with get_db_context() as s:
            for p in self.phones:
                await s.execute(sql_text(
                    "DELETE FROM whatsapp_outbound_messages WHERE to_phone = :p"), {"p": p})
                await s.execute(sql_text(
                    "DELETE FROM whatsapp_inbound_messages WHERE from_phone = :p"), {"p": p})
            for tid in self.tenant_ids:
                await s.execute(sql_text("DELETE FROM tenants WHERE id = :t"), {"t": tid})


@pytest_asyncio.fixture
async def world(db: AsyncSession):
    w = World(db)
    try:
        yield w
    finally:
        await w.cleanup()


def _body(from_phone: str, message: dict, *, number_id: str | None = NUMBER_ID,
          msg_id: str | None = "auto") -> bytes:
    value: dict = {"messaging_product": "whatsapp"}
    if number_id is not None:
        value["metadata"] = {"phone_number_id": number_id, "display_phone_number": "+27 21 555 0100"}
    m = {"from": _digits(from_phone), "timestamp": "1700000000", **message}
    if msg_id == "auto":
        m["id"] = f"wamid.Q{uuid.uuid4().hex}"
    elif msg_id is not None:
        m["id"] = msg_id
    value["messages"] = [m]
    return json.dumps({
        "object": "whatsapp_business_account",
        "entry": [{"id": "waba", "changes": [{"field": "messages", "value": value}]}],
    }).encode()


def _text(from_phone: str, text: str, **kw) -> bytes:
    return _body(from_phone, {"type": "text", "text": {"body": text}}, **kw)


def _pick(from_phone: str, row_id: str) -> bytes:
    return _body(from_phone, {"type": "interactive", "interactive": {
        "type": "list_reply", "list_reply": {"id": row_id, "title": "School"}}})


async def _post(body: bytes, *, drain: bool = True) -> httpx.Response:
    from app.main import app

    sig = "sha256=" + hmac.new(APP_SECRET.encode(), body, hashlib.sha256).hexdigest()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver",
    ) as c:
        r = await c.post(WEBHOOK, content=body, headers={"X-Hub-Signature-256": sig})
    if drain:
        await jobs.drain_inline()
    return r


async def _rows(phone: str) -> list[WhatsAppInboundMessage]:
    async with get_db_context() as s:
        res = await s.execute(
            select(WhatsAppInboundMessage)
            .where(WhatsAppInboundMessage.from_phone == _digits(phone))
            .order_by(WhatsAppInboundMessage.created_at)
        )
        return list(res.scalars().all())


async def _reload(user: User) -> User:
    async with get_db_context() as s:
        return await s.get(User, user.id)


def _bot_spy(reply_for=lambda user: TextReply(body=f"hello {user.id}")):
    calls: list[dict] = []

    async def _bot(**kw):
        calls.append(kw)
        return BotMode.MENU, reply_for(kw["user"])

    return calls, patch("app.api.v1.whatsapp.handle_inbound_message", new=_bot)


# ---------------------------------------------------------------------------
# Destination number (F-16)
# ---------------------------------------------------------------------------

class TestDestinationNumber:
    async def test_message_to_another_business_number_is_ignored(self, world, wa_svc, caplog):
        phone = _phone()
        world.phones.add(_digits(phone))
        calls, bot = _bot_spy()
        with bot:
            r = await _post(_text(phone, "hi", number_id="999999"))
        assert r.status_code == 200
        assert await _rows(phone) == []
        assert calls == [] and wa_svc["svc"].sent == []
        log = "\n".join(x.getMessage() for x in caplog.records if x.name.startswith("app."))
        assert "unexpected business number" in log
        assert _digits(phone) not in log

    async def test_message_without_metadata_is_ignored(self, world, wa_svc):
        phone = _phone()
        world.phones.add(_digits(phone))
        r = await _post(_text(phone, "hi", number_id=None))
        assert r.status_code == 200
        assert await _rows(phone) == []

    def test_parser_surfaces_phone_number_id(self):
        [m] = WhatsAppService.parse_webhook_message(json.loads(_text("+27821110000", "x")))
        assert m["phone_number_id"] == NUMBER_ID


# ---------------------------------------------------------------------------
# Queue: store, commit, enqueue, return (F-13)
# ---------------------------------------------------------------------------

class TestQueue:
    async def test_webhook_queues_and_does_not_run_the_bot_when_redis_is_up(
        self, world, wa_svc, monkeypatch,
    ):
        from app.config import settings

        t = await world.tenant()
        phone = _phone()
        await world.user(t, phone)
        monkeypatch.setattr(settings, "redis_url", "redis://example:6379")
        queued = []

        class Pool:
            async def exists(self, key):
                return 1  # a worker is alive

            async def enqueue_job(self, name, **kw):
                queued.append((name, kw))

        async def _pool():
            return Pool()

        monkeypatch.setattr(jobs, "_get_pool", _pool)
        calls, bot = _bot_spy()
        with bot:
            r = await _post(_text(phone, "hi"))
        assert r.status_code == 200 and r.json() == {"status": "ok"}
        assert calls == [] and wa_svc["svc"].sent == []
        [row] = await _rows(phone)
        assert row.processed_at is None  # committed, waiting for the worker
        assert queued == [("whatsapp_inbound", {"inbound_id": str(row.id)})]

        # What the worker then does with it.
        monkeypatch.setattr(settings, "redis_url", None)
        with bot:
            await jobs.run_now("whatsapp_inbound", inbound_id=str(row.id))
        assert len(calls) == 1
        [row] = await _rows(phone)
        assert row.processed_at is not None and row.auto_replied is True

    async def test_webhook_runs_the_job_inline_without_redis(self, world, wa_svc, monkeypatch):
        from app.config import settings

        monkeypatch.setattr(settings, "redis_url", None)
        t = await world.tenant()
        phone = _phone()
        await world.user(t, phone)
        calls, bot = _bot_spy()
        with bot:
            r = await _post(_text(phone, "hi"))
        assert r.status_code == 200
        assert len(calls) == 1
        assert [b for _, b in wa_svc["svc"].sent] == [f"hello {calls[0]['user'].id}"]

    async def test_row_is_committed_before_the_bot_runs(self, world, wa_svc):
        t = await world.tenant()
        phone = _phone()
        await world.user(t, phone)
        seen = {}

        async def _bot(**kw):
            # A separate session sees the stored, claimed row.
            async with get_db_context() as s:
                rows = (await s.execute(select(WhatsAppInboundMessage).where(
                    WhatsAppInboundMessage.from_phone == _digits(phone)))).scalars().all()
                seen["rows"] = [(r.text, r.processed_at is not None) for r in rows]
            return BotMode.MENU, TextReply(body="ok")

        with patch("app.api.v1.whatsapp.handle_inbound_message", new=_bot):
            await _post(_text(phone, "hello there"))
        assert seen["rows"] == [("hello there", True)]

    async def test_meta_retry_during_processing_is_answered_once(self, world, wa_svc):
        t = await world.tenant()
        phone = _phone()
        await world.user(t, phone)
        body = _text(phone, "hi")
        calls = []
        retry_status = {}

        async def _bot(**kw):
            calls.append(kw)
            if len(calls) == 1:
                # Meta gives up waiting and retries while we work.
                retry_status["code"] = (await _post(body, drain=False)).status_code
            return BotMode.MENU, TextReply(body="ok")

        with patch("app.api.v1.whatsapp.handle_inbound_message", new=_bot):
            first = await _post(body)
            await jobs.drain_inline()
        assert first.status_code == 200 and retry_status["code"] == 200
        assert len(calls) == 1
        assert len(await _rows(phone)) == 1
        assert [b for _, b in wa_svc["svc"].sent] == ["ok"]

    async def test_concurrent_duplicates_store_one_row(self, world):
        phone = _phone()
        world.phones.add(_digits(phone))
        msg = {"from_phone": _digits(phone), "text": "hi", "message_type": "text",
               "message_id": f"wamid.D{uuid.uuid4().hex}"}
        ids = await asyncio.gather(*[wa_api.ingest_inbound_message(msg, {}) for _ in range(3)])
        assert len([i for i in ids if i is not None]) == 1
        assert len(await _rows(phone)) == 1

    async def test_message_without_meta_id_dedupes_on_a_hash(self, world, wa_svc):
        t = await world.tenant()
        phone = _phone()
        await world.user(t, phone)
        body = _text(phone, "no id here", msg_id=None)
        calls, bot = _bot_spy()
        with bot:
            await _post(body)
            await _post(body)
        [row] = await _rows(phone)
        assert row.meta_message_id.startswith("local:")
        assert len(calls) == 1

    async def test_job_is_idempotent(self, world, wa_svc):
        t = await world.tenant()
        phone = _phone()
        await world.user(t, phone)
        calls, bot = _bot_spy()
        with bot:
            await _post(_text(phone, "hi"))
            [row] = await _rows(phone)
            await wa_api.process_stored_inbound(row.id)
            await wa_api.process_stored_inbound(row.id)
        assert len(calls) == 1


class TestSenderLock:
    async def test_one_senders_messages_are_handled_one_at_a_time_in_order(self, world, wa_svc):
        t = await world.tenant()
        phone = _phone()
        await world.user(t, phone)
        ids = []
        for text in ("first", "second", "third"):
            ids.append(await wa_api.ingest_inbound_message(
                {"from_phone": _digits(phone), "text": text, "message_type": "text",
                 "message_id": f"wamid.L{uuid.uuid4().hex}"},
                json.loads(_text(phone, text)),
            ))
        active = {"now": 0, "max": 0}
        order = []

        async def _bot(**kw):
            active["now"] += 1
            active["max"] = max(active["max"], active["now"])
            await asyncio.sleep(0.05)
            order.append(kw["text"])
            active["now"] -= 1
            return BotMode.MENU, TextReply(body="ok")

        async def _keep_all(*a, **k):
            return set()

        with patch("app.api.v1.whatsapp.handle_inbound_message", new=_bot), \
                patch("app.api.v1.whatsapp._superseded_ids", new=_keep_all):
            # Started newest first: the lock holder still answers in order.
            await asyncio.gather(*[wa_api.process_stored_inbound(i) for i in reversed(ids)])
        assert active["max"] == 1
        assert order == ["first", "second", "third"]


async def _store(phone: str, text: str, *, ago: timedelta | None = None) -> uuid.UUID:
    """Store an unanswered text from ``phone`` (optionally backdated)."""
    inbound_id = await wa_api.ingest_inbound_message(
        {"from_phone": _digits(phone), "text": text, "message_type": "text",
         "message_id": f"wamid.B{uuid.uuid4().hex}"},
        json.loads(_text(phone, text)),
    )
    if ago is not None:
        async with get_db_context() as s:
            row = await s.get(WhatsAppInboundMessage, inbound_id)
            row.created_at = datetime.now(timezone.utc) - ago
            await s.commit()
    return inbound_id


class TestBacklogCatchUp:
    """A sender's backlog (e.g. messages stuck while no worker ran) gets one
    answer — to the newest message — opened with an apology."""

    async def test_only_the_newest_is_answered_with_an_apology(self, world, wa_svc):
        t = await world.tenant()
        phone = _phone()
        await world.user(t, phone)
        await _store(phone, "hi", ago=timedelta(minutes=30))
        await _store(phone, "1", ago=timedelta(minutes=20))
        newest = await _store(phone, "balance")
        calls, spy = _bot_spy()
        with spy:
            await wa_api.process_stored_inbound(newest)

        assert [c["text"] for c in calls] == ["balance"]
        assert wa_svc["svc"].sent[0] == ("text", wa_api.SLOW_REPLY_TEXT)
        assert len(wa_svc["svc"].sent) == 2
        rows = await _rows(phone)
        assert all(r.processed_at is not None for r in rows)
        assert [r.auto_reply_error for r in rows[:2]] == [wa_api.SUPERSEDED] * 2

    async def test_stop_in_the_backlog_is_still_handled(self, world, wa_svc):
        t = await world.tenant()
        phone = _phone()
        await world.user(t, phone)
        await _store(phone, "hi", ago=timedelta(minutes=10))
        await _store(phone, "STOP", ago=timedelta(minutes=5))
        newest = await _store(phone, "menu")
        calls, spy = _bot_spy()
        with spy:
            await wa_api.process_stored_inbound(newest)

        assert [c["text"] for c in calls] == ["STOP", "menu"]
        rows = await _rows(phone)
        assert rows[0].auto_reply_error == wa_api.SUPERSEDED
        assert rows[1].auto_reply_error != wa_api.SUPERSEDED

    async def test_nothing_is_skipped_while_writing_to_the_school(
        self, world, wa_svc, monkeypatch,
    ):
        from app.services import whatsapp_contact_flow

        t = await world.tenant()
        phone = _phone()
        await world.user(t, phone)
        await _store(phone, "Thabo was sick", ago=timedelta(minutes=10))
        newest = await _store(phone, "he is better now")

        async def _in_session(_user_id):
            return True

        monkeypatch.setattr(whatsapp_contact_flow, "has_session", _in_session)
        calls, spy = _bot_spy()
        with spy:
            await wa_api.process_stored_inbound(newest)

        assert [c["text"] for c in calls] == ["Thabo was sick", "he is better now"]
        assert all(r.auto_reply_error != wa_api.SUPERSEDED for r in await _rows(phone))

    async def test_a_prompt_reply_has_no_apology(self, world, wa_svc):
        t = await world.tenant()
        phone = _phone()
        await world.user(t, phone)
        newest = await _store(phone, "hi")
        _, spy = _bot_spy()
        with spy:
            await wa_api.process_stored_inbound(newest)
        assert [kind for kind, _ in wa_svc["svc"].sent] == ["text"]
        assert wa_svc["svc"].sent[0][1] != wa_api.SLOW_REPLY_TEXT

    async def test_a_late_single_reply_opens_with_an_apology(self, world, wa_svc):
        t = await world.tenant()
        phone = _phone()
        await world.user(t, phone)
        late = await _store(phone, "hi", ago=timedelta(minutes=10))
        _, spy = _bot_spy()
        with spy:
            await wa_api.process_stored_inbound(late)
        assert wa_svc["svc"].sent[0] == ("text", wa_api.SLOW_REPLY_TEXT)
        assert len(wa_svc["svc"].sent) == 2

    async def test_redis_lock_blocks_a_second_holder(self):
        class FakeRedis:
            def __init__(self):
                self.store = {}

            async def set(self, key, value, nx=False, ex=None):
                if nx and key in self.store:
                    return None
                self.store[key] = value
                return True

            async def eval(self, script, n, key, token):
                if self.store.get(key) == token:
                    del self.store[key]
                    return 1
                return 0

        fake = FakeRedis()

        async def _client():
            return fake

        with patch.object(whatsapp_identity, "_redis_client", _client):
            async with whatsapp_identity.sender_lock("+27820000001"):
                assert "wa:lock:27820000001" in fake.store
                with pytest.raises(whatsapp_identity.SenderBusy):
                    async with whatsapp_identity.sender_lock("+27820000001", wait=0.1, poll=0.02):
                        pass
            assert fake.store == {}

    async def test_busy_sender_is_requeued_with_a_delay(self, world, monkeypatch):
        phone = _phone()
        world.phones.add(_digits(phone))
        inbound_id = await wa_api.ingest_inbound_message(
            {"from_phone": _digits(phone), "text": "x", "message_type": "text",
             "message_id": f"wamid.B{uuid.uuid4().hex}"}, {},
        )
        queued = []

        async def _enqueue(name, **kw):
            queued.append((name, kw))
            return "queued"

        monkeypatch.setattr(jobs, "enqueue", _enqueue)
        monkeypatch.setattr(whatsapp_identity, "LOCK_WAIT_SECONDS", 0.05)

        @__import__("contextlib").asynccontextmanager
        async def _busy(_phone, **kw):
            raise whatsapp_identity.SenderBusy("x")
            yield  # pragma: no cover

        monkeypatch.setattr(whatsapp_identity, "sender_lock", _busy)
        await wa_api.process_stored_inbound(inbound_id)
        assert queued == [("whatsapp_inbound", {
            "inbound_id": str(inbound_id), "lock_attempt": 1,
            "_defer_seconds": wa_api.LOCK_RETRY_DEFER_SECONDS,
        })]


# ---------------------------------------------------------------------------
# Sender identity (F-05 / F-04)
# ---------------------------------------------------------------------------

class TestIdentity:
    async def test_exact_digits_only(self, db, world):
        t = await world.tenant()
        local = "0" + str(uuid.uuid4().int)[:9]
        await world.user(t, local)
        spaced = "+27 84 " + str(uuid.uuid4().int)[:3] + " " + str(uuid.uuid4().int)[:4]
        u2 = await world.user(t, spaced)
        # A local number is never matched by an international sender.
        assert await whatsapp_identity.find_users_by_whatsapp_phone(db, "27" + local[1:]) == []
        assert await whatsapp_identity.find_users_by_whatsapp_phone(db, "263" + local[1:]) == []
        # Spacing doesn't matter; the digits do.
        [hit] = await whatsapp_identity.find_users_by_whatsapp_phone(db, _digits(spaced))
        assert hit.id == u2.id
        # No suffix matching.
        assert await whatsapp_identity.find_users_by_whatsapp_phone(db, _digits(spaced)[1:]) == []

    async def test_near_miss_number_gets_no_data(self, world, wa_svc):
        t = await world.tenant()
        local = "0" + str(uuid.uuid4().int)[:9]
        await world.user(t, local)
        sender = "+263" + local[1:]
        world.phones.add(_digits(sender))
        calls, bot = _bot_spy()
        with bot:
            await _post(_text(sender, "balance"))
        assert calls == []

    async def test_staff_number_gets_the_parent_only_reply(self, world, wa_svc):
        t = await world.tenant()
        phone = _phone()
        await world.user(t, phone, role=Role.TEACHER)
        with patch("app.services.whatsapp_bot._load_plan_features",
                   new=AsyncMock(return_value={"whatsapp_enabled": True})):
            await _post(_text(phone, "show me the class list"))
        assert [b for _, b in wa_svc["svc"].sent] == [whatsapp_identity.STAFF_TEXT]

    async def test_staff_row_on_handle_inbound_is_refused(self, db, world):
        from app.services.whatsapp_bot import handle_inbound_message

        t = await world.tenant()
        phone = _phone()
        teacher = await world.user(t, phone, role=Role.SCHOOL_ADMIN)
        with patch("app.services.whatsapp_bot._load_plan_features",
                   new=AsyncMock(return_value={"whatsapp_enabled": True})):
            mode, reply = await handle_inbound_message(
                db=db, tenant=t, user=teacher, from_phone=phone, text="hi",
                interactive_id=None,
            )
        assert reply.body == whatsapp_identity.STAFF_TEXT

    async def test_two_verified_parents_get_a_school_picker_then_it_is_remembered(
        self, world, wa_svc,
    ):
        phone = _phone()
        a_school = await world.tenant(name="Acacia Primary")
        b_school = await world.tenant(name="Baobab College")
        a = await world.user(a_school, phone)
        b = await world.user(b_school, phone)
        calls, bot = _bot_spy()
        with bot:
            await _post(_text(phone, "balance"))
            # 1. Picker, nobody's data.
            assert calls == []
            [(kind, sections)] = wa_svc["svc"].sent
            assert kind == "list"
            rows = sections[0]["rows"]
            assert {r["id"] for r in rows} == {f"school:{a.id}", f"school:{b.id}"}
            assert {r["title"] for r in rows} == {"Acacia Primary", "Baobab College"}

            # 2. Picking Baobab opens its main menu.
            await _post(_pick(phone, f"school:{b.id}"))
            assert calls[-1]["user"].id == b.id
            assert calls[-1]["interactive_id"] == "menu:main"

            # 3. The choice is remembered.
            await _post(_text(phone, "attendance"))
            assert calls[-1]["user"].id == b.id and calls[-1]["text"] == "attendance"

            # 4. "switch school" brings the picker back.
            before = len(calls)
            await _post(_text(phone, "Switch school"))
            assert len(calls) == before
            assert wa_svc["svc"].sent[-1][0] == "list"

    async def test_a_forged_pick_for_another_number_is_ignored(self, world, wa_svc):
        phone = _phone()
        a = await world.user(await world.tenant(), phone)
        await world.user(await world.tenant(), phone)
        stranger = await world.user(await world.tenant(), _phone())
        calls, bot = _bot_spy()
        with bot:
            await _post(_pick(phone, f"school:{stranger.id}"))
        assert calls == []
        assert wa_svc["svc"].sent[-1][0] == "list"  # picker again, nobody chosen
        assert a.id not in {c["user"].id for c in calls}

    async def _two_schools(self, world, wa_svc):
        phone = _phone()
        a = await world.user(await world.tenant(name="Greenfield Primary School"), phone)
        b = await world.user(await world.tenant(name="Baobab College"), phone)
        return phone, a, b

    async def test_naming_a_school_switches_straight_to_it(self, world, wa_svc):
        phone, a, b = await self._two_schools(world, wa_svc)
        calls, bot = _bot_spy()
        with bot:
            await _post(_text(phone, "change to greenfeild"))
            assert calls[-1]["user"].id == a.id
            assert calls[-1]["interactive_id"] == "menu:main"
            school = calls[-1]["school"]
            assert school.multi and school.switched and school.current.name == \
                "Greenfield Primary School"
            # Remembered: the next question is for Greenfield.
            await _post(_text(phone, "what's the school fees"))
            assert calls[-1]["user"].id == a.id and calls[-1]["text"] == "what's the school fees"
            assert not calls[-1]["school"].switched
            await _post(_text(phone, "Baobab"))
            assert calls[-1]["user"].id == b.id

    async def test_bare_switch_asks_first(self, world, wa_svc):
        phone, a, b = await self._two_schools(world, wa_svc)
        calls, bot = _bot_spy()
        with bot:
            await _post(_pick(phone, f"school:{b.id}"))
            before = len(calls)
            await _post(_text(phone, "Switch"))
            assert len(calls) == before                      # no bot, no AI
            assert wa_svc["svc"].sent[-1] == (
                "buttons", "You're talking about *Baobab College*.\n\n"
                           "Switch to another school?")
            # No → stays on Baobab, main menu.
            await _post(_body(phone, {"type": "interactive", "interactive": {
                "type": "button_reply", "button_reply": {"id": "switch:no", "title": "No"}}}))
            assert calls[-1]["user"].id == b.id and calls[-1]["interactive_id"] == "menu:main"
            # Ask again, typed yes → the picker.
            await _post(_text(phone, "change"))
            n = len(calls)
            await _post(_text(phone, "yes"))
            assert len(calls) == n and wa_svc["svc"].sent[-1][0] == "list"

    async def test_real_questions_are_not_hijacked(self, world, wa_svc):
        phone, a, b = await self._two_schools(world, wa_svc)
        calls, bot = _bot_spy()
        with bot:
            await _post(_pick(phone, f"school:{a.id}"))
            for text in ("can I change my child's class?", "switch off notifications",
                         "what's the school fees"):
                await _post(_text(phone, text))
                assert calls[-1]["user"].id == a.id and calls[-1]["text"] == text

    async def test_menu_switch_row_shows_the_picker(self, world, wa_svc):
        phone, a, b = await self._two_schools(world, wa_svc)
        calls, bot = _bot_spy()
        with bot:
            await _post(_pick(phone, f"school:{a.id}"))
            n = len(calls)
            await _post(_pick(phone, "menu:switch_school"))
            assert len(calls) == n and wa_svc["svc"].sent[-1][0] == "list"

    async def test_menu_after_a_pick_names_the_school(self, world, wa_svc):
        """The real menu bot (one reply), with the Switch school row."""
        phone, a, b = await self._two_schools(world, wa_svc)
        sent_lists: list = []
        svc = wa_svc["svc"]
        orig = svc.send_interactive_list

        async def _list(to_phone, body, button_text, sections, header=None, footer=None):
            sent_lists.append((body, sections))
            return await orig(to_phone, body, button_text, sections, header, footer)

        svc.send_interactive_list = _list
        with patch("app.services.whatsapp_bot._load_plan_features",
                   new=AsyncMock(return_value={"whatsapp_enabled": True})):
            await _post(_pick(phone, f"school:{b.id}"))
        body, sections = sent_lists[-1]
        assert "You're talking about *Baobab College*. Tap *Switch school* anytime." in body
        rows = [r for s in sections for r in s["rows"]]
        assert "menu:switch_school" in {r["id"] for r in rows} and len(rows) <= 10

    async def test_single_school_parent_switch_school(self, world, wa_svc):
        t = await world.tenant(name="Greenfield Primary School")
        phone = _phone()
        await world.user(t, phone)
        with patch("app.services.whatsapp_bot._load_plan_features",
                   new=AsyncMock(return_value={"whatsapp_enabled": True})):
            await _post(_text(phone, "switch school"))
        [(kind, body)] = wa_svc["svc"].sent
        assert kind == "buttons"
        assert body.startswith("Your number is only linked to *Greenfield Primary School*")

    async def test_one_free_text_turn_sends_exactly_one_reply(self, world, wa_svc):
        """Legacy path guard against double replies (MENU mode, real bot)."""
        t = await world.tenant()
        phone = _phone()
        await world.user(t, phone)
        with patch("app.services.whatsapp_bot._load_plan_features",
                   new=AsyncMock(return_value={"whatsapp_enabled": True})):
            await _post(_text(phone, "Switch"))
            assert len(wa_svc["svc"].sent) == 1
            await _post(_text(phone, "There other school"))
            assert len(wa_svc["svc"].sent) == 2

    async def test_several_unverified_parents_take_the_unverified_path(self, world, wa_svc):
        phone = _phone()
        older = await world.user(
            await world.tenant(), phone, verified=False,
            created_at=datetime.now(timezone.utc) - timedelta(days=30),
        )
        await world.user(await world.tenant(), phone, verified=False)
        from app.services import whatsapp_verification as wa_verify

        with patch("app.services.whatsapp_bot._load_plan_features",
                   new=AsyncMock(return_value={"whatsapp_enabled": True})):
            await _post(_text(phone, "balance"))
        assert wa_svc["svc"].sent == [("text", wa_verify.CONNECT_PROMPT_TEXT)]
        [row] = await _rows(phone)
        assert row.matched_user_id == older.id

    async def test_verified_parent_wins_over_unverified_and_staff(self, world, wa_svc):
        phone = _phone()
        await world.user(await world.tenant(), phone, verified=False)
        await world.user(await world.tenant(), phone, role=Role.TEACHER)
        verified = await world.user(await world.tenant(), phone)
        calls, bot = _bot_spy()
        with bot:
            await _post(_text(phone, "hi"))
        assert [c["user"].id for c in calls] == [verified.id]

    async def test_stop_and_start_apply_to_every_account_on_the_number(self, world, wa_svc):
        phone = _phone()
        users = [
            await world.user(await world.tenant(), phone),
            await world.user(await world.tenant(), phone),
            await world.user(await world.tenant(), phone, verified=False),
            await world.user(await world.tenant(), phone, role=Role.TEACHER),
        ]
        await _post(_text(phone, "STOP"))
        assert [(await _reload(u)).whatsapp_opted_in for u in users] == [False] * 4
        assert "unsubscribed" in wa_svc["svc"].sent[-1][1]
        await _post(_text(phone, "start"))
        assert [(await _reload(u)).whatsapp_opted_in for u in users] == [True] * 4

    async def test_stop_from_a_staff_only_number(self, world, wa_svc):
        phone = _phone()
        teacher = await world.user(await world.tenant(), phone, role=Role.TEACHER)
        await _post(_text(phone, "stop"))
        assert (await _reload(teacher)).whatsapp_opted_in is False


# ---------------------------------------------------------------------------
# Send results + retries (F-13)
# ---------------------------------------------------------------------------

class TestSendResults:
    async def test_failed_send_is_recorded(self, world, wa_svc):
        wa_svc["svc"] = RecordingWhatsApp(fail=True)
        t = await world.tenant()
        phone = _phone()
        await world.user(t, phone)
        calls, bot = _bot_spy()
        with bot:
            await _post(_text(phone, "hi"))
        [row] = await _rows(phone)
        assert row.auto_replied is False
        assert "HTTP 500" in (row.auto_reply_error or "")
        async with get_db_context() as s:
            [out] = (await s.execute(select(WhatsAppOutboundMessage).where(
                WhatsAppOutboundMessage.inbound_message_id == row.id))).scalars().all()
        assert out.meta_message_id is None and "HTTP 500" in out.error

    async def test_successful_send_is_recorded(self, world, wa_svc):
        t = await world.tenant()
        phone = _phone()
        await world.user(t, phone)
        calls, bot = _bot_spy()
        with bot:
            await _post(_text(phone, "hi"))
        [row] = await _rows(phone)
        assert row.auto_replied is True and row.auto_reply_error is None
        async with get_db_context() as s:
            [out] = (await s.execute(select(WhatsAppOutboundMessage).where(
                WhatsAppOutboundMessage.inbound_message_id == row.id))).scalars().all()
        assert out.meta_message_id and out.error is None


def _http_client(responses):
    """httpx.AsyncClient stand-in returning / raising ``responses`` in turn."""
    calls = []
    items = list(responses)

    async def _post(url, json=None, headers=None):
        calls.append(json)
        item = items.pop(0)
        if isinstance(item, Exception):
            raise item
        resp = MagicMock(status_code=item, text=f"status {item}", headers={})
        resp.json.return_value = {"messages": [{"id": "wamid.ok"}]}
        return resp

    client = MagicMock()
    client.post = _post
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    return calls, client


class TestSendRetry:
    def _svc(self):
        svc = WhatsAppService(WhatsAppConfig(
            phone_number_id=NUMBER_ID, business_account_id="9", access_token="t",
            verify_token="v", app_secret="s",
        ))
        svc.SEND_RETRY_DELAYS = (0, 0)
        return svc

    @pytest.mark.parametrize("sequence", [[500, 200], [503, 502, 200], [429, 200]])
    async def test_transient_status_is_retried(self, sequence):
        calls, client = _http_client(sequence)
        svc = self._svc()
        with patch("app.services.whatsapp_service.httpx.AsyncClient", return_value=client):
            result = await svc.send_text_message("+27821234567", "hi")
        assert result is not None and len(calls) == len(sequence)
        assert svc.last_send_error is None

    async def test_connect_error_is_retried(self):
        calls, client = _http_client([httpx.ConnectError("refused"), 200])
        svc = self._svc()
        with patch("app.services.whatsapp_service.httpx.AsyncClient", return_value=client):
            assert await svc.send_text_message("+27821234567", "hi") is not None
        assert len(calls) == 2

    @pytest.mark.parametrize("exc", [
        httpx.ReadTimeout("slow"), httpx.WriteTimeout("slow"),
        httpx.RemoteProtocolError("dropped"),
    ])
    async def test_ambiguous_error_is_not_retried(self, exc):
        # Orchestrator Phase 0: after the request may have reached Meta a
        # retry can duplicate the message, so one POST, not three.
        calls, client = _http_client([exc, 200])
        svc = self._svc()
        with patch("app.services.whatsapp_service.httpx.AsyncClient", return_value=client):
            assert await svc.send_text_message("+27821234567", "hi") is None
        assert len(calls) == 1
        assert svc.last_send_ambiguous is True

    @pytest.mark.parametrize("status", [400, 401, 404])
    async def test_client_error_is_not_retried(self, status):
        calls, client = _http_client([status, 200])
        svc = self._svc()
        with patch("app.services.whatsapp_service.httpx.AsyncClient", return_value=client):
            assert await svc.send_text_message("+27821234567", "hi") is None
        assert len(calls) == 1
        assert svc.last_send_error.startswith(f"HTTP {status}")

    async def test_retries_are_bounded(self):
        calls, client = _http_client([500, 500, 500, 500])
        svc = self._svc()
        with patch("app.services.whatsapp_service.httpx.AsyncClient", return_value=client):
            assert await svc.send_text_message("+27821234567", "hi") is None
        assert len(calls) == 3


# ---------------------------------------------------------------------------
# Global AI budget (F-14)
# ---------------------------------------------------------------------------

class _CounterRedis:
    def __init__(self):
        self.values: dict[str, int] = {}

    async def incr(self, key):
        self.values[key] = self.values.get(key, 0) + 1
        return self.values[key]

    async def incrby(self, key, n):
        self.values[key] = self.values.get(key, 0) + n
        return self.values[key]

    async def get(self, key):
        v = self.values.get(key)
        return None if v is None else str(v)

    async def expire(self, key, ttl):
        return True


@pytest.fixture
def counter_redis(monkeypatch):
    fake = _CounterRedis()

    async def _client():
        return fake

    monkeypatch.setattr(ai_telemetry, "_redis_client", _client)
    return fake


def _ai_cfg(**kw) -> AIConfig:
    return AIConfig(api_key="sk-test", model="claude-haiku-4-5",
                    daily_message_cap_per_user=200, max_conversation_turns=10, **kw)


class TestGlobalAIBudget:
    async def test_platform_message_cap_drops_to_menu(self, db, counter_redis):
        cfg = _ai_cfg(global_daily_message_cap=2)
        inner = AsyncMock(return_value=TextReply(body="from claude"))
        menu = AsyncMock(return_value=TextReply(body="menu"))
        bodies = []
        with patch.object(whatsapp_ai_bot, "_handle_ai_message_inner", inner), \
                patch.object(whatsapp_ai_bot, "_menu_fallback", menu):
            for _ in range(3):
                # Different parents and schools: the cap is platform-wide.
                user = SimpleNamespace(id=uuid.uuid4(), tenant_id=uuid.uuid4(), role="PARENT")
                reply = await whatsapp_ai_bot.handle_ai_message(
                    db=db, user=user, tenant_name="S", text="hi", cfg=cfg,
                )
                bodies.append(reply.body)
        assert bodies == ["from claude", "from claude", "menu"]

    async def test_platform_cap_fails_closed_without_redis(self, db, monkeypatch):
        async def _none():
            return None

        monkeypatch.setattr(ai_telemetry, "_redis_client", _none)
        r = await ai_telemetry.check_and_increment_global_messages(100)
        assert r.allowed is False
        assert await ai_telemetry.check_model_call_budget(100, 100) is False

    async def test_model_calls_are_counted(self, counter_redis):
        assert await ai_telemetry.check_model_call_budget(2, 0) is True
        assert await ai_telemetry.check_model_call_budget(2, 0) is True
        assert await ai_telemetry.check_model_call_budget(2, 0) is False

    async def test_tokens_are_counted(self, counter_redis):
        await ai_telemetry.record_model_tokens(600, 400)
        assert await ai_telemetry.check_model_call_budget(100, 2000) is True
        await ai_telemetry.record_model_tokens(900, 100)
        assert await ai_telemetry.check_model_call_budget(100, 2000) is False

    async def test_loop_stops_at_the_model_call_budget(self, db, counter_redis):
        """Each loop iteration is a model call; the budget is checked
        before every one, not once per inbound message."""
        cfg = _ai_cfg(global_daily_model_call_cap=1)
        tool_block = SimpleNamespace(type="tool_use", id="t1", name="get_my_children", input={})
        resp = SimpleNamespace(content=[tool_block], stop_reason="tool_use",
                               usage=SimpleNamespace(input_tokens=100, output_tokens=20))
        client = MagicMock()
        client.messages.create = AsyncMock(return_value=resp)
        user = SimpleNamespace(id=uuid.uuid4(), tenant_id=None, role="PARENT",
                               first_name="A", last_name="B")
        store = SimpleNamespace(get_history=AsyncMock(return_value=[]), save_history=AsyncMock(),
                                clear=AsyncMock())
        with patch("anthropic.AsyncAnthropic", return_value=client) as ctor, \
                patch.object(whatsapp_ai_bot, "get_bot_session_store", return_value=store), \
                patch.object(whatsapp_ai_bot.tools, "get_my_children", new=AsyncMock(return_value=[])), \
                patch.object(whatsapp_ai_bot, "_run_tool", new=AsyncMock(return_value={"ok": True})), \
                patch.object(whatsapp_ai_bot, "_menu_fallback",
                             new=AsyncMock(return_value=TextReply(body="menu"))):
            reply = await whatsapp_ai_bot.handle_ai_message(
                db=db, user=user, tenant_name="S", text="hi", cfg=cfg,
            )
        assert reply.body == "menu"
        client.messages.create.assert_awaited_once()
        assert ctor.call_args.kwargs["max_retries"] == 1
        assert sum(v for k, v in counter_redis.values.items() if k.startswith("ai:global:tokens")) == 120

    async def test_global_caps_configurable(self, monkeypatch, db):
        from app.services import ai_config

        monkeypatch.setenv("AI_GLOBAL_DAILY_MESSAGE_CAP", "123")
        cfg = await ai_config.get_config(db)
        assert cfg.global_daily_message_cap == 123
        assert _ai_cfg().global_daily_message_cap == ai_config.DEFAULT_GLOBAL_DAILY_MESSAGE_CAP == 20000


# ---------------------------------------------------------------------------
# Phone normalisation migration
# ---------------------------------------------------------------------------

def _migration():
    spec = importlib.util.spec_from_file_location("wa_mig_000003", MIGRATION)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestPhoneMigration:
    @pytest.mark.parametrize("value,country,expected", [
        ("+27821234567", None, ("+27821234567", "already")),
        ("+27 82 123 4567", None, ("+27821234567", "international")),
        ("27821234567", None, ("+27821234567", "international")),
        ("263771234567", None, ("+263771234567", "international")),
        ("0027821234567", None, ("+27821234567", "international")),
        ("0771234567", "ZW", ("+263771234567", "local")),
        ("082 123 4567", "ZA", ("+27821234567", "local")),
        ("0712345678", None, (None, "ambiguous")),       # ZA or ZW? don't guess
        ("712345678", "ZA", (None, "ambiguous")),
        ("call me", "ZA", (None, "ambiguous")),
        ("", "ZA", (None, "empty")),
        (None, "ZA", (None, "empty")),
    ])
    def test_normalise_stored_phone(self, value, country, expected):
        assert _migration().normalise_stored_phone(value, country) == expected

    async def test_normalise_existing_rows(self, world, caplog):
        mig = _migration()
        za = await world.tenant(country="ZA")
        nowhere = await world.tenant()
        local = "08" + str(uuid.uuid4().int)[:8]
        bare = "27" + str(uuid.uuid4().int)[:9]
        ambiguous = "07" + str(uuid.uuid4().int)[:8]
        u_local = await world.user(za, local)
        u_bare = await world.user(nowhere, bare)
        u_amb = await world.user(nowhere, ambiguous)
        ok = await world.user(nowhere, _phone())
        world.phones.update({"27" + local[1:]})
        ids = [u_local.id, u_bare.id, u_amb.id, ok.id]

        async with engine.connect() as conn:
            trans = await conn.begin()
            try:
                stats = await conn.run_sync(lambda c: mig.normalise_existing(c, user_ids=ids))
                rows = dict((await conn.execute(sql_text(
                    "SELECT id, whatsapp_phone FROM users WHERE id = ANY(:ids)"),
                    {"ids": ids})).all())
                digits = dict((await conn.execute(sql_text(
                    "SELECT id, whatsapp_phone_digits FROM users WHERE id = ANY(:ids)"),
                    {"ids": ids})).all())
            finally:
                await trans.rollback()
        assert stats == {"changed": 2, "ambiguous": 1, "unchanged": 1}
        assert rows[u_local.id] == "+27" + local[1:]
        assert rows[u_bare.id] == "+" + bare
        assert rows[u_amb.id] == ambiguous
        assert digits[u_local.id] == "27" + local[1:]
        log = "\n".join(r.getMessage() for r in caplog.records
                        if not r.name.startswith("sqlalchemy"))
        assert ambiguous not in log and "ambiguous" in log

        # Idempotent: a second pass changes nothing.
        async with engine.connect() as conn:
            trans = await conn.begin()
            try:
                await conn.run_sync(lambda c: mig.normalise_existing(c, user_ids=ids))
                again = await conn.run_sync(lambda c: mig.normalise_existing(c, user_ids=ids))
            finally:
                await trans.rollback()
        assert again == {"changed": 0, "ambiguous": 1, "unchanged": 3}


# ---------------------------------------------------------------------------
# Retention (F-15 / F-08)
# ---------------------------------------------------------------------------

class TestRetention:
    async def test_only_rows_older_than_the_window_are_deleted(self, world):
        # A fixed clock far in the past so real local rows are never in range.
        now = datetime(2001, 7, 1, tzinfo=timezone.utc)
        phone = _digits(_phone())
        world.phones.add(phone)
        old_at = now - timedelta(days=200)
        young_at = now - timedelta(days=10)
        async with get_db_context() as s:
            old_in = WhatsAppInboundMessage(
                id=uuid.uuid4(), from_phone=phone, message_type="text", text="old",
                meta_message_id=f"wamid.R{uuid.uuid4().hex}", raw_payload={"a": 1},
                created_at=old_at,
            )
            young_in = WhatsAppInboundMessage(
                id=uuid.uuid4(), from_phone=phone, message_type="text", text="young",
                meta_message_id=f"wamid.R{uuid.uuid4().hex}", raw_payload={"a": 2},
                created_at=young_at,
            )
            s.add_all([old_in, young_in])
            await s.flush()
            s.add_all([
                WhatsAppOutboundMessage(id=uuid.uuid4(), to_phone=phone, message_type="text",
                                        body_text="old reply", created_at=old_at,
                                        inbound_message_id=old_in.id),
                WhatsAppOutboundMessage(id=uuid.uuid4(), to_phone=phone, message_type="text",
                                        body_text="young reply", created_at=young_at),
            ])

        async with get_db_context() as s:
            first = await purge_old_messages(s, days=180, now=now)
        async with get_db_context() as s:
            second = await purge_old_messages(s, days=180, now=now)
        assert first == {"inbound": 1, "outbound": 1}
        assert second == {"inbound": 0, "outbound": 0}

        async with get_db_context() as s:
            ins = (await s.execute(select(WhatsAppInboundMessage).where(
                WhatsAppInboundMessage.from_phone == phone))).scalars().all()
            outs = (await s.execute(select(WhatsAppOutboundMessage).where(
                WhatsAppOutboundMessage.to_phone == phone))).scalars().all()
        assert [(r.text, r.raw_payload) for r in ins] == [("young", {"a": 2})]
        assert [r.body_text for r in outs] == ["young reply"]

    def test_retention_days_setting(self, monkeypatch):
        from app.services.whatsapp_log import retention_days

        monkeypatch.delenv("WHATSAPP_RETENTION_DAYS", raising=False)
        assert retention_days() == 180
        monkeypatch.setenv("WHATSAPP_RETENTION_DAYS", "90")
        assert retention_days() == 90
        monkeypatch.setenv("WHATSAPP_RETENTION_DAYS", "1")
        assert retention_days() == 7

    def test_retention_job_is_scheduled(self):
        job = jobs.get_job("whatsapp_retention")
        assert job.scheduled and job.hour == {3}
        assert not jobs.get_job("whatsapp_inbound").scheduled

    async def test_hard_deleting_a_school_purges_its_whatsapp_logs(self, world):
        from app.services.tenant_service import TenantService

        t = await world.tenant()
        phone = _phone()
        parent = await world.user(t, phone)
        async with get_db_context() as s:
            s.add(WhatsAppInboundMessage(
                id=uuid.uuid4(), from_phone=_digits(phone), message_type="text", text="hi",
                meta_message_id=f"wamid.H{uuid.uuid4().hex}", matched_user_id=parent.id,
            ))
            s.add(WhatsAppOutboundMessage(
                id=uuid.uuid4(), to_phone=_digits(phone), message_type="text",
                body_text="balance R100", target_user_id=parent.id,
            ))
        async with get_db_context() as s:
            await TenantService().hard_delete_tenant(s, t.id)
        world.tenant_ids.remove(t.id)
        assert await _rows(phone) == []
        async with get_db_context() as s:
            outs = (await s.execute(select(WhatsAppOutboundMessage).where(
                WhatsAppOutboundMessage.to_phone == _digits(phone)))).scalars().all()
        assert outs == []
