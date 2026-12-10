"""Android/iOS app sessions (docs/mobile-architecture-assessment.md §4).

Signed installations, device sessions (``sid``), the one-time exchange
code for the web view, /app/renew, logout and "My devices", plus: with the
feature off nothing changes for browsers.
"""

from __future__ import annotations

import base64
import secrets
import time
import uuid

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import select

from app.config import settings
from app.models.mobile_app import DeviceSession
from app.models.user import Role
from app.services import mobile_session_service as mobile
from app.utils.security import decode_access_token, decode_refresh_token
from tests.test_api.test_auth_hardening import (
    PASSWORD,
    client,
    make_user,
    set_cookies,
    sets_live_cookie,
)

ORIGIN = "https://app.example.test"


@pytest.fixture
def app_on(monkeypatch):
    monkeypatch.setattr(settings, "mobile_app_enabled", True)
    monkeypatch.setattr(settings, "app_base_url", ORIGIN)
    yield


class Device:
    """A fake app install with its own P-256 key."""

    def __init__(self):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.id: str | None = None

    @property
    def public_key(self) -> str:
        der = self.key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        return base64.b64encode(der).decode()

    async def register(self, c) -> str:
        resp = await c.post("/api/v1/app/installations", json={
            "platform": "ANDROID", "public_key": self.public_key,
            "app_version": "0.1.0", "os_version": "Android 14",
        })
        assert resp.status_code == 201, resp.text
        self.id = resp.json()["data"]["installation_id"]
        return self.id

    def headers(self, method: str, path: str, body: bytes = b"", *, ts: int | None = None,
                nonce: str | None = None, key=None) -> dict[str, str]:
        ts_s = str(int(time.time()) if ts is None else ts)
        nonce = nonce or secrets.token_urlsafe(16)
        msg = mobile.signing_message(self.id, ts_s, nonce, method, path, body)
        sig = (key or self.key).sign(msg, ec.ECDSA(hashes.SHA256()))
        return {
            mobile.H_INSTALLATION: self.id,
            mobile.H_TIMESTAMP: ts_s,
            mobile.H_NONCE: nonce,
            mobile.H_SIGNATURE: base64.b64encode(sig).decode(),
            "Content-Type": "application/json",
        }

    async def post(self, c, path: str, payload: dict | None = None, extra: dict | None = None, **kw):
        import json

        body = json.dumps(payload or {}).encode()
        h = self.headers("POST", path, body, **kw)
        h.update(extra or {})
        return await c.post(path, content=body, headers=h)

    async def login(self, c, user) -> dict:
        resp = await self.post(c, "/api/v1/auth/login", {"email": user.email, "password": PASSWORD})
        assert resp.status_code == 200, resp.text
        return resp.json()["data"]


async def _code(c, device, tokens) -> str:
    resp = await device.post(
        c, "/api/v1/auth/app-session/code",
        extra={"Authorization": f"Bearer {tokens['access_token']}"},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["code"]


async def _exchange(c, code, origin=ORIGIN, app_header="1"):
    headers = {"Origin": origin}
    if app_header:
        headers["X-ClassUp-App"] = app_header
    return await c.post("/api/v1/auth/app-session/exchange", json={"code": code}, headers=headers)


# ---------------------------------------------------------------------------
# Feature flag
# ---------------------------------------------------------------------------


async def test_endpoints_404_when_feature_off(monkeypatch):
    monkeypatch.setattr(settings, "mobile_app_enabled", False)
    device = Device()
    async with client() as c:
        resp = await c.post("/api/v1/app/installations", json={
            "platform": "ANDROID", "public_key": device.public_key,
        })
        assert resp.status_code == 404
        assert (await c.get("/app/renew")).status_code == 404
        assert (await _exchange(c, "x" * 40)).status_code == 404


async def test_signed_login_refused_when_feature_off(db, test_tenant, monkeypatch):
    user = await make_user(db, test_tenant)
    device = Device()
    device.id = str(uuid.uuid4())
    monkeypatch.setattr(settings, "mobile_app_enabled", False)
    async with client() as c:
        resp = await device.post(c, "/api/v1/auth/login", {"email": user.email, "password": PASSWORD})
    assert resp.status_code == 404
    assert not sets_live_cookie(resp, "access_token")


async def test_browser_login_unchanged(db, test_tenant, app_on):
    user = await make_user(db, test_tenant)
    async with client() as c:
        resp = await c.post("/api/v1/auth/login", json={"email": user.email, "password": PASSWORD})
    assert resp.status_code == 200
    assert sets_live_cookie(resp, "access_token")
    assert sets_live_cookie(resp, "refresh_token")
    assert "sid" not in decode_access_token(resp.json()["data"]["access_token"])


# ---------------------------------------------------------------------------
# Installations + signatures
# ---------------------------------------------------------------------------


async def test_installation_rejects_non_p256_key(app_on):
    from cryptography.hazmat.primitives.asymmetric import rsa

    der = rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    async with client() as c:
        resp = await c.post("/api/v1/app/installations", json={
            "platform": "ANDROID", "public_key": base64.b64encode(der).decode(),
        })
    assert resp.status_code == 401


async def test_signed_login_binds_session_and_sets_no_cookies(db, test_tenant, app_on):
    user = await make_user(db, test_tenant)
    device = Device()
    async with client() as c:
        await device.register(c)
        resp = await device.post(c, "/api/v1/auth/login", {"email": user.email, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    assert set_cookies(resp) == {}
    data = resp.json()["data"]
    access = decode_access_token(data["access_token"])
    refresh = decode_refresh_token(data["refresh_token"])
    assert access["iid"] == device.id and refresh["iid"] == device.id
    assert access["sid"] == refresh["sid"]
    sess = await db.get(DeviceSession, uuid.UUID(access["sid"]))
    assert sess is not None and sess.user_id == user.id and sess.tenant_id == test_tenant.id


async def test_bad_signature_refused(db, test_tenant, app_on):
    user = await make_user(db, test_tenant)
    device = Device()
    async with client() as c:
        await device.register(c)
        other = ec.generate_private_key(ec.SECP256R1())
        resp = await device.post(c, "/api/v1/auth/login",
                                 {"email": user.email, "password": PASSWORD}, key=other)
    assert resp.status_code == 401


async def test_stale_timestamp_refused(db, test_tenant, app_on):
    user = await make_user(db, test_tenant)
    device = Device()
    async with client() as c:
        await device.register(c)
        resp = await device.post(
            c, "/api/v1/auth/login", {"email": user.email, "password": PASSWORD},
            ts=int(time.time()) - settings.mobile_signature_skew_seconds - 5,
        )
    assert resp.status_code == 401
    assert "clock" in resp.text


async def test_nonce_replay_refused(db, test_tenant, app_on):
    user = await make_user(db, test_tenant)
    device = Device()
    async with client() as c:
        await device.register(c)
        nonce = secrets.token_urlsafe(16)
        first = await device.post(c, "/api/v1/auth/login",
                                  {"email": user.email, "password": PASSWORD}, nonce=nonce)
        again = await device.post(c, "/api/v1/auth/login",
                                  {"email": user.email, "password": PASSWORD}, nonce=nonce)
    assert first.status_code == 200
    assert again.status_code == 401


async def test_super_admin_cannot_sign_in_on_app(db, app_on):
    from app.models import User
    from app.utils.security import hash_password

    admin = User(
        id=uuid.uuid4(), tenant_id=None, email=f"sa-{uuid.uuid4().hex[:8]}@example.com",
        password_hash=hash_password(PASSWORD), first_name="S", last_name="A",
        role=Role.SUPER_ADMIN.value, is_active=True, language="en",
    )
    db.add(admin)
    await db.commit()
    device = Device()
    async with client() as c:
        await device.register(c)
        resp = await device.post(c, "/api/v1/auth/login", {"email": admin.email, "password": PASSWORD})
    assert resp.status_code == 403


# ---------------------------------------------------------------------------
# Refresh
# ---------------------------------------------------------------------------


async def test_app_refresh_needs_the_installation_signature(db, test_tenant, app_on):
    user = await make_user(db, test_tenant)
    device = Device()
    async with client() as c:
        await device.register(c)
        tokens = await device.login(c, user)
        # Copied token, no signature: refused.
        stolen = await c.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
        assert stolen.status_code == 401
        # Another installation's signature: refused.
        thief = Device()
        await thief.register(c)
        other = await thief.post(c, "/api/v1/auth/refresh", {"refresh_token": tokens["refresh_token"]})
        assert other.status_code == 401
        # The right installation: new pair, same session, no cookies.
        ok = await device.post(c, "/api/v1/auth/refresh", {"refresh_token": tokens["refresh_token"]})
    assert ok.status_code == 200, ok.text
    assert set_cookies(ok) == {}
    new = ok.json()["data"]
    assert decode_access_token(new["access_token"])["sid"] == decode_access_token(tokens["access_token"])["sid"]


async def test_refresh_after_session_revoked_fails(db, test_tenant, app_on):
    user = await make_user(db, test_tenant)
    device = Device()
    async with client() as c:
        await device.register(c)
        tokens = await device.login(c, user)
        sid = decode_access_token(tokens["access_token"])["sid"]
        assert await mobile.revoke_session(db, sid, "test")
        resp = await device.post(c, "/api/v1/auth/refresh", {"refresh_token": tokens["refresh_token"]})
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# Exchange
# ---------------------------------------------------------------------------


async def test_exchange_sets_access_and_app_cookie_only(db, test_tenant, app_on):
    user = await make_user(db, test_tenant)
    device = Device()
    async with client() as c:
        await device.register(c)
        tokens = await device.login(c, user)
        code = await _code(c, device, tokens)
        resp = await _exchange(c, code)
    assert resp.status_code == 204, resp.text
    cookies = set_cookies(resp)
    assert sets_live_cookie(resp, "access_token")
    assert sets_live_cookie(resp, "cu_app")
    assert "refresh_token" not in cookies
    assert "HttpOnly" in cookies["access_token"]
    access = cookies["access_token"].split(";", 1)[0].split("=", 1)[1]
    assert decode_access_token(access)["sid"] == decode_access_token(tokens["access_token"])["sid"]


async def test_exchange_code_is_single_use(db, test_tenant, app_on):
    user = await make_user(db, test_tenant)
    device = Device()
    async with client() as c:
        await device.register(c)
        code = await _code(c, device, await device.login(c, user))
        assert (await _exchange(c, code)).status_code == 204
        assert (await _exchange(c, code)).status_code == 401


async def test_exchange_code_expires(db, test_tenant, app_on, monkeypatch):
    user = await make_user(db, test_tenant)
    device = Device()
    async with client() as c:
        await device.register(c)
        code = await _code(c, device, await device.login(c, user))
        await store.delete(mobile._code_key(code))  # what the TTL does
        assert (await _exchange(c, code)).status_code == 401


async def test_exchange_needs_same_origin_and_app_header(db, test_tenant, app_on):
    user = await make_user(db, test_tenant)
    device = Device()
    async with client() as c:
        await device.register(c)
        tokens = await device.login(c, user)
        code = await _code(c, device, tokens)
        assert (await _exchange(c, code, origin="https://evil.example")).status_code == 403
        assert (await _exchange(c, code, app_header=None)).status_code == 403
        # Refused attempts don't burn the code.
        assert (await _exchange(c, code)).status_code == 204


async def test_code_needs_signature_from_the_session_installation(db, test_tenant, app_on):
    user = await make_user(db, test_tenant)
    device, other = Device(), Device()
    async with client() as c:
        await device.register(c)
        await other.register(c)
        tokens = await device.login(c, user)
        unsigned = await c.post("/api/v1/auth/app-session/code",
                                headers={"Authorization": f"Bearer {tokens['access_token']}"})
        wrong = await other.post(c, "/api/v1/auth/app-session/code",
                                 extra={"Authorization": f"Bearer {tokens['access_token']}"})
    assert unsigned.status_code == 401
    assert wrong.status_code == 401


# ---------------------------------------------------------------------------
# Revocation, renew, logout, My devices
# ---------------------------------------------------------------------------


async def _web_view_cookie(c, device, user) -> tuple[dict, str]:
    tokens = await device.login(c, user)
    resp = await _exchange(c, await _code(c, device, tokens))
    access = set_cookies(resp)["access_token"].split(";", 1)[0].split("=", 1)[1]
    return tokens, access


async def test_revoked_session_cookie_goes_to_renew(db, test_tenant, app_on):
    user = await make_user(db, test_tenant)
    device = Device()
    async with client() as c:
        await device.register(c)
        tokens, access = await _web_view_cookie(c, device, user)
        cookies = {"access_token": access, "cu_app": "1"}
        live = await c.get("/dashboard", cookies=cookies)
        assert live.status_code == 200
        await mobile.revoke_session(db, decode_access_token(access)["sid"], "test")
        resp = await c.get("/dashboard?tab=x", cookies=cookies)
    assert resp.status_code == 302
    assert resp.headers["location"] == "/app/renew?next=%2Fdashboard%3Ftab%3Dx"


async def test_browser_without_app_cookie_still_goes_to_login(app_on):
    async with client() as c:
        resp = await c.get("/dashboard")
    assert resp.status_code in (302, 303)
    assert resp.headers["location"].startswith("/login")


async def test_renew_page_renders_with_safe_next(app_on):
    async with client() as c:
        resp = await c.get("/app/renew", params={"next": "https://evil.example/x"})
    assert resp.status_code == 200
    assert "evil.example" not in resp.text
    assert "renewSession" in resp.text


async def test_logout_ends_the_device_session(db, test_tenant, app_on):
    user = await make_user(db, test_tenant)
    device = Device()
    async with client() as c:
        await device.register(c)
        tokens = await device.login(c, user)
        sid = decode_access_token(tokens["access_token"])["sid"]
        resp = await c.post("/api/v1/auth/logout", json={"refresh_token": tokens["refresh_token"]},
                            headers={"Authorization": f"Bearer {tokens['access_token']}"})
        assert resp.status_code == 200
        assert not await mobile.session_is_active(sid)
        again = await device.post(c, "/api/v1/auth/refresh", {"refresh_token": tokens["refresh_token"]})
    assert again.status_code == 401


async def test_web_logout_in_app_ends_the_device_session(db, test_tenant, app_on):
    user = await make_user(db, test_tenant)
    device = Device()
    async with client() as c:
        await device.register(c)
        _, access = await _web_view_cookie(c, device, user)
        resp = await c.get("/logout", cookies={"access_token": access, "cu_app": "1"})
    assert resp.status_code == 302
    assert not await mobile.session_is_active(decode_access_token(access)["sid"])


async def test_my_devices_lists_and_signs_out_own_sessions_only(db, test_tenant, app_on):
    user = await make_user(db, test_tenant)
    stranger = await make_user(db, test_tenant)
    phone, tablet = Device(), Device()
    async with client() as c:
        await phone.register(c)
        await tablet.register(c)
        mine = await phone.login(c, user)
        await tablet.login(c, user)
        theirs = await tablet.login(c, stranger)
        auth = {"Authorization": f"Bearer {mine['access_token']}"}
        listed = await c.get("/api/v1/app/sessions", headers=auth)
        assert listed.status_code == 200
        rows = listed.json()["data"]
        assert len(rows) == 2 and sum(r["current"] for r in rows) == 1
        their_sid = decode_access_token(theirs["access_token"])["sid"]
        assert (await c.delete(f"/api/v1/app/sessions/{their_sid}", headers=auth)).status_code == 404
        other_sid = next(r["sid"] for r in rows if not r["current"])
        assert (await c.delete(f"/api/v1/app/sessions/{other_sid}", headers=auth)).status_code == 200
    assert not await mobile.session_is_active(other_sid)
    assert await mobile.session_is_active(their_sid)


async def test_device_sessions_are_tenant_scoped(db, test_tenant, app_on):
    user = await make_user(db, test_tenant)
    device = Device()
    async with client() as c:
        await device.register(c)
        await device.login(c, user)
    rows = (await db.execute(
        select(DeviceSession).where(DeviceSession.user_id == user.id)
    )).scalars().all()
    assert rows and all(r.tenant_id == test_tenant.id for r in rows)


from app.services.security_store import store  # noqa: E402


# ---------------------------------------------------------------------------
# The iPhone client (mobile/ios/App/App/ClassUpNative.swift), byte for byte
# ---------------------------------------------------------------------------

# Fixed P-256 SubjectPublicKeyInfo header the Swift code puts before the
# 65-byte X9.63 point it gets from SecKeyCopyExternalRepresentation.
SPKI_P256_HEADER = bytes.fromhex("3059301306072a8648ce3d020106082a8648ce3d030107034200")


class IPhone(Device):
    """Signs like ClassUpNative.swift: SPKI built from the raw point, a
    32-hex-digit nonce, compact JSON bodies and an EMPTY body for the code
    call (``body: nil``)."""

    @property
    def public_key(self) -> str:
        point = self.key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint,
        )
        assert len(point) == 65
        return base64.b64encode(SPKI_P256_HEADER + point).decode()

    async def register(self, c) -> str:
        resp = await c.post("/api/v1/app/installations", json={
            "platform": "IOS", "public_key": self.public_key,
            "app_version": "0.2.0", "os_version": "18.2",
        })
        assert resp.status_code == 201, resp.text
        self.id = resp.json()["data"]["installation_id"]
        return self.id

    async def call(self, c, path: str, payload: dict | None, bearer: str | None = None):
        import json

        body = b"" if payload is None else json.dumps(payload, separators=(",", ":")).encode()
        h = self.headers("POST", path, body, nonce=secrets.token_hex(16))
        if bearer:
            h["Authorization"] = f"Bearer {bearer}"
        return await c.post(path, content=body, headers=h)


def test_swift_spki_matches_the_standard_encoding():
    phone = IPhone()
    assert phone.public_key == Device.public_key.fget(phone)


async def test_iphone_stays_signed_in_after_the_app_is_closed(db, test_tenant, app_on):
    """Parent signs in once; iOS drops the web view cookies (app closed);
    the next launch renews natively and the page loads with no password."""
    parent = await make_user(db, test_tenant, role=Role.PARENT.value)
    phone = IPhone()
    async with client() as c:
        await phone.register(c)
        resp = await phone.call(c, "/api/v1/auth/login",
                                {"email": parent.email, "password": PASSWORD, "remember_me": False})
        assert resp.status_code == 200, resp.text
        assert "set-cookie" not in resp.headers  # tokens stay native
        tokens = resp.json()["data"]
        # Parents: the refresh token lasts 90 days even without "remember me".
        assert tokens["refresh_expires_in"] >= 89 * 24 * 3600

        resp = await phone.call(c, "/api/v1/auth/app-session/code", None, bearer=tokens["access_token"])
        assert resp.status_code == 200, resp.text
        assert (await _exchange(c, resp.json()["data"]["code"])).status_code == 204
        assert (await c.get("/dashboard")).status_code == 200

        # App closed: the web view lost every cookie, the Keychain kept the refresh token.
        c.cookies.clear()
        resp = await c.get("/dashboard")
        assert resp.status_code in (302, 303, 307)
        assert resp.headers["location"].startswith("/login")

        # Login page: native.js sees ClassUpNative.status() == signedIn and renews.
        resp = await phone.call(c, "/api/v1/auth/refresh", {"refresh_token": tokens["refresh_token"]})
        assert resp.status_code == 200, resp.text
        renewed = resp.json()["data"]
        resp = await phone.call(c, "/api/v1/auth/app-session/code", None, bearer=renewed["access_token"])
        assert resp.status_code == 200, resp.text
        assert (await _exchange(c, resp.json()["data"]["code"])).status_code == 204
        assert (await c.get("/dashboard")).status_code == 200

        # Sign out from the app: the Keychain token is dead on the server too.
        resp = await phone.call(c, "/api/v1/auth/logout", {"refresh_token": renewed["refresh_token"]},
                                bearer=renewed["access_token"])
        assert resp.status_code == 200, resp.text
        resp = await phone.call(c, "/api/v1/auth/refresh", {"refresh_token": renewed["refresh_token"]})
        assert resp.status_code == 401
