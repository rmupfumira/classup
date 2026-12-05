"""Parents stay signed in on their own device (owner, 2026-12-05).

- a parent's web login is always "remembered": refresh cookie and token
  last ``jwt_parent_refresh_token_expire_days`` (90), ticked or not;
- staff keep the old rule: 30 days with "remember me", 24 hours without;
- the silent refresh keeps the parent's 90 days (sliding).
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime

import httpx
import jwt
import pytest

from app.config import settings
from app.main import app
from app.models import User
from app.models.user import Role
from app.utils.auth_cookies import refresh_lifetime
from app.utils.security import hash_password

PASSWORD = "Sess1on-Length-Test!"
DAY = 24 * 60 * 60


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def _user(db, tenant, role: str) -> User:
    user = User(id=uuid.uuid4(), tenant_id=tenant.id,
                email=f"sess-{uuid.uuid4().hex[:10]}@example.com",
                password_hash=hash_password(PASSWORD), first_name="Sam", last_name="Session",
                role=role, is_active=True, language="en")
    db.add(user)
    await db.commit()
    return user


def _cookie(resp: httpx.Response, name: str) -> str:
    for raw in resp.headers.get_list("set-cookie"):
        if raw.startswith(f"{name}="):
            return raw
    raise AssertionError(f"no {name} cookie")


def _max_age(raw: str) -> int:
    return int(re.search(r"Max-Age=(\d+)", raw, re.I).group(1))


def _token_days(raw: str) -> float:
    token = raw.split("=", 1)[1].split(";", 1)[0]
    payload = jwt.decode(token, options={"verify_signature": False})
    return (payload["exp"] - datetime.now(UTC).timestamp()) / DAY


@pytest.mark.parametrize("remember", [False, True])
async def test_parent_web_login_lasts_90_days(db, test_tenant, remember):
    parent = await _user(db, test_tenant, Role.PARENT.value)
    data = {"email": parent.email, "password": PASSWORD}
    if remember:
        data["remember_me"] = "true"
    async with _client() as c:
        resp = await c.post("/login", data=data)
    assert resp.status_code == 302
    raw = _cookie(resp, "refresh_token")
    days = settings.jwt_parent_refresh_token_expire_days
    assert days == 90
    assert _max_age(raw) == days * DAY
    assert days - 1 < _token_days(raw) <= days


async def test_staff_keep_the_remember_me_rule(db, test_tenant):
    teacher = await _user(db, test_tenant, Role.TEACHER.value)
    async with _client() as c:
        short = await c.post("/login", data={"email": teacher.email, "password": PASSWORD})
        long = await c.post("/login", data={"email": teacher.email, "password": PASSWORD,
                                            "remember_me": "true"})
    assert _max_age(_cookie(short, "refresh_token")) == settings.jwt_session_refresh_hours * 3600
    assert _max_age(_cookie(long, "refresh_token")) == settings.jwt_refresh_token_expire_days * DAY


async def test_parent_refresh_keeps_90_days(db, test_tenant):
    parent = await _user(db, test_tenant, Role.PARENT.value)
    async with _client() as c:
        login = await c.post("/api/v1/auth/login",
                             json={"email": parent.email, "password": PASSWORD})
        assert login.status_code == 200
        refreshed = await c.post("/api/v1/auth/refresh",
                                 json={"refresh_token": login.json()["data"]["refresh_token"]})
    assert refreshed.status_code == 200, refreshed.text
    raw = _cookie(refreshed, "refresh_token")
    assert _max_age(raw) == 90 * DAY
    assert 89 < _token_days(raw) <= 90


def test_lifetime_rules():
    assert refresh_lifetime("PARENT", False).days == 90
    assert refresh_lifetime("TEACHER", True).days == settings.jwt_refresh_token_expire_days
    assert refresh_lifetime("SCHOOL_ADMIN", False).total_seconds() == \
        settings.jwt_session_refresh_hours * 3600
