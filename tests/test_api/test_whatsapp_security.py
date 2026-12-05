"""Security fixes from the WhatsApp bot assessment (2026-11-27).

One class per finding:

- F-01 / F-09  webhook signature required, fails closed, no APP_SECRET_KEY fallback
- F-06         STOP / START only on a whole-message keyword
- F-05         bot + notifier refuse inactive / deleted / lapsed tenants
- F-17         bot photo tool skips soft-deleted files
- F-12 / F-13  no phone / email in log lines; neutral onboarding greeting
- F-15         constant-time verify token, masked in the admin API
- F-10         normalised rate keys; AI fails closed to MENU without Redis
- F-14         signed /unsubscribe links

Nothing here calls Meta, Anthropic or R2. The webhook tests patch the
service lookup instead of writing the platform WhatsApp config row, so
local settings are never touched.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import logging
import uuid
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy import text as sql_text
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db_context
from app.models import (
    FileEntity, ParentStudent, PhotoShare, PhotoShareFile, SchoolClass,
    Student, Tenant, User, WhatsAppInboundMessage,
)
from app.models.user import Role
from app.services import ai_telemetry, parent_notifier, whatsapp_ai_bot, whatsapp_service
from app.services.ai_config import AIConfig, DEFAULT_TENANT_DAILY_CAP
from app.services.whatsapp_bot import BotMode, handle_inbound_message
from app.services.whatsapp_menu_bot import TextReply
from app.services.whatsapp_service import (
    MASKED, WhatsAppConfig, WhatsAppService, mask_phone, mask_tail,
)
from app.utils.security import (
    build_unsubscribe_url, hash_password, sign_unsubscribe_token,
    verify_unsubscribe_token,
)
from app.utils.tenant_context import _tenant_id

APP_SECRET = "meta-app-secret-for-tests"
WEBHOOK = "/api/v1/whatsapp/webhook"


# ---------------------------------------------------------------------------
# Helpers + fixtures
# ---------------------------------------------------------------------------

def _cfg(app_secret: str = APP_SECRET, verify_token: str = "verify-token-abcd") -> WhatsAppConfig:
    return WhatsAppConfig(
        phone_number_id="1555000", business_account_id="999",
        access_token="EAAG-test", verify_token=verify_token,
        app_secret=app_secret,
    )


def _sign(body: bytes, secret: str = APP_SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _payload(from_phone: str, text: str, msg_id: str | None = None) -> bytes:
    body = {
        "object": "whatsapp_business_account",
        "entry": [{
            "id": "waba",
            "changes": [{
                "field": "messages",
                "value": {
                    "messaging_product": "whatsapp",
                    "metadata": {"phone_number_id": "1555000"},
                    "messages": [{
                        "from": from_phone,
                        "id": msg_id or f"wamid.TEST{uuid.uuid4().hex}",
                        "timestamp": "1700000000",
                        "type": "text",
                        "text": {"body": text},
                    }],
                },
            }],
        }],
    }
    return json.dumps(body).encode()


class _WebhookClient(httpx.AsyncClient):
    """The webhook queues the bot work; without Redis (tests) it runs in
    this process. Wait for it so assertions see the outcome."""

    async def post(self, *args, **kwargs):
        from app.jobs import drain_inline

        response = await super().post(*args, **kwargs)
        await drain_inline()
        return response


def _client() -> httpx.AsyncClient:
    from app.main import app

    return _WebhookClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver",
    )


def _app_log(caplog) -> str:
    """Rendered app log lines — SQLAlchemy's echo (DEBUG test env) logs
    bound parameters and isn't part of what we ship to log drains."""
    return "\n".join(
        r.getMessage() for r in caplog.records
        if not r.name.startswith("sqlalchemy")
    )


def _random_phone() -> str:
    # 27 + 9 random digits — never matches a real seeded user.
    return "2789" + str(uuid.uuid4().int)[:7]


async def _inbound_rows(meta_id: str) -> list[WhatsAppInboundMessage]:
    async with get_db_context() as s:
        res = await s.execute(
            select(WhatsAppInboundMessage).where(
                WhatsAppInboundMessage.meta_message_id == meta_id
            )
        )
        return list(res.scalars().all())


async def _delete_inbound(meta_id: str) -> None:
    async with get_db_context() as s:
        await s.execute(
            WhatsAppInboundMessage.__table__.delete().where(
                WhatsAppInboundMessage.meta_message_id == meta_id
            )
        )
        await s.commit()


@pytest.fixture
def patched_service():
    """Make the webhook see a configured service with a known app secret."""
    holder = {"cfg": _cfg()}

    async def _svc(_db):
        return WhatsAppService(holder["cfg"])

    with patch("app.api.v1.whatsapp.get_whatsapp_service_from_db", new=_svc):
        yield holder


@pytest_asyncio.fixture
async def wa_parent(db: AsyncSession):
    """Tenant with WhatsApp on + an opted-in parent with a WhatsApp number."""
    tenant_id = uuid.uuid4()
    slug = f"wasec-{tenant_id.hex[:8]}"
    tenant = Tenant(
        id=tenant_id, name=f"WA Sec {tenant_id.hex[:6]}", slug=slug,
        email=f"admin@{slug}.test", education_type="PRIMARY_SCHOOL",
        settings={"features": {"whatsapp_enabled": True}},
        is_active=True, onboarding_completed=True,
    )
    db.add(tenant)
    await db.flush()
    phone = "+" + _random_phone()
    parent = User(
        id=uuid.uuid4(), tenant_id=tenant_id,
        email=f"parent-{tenant_id.hex[:6]}@wasec.test",
        password_hash=hash_password("x"),
        first_name="Thandi", last_name="Nkosi",
        role=Role.PARENT.value, is_active=True,
        phone=phone, whatsapp_phone=phone, whatsapp_opted_in=True,
        email_opted_in=True,
    )
    db.add(parent)
    await db.commit()
    try:
        yield SimpleNamespace(tenant=tenant, parent=parent, phone=phone)
    finally:
        async with get_db_context() as db2:
            await db2.execute(
                sql_text("DELETE FROM whatsapp_inbound_messages WHERE tenant_id = :tid"),
                {"tid": tenant_id},
            )
            await db2.execute(sql_text("DELETE FROM tenants WHERE id = :tid"), {"tid": tenant_id})
            await db2.commit()


def _sub(status: str, *, trial_end=None, grace_period_end=None, **features):
    plan = SimpleNamespace(features={"whatsapp_enabled": True, **features}, name="Plan")
    return SimpleNamespace(
        plan=plan, status=status, trial_end=trial_end,
        grace_period_end=grace_period_end,
    )


@contextlib.contextmanager
def _patch_sub(sub):
    """The school's subscription as both the subscription service and the
    bot's per-school gate snapshot (wa_bot.tenant_gate, which reads the
    database directly) see it."""
    from app.services.wa_bot import tenant_gate

    svc = SimpleNamespace(get_tenant_subscription=AsyncMock(return_value=sub),
                          get_access_snapshot=AsyncMock(return_value=sub))

    async def snapshot(_session, tenant_id):
        return tenant_gate.TenantSnapshot(
            tenant_id,
            tenant_gate.TenantView(id=tenant_id, is_active=True, deleted_at=None,
                                   settings={"features": {"whatsapp_enabled": True}}),
            tenant_gate.SubscriptionView(sub.status, sub.trial_end, sub.grace_period_end),
            dict(sub.plan.features),
            loaded_at=0.0,
        )

    with patch("app.services.subscription_service.get_subscription_service",
               return_value=svc),          patch("app.services.wa_bot.tenant_gate.get", side_effect=snapshot):
        yield


TODAY = date.today()
YESTERDAY = TODAY - timedelta(days=1)
TOMORROW = TODAY + timedelta(days=1)


# ---------------------------------------------------------------------------
# F-01 / F-09: webhook signature
# ---------------------------------------------------------------------------

class TestWebhookSignature:
    async def test_unsigned_request_rejected_and_not_stored(self, patched_service):
        meta_id = f"wamid.TEST{uuid.uuid4().hex}"
        body = _payload(_random_phone(), "hello", meta_id)
        async with _client() as c:
            r = await c.post(WEBHOOK, content=body, headers={"Content-Type": "application/json"})
        assert r.status_code == 403
        assert await _inbound_rows(meta_id) == []

    async def test_wrong_signature_rejected(self, patched_service):
        meta_id = f"wamid.TEST{uuid.uuid4().hex}"
        body = _payload(_random_phone(), "hello", meta_id)
        async with _client() as c:
            r = await c.post(
                WEBHOOK, content=body,
                headers={"X-Hub-Signature-256": _sign(body, "not-the-secret")},
            )
        assert r.status_code == 403
        assert await _inbound_rows(meta_id) == []

    async def test_malformed_signature_rejected(self, patched_service):
        body = _payload(_random_phone(), "hello")
        async with _client() as c:
            r = await c.post(WEBHOOK, content=body, headers={"X-Hub-Signature-256": "deadbeef"})
        assert r.status_code == 403

    async def test_signature_over_different_body_rejected(self, patched_service):
        signed = _payload(_random_phone(), "hello")
        sent = _payload(_random_phone(), "STOP")
        async with _client() as c:
            r = await c.post(WEBHOOK, content=sent, headers={"X-Hub-Signature-256": _sign(signed)})
        assert r.status_code == 403

    async def test_valid_signature_accepted_and_stored(self, patched_service):
        meta_id = f"wamid.TEST{uuid.uuid4().hex}"
        body = _payload(_random_phone(), "hello", meta_id)
        try:
            async with _client() as c:
                r = await c.post(WEBHOOK, content=body, headers={"X-Hub-Signature-256": _sign(body)})
            assert r.status_code == 200
            assert r.json() == {"status": "ok"}
            assert len(await _inbound_rows(meta_id)) == 1
        finally:
            await _delete_inbound(meta_id)

    async def test_no_app_secret_fails_closed_even_when_signed(self, patched_service):
        patched_service["cfg"] = _cfg(app_secret="")
        meta_id = f"wamid.TEST{uuid.uuid4().hex}"
        body = _payload(_random_phone(), "hello", meta_id)
        async with _client() as c:
            # Signed with APP_SECRET_KEY: the old fallback must be gone.
            from app.config import settings
            r = await c.post(
                WEBHOOK, content=body,
                headers={"X-Hub-Signature-256": _sign(body, settings.app_secret_key)},
            )
        assert r.status_code == 403
        assert await _inbound_rows(meta_id) == []

    async def test_forged_unsigned_stop_leaves_opt_in_unchanged(
        self, db: AsyncSession, wa_parent, patched_service,
    ):
        body = _payload(wa_parent.phone.lstrip("+"), "STOP")
        async with _client() as c:
            r = await c.post(WEBHOOK, content=body)
        assert r.status_code == 403
        await db.refresh(wa_parent.parent)
        assert wa_parent.parent.whatsapp_opted_in is True

    async def test_signed_stop_is_honoured(
        self, db: AsyncSession, wa_parent, patched_service,
    ):
        body = _payload(wa_parent.phone.lstrip("+"), "STOP")
        async with _client() as c:
            r = await c.post(WEBHOOK, content=body, headers={"X-Hub-Signature-256": _sign(body)})
        assert r.status_code == 200
        await db.refresh(wa_parent.parent)
        assert wa_parent.parent.whatsapp_opted_in is False

    def test_verify_signature_has_no_app_secret_key_fallback(self):
        from app.config import settings
        svc = WhatsAppService(_cfg(app_secret=""))
        body = b'{"entry":[]}'
        assert svc.verify_webhook_signature(body, _sign(body, settings.app_secret_key)) is False
        assert svc.verify_webhook_signature(body, "") is False

    def test_env_only_service_does_not_use_app_secret_key(self):
        from app.config import settings
        svc = WhatsAppService()
        assert svc.app_secret == settings.whatsapp_app_secret


# ---------------------------------------------------------------------------
# F-15: verify token
# ---------------------------------------------------------------------------

class TestVerifyToken:
    async def _handshake(self, token: str):
        cfg = _cfg(verify_token="verify-token-abcd")
        with patch("app.api.v1.whatsapp.get_config", new=AsyncMock(return_value=cfg)):
            async with _client() as c:
                return await c.get(WEBHOOK, params={
                    "hub.mode": "subscribe", "hub.verify_token": token,
                    "hub.challenge": "12345",
                })

    async def test_correct_token_echoes_challenge(self):
        r = await self._handshake("verify-token-abcd")
        assert r.status_code == 200
        assert r.text == "12345"

    async def test_wrong_token_rejected(self):
        r = await self._handshake("verify-token-abce")
        assert r.status_code == 403

    async def test_empty_configured_token_never_matches(self):
        cfg = _cfg(verify_token="")
        with patch("app.api.v1.whatsapp.get_config", new=AsyncMock(return_value=cfg)):
            async with _client() as c:
                r = await c.get(WEBHOOK, params={
                    "hub.mode": "subscribe", "hub.verify_token": "", "hub.challenge": "1",
                })
        assert r.status_code == 403

    def test_masked_in_api_shape(self):
        masked = _cfg(verify_token="my-long-verify-token").with_masked_secrets()
        assert masked["verify_token"] == "****oken"
        assert "my-long" not in json.dumps(masked)
        assert masked["access_token"] == MASKED
        assert masked["app_secret"] == MASKED

    def test_mask_tail_short_values(self):
        assert mask_tail("") == ""
        assert mask_tail("abc") == "***"

    async def test_saving_masked_value_keeps_real_token(self, db: AsyncSession):
        """Round trip inside a rolled-back transaction — the platform
        config row is never changed for real."""
        try:
            await whatsapp_service.save_config(db, {
                "phone_number_id": "1555", "access_token": "EAAG",
                "verify_token": "the-real-verify-token", "app_secret": "s",
            })
            shown = (await whatsapp_service.get_config(db)).with_masked_secrets()
            assert shown["verify_token"] == "****oken"
            await whatsapp_service.save_config(db, {
                "verify_token": shown["verify_token"],
                "access_token": MASKED, "app_secret": MASKED,
            })
            cfg = await whatsapp_service.get_config(db)
            assert cfg.verify_token == "the-real-verify-token"
            assert cfg.access_token == "EAAG"
            # A genuinely new token still replaces it.
            await whatsapp_service.save_config(db, {"verify_token": "brand-new-token"})
            assert (await whatsapp_service.get_config(db)).verify_token == "brand-new-token"
        finally:
            await db.rollback()


# ---------------------------------------------------------------------------
# F-06: STOP / START whole-message matching (through the dispatcher)
# ---------------------------------------------------------------------------

def _tenant_ns(**overrides):
    base = dict(
        id=uuid.uuid4(), name="School",
        settings={"features": {"whatsapp_enabled": True}},
        is_active=True, deleted_at=None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _user_ns(opted_in: bool):
    # Connected 27820000000 (F-02 verification), the number these tests
    # message from, so the bot serves them.
    return SimpleNamespace(
        id=uuid.uuid4(), tenant_id=uuid.uuid4(), first_name="A", last_name="B",
        role="PARENT", whatsapp_opted_in=opted_in,
        whatsapp_phone="+27820000000", whatsapp_verified_at=datetime.now(timezone.utc),
    )


class TestStopStartSentences:
    @pytest.mark.parametrize("text", [
        "When does school start?", "can school start later",
        "please start sending the newsletter", "how do I subscribe to the calendar",
    ])
    async def test_start_in_sentence_does_not_resubscribe(self, db: AsyncSession, text):
        user = _user_ns(opted_in=False)
        with patch(
            "app.services.whatsapp_bot._load_plan_features",
            new=AsyncMock(return_value={"whatsapp_enabled": True}),
        ):
            mode, reply = await handle_inbound_message(
                db=db, tenant=_tenant_ns(), user=user, from_phone="27820000000",
                text=text, interactive_id=None,
            )
        assert user.whatsapp_opted_in is False
        assert "opted out" in reply.body  # the resume prompt, not a confirmation

    @pytest.mark.parametrize("text", [
        "please cancel my lunch order", "when is the end of term?",
        "stop the bus at the corner please", "I want to quit the choir",
    ])
    async def test_stop_in_sentence_does_not_unsubscribe(self, db: AsyncSession, text):
        user = _user_ns(opted_in=True)
        with patch(
            "app.services.whatsapp_bot._load_plan_features",
            new=AsyncMock(return_value={"whatsapp_enabled": True}),
        ), patch(
            "app.services.whatsapp_menu_bot.handle_menu_message",
            new=AsyncMock(return_value=TextReply(body="menu")),
        ):
            mode, reply = await handle_inbound_message(
                db=db, tenant=_tenant_ns(), user=user, from_phone="27820000000",
                text=text, interactive_id=None,
            )
        assert user.whatsapp_opted_in is True
        assert reply.body == "menu"

    @pytest.mark.parametrize("text", ["STOP", "Stop.", "opt-out", " unsubscribe! ", "STAAK"])
    async def test_keyword_alone_unsubscribes(self, db: AsyncSession, text):
        user = _user_ns(opted_in=True)
        with patch(
            "app.services.whatsapp_bot._load_plan_features",
            new=AsyncMock(return_value={"whatsapp_enabled": True}),
        ):
            await handle_inbound_message(
                db=db, tenant=_tenant_ns(), user=user, from_phone="27820000000",
                text=text, interactive_id=None,
            )
        assert user.whatsapp_opted_in is False

    @pytest.mark.parametrize("text", ["START", "start.", "Opt in", "resubscribe"])
    async def test_keyword_alone_resubscribes(self, db: AsyncSession, text):
        user = _user_ns(opted_in=False)
        with patch(
            "app.services.whatsapp_bot._load_plan_features",
            new=AsyncMock(return_value={"whatsapp_enabled": True}),
        ):
            await handle_inbound_message(
                db=db, tenant=_tenant_ns(), user=user, from_phone="27820000000",
                text=text, interactive_id=None,
            )
        assert user.whatsapp_opted_in is True


# ---------------------------------------------------------------------------
# F-05: tenant + subscription gate — bot
# ---------------------------------------------------------------------------

class TestBotTenantGate:
    async def _dispatch(self, db, tenant, user, text="hi"):
        with patch(
            "app.services.whatsapp_menu_bot.handle_menu_message",
            new=AsyncMock(return_value=TextReply(body="menu")),
        ):
            return await handle_inbound_message(
                db=db, tenant=tenant, user=user, from_phone="27820000000",
                text=text, interactive_id=None,
            )

    async def test_inactive_tenant_is_off_even_with_plan(self, db: AsyncSession, caplog):
        caplog.set_level(logging.INFO)
        with _patch_sub(_sub("ACTIVE")):
            mode, reply = await self._dispatch(db, _tenant_ns(is_active=False), _user_ns(True))
        assert mode is BotMode.OFF and reply is None
        assert "tenant-inactive" in _app_log(caplog)

    async def test_soft_deleted_tenant_is_off(self, db: AsyncSession):
        tenant = _tenant_ns(deleted_at=datetime.now(timezone.utc))
        with _patch_sub(_sub("ACTIVE")):
            mode, reply = await self._dispatch(db, tenant, _user_ns(True))
        assert mode is BotMode.OFF and reply is None

    @pytest.mark.parametrize("sub", [
        _sub("SUSPENDED"),
        _sub("CANCELLED"),
        _sub("TRIALING", trial_end=YESTERDAY),
        _sub("PAST_DUE", grace_period_end=YESTERDAY),
        _sub("PAST_DUE", grace_period_end=None),
    ])
    async def test_lapsed_subscription_is_off(self, db: AsyncSession, sub, caplog):
        caplog.set_level(logging.INFO)
        with _patch_sub(sub):
            mode, reply = await self._dispatch(db, _tenant_ns(), _user_ns(True))
        assert mode is BotMode.OFF and reply is None
        assert "no bot service" in _app_log(caplog)

    @pytest.mark.parametrize("sub", [
        _sub("ACTIVE"),
        _sub("TRIALING", trial_end=TODAY),
        _sub("PAST_DUE", grace_period_end=TOMORROW),
    ])
    async def test_good_standing_is_served(self, db: AsyncSession, sub):
        with _patch_sub(sub):
            mode, reply = await self._dispatch(db, _tenant_ns(), _user_ns(True))
        assert mode is BotMode.MENU
        assert reply.body == "menu"

    async def test_stop_still_honoured_for_inactive_tenant(self, db: AsyncSession):
        user = _user_ns(True)
        with _patch_sub(_sub("SUSPENDED")):
            mode, reply = await self._dispatch(db, _tenant_ns(is_active=False), user, text="STOP")
        assert user.whatsapp_opted_in is False
        assert "unsubscribed" in reply.body

    async def test_stop_still_honoured_for_suspended_subscription(self, db: AsyncSession):
        user = _user_ns(True)
        with _patch_sub(_sub("SUSPENDED")):
            await self._dispatch(db, _tenant_ns(), user, text="stop")
        assert user.whatsapp_opted_in is False


# ---------------------------------------------------------------------------
# F-05: tenant + subscription gate — parent notifier
# ---------------------------------------------------------------------------

def _wa_service_ok():
    svc = MagicMock()
    svc.is_configured = True
    return svc


class TestNotifierTenantGate:
    async def _gate(self, db, user, sub):
        with _patch_sub(sub), patch(
            "app.services.parent_notifier.get_whatsapp_service_from_db",
            new=AsyncMock(return_value=_wa_service_ok()),
        ):
            return await parent_notifier._can_notify_whatsapp(db, user)

    async def test_active_tenant_and_subscription_pass(self, db: AsyncSession, wa_parent):
        assert await self._gate(db, wa_parent.parent, _sub("ACTIVE")) is True

    async def test_inactive_tenant_skipped(self, db: AsyncSession, wa_parent, caplog):
        caplog.set_level(logging.INFO)
        wa_parent.tenant.is_active = False
        await db.commit()
        assert await self._gate(db, wa_parent.parent, _sub("ACTIVE")) is False
        assert "tenant-inactive" in _app_log(caplog)

    async def test_soft_deleted_tenant_skipped(self, db: AsyncSession, wa_parent, caplog):
        caplog.set_level(logging.INFO)
        wa_parent.tenant.deleted_at = datetime.now(timezone.utc)
        await db.commit()
        assert await self._gate(db, wa_parent.parent, _sub("ACTIVE")) is False
        assert "tenant-deleted" in _app_log(caplog)

    @pytest.mark.parametrize("sub,reason", [
        (_sub("SUSPENDED"), "subscription-suspended"),
        (_sub("CANCELLED"), "subscription-cancelled"),
        (_sub("TRIALING", trial_end=YESTERDAY), "subscription-trialing"),
        (_sub("PAST_DUE", grace_period_end=YESTERDAY), "subscription-past_due"),
        (None, "no-subscription"),
    ])
    async def test_lapsed_subscription_skipped(
        self, db: AsyncSession, wa_parent, caplog, sub, reason,
    ):
        caplog.set_level(logging.INFO)
        assert await self._gate(db, wa_parent.parent, sub) is False
        assert reason in _app_log(caplog)
        # The gate logs the user id, never the number.
        assert wa_parent.phone.lstrip("+") not in _app_log(caplog)


# ---------------------------------------------------------------------------
# F-17: soft-deleted photo files
# ---------------------------------------------------------------------------

class _FakeResp:
    def __init__(self, content: bytes):
        self.status_code = 200
        self.content = content


class _FakeHttpx:
    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url):
        return _FakeResp(url.encode())


class TestDeletedPhotoSkipped:
    async def test_soft_deleted_file_not_sent(self, db: AsyncSession, wa_parent):
        from app.services import whatsapp_bot_tools

        tid = wa_parent.tenant.id
        cls = SchoolClass(id=uuid.uuid4(), tenant_id=tid, name="Grade 1", is_active=True)
        db.add(cls)
        await db.flush()
        child = Student(
            id=uuid.uuid4(), tenant_id=tid, first_name="Lulu", last_name="N",
            class_id=cls.id, is_active=True,
        )
        db.add(child)
        await db.flush()
        db.add(ParentStudent(
            id=uuid.uuid4(), parent_id=wa_parent.parent.id, student_id=child.id,
            relationship_type="PARENT", is_primary=True,
        ))
        share = PhotoShare(
            id=uuid.uuid4(), tenant_id=tid, class_id=cls.id,
            caption="Sports day", shared_by=wa_parent.parent.id,
        )
        db.add(share)
        await db.flush()
        live = FileEntity(
            id=uuid.uuid4(), tenant_id=tid, storage_path="live.jpg",
            original_name="live.jpg", content_type="image/jpeg", file_size=10,
            file_category="PHOTO", uploaded_by=wa_parent.parent.id,
        )
        gone = FileEntity(
            id=uuid.uuid4(), tenant_id=tid, storage_path="gone.jpg",
            original_name="gone.jpg", content_type="image/jpeg", file_size=10,
            file_category="PHOTO", uploaded_by=wa_parent.parent.id,
            deleted_at=datetime.now(timezone.utc),
        )
        db.add_all([live, gone])
        await db.flush()
        db.add_all([
            PhotoShareFile(id=uuid.uuid4(), photo_share_id=share.id, file_entity_id=gone.id, display_order=0),
            PhotoShareFile(id=uuid.uuid4(), photo_share_id=share.id, file_entity_id=live.id, display_order=1),
        ])
        await db.commit()

        fake_files = SimpleNamespace(
            generate_presigned_url=lambda fe, expires_in=300: f"https://r2.test/{fe.storage_path}",
        )
        tok = _tenant_id.set(tid)
        try:
            with patch(
                "app.services.file_service.get_file_service", return_value=fake_files,
            ), patch("httpx.AsyncClient", _FakeHttpx):
                photos = await whatsapp_bot_tools.get_recent_photos(
                    db, wa_parent.parent.id, limit=5,
                )
        finally:
            _tenant_id.reset(tok)
        sent = [p.image_bytes for p in photos]
        assert sent == [b"https://r2.test/live.jpg"]


# ---------------------------------------------------------------------------
# F-12 / F-13: logs carry no phone / email; neutral onboarding greeting
# ---------------------------------------------------------------------------

class TestNoPiiInLogs:
    def test_mask_phone(self):
        assert mask_phone("+27 82 123 4567") == "***4567"
        assert mask_phone(None) == "-"

    async def test_webhook_path_logs_no_phone(self, patched_service, caplog):
        caplog.set_level(logging.DEBUG)
        phone = _random_phone()
        meta_id = f"wamid.TEST{uuid.uuid4().hex}"
        body = _payload(phone, "hello there", meta_id)
        try:
            async with _client() as c:
                r = await c.post(WEBHOOK, content=body, headers={"X-Hub-Signature-256": _sign(body)})
            assert r.status_code == 200
        finally:
            await _delete_inbound(meta_id)
        assert "WhatsApp bot dispatch" in _app_log(caplog)
        assert phone not in _app_log(caplog)
        assert phone[-9:] not in _app_log(caplog)

    async def test_known_user_path_logs_no_phone_or_email(
        self, wa_parent, patched_service, caplog,
    ):
        caplog.set_level(logging.DEBUG)
        body = _payload(wa_parent.phone.lstrip("+"), "hi")
        async with _client() as c:
            r = await c.post(WEBHOOK, content=body, headers={"X-Hub-Signature-256": _sign(body)})
        assert r.status_code == 200
        assert wa_parent.phone.lstrip("+") not in _app_log(caplog)
        assert wa_parent.parent.email not in _app_log(caplog)

    async def test_send_logs_masked_phone(self, caplog):
        caplog.set_level(logging.DEBUG)
        svc = WhatsAppService(_cfg())
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"messages": [{"id": "wamid.1"}]}
        client = AsyncMock()
        client.post = AsyncMock(return_value=resp)
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        with patch("app.services.whatsapp_service.httpx.AsyncClient", return_value=client):
            await svc.send_text_message("+27821239876", "hello")
        assert "SEND OK" in _app_log(caplog)
        assert "27821239876" not in _app_log(caplog)
        assert "***9876" in _app_log(caplog)

    async def test_send_failure_logs_masked_phone(self, caplog):
        caplog.set_level(logging.DEBUG)
        svc = WhatsAppService(_cfg())
        with patch(
            "app.services.whatsapp_service.httpx.AsyncClient",
            side_effect=RuntimeError("boom"),
        ):
            await svc.send_text_message("+27821239876", "hello")
        assert "SEND EXC" in _app_log(caplog)
        assert "27821239876" not in _app_log(caplog)

    async def test_not_configured_logs_masked_phone(self, caplog):
        caplog.set_level(logging.DEBUG)
        svc = WhatsAppService(_cfg())
        svc.access_token = ""
        await svc.send_text_message("+27821239876", "hello")
        assert "27821239876" not in _app_log(caplog)

    async def test_notifier_failure_logs_no_phone(self, db: AsyncSession, wa_parent, caplog):
        caplog.set_level(logging.DEBUG)
        svc = MagicMock()
        svc.send_announcement = AsyncMock(side_effect=RuntimeError("meta down"))
        with patch(
            "app.services.parent_notifier.get_whatsapp_service_from_db",
            new=AsyncMock(return_value=svc),
        ):
            ok = await parent_notifier._send_template(
                db, wa_parent.parent, "send_announcement", "School", "Subject",
            )
        assert ok is False
        assert wa_parent.phone.lstrip("+") not in _app_log(caplog)

    async def test_rate_limit_drop_logs_masked_phone(self, caplog, monkeypatch):
        from app.api.v1 import whatsapp as wa_api
        caplog.set_level(logging.DEBUG)

        async def _deny(*a, **k):
            return False

        monkeypatch.setattr(ai_telemetry, "check_phone_rate_limit", _deny)
        await wa_api.process_inbound_message(
            {"from_phone": "27821239876", "text": "hi", "message_id": None}, {},
        )
        assert "rate limit" in _app_log(caplog)
        assert "27821239876" not in _app_log(caplog)

    async def test_onboarding_greeting_and_log_hide_identity(
        self, db: AsyncSession, wa_parent, caplog,
    ):
        from app.api.v1 import whatsapp as wa_api
        caplog.set_level(logging.DEBUG)
        mock_svc = AsyncMock()
        with patch(
            "app.api.v1.whatsapp.get_whatsapp_service_from_db",
            new=AsyncMock(return_value=mock_svc),
        ), patch("redis.asyncio.from_url", side_effect=RuntimeError("no redis")):
            sent = await wa_api._send_onboarding_if_new(
                from_phone=wa_parent.phone.lstrip("+"), user=wa_parent.parent, db=db,
            )
        assert sent is True
        body = mock_svc.send_text_message.call_args.kwargs["body"]
        assert "Thandi" not in body and "Nkosi" not in body
        assert "Profile" in body
        assert wa_parent.parent.email not in _app_log(caplog)
        assert wa_parent.phone.lstrip("+") not in _app_log(caplog)


# ---------------------------------------------------------------------------
# F-10: rate keys + AI fails closed without Redis
# ---------------------------------------------------------------------------

class _FakeRedis:
    def __init__(self, fail: bool = False):
        self.counts: dict[str, int] = {}
        self.fail = fail

    async def incr(self, key):
        if self.fail:
            raise ConnectionError("redis down")
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]

    async def expire(self, key, ttl):
        return True


class TestRateLimitsAndAiFallback:
    def test_phone_rate_key_normalised(self):
        a = ai_telemetry.phone_rate_key("27821234567", 7)
        assert a == ai_telemetry.phone_rate_key("+27821234567", 7)
        assert a == ai_telemetry.phone_rate_key("+27 82 123-4567", 7)
        assert a != ai_telemetry.phone_rate_key("27821234568", 7)

    async def test_spelling_variants_share_one_bucket(self, monkeypatch):
        fake = _FakeRedis()

        async def _client():
            return fake

        monkeypatch.setattr(ai_telemetry, "_redis_client", _client)
        assert await ai_telemetry.check_phone_rate_limit("27821234567", max_per_minute=1) is True
        assert await ai_telemetry.check_phone_rate_limit("+27821234567", max_per_minute=1) is False

    async def test_user_rate_limit_keyed_on_user(self, monkeypatch):
        fake = _FakeRedis()

        async def _client():
            return fake

        monkeypatch.setattr(ai_telemetry, "_redis_client", _client)
        uid = uuid.uuid4()
        assert await ai_telemetry.check_user_rate_limit(uid, max_per_minute=1) is True
        assert await ai_telemetry.check_user_rate_limit(uid, max_per_minute=1) is False
        assert await ai_telemetry.check_user_rate_limit(uuid.uuid4(), max_per_minute=1) is True

    async def test_matched_user_over_limit_is_dropped(
        self, wa_parent, patched_service, monkeypatch,
    ):
        async def _deny(*a, **k):
            return False

        monkeypatch.setattr(ai_telemetry, "check_user_rate_limit", _deny)
        meta_id = f"wamid.TEST{uuid.uuid4().hex}"
        body = _payload(wa_parent.phone.lstrip("+"), "hi", meta_id)
        bot = AsyncMock(return_value=(BotMode.MENU, TextReply(body="menu")))
        with patch("app.api.v1.whatsapp.handle_inbound_message", bot):
            async with _client() as c:
                r = await c.post(WEBHOOK, content=body, headers={"X-Hub-Signature-256": _sign(body)})
        assert r.status_code == 200
        # Stored (the webhook stores before the worker matches the user),
        # but never answered.
        [row] = await _inbound_rows(meta_id)
        assert row.auto_replied is False
        assert row.auto_reply_error == "rate limited"
        bot.assert_not_awaited()

    def test_default_tenant_cap_is_non_zero(self):
        cfg = AIConfig(api_key="k", model="m", daily_message_cap_per_user=200,
                       max_conversation_turns=10)
        assert cfg.daily_message_cap_per_tenant == DEFAULT_TENANT_DAILY_CAP > 0

    async def test_quota_fails_closed_without_redis(self, monkeypatch):
        async def _none():
            return None

        monkeypatch.setattr(ai_telemetry, "_redis_client", _none)
        r = await ai_telemetry.check_and_increment_user_quota(uuid.uuid4(), 100, fail_closed=True)
        assert r.allowed is False

    async def test_quota_fails_closed_on_redis_error(self, monkeypatch):
        fake = _FakeRedis(fail=True)

        async def _client():
            return fake

        monkeypatch.setattr(ai_telemetry, "_redis_client", _client)
        r = await ai_telemetry.check_and_increment_tenant_quota(uuid.uuid4(), 100, fail_closed=True)
        assert r.allowed is False

    @pytest.mark.parametrize("redis_state", ["missing", "erroring"])
    async def test_ai_mode_falls_back_to_menu_without_redis(
        self, db: AsyncSession, monkeypatch, redis_state,
    ):
        fake = _FakeRedis(fail=True)

        async def _client():
            return None if redis_state == "missing" else fake

        monkeypatch.setattr(ai_telemetry, "_redis_client", _client)
        cfg = AIConfig(api_key="sk-test", model="claude-haiku-4-5",
                       daily_message_cap_per_user=200, max_conversation_turns=10)
        user = SimpleNamespace(id=uuid.uuid4(), tenant_id=uuid.uuid4(), role="PARENT")
        inner = AsyncMock(return_value=TextReply(body="from claude"))
        with patch.object(whatsapp_ai_bot, "_handle_ai_message_inner", inner), patch.object(
            whatsapp_ai_bot, "_menu_fallback",
            new=AsyncMock(return_value=TextReply(body="menu")),
        ):
            reply = await whatsapp_ai_bot.handle_ai_message(
                db=db, user=user, tenant_name="S", text="hello", cfg=cfg,
            )
        assert reply.body == "menu"
        inner.assert_not_awaited()

    async def test_ai_mode_runs_when_redis_works(self, db: AsyncSession, monkeypatch):
        fake = _FakeRedis()

        async def _client():
            return fake

        monkeypatch.setattr(ai_telemetry, "_redis_client", _client)
        cfg = AIConfig(api_key="sk-test", model="claude-haiku-4-5",
                       daily_message_cap_per_user=200, max_conversation_turns=10)
        user = SimpleNamespace(id=uuid.uuid4(), tenant_id=uuid.uuid4(), role="PARENT")
        inner = AsyncMock(return_value=TextReply(body="from claude"))
        with patch.object(whatsapp_ai_bot, "_handle_ai_message_inner", inner):
            reply = await whatsapp_ai_bot.handle_ai_message(
                db=db, user=user, tenant_name="S", text="hello", cfg=cfg,
            )
        assert reply.body == "from claude"


# ---------------------------------------------------------------------------
# F-14: signed unsubscribe links
# ---------------------------------------------------------------------------

class TestSignedUnsubscribe:
    def test_token_round_trip(self):
        uid = uuid.uuid4()
        sig = sign_unsubscribe_token(uid)
        assert verify_unsubscribe_token(uid, sig)
        assert not verify_unsubscribe_token(uuid.uuid4(), sig)
        assert not verify_unsubscribe_token(uid, "")
        assert not verify_unsubscribe_token(uid, sig[:-1] + ("0" if sig[-1] != "0" else "1"))

    def test_url_has_no_email(self):
        uid = uuid.uuid4()
        url = build_unsubscribe_url("https://app.test/", uid)
        assert url == f"https://app.test/unsubscribe?u={uid}&sig={sign_unsubscribe_token(uid)}"

    async def test_valid_link_opts_out_only_that_user(self, db: AsyncSession, wa_parent):
        # Same email at a second school must NOT be touched.
        other_tid = uuid.uuid4()
        db.add(Tenant(
            id=other_tid, name="Other", slug=f"other-{other_tid.hex[:8]}",
            email=f"o@{other_tid.hex[:6]}.test", education_type="PRIMARY_SCHOOL",
            settings={}, is_active=True, onboarding_completed=True,
        ))
        await db.flush()
        twin = User(
            id=uuid.uuid4(), tenant_id=other_tid, email=wa_parent.parent.email,
            password_hash=hash_password("x"), first_name="T", last_name="N",
            role=Role.PARENT.value, is_active=True,
            whatsapp_opted_in=True, email_opted_in=True,
        )
        db.add(twin)
        await db.commit()
        try:
            uid = wa_parent.parent.id
            async with _client() as c:
                r = await c.get("/unsubscribe", params={"u": str(uid), "sig": sign_unsubscribe_token(uid)})
            assert r.status_code == 200
            assert "unsubscribed" in r.text
            assert wa_parent.parent.email not in r.text
            await db.refresh(wa_parent.parent)
            await db.refresh(twin)
            assert wa_parent.parent.email_opted_in is False
            assert wa_parent.parent.whatsapp_opted_in is False
            assert twin.email_opted_in is True
            assert twin.whatsapp_opted_in is True
        finally:
            async with get_db_context() as db2:
                await db2.execute(sql_text("DELETE FROM tenants WHERE id = :tid"), {"tid": other_tid})
                await db2.commit()

    async def test_bad_signature_changes_nothing(self, db: AsyncSession, wa_parent):
        uid = wa_parent.parent.id
        async with _client() as c:
            r = await c.get("/unsubscribe", params={"u": str(uid), "sig": "0" * 32})
            r2 = await c.post("/unsubscribe", params={"u": str(uid), "sig": "0" * 32},
                              data={"List-Unsubscribe": "One-Click"})
        assert r.status_code == 200
        assert "expired" in r.text and "Sign in" in r.text
        assert r2.status_code == 403
        await db.refresh(wa_parent.parent)
        assert wa_parent.parent.email_opted_in is True
        assert wa_parent.parent.whatsapp_opted_in is True

    async def test_old_unsigned_email_link_is_neutral(self, db: AsyncSession, wa_parent):
        email = wa_parent.parent.email
        async with _client() as c:
            known = await c.get("/unsubscribe", params={"email": email})
            unknown = await c.get("/unsubscribe", params={"email": "nobody@nowhere.test"})
            post = await c.post("/unsubscribe", params={"email": email},
                                data={"List-Unsubscribe": "One-Click"})
        assert known.status_code == 200 and unknown.status_code == 200
        assert "expired" in known.text
        # Same page whether or not the address is registered.
        assert known.text == unknown.text
        assert email not in known.text
        assert post.status_code == 403
        await db.refresh(wa_parent.parent)
        assert wa_parent.parent.email_opted_in is True
        assert wa_parent.parent.whatsapp_opted_in is True

    async def test_valid_one_click_post(self, db: AsyncSession, wa_parent):
        uid = wa_parent.parent.id
        async with _client() as c:
            r = await c.post(
                "/unsubscribe", params={"u": str(uid), "sig": sign_unsubscribe_token(uid)},
                data={"List-Unsubscribe": "One-Click"},
            )
        assert r.status_code == 200
        await db.refresh(wa_parent.parent)
        assert wa_parent.parent.email_opted_in is False

    def test_list_unsubscribe_header_is_signed(self):
        from app.services.email_service import _list_unsubscribe_headers
        uid = uuid.uuid4()
        h = _list_unsubscribe_headers(
            "parent@example.com", "notifications@classup.co.za",
            "https://app.classup.co.za", user_id=uid,
        )
        assert f"/unsubscribe?u={uid}&sig={sign_unsubscribe_token(uid)}" in h["List-Unsubscribe"]
        assert "email=" not in h["List-Unsubscribe"]
        assert h["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"

    def test_list_unsubscribe_header_without_user_is_mailto_only(self):
        from app.services.email_service import _list_unsubscribe_headers
        h = _list_unsubscribe_headers(
            "parent@example.com", "notifications@classup.co.za", "https://app.classup.co.za",
        )
        assert "https://" not in h["List-Unsubscribe"]
        assert "List-Unsubscribe-Post" not in h
