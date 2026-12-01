"""Authentication hardening (audit F-04, F-09, F-10, F-22, F-24).

Covers: one login path with MFA for web + API, the web MFA step, the
pre-auth school chooser, per-account lockout, Redis-down rate limiting,
token_version revocation, refresh rotation + reuse detection, web silent
refresh, single-use reset tokens, WebSocket token types / tickets, and the
F-24 input / disclosure fixes.
"""

from __future__ import annotations

import time
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx
import jwt
import pyotp
import pytest
from fastapi import Request
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.main import app
from app.models import Tenant, User
from app.models.user import Role
from app.services.security_store import store
from app.utils.security import (
    create_access_token,
    create_mfa_challenge_token,
    create_password_reset_token,
    create_refresh_token,
    hash_password,
)

PASSWORD = "Correct-Horse-9"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def client(**kw) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", **kw,
    )


def set_cookies(resp: httpx.Response) -> dict[str, str]:
    """name -> raw Set-Cookie header for every cookie the response sets."""
    out = {}
    for raw in resp.headers.get_list("set-cookie"):
        out[raw.split("=", 1)[0]] = raw
    return out


def sets_live_cookie(resp: httpx.Response, name: str) -> bool:
    raw = set_cookies(resp).get(name)
    return bool(raw) and not raw.startswith(f'{name}="";') and "Max-Age=0" not in raw


async def make_user(db: AsyncSession, tenant: Tenant, *, password=PASSWORD, totp=False,
                    role=Role.SCHOOL_ADMIN.value, email=None) -> User:
    user = User(
        id=uuid.uuid4(),
        tenant_id=tenant.id,
        email=email or f"auth-{uuid.uuid4().hex[:10]}@example.com",
        password_hash=hash_password(password),
        first_name="Ada",
        last_name="Auth",
        role=role,
        is_active=True,
        language="en",
    )
    if totp:
        user.totp_secret = pyotp.random_base32()
        user.totp_enabled = True
        user.totp_backup_codes = []
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def api_login(c: httpx.AsyncClient, user: User, password=PASSWORD, **extra) -> httpx.Response:
    return await c.post("/api/v1/auth/login", json={"email": user.email, "password": password, **extra})


@pytest.fixture
def emails(monkeypatch):
    """Capture outgoing email instead of sending it."""
    sent: list[dict] = []

    class FakeEmail:
        async def send_password_reset(self, **kw):
            sent.append({"kind": "reset", **kw})

        async def send_raw_email(self, **kw):
            sent.append({"kind": "raw", **kw})

    from app.api.v1 import auth as api_auth
    monkeypatch.setattr(api_auth, "get_email_service", lambda: FakeEmail())
    return sent


# ---------------------------------------------------------------------------
# F-04 — web login enforces MFA
# ---------------------------------------------------------------------------


async def test_web_login_with_totp_sets_no_session_cookie(db, test_tenant):
    user = await make_user(db, test_tenant, totp=True)
    async with client() as c:
        resp = await c.post("/login", data={"email": user.email, "password": PASSWORD,
                                            "next": "/billing/statement"})
    assert resp.status_code == 302
    assert resp.headers["location"].startswith("/login/mfa?next=/billing/statement")
    cookies = set_cookies(resp)
    assert "access_token" not in cookies
    assert "refresh_token" not in cookies
    assert sets_live_cookie(resp, "mfa_challenge")
    assert "Path=/login" in cookies["mfa_challenge"]


async def test_web_mfa_page_wrong_then_right_code(db, test_tenant):
    user = await make_user(db, test_tenant, totp=True)
    async with client() as c:
        await c.post("/login", data={"email": user.email, "password": PASSWORD,
                                     "next": "/billing/statement"})
        page = await c.get("/login/mfa?next=/billing/statement")
        assert page.status_code == 200
        assert 'name="code"' in page.text
        assert 'autocomplete="one-time-code"' in page.text

        wrong = await c.post("/login/mfa", data={"code": "000000", "next": "/billing/statement"})
        assert wrong.status_code == 401
        assert "Invalid or expired code" in wrong.text
        assert "access_token" not in set_cookies(wrong)

        right = await c.post("/login/mfa", data={
            "code": pyotp.TOTP(user.totp_secret).now(), "next": "/billing/statement",
        })
        assert right.status_code == 302
        # Deep link survives the MFA step.
        assert right.headers["location"] == "/billing/statement"
        assert sets_live_cookie(right, "access_token")
        assert sets_live_cookie(right, "refresh_token")

        # The challenge is single use: replaying it fails.
        replay = await c.post("/login/mfa", data={"code": pyotp.TOTP(user.totp_secret).now()},
                              cookies={"mfa_challenge": ""})
        assert replay.status_code in (302, 401)
        assert "access_token" not in set_cookies(replay)


async def test_mfa_challenge_cannot_be_replayed(db, test_tenant):
    user = await make_user(db, test_tenant, totp=True)
    challenge = create_mfa_challenge_token(user.id, user.tenant_id, token_version=0)
    code = pyotp.TOTP(user.totp_secret).now()
    async with client() as c:
        ok = await c.post("/api/v1/auth/login/mfa", json={"mfa_token": challenge, "code": code})
        assert ok.status_code == 200
        again = await c.post("/api/v1/auth/login/mfa", json={"mfa_token": challenge, "code": code})
        assert again.status_code == 401


async def test_web_mfa_without_challenge_redirects_to_login(db, test_tenant):
    async with client() as c:
        resp = await c.get("/login/mfa?next=/reports")
    assert resp.status_code == 302
    assert resp.headers["location"].startswith("/login?next=/reports")


async def test_web_mfa_is_rate_limited(db, test_tenant):
    user = await make_user(db, test_tenant, totp=True)
    async with client() as c:
        await c.post("/login", data={"email": user.email, "password": PASSWORD})
        statuses = [
            (await c.post("/login/mfa", data={"code": "111111"})).status_code for _ in range(12)
        ]
    assert statuses[0] == 401
    assert statuses[-1] == 429


async def test_api_mfa_wrong_codes_lock_the_account(db, test_tenant, monkeypatch):
    from app.exceptions import ClassUpException
    from app.services.auth_service import AuthService

    user = await make_user(db, test_tenant, totp=True)
    svc = AuthService()
    challenge = create_mfa_challenge_token(user.id, user.tenant_id, token_version=0)
    for _ in range(settings.login_lockout_threshold):
        with pytest.raises(ClassUpException) as exc:
            await svc.complete_mfa(db, challenge, "000000")
        assert exc.value.status_code == 401
    with pytest.raises(ClassUpException) as exc:
        await svc.complete_mfa(db, challenge, pyotp.TOTP(user.totp_secret).now())
    assert exc.value.status_code == 429


async def test_api_login_with_totp_returns_challenge_not_tokens(db, test_tenant):
    user = await make_user(db, test_tenant, totp=True)
    async with client() as c:
        resp = await api_login(c, user)
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "mfa_required"
    assert body["mfa_token"]
    assert "access_token" not in set_cookies(resp)


async def test_web_login_without_totp_sets_both_cookies(db, test_tenant):
    user = await make_user(db, test_tenant)
    async with client() as c:
        resp = await c.post("/login", data={"email": user.email, "password": PASSWORD,
                                            "next": "/profile"})
    assert resp.status_code == 302
    assert resp.headers["location"] == "/profile"
    assert sets_live_cookie(resp, "access_token")
    assert sets_live_cookie(resp, "refresh_token")
    payload = jwt.decode(
        set_cookies(resp)["access_token"].split("=", 1)[1].split(";", 1)[0],
        options={"verify_signature": False},
    )
    assert payload["tv"] == 0
    assert payload["iss"] == settings.jwt_issuer
    assert payload["aud"] == settings.jwt_audience


async def test_short_legacy_password_can_log_in(db, test_tenant):
    user = await make_user(db, test_tenant, password="abc12")
    async with client() as c:
        resp = await api_login(c, user, password="abc12")
    assert resp.status_code == 200
    assert resp.json()["data"]["access_token"]


async def test_login_password_max_length(db, test_tenant):
    user = await make_user(db, test_tenant)
    async with client() as c:
        resp = await api_login(c, user, password="x" * 129)
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# F-24 — tenant chooser carries a pre-auth token, never the password
# ---------------------------------------------------------------------------


@pytest.fixture
async def same_email_two_schools(db):
    email = f"multi-{uuid.uuid4().hex[:8]}@example.com"
    tenants, users = [], []
    for label in ("alpha", "beta"):
        t = Tenant(
            id=uuid.uuid4(), name=f"School {label} {uuid.uuid4().hex[:4]}",
            slug=f"school-{label}-{uuid.uuid4().hex[:8]}", email=f"a@{uuid.uuid4().hex[:6]}.test",
            education_type="PRIMARY_SCHOOL", settings={}, is_active=True, onboarding_completed=True,
        )
        db.add(t)
        tenants.append(t)
    await db.commit()
    for t in tenants:
        u = User(
            id=uuid.uuid4(), tenant_id=t.id, email=email, password_hash=hash_password(PASSWORD),
            first_name="Pat", last_name="Parent", role=Role.PARENT.value, is_active=True, language="en",
        )
        db.add(u)
        users.append(u)
    await db.commit()
    yield SimpleNamespace(email=email, tenants=tenants, users=users)
    await db.execute(delete(User).where(User.id.in_([u.id for u in users])))
    await db.execute(delete(Tenant).where(Tenant.id.in_([t.id for t in tenants])))
    await db.commit()


async def test_tenant_chooser_has_no_plaintext_password(db, same_email_two_schools):
    s = same_email_two_schools
    async with client() as c:
        page = await c.post("/login", data={"email": s.email, "password": PASSWORD})
        assert page.status_code == 200
        assert 'name="tenant_slug"' in page.text
        assert PASSWORD not in page.text
        assert 'name="password"' not in page.text
        import re
        preauth = re.search(r'name="preauth" value="([^"]+)"', page.text).group(1)

        done = await c.post("/login", data={
            "email": s.email, "preauth": preauth, "tenant_slug": s.tenants[1].slug, "next": "/profile",
        })
        assert done.status_code == 302
        assert done.headers["location"] == "/profile"
        assert sets_live_cookie(done, "access_token")
        token = set_cookies(done)["access_token"].split("=", 1)[1].split(";", 1)[0]
        assert jwt.decode(token, options={"verify_signature": False})["tenant_id"] == str(s.tenants[1].id)

        # Single use.
        again = await c.post("/login", data={
            "email": s.email, "preauth": preauth, "tenant_slug": s.tenants[0].slug,
        })
        assert again.status_code == 401
        assert "access_token" not in set_cookies(again)


async def test_preauth_rejects_school_not_in_token(db, same_email_two_schools, test_tenant):
    from app.exceptions import UnauthorizedException
    from app.services.auth_service import AuthService
    from app.utils.security import create_preauth_token

    s = same_email_two_schools
    token = create_preauth_token(s.email, [s.users[0].id])
    with pytest.raises(UnauthorizedException):
        await AuthService().login_with_preauth(db, token, s.tenants[1].slug)


# ---------------------------------------------------------------------------
# F-10 — per-account lockout, rate limits, Redis-down fallback
# ---------------------------------------------------------------------------


async def test_lockout_after_threshold_and_reset_after_window(db, test_tenant, monkeypatch):
    from app.exceptions import ClassUpException, UnauthorizedException
    from app.schemas.auth import LoginRequest
    from app.services.auth_service import AuthService

    monkeypatch.setattr(settings, "login_lockout_seconds", 2)
    user = await make_user(db, test_tenant)
    svc = AuthService()
    bad = LoginRequest(email=user.email, password="wrong-password")
    good = LoginRequest(email=user.email.upper(), password=PASSWORD)  # normalised email

    for _ in range(settings.login_lockout_threshold):
        with pytest.raises(UnauthorizedException):
            await svc.login(db, bad)
    # Locked: even the right password is refused.
    with pytest.raises(ClassUpException) as exc:
        await svc.login(db, LoginRequest(email=user.email, password=PASSWORD))
    assert exc.value.status_code == 429
    # A different school slug can't be used to dodge the lock.
    with pytest.raises(ClassUpException) as exc:
        await svc.login(db, LoginRequest(email=user.email, password=PASSWORD,
                                         tenant_slug=test_tenant.slug))
    assert exc.value.status_code == 429

    time.sleep(2.2)
    result = await svc.login(db, LoginRequest(email=user.email, password=PASSWORD))
    assert result.tokens is not None
    del good


async def test_success_clears_failure_count(db, test_tenant):
    from app.exceptions import UnauthorizedException
    from app.schemas.auth import LoginRequest
    from app.services.auth_service import AuthService

    user = await make_user(db, test_tenant)
    svc = AuthService()
    for _ in range(settings.login_lockout_threshold - 1):
        with pytest.raises(UnauthorizedException):
            await svc.login(db, LoginRequest(email=user.email, password="nope"))
    await svc.login(db, LoginRequest(email=user.email, password=PASSWORD))
    for _ in range(settings.login_lockout_threshold - 1):
        with pytest.raises(UnauthorizedException):
            await svc.login(db, LoginRequest(email=user.email, password="nope"))
    assert (await svc.login(db, LoginRequest(email=user.email, password=PASSWORD))).tokens


async def test_api_locked_account_gets_429(db, test_tenant):
    from app.rate_limit import limiter

    user = await make_user(db, test_tenant)
    async with client() as c:
        for i in range(settings.login_lockout_threshold):
            if i % 5 == 0:
                limiter.reset()  # isolate the per-account lock from the per-IP limit
            await api_login(c, user, password="wrong-password")
        limiter.reset()
        resp = await api_login(c, user)
    assert resp.status_code == 429
    assert "locked" in resp.json()["message"]


async def test_web_login_is_ip_rate_limited(db, test_tenant):
    async with client() as c:
        statuses = [
            (await c.post("/login", data={"email": f"x{i}@example.com", "password": "nope"})).status_code
            for i in range(12)
        ]
    assert statuses[0] == 401
    assert statuses[-1] == 429


@pytest.mark.parametrize("path, payload", [
    ("/api/v1/auth/refresh", {"refresh_token": "junk"}),
    ("/api/v1/auth/forgot-password", {"email": "nobody@example.com"}),
    ("/api/v1/auth/reset-password", {"token": "junk", "password": "abcdefgh1", "confirm_password": "abcdefgh1"}),
    ("/api/v1/auth/invitations/verify", {"code": "ABCDEFGH", "email": "nobody@example.com"}),
    ("/api/v1/invitations/verify", {"code": "ABCDEFGH", "email": "nobody@example.com"}),
    ("/api/v1/auth/login/mfa", {"mfa_token": "junk", "code": "123456"}),
])
async def test_public_auth_endpoints_are_rate_limited(path, payload, emails):
    async with client() as c:
        statuses = [(await c.post(path, json=payload)).status_code for _ in range(40)]
    assert 429 in statuses


async def test_two_fa_disable_is_rate_limited(db, test_tenant):
    user = await make_user(db, test_tenant, totp=True)
    token = create_access_token(user.id, user.tenant_id, user.role, "x", token_version=0)
    async with client(headers={"Authorization": f"Bearer {token}"}) as c:
        statuses = [
            (await c.post("/api/v1/auth/2fa/disable",
                          json={"current_password": "wrong", "code": "000000"})).status_code
            for _ in range(7)
        ]
    assert statuses[0] == 401
    assert 429 in statuses


async def test_limiter_still_limits_when_redis_is_down():
    from fastapi import FastAPI
    from slowapi.errors import RateLimitExceeded

    from app.rate_limit import build_limiter, rate_limit_exceeded_handler

    dead = build_limiter("redis://127.0.0.1:1/0")
    mini = FastAPI()
    mini.state.limiter = dead
    mini.add_exception_handler(RateLimitExceeded, rate_limit_exceeded_handler)

    @mini.post("/api/ping")
    @dead.limit("3/minute")
    async def ping(request: Request):
        return {"ok": True}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=mini), base_url="http://t") as c:
        statuses = [(await c.post("/api/ping")).status_code for _ in range(5)]
    assert statuses[:3] == [200, 200, 200]
    assert statuses[3:] == [429, 429]


async def test_security_store_falls_back_to_memory_when_redis_is_down(monkeypatch):
    from app.services import login_throttle

    monkeypatch.setattr(settings, "redis_url", "redis://127.0.0.1:1/0")
    store.reset()
    keys = login_throttle.login_keys(f"down-{uuid.uuid4().hex}@example.com", None)
    for _ in range(settings.login_lockout_threshold):
        await login_throttle.record_failure(keys)
    with pytest.raises(login_throttle.AccountLockedException):
        await login_throttle.check(keys)


def test_client_ip_ignores_spoofed_leftmost_forwarded_for(monkeypatch):
    from starlette.requests import Request

    from app.rate_limit import client_ip

    def req(headers):
        return Request({
            "type": "http", "method": "GET", "path": "/", "query_string": b"",
            "client": ("100.64.0.7", 1234),
            "headers": [(k.encode(), v.encode()) for k, v in headers.items()],
        })

    monkeypatch.setattr(settings, "forwarded_allow_ips", "*")
    assert client_ip(req({"x-forwarded-for": "6.6.6.6, 203.0.113.9"})) == "203.0.113.9"
    assert client_ip(req({"x-real-ip": "198.51.100.4", "x-forwarded-for": "6.6.6.6"})) == "198.51.100.4"
    assert client_ip(req({})) == "100.64.0.7"

    monkeypatch.setattr(settings, "forwarded_allow_ips", "100.64.0.0/10")
    # With an explicit list uvicorn already resolved request.client.
    assert client_ip(req({"x-forwarded-for": "6.6.6.6"})) == "100.64.0.7"


def test_forwarded_allow_ips_setting_parses():
    from app.config import Settings

    s = Settings(forwarded_allow_ips="127.0.0.1, 100.64.0.0/10")
    assert s.forwarded_allow_ips_list == ["127.0.0.1", "100.64.0.0/10"]
    assert Settings(forwarded_allow_ips="*").forwarded_allow_ips_list == "*"


def test_access_token_lifetime_is_clamped_outside_development():
    from app.config import Settings

    # Production refuses weak or shared secrets (and a missing settings
    # encryption key), so pass distinct strong ones.
    import secrets as _secrets

    from cryptography.fernet import Fernet

    secrets = {
        "app_secret_key": _secrets.token_hex(32),
        "jwt_secret_key": _secrets.token_hex(32),
        "settings_encryption_key": Fernet.generate_key().decode(),
    }
    assert Settings(
        app_env="production", jwt_access_token_expire_minutes=1440, **secrets
    ).jwt_access_token_expire_minutes == 60
    assert Settings(app_env="development", jwt_access_token_expire_minutes=1440).jwt_access_token_expire_minutes == 1440


# ---------------------------------------------------------------------------
# F-09 — token_version revocation
# ---------------------------------------------------------------------------


async def _me(token: str) -> int:
    async with client(headers={"Authorization": f"Bearer {token}"}) as c:
        return (await c.get("/api/v1/auth/me")).status_code


async def _bearer_for(user: User) -> str:
    async with client() as c:
        return (await api_login(c, user)).json()["data"]["access_token"]


async def test_password_change_revokes_other_sessions_keeps_this_one(db, test_tenant):
    user = await make_user(db, test_tenant)
    other = await _bearer_for(user)
    assert await _me(other) == 200

    async with client() as web:
        await api_login(web, user)
        resp = await web.put("/api/v1/auth/me/password", json={
            "current_password": PASSWORD, "new_password": "New-Password-77",
            "confirm_password": "New-Password-77",
        })
        assert resp.status_code == 200
        assert sets_live_cookie(resp, "access_token")
        # This browser is still signed in …
        assert (await web.get("/api/v1/auth/me")).status_code == 200
    # … the other session is not.
    assert await _me(other) == 401


async def test_password_reset_revokes_sessions(db, test_tenant):
    user = await make_user(db, test_tenant)
    other = await _bearer_for(user)
    token = create_password_reset_token(user.id, password_hash=user.password_hash)
    async with client() as c:
        resp = await c.post("/api/v1/auth/reset-password", json={
            "token": token, "password": "Reset-Password-1", "confirm_password": "Reset-Password-1",
        })
    assert resp.status_code == 200
    assert await _me(other) == 401


async def test_deactivation_revokes_sessions(db, test_tenant):
    user = await make_user(db, test_tenant)
    bearer = await _bearer_for(user)
    async with client() as web:
        await api_login(web, user)
        user.is_active = False
        await db.commit()
        assert (await web.get("/api/v1/auth/me")).status_code == 401
        profile = await web.get("/profile")
        assert profile.status_code == 302 and "/login" in profile.headers["location"]
    assert await _me(bearer) == 401


async def test_role_change_revokes_sessions(db, test_tenant):
    user = await make_user(db, test_tenant)
    bearer = await _bearer_for(user)
    user.role = Role.TEACHER.value
    await db.commit()
    assert await _me(bearer) == 401
    # A fresh login carries the new role.
    async with client() as c:
        fresh = (await api_login(c, user)).json()["data"]["access_token"]
    assert jwt.decode(fresh, options={"verify_signature": False})["role"] == Role.TEACHER.value


async def test_sign_out_everywhere(db, test_tenant):
    user = await make_user(db, test_tenant)
    other = await _bearer_for(user)
    async with client() as web:
        login = await api_login(web, user)
        refresh = login.json()["data"]["refresh_token"]
        resp = await web.post("/api/v1/auth/logout-all")
        assert resp.status_code == 200
        assert (await web.get("/api/v1/auth/me")).status_code == 401
    assert await _me(other) == 401
    async with client() as c:
        assert (await c.post("/api/v1/auth/refresh", json={"refresh_token": refresh})).status_code == 401


async def test_legacy_token_without_tv_iss_aud_still_accepted(db, test_tenant):
    user = await make_user(db, test_tenant)
    now = datetime.utcnow()
    legacy = jwt.encode({
        "sub": str(user.id), "tenant_id": str(user.tenant_id), "role": user.role, "name": "x",
        "exp": now + timedelta(hours=1), "iat": now, "jti": str(uuid.uuid4()), "type": "access",
    }, settings.effective_jwt_secret, algorithm=settings.jwt_algorithm)
    assert await _me(legacy) == 200


async def test_wrong_audience_or_issuer_rejected(db, test_tenant):
    user = await make_user(db, test_tenant)
    now = datetime.utcnow()
    for extra in ({"aud": "someone-else"}, {"iss": "evil"}):
        tok = jwt.encode({
            "sub": str(user.id), "tenant_id": str(user.tenant_id), "role": user.role,
            "exp": now + timedelta(hours=1), "iat": now, "type": "access", "tv": 0, **extra,
        }, settings.effective_jwt_secret, algorithm=settings.jwt_algorithm)
        assert await _me(tok) == 401


# ---------------------------------------------------------------------------
# F-09 — refresh rotation, reuse detection, web silent refresh
# ---------------------------------------------------------------------------


async def test_refresh_rotation_and_reuse_detection(db, test_tenant, monkeypatch):
    user = await make_user(db, test_tenant)
    async with client() as c:
        r1 = (await api_login(c, user)).json()["data"]["refresh_token"]

    async with client() as c:
        first = await c.post("/api/v1/auth/refresh", json={"refresh_token": r1})
        assert first.status_code == 200
        r2 = first.json()["data"]["refresh_token"]
        assert r2 != r1
        # Parallel request inside the grace window gets the same new pair.
        twin = await c.post("/api/v1/auth/refresh", json={"refresh_token": r1})
        assert twin.status_code == 200
        assert twin.json()["data"]["refresh_token"] == r2

    # Later reuse of r1 = theft: the whole family is revoked.
    monkeypatch.setattr(settings, "jwt_refresh_reuse_grace_seconds", 0)
    time.sleep(1.1)
    async with client() as c:
        reuse = await c.post("/api/v1/auth/refresh", json={"refresh_token": r1})
        assert reuse.status_code == 401
        after = await c.post("/api/v1/auth/refresh", json={"refresh_token": r2})
        assert after.status_code == 401
    await db.refresh(user)
    assert user.token_version == 1


async def test_refresh_rejects_access_tokens(db, test_tenant):
    user = await make_user(db, test_tenant)
    access = create_access_token(user.id, user.tenant_id, user.role, "x", token_version=0)
    async with client() as c:
        assert (await c.post("/api/v1/auth/refresh", json={"refresh_token": access})).status_code == 401


async def test_web_silent_refresh_after_access_expiry(db, test_tenant):
    user = await make_user(db, test_tenant)
    expired = create_access_token(user.id, user.tenant_id, user.role, "x",
                                  expires_delta=timedelta(seconds=-5), token_version=0)
    refresh = create_refresh_token(user.id, token_version=0, remember=True)
    async with client(cookies={"access_token": expired, "refresh_token": refresh}) as c:
        page = await c.get("/profile")
        assert page.status_code == 200, page.headers.get("location")
        assert sets_live_cookie(page, "access_token")
        assert sets_live_cookie(page, "refresh_token")
        assert "Max-Age=2592000" in set_cookies(page)["refresh_token"]  # remember-me kept
        # The rotated cookies keep working.
        assert (await c.get("/api/v1/auth/me")).status_code == 200


async def test_web_without_refresh_cookie_goes_to_login_with_next(db, test_tenant):
    user = await make_user(db, test_tenant)
    expired = create_access_token(user.id, user.tenant_id, user.role, "x",
                                  expires_delta=timedelta(seconds=-5), token_version=0)
    async with client(cookies={"access_token": expired}) as c:
        page = await c.get("/profile")
    assert page.status_code == 302
    assert page.headers["location"].startswith("/login?next=/profile")


async def test_logout_burns_refresh_token(db, test_tenant):
    user = await make_user(db, test_tenant)
    async with client() as c:
        refresh = (await api_login(c, user)).json()["data"]["refresh_token"]
        out = await c.get("/logout")
        assert out.status_code == 302
        assert not sets_live_cookie(out, "access_token")
        assert "refresh_token" in set_cookies(out)
    async with client() as c:
        assert (await c.post("/api/v1/auth/refresh", json={"refresh_token": refresh})).status_code == 401


# ---------------------------------------------------------------------------
# F-09 — reset tokens
# ---------------------------------------------------------------------------


async def test_reset_token_is_single_use(db, test_tenant):
    user = await make_user(db, test_tenant)
    token = create_password_reset_token(user.id, password_hash=user.password_hash)
    body = {"token": token, "password": "Reset-Password-1", "confirm_password": "Reset-Password-1"}
    async with client() as c:
        assert (await c.post("/api/v1/auth/reset-password", json=body)).status_code == 200
        body2 = {**body, "password": "Reset-Password-2", "confirm_password": "Reset-Password-2"}
        assert (await c.post("/api/v1/auth/reset-password", json=body2)).status_code == 401


async def test_reset_token_rejected_for_inactive_user(db, test_tenant):
    user = await make_user(db, test_tenant)
    token = create_password_reset_token(user.id, password_hash=user.password_hash)
    user.is_active = False
    await db.commit()
    async with client() as c:
        resp = await c.post("/api/v1/auth/reset-password", json={
            "token": token, "password": "Reset-Password-1", "confirm_password": "Reset-Password-1",
        })
    assert resp.status_code == 401


async def test_reset_token_without_hash_binding_rejected(db, test_tenant):
    user = await make_user(db, test_tenant)
    now = datetime.utcnow()
    legacy = jwt.encode({
        "sub": str(user.id), "exp": now + timedelta(hours=1), "iat": now,
        "jti": str(uuid.uuid4()), "type": "password_reset",
    }, settings.effective_jwt_secret, algorithm=settings.jwt_algorithm)
    async with client() as c:
        resp = await c.post("/api/v1/auth/reset-password", json={
            "token": legacy, "password": "Reset-Password-1", "confirm_password": "Reset-Password-1",
        })
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# F-22 — WebSocket auth
# ---------------------------------------------------------------------------


async def test_websocket_rejects_non_access_tokens(db, test_tenant):
    from app.api.v1.websocket import authenticate_ws
    from app.utils.security import create_preauth_token

    user = await make_user(db, test_tenant)
    for tok in (
        create_refresh_token(user.id, token_version=0),
        create_password_reset_token(user.id, password_hash=user.password_hash),
        create_mfa_challenge_token(user.id, user.tenant_id, token_version=0),
        create_preauth_token(user.email, [user.id]),
        "not-a-ticket",
    ):
        assert await authenticate_ws(tok) is None
    access = create_access_token(user.id, user.tenant_id, user.role, "x", token_version=0)
    assert (await authenticate_ws(access))["sub"] == str(user.id)

    # Revoked access token refused.
    user.is_active = False
    await db.commit()
    assert await authenticate_ws(access) is None


async def test_websocket_ticket_is_single_use(db, test_tenant):
    from app.api.v1.websocket import authenticate_ws

    user = await make_user(db, test_tenant)
    async with client() as c:
        await api_login(c, user)
        resp = await c.post("/api/v1/ws/ticket")
    assert resp.status_code == 200
    ticket = resp.json()["data"]["ticket"]
    assert "." not in ticket
    claims = await authenticate_ws(ticket)
    assert claims == {"sub": str(user.id), "tenant_id": str(user.tenant_id)}
    assert await authenticate_ws(ticket) is None


async def test_websocket_ticket_requires_auth():
    async with client() as c:
        assert (await c.post("/api/v1/ws/ticket")).status_code == 401


# ---------------------------------------------------------------------------
# F-24 — forgot-password duplicates, trial signup escaping, error leaks
# ---------------------------------------------------------------------------


async def test_forgot_password_with_same_email_at_two_schools(same_email_two_schools, emails):
    s = same_email_two_schools
    async with client() as c:
        resp = await c.post("/api/v1/auth/forgot-password", json={"email": s.email})
        unknown = await c.post("/api/v1/auth/forgot-password", json={"email": f"no-{s.email}"})
    assert resp.status_code == 200
    assert unknown.status_code == 200
    assert resp.json()["message"] == unknown.json()["message"]
    resets = [e for e in emails if e["kind"] == "reset"]
    assert len(resets) == 2
    assert {e["school_name"] for e in resets} == {t.name for t in s.tenants}


async def test_trial_signup_escapes_html(emails, db):
    async with client() as c:
        resp = await c.post("/api/v1/auth/trial-signup", json={
            "school_name": "<script>alert(1)</script> Academy",
            "contact_name": '<img src=x onerror="x()">',
            "email": "head@example.com",
            "phone": "+263771234567",
            "school_type": "other",
            "school_type_other": "<b>bold</b>",
            "message": "<a href='http://evil'>click</a>",
        })
    assert resp.status_code == 200
    assert emails, "expected at least the applicant confirmation"
    for e in emails:
        html = e["html_body"]
        assert "<script>" not in html
        assert "<img" not in html
        assert "<a href='http://evil'>" not in html
        assert "&lt;script&gt;" in html or "&lt;img" in html
        assert chr(10) not in e["subject"]  # plain-text subject, single line


async def test_users_api_errors_use_http_status_and_hide_internals(db, test_tenant, test_admin, monkeypatch):
    from app.services import user_service as us

    async def boom(*a, **kw):
        raise RuntimeError("psycopg internal detail: relation users_secret")

    monkeypatch.setattr(us.UserService, "deactivate_teacher", boom)
    token = create_access_token(test_admin.id, test_tenant.id, test_admin.role, "x", token_version=0)
    async with client(headers={"Authorization": f"Bearer {token}"}) as c:
        resp = await c.post(f"/api/v1/users/teachers/{uuid.uuid4()}/deactivate")
    assert resp.status_code == 500
    assert resp.json()["status"] == "error"
    assert "psycopg" not in resp.text
