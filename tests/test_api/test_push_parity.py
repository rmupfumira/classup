"""Push for every in-app notification (owner rule: whatever goes by WhatsApp
or email also goes as a push): app tokens, the after-commit hook, the FCM
sender, and the WhatsApp/email paths that now also write in-app rows.
"""

from __future__ import annotations

import json
import uuid

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import select

from app.config import settings
from app.models.mobile_app import AppPushToken
from app.models.notification import Notification
from app.models.user import Role
from app.services import fcm_service, push_dispatch
from app.services.notification_service import get_notification_service
from tests.test_api.test_auth_hardening import PASSWORD, client, make_user

TOKEN = "fcm-token-" + "x" * 40


async def _login(c, user):
    resp = await c.post("/api/v1/auth/login", json={"email": user.email, "password": PASSWORD})
    assert resp.status_code == 200
    return resp


@pytest.fixture
def queued(monkeypatch):
    """Capture what the after-commit hook queues instead of running it."""
    got: list[list[str]] = []

    async def fake_enqueue(ids):
        got.append(ids)

    monkeypatch.setattr(push_dispatch, "_enqueue", fake_enqueue)
    return got


@pytest.fixture
def fcm(monkeypatch):
    """FCM configured with a throwaway key; sends recorded, not made."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    monkeypatch.setattr(settings, "fcm_service_account_json", json.dumps({
        "project_id": "classup-test", "client_email": "push@classup-test.iam.example",
        "private_key": pem, "token_uri": "https://oauth2.example/token",
    }))
    fcm_service.reset_cache()
    sent: list[dict] = []
    outcome = {"value": (fcm_service.OK, None)}

    async def fake_send(token, title, body, data, *, client=None):
        sent.append({"token": token, "title": title, "body": body, "data": data})
        return outcome["value"]

    monkeypatch.setattr(fcm_service, "send", fake_send)
    yield sent, outcome
    fcm_service.reset_cache()


# ---------------------------------------------------------------------------
# Token registration
# ---------------------------------------------------------------------------


async def test_register_and_move_token_between_users(db, test_tenant):
    a = await make_user(db, test_tenant, role=Role.PARENT.value)
    b = await make_user(db, test_tenant, role=Role.PARENT.value)
    async with client() as c:
        await _login(c, a)
        r = await c.post("/api/v1/push/app-token", json={"token": TOKEN, "platform": "ANDROID"})
        assert r.status_code == 200, r.text
    async with client() as c:
        await _login(c, b)
        r = await c.post("/api/v1/push/app-token", json={"token": TOKEN, "platform": "ANDROID"})
        assert r.status_code == 200
    rows = (await db.execute(select(AppPushToken).where(AppPushToken.token == TOKEN))).scalars().all()
    await db.refresh(rows[0])
    assert len(rows) == 1 and rows[0].user_id == b.id


async def test_register_needs_sign_in():
    async with client() as c:
        r = await c.post("/api/v1/push/app-token", json={"token": TOKEN, "platform": "ANDROID"})
    assert r.status_code == 401


async def test_remove_only_own_token(db, test_tenant):
    a = await make_user(db, test_tenant, role=Role.PARENT.value)
    b = await make_user(db, test_tenant, role=Role.PARENT.value)
    async with client() as c:
        await _login(c, a)
        await c.post("/api/v1/push/app-token", json={"token": TOKEN, "platform": "ANDROID"})
    async with client() as c:
        await _login(c, b)
        r = await c.post("/api/v1/push/app-token/remove", json={"token": TOKEN})
        assert r.json()["data"]["removed"] is False
    async with client() as c:
        await _login(c, a)
        r = await c.post("/api/v1/push/app-token/remove", json={"token": TOKEN})
        assert r.json()["data"]["removed"] is True


# ---------------------------------------------------------------------------
# After-commit hook
# ---------------------------------------------------------------------------


async def test_committed_notification_is_queued(db, test_tenant, queued):
    user = await make_user(db, test_tenant, role=Role.PARENT.value)
    n = await get_notification_service().create_notification(
        db, user_id=user.id, title="Absent", body="x", notification_type="ATTENDANCE_ABSENT",
        tenant_id=test_tenant.id,
    )
    import asyncio
    await asyncio.sleep(0)
    assert [str(n.id)] in queued


async def test_rolled_back_notification_is_not_queued(db, test_tenant, queued):
    user = await make_user(db, test_tenant, role=Role.PARENT.value)
    await get_notification_service().create_notification(
        db, user_id=user.id, title="Absent", body="x", notification_type="ATTENDANCE_ABSENT",
        tenant_id=test_tenant.id, commit=False,
    )
    await db.rollback()
    import asyncio
    await asyncio.sleep(0)
    assert queued == []


async def test_present_marks_are_not_pushed(db, test_tenant, queued):
    user = await make_user(db, test_tenant, role=Role.PARENT.value)
    await get_notification_service().create_notification(
        db, user_id=user.id, title="Arrived", body="x", notification_type="ATTENDANCE_MARKED",
        tenant_id=test_tenant.id,
    )
    import asyncio
    await asyncio.sleep(0)
    assert queued == []


# ---------------------------------------------------------------------------
# Delivery
# ---------------------------------------------------------------------------


async def _token_for(db, tenant, user, token=TOKEN):
    db.add(AppPushToken(tenant_id=tenant.id, user_id=user.id, platform="ANDROID", token=token))
    await db.commit()


async def test_deliver_sends_to_app_with_open_link(db, test_tenant, fcm, queued):
    sent, _ = fcm
    user = await make_user(db, test_tenant, role=Role.PARENT.value)
    await _token_for(db, test_tenant, user)
    n = await get_notification_service().create_notification(
        db, user_id=user.id, title="Report ready", body="Term 1", notification_type="REPORT_READY",
        tenant_id=test_tenant.id,
    )
    counts = await push_dispatch.deliver([str(n.id)])
    assert counts["app_sent"] == 1
    assert sent[0]["title"] == "Report ready"
    assert sent[0]["data"]["url"] == f"/notifications/{n.id}/open"


async def test_dead_token_is_deleted(db, test_tenant, fcm, queued):
    sent, outcome = fcm
    outcome["value"] = (fcm_service.DEAD, "UNREGISTERED")
    user = await make_user(db, test_tenant, role=Role.PARENT.value)
    await _token_for(db, test_tenant, user)
    n = await get_notification_service().create_notification(
        db, user_id=user.id, title="x", body="y", notification_type="REPORT_READY",
        tenant_id=test_tenant.id,
    )
    counts = await push_dispatch.deliver([str(n.id)])
    assert counts["app_dead"] == 1
    db.expire_all()
    left = (await db.execute(select(AppPushToken).where(AppPushToken.token == TOKEN))).scalars().all()
    assert left == []


async def test_nothing_sent_when_fcm_not_configured(db, test_tenant, monkeypatch, queued):
    monkeypatch.setattr(settings, "fcm_service_account_json", "")
    fcm_service.reset_cache()
    user = await make_user(db, test_tenant, role=Role.PARENT.value)
    await _token_for(db, test_tenant, user)
    n = await get_notification_service().create_notification(
        db, user_id=user.id, title="x", body="y", notification_type="REPORT_READY",
        tenant_id=test_tenant.id,
    )
    counts = await push_dispatch.deliver([str(n.id)])
    assert counts["app_sent"] == 0


# ---------------------------------------------------------------------------
# FCM sender (HTTP mocked)
# ---------------------------------------------------------------------------


@pytest.fixture
def fcm_account(monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    monkeypatch.setattr(settings, "fcm_service_account_json", json.dumps({
        "project_id": "p1", "client_email": "a@b", "private_key": pem,
        "token_uri": "https://oauth2.example/token",
    }))
    fcm_service.reset_cache()
    yield
    fcm_service.reset_cache()


def _transport(send_status: int, send_body: dict, seen: list):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "oauth2.example":
            return httpx.Response(200, json={"access_token": "at", "expires_in": 3600})
        return httpx.Response(send_status, json=send_body)
    return httpx.MockTransport(handler)


async def test_fcm_send_ok(fcm_account):
    seen: list = []
    async with httpx.AsyncClient(transport=_transport(200, {"name": "m1"}, seen)) as c:
        outcome, err = await fcm_service.send(TOKEN, "T", "B", {"url": "/x"}, client=c)
    assert outcome == fcm_service.OK and err is None
    msg = json.loads(seen[-1].content)["message"]
    assert seen[-1].url.path == "/v1/projects/p1/messages:send"
    assert seen[-1].headers["Authorization"] == "Bearer at"
    assert msg["token"] == TOKEN and msg["data"]["url"] == "/x"
    assert msg["android"]["notification"]["channel_id"] == "classup"


async def test_fcm_unregistered_is_dead(fcm_account):
    body = {"error": {"code": 404, "status": "NOT_FOUND", "message": "Requested entity was not found.",
                      "details": [{"errorCode": "UNREGISTERED"}]}}
    async with httpx.AsyncClient(transport=_transport(404, body, [])) as c:
        outcome, _ = await fcm_service.send(TOKEN, "T", "B", {}, client=c)
    assert outcome == fcm_service.DEAD


async def test_fcm_server_error_is_failed(fcm_account):
    async with httpx.AsyncClient(transport=_transport(503, {"error": {"message": "busy"}}, [])) as c:
        outcome, err = await fcm_service.send(TOKEN, "T", "B", {}, client=c)
    assert outcome == fcm_service.FAILED and err == "busy"


async def test_fcm_bad_config_is_not_configured(monkeypatch):
    monkeypatch.setattr(settings, "fcm_service_account_json", "{not json")
    fcm_service.reset_cache()
    assert fcm_service.is_configured() is False
    fcm_service.reset_cache()


# ---------------------------------------------------------------------------
# WhatsApp / email paths that now also write in-app rows
# ---------------------------------------------------------------------------


async def test_notify_admins_writes_in_app_once(db, test_tenant, monkeypatch, queued):
    from app.services.email_service import EmailService

    admin = await make_user(db, test_tenant, role=Role.SCHOOL_ADMIN.value)

    async def no_email(self, **kw):
        return "id"

    monkeypatch.setattr(EmailService, "send_admin_notification", no_email)
    svc = EmailService()
    for _ in range(2):
        await svc.notify_admins(db, test_tenant.id, "STUDENT_ENROLLED", "New student", "Ada joined")
    rows = (await db.execute(select(Notification).where(
        Notification.user_id == admin.id, Notification.notification_type == "STUDENT_ENROLLED",
    ))).scalars().all()
    assert len(rows) == 1


def test_reminder_steps_always_include_in_app():
    from app.models.billing_reminder import ReminderChannel as C
    from app.services.billing_reminder_service import with_in_app

    assert with_in_app([C.EMAIL]) == [C.IN_APP, C.EMAIL]
    assert with_in_app([C.WHATSAPP, C.IN_APP]) == [C.WHATSAPP, C.IN_APP]
    assert with_in_app([C.IN_APP]) == [C.IN_APP]


def test_rsvp_receipt_is_quiet():
    from app.models.notification import is_quiet_type

    assert is_quiet_type("EVENT_RSVP_CONFIRMED")
