"""iPhone push: APNs sender (HTTP mocked), iOS token registration and
routing of each phone's pushes to Apple or Firebase."""

from __future__ import annotations

import json

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import select

from app.config import settings
from app.models.mobile_app import AppPushToken
from app.models.user import Role
from app.services import apns_service, fcm_service, push_dispatch
from app.services.notification_service import get_notification_service
from tests.test_api.test_auth_hardening import client, make_user
from tests.test_api.test_push_parity import _login, fcm, queued  # noqa: F401 - fixtures

APNS_TOKEN = "a1" * 32  # 64 hex chars, like a real device token


@pytest.fixture
def apns_key(monkeypatch):
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    # As pasted into a Railway variable: newlines as literal \n.
    monkeypatch.setattr(settings, "apns_key_p8", pem.replace("\n", "\\n"))
    monkeypatch.setattr(settings, "apns_key_id", "KEY123")
    monkeypatch.setattr(settings, "apns_team_id", "TEAM456")
    monkeypatch.setattr(settings, "apns_topic", "za.co.classup.app.staging")
    apns_service.reset_cache()
    yield key.public_key()
    apns_service.reset_cache()


def _transport(responses: dict[str, tuple[int, dict]], seen: list):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        status, body = responses.get(request.url.host, (500, {}))
        return httpx.Response(status, json=body)
    return httpx.MockTransport(handler)


async def test_apns_send_ok(apns_key):
    seen: list = []
    t = _transport({"api.push.apple.com": (200, {})}, seen)
    async with httpx.AsyncClient(transport=t) as c:
        outcome, err = await apns_service.send(
            APNS_TOKEN, "Report ready", "Term 1", {"url": "/notifications/1/open", "tag": "r:1"}, client=c)
    assert outcome == apns_service.OK and err is None
    req = seen[0]
    assert req.url.path == f"/3/device/{APNS_TOKEN}"
    assert req.headers["apns-topic"] == "za.co.classup.app.staging"
    assert req.headers["apns-push-type"] == "alert"
    assert req.headers["apns-collapse-id"] == "r:1"
    bearer = req.headers["authorization"].split(" ", 1)[1]
    assert jwt.get_unverified_header(bearer)["kid"] == "KEY123"
    claims = jwt.decode(bearer, apns_key, algorithms=["ES256"])
    assert claims["iss"] == "TEAM456"
    body = json.loads(req.content)
    assert body["aps"]["alert"] == {"title": "Report ready", "body": "Term 1"}
    assert body["url"] == "/notifications/1/open"


async def test_apns_sandbox_token_falls_back(apns_key):
    seen: list = []
    t = _transport({"api.push.apple.com": (400, {"reason": "BadDeviceToken"}),
                    "api.sandbox.push.apple.com": (200, {})}, seen)
    async with httpx.AsyncClient(transport=t) as c:
        outcome, _ = await apns_service.send(APNS_TOKEN, "T", "B", {}, client=c)
    assert outcome == apns_service.OK
    assert [r.url.host for r in seen] == ["api.push.apple.com", "api.sandbox.push.apple.com"]


async def test_apns_unregistered_is_dead(apns_key):
    t = _transport({"api.push.apple.com": (410, {"reason": "Unregistered"})}, [])
    async with httpx.AsyncClient(transport=t) as c:
        outcome, err = await apns_service.send(APNS_TOKEN, "T", "B", {}, client=c)
    assert outcome == apns_service.DEAD and err == "Unregistered"


async def test_apns_bad_on_both_hosts_is_dead(apns_key):
    bad = (400, {"reason": "BadDeviceToken"})
    t = _transport({"api.push.apple.com": bad, "api.sandbox.push.apple.com": bad}, [])
    async with httpx.AsyncClient(transport=t) as c:
        outcome, _ = await apns_service.send(APNS_TOKEN, "T", "B", {}, client=c)
    assert outcome == apns_service.DEAD


async def test_apns_server_error_is_failed(apns_key):
    t = _transport({"api.push.apple.com": (503, {"reason": "ServiceUnavailable"})}, [])
    async with httpx.AsyncClient(transport=t) as c:
        outcome, err = await apns_service.send(APNS_TOKEN, "T", "B", {}, client=c)
    assert outcome == apns_service.FAILED and err == "ServiceUnavailable"


async def test_apns_expired_provider_token_is_reminted(apns_key):
    apns_service._provider_token()
    assert "jwt" in apns_service._cache
    t = _transport({"api.push.apple.com": (403, {"reason": "ExpiredProviderToken"})}, [])
    async with httpx.AsyncClient(transport=t) as c:
        outcome, _ = await apns_service.send(APNS_TOKEN, "T", "B", {}, client=c)
    assert outcome == apns_service.FAILED
    assert "jwt" not in apns_service._cache


async def test_apns_not_configured(monkeypatch):
    monkeypatch.setattr(settings, "apns_key_p8", "")
    assert not apns_service.is_configured()
    outcome, err = await apns_service.send(APNS_TOKEN, "T", "B", {})
    assert outcome == apns_service.FAILED and err == "not configured"


# ---------------------------------------------------------------------------
# Registration + routing
# ---------------------------------------------------------------------------


async def test_ios_token_registers_as_apns(db, test_tenant):
    user = await make_user(db, test_tenant, role=Role.PARENT.value)
    async with client() as c:
        await _login(c, user)
        r = await c.post("/api/v1/push/app-token", json={"token": APNS_TOKEN, "platform": "IOS"})
        assert r.status_code == 200, r.text
    row = (await db.execute(select(AppPushToken).where(AppPushToken.token == APNS_TOKEN))).scalar_one()
    await db.refresh(row)
    assert row.platform == "IOS" and row.provider == "APNS"


async def test_each_phone_goes_to_its_provider(db, test_tenant, fcm, queued, monkeypatch):  # noqa: F811
    fcm_sent, _ = fcm
    apns_sent: list = []

    async def fake_apns(token, title, body, data, *, client=None):
        apns_sent.append(token)
        return apns_service.OK, None

    monkeypatch.setattr(apns_service, "is_configured", lambda: True)
    monkeypatch.setattr(apns_service, "send", fake_apns)
    user = await make_user(db, test_tenant, role=Role.PARENT.value)
    db.add(AppPushToken(tenant_id=test_tenant.id, user_id=user.id, platform="ANDROID",
                        provider="FCM", token="fcm-" + "y" * 40))
    db.add(AppPushToken(tenant_id=test_tenant.id, user_id=user.id, platform="IOS",
                        provider="APNS", token=APNS_TOKEN))
    await db.commit()
    n = await get_notification_service().create_notification(
        db, user_id=user.id, title="Invoice", body="Due", notification_type="INVOICE_SENT",
        tenant_id=test_tenant.id,
    )
    counts = await push_dispatch.deliver([str(n.id)])
    assert counts["app_sent"] == 2
    assert apns_sent == [APNS_TOKEN]
    assert [s["token"] for s in fcm_sent] == ["fcm-" + "y" * 40]


async def test_iphone_skipped_when_apns_not_configured(db, test_tenant, fcm, queued, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "apns_key_p8", "")
    user = await make_user(db, test_tenant, role=Role.PARENT.value)
    db.add(AppPushToken(tenant_id=test_tenant.id, user_id=user.id, platform="IOS",
                        provider="APNS", token=APNS_TOKEN))
    await db.commit()
    n = await get_notification_service().create_notification(
        db, user_id=user.id, title="x", body="y", notification_type="REPORT_READY",
        tenant_id=test_tenant.id,
    )
    counts = await push_dispatch.deliver([str(n.id)])
    assert counts["app_sent"] == 0 and counts["app_dead"] == 0
    db.expire_all()
    assert (await db.execute(select(AppPushToken).where(AppPushToken.token == APNS_TOKEN))).scalar_one()
    assert fcm_service.is_configured()
