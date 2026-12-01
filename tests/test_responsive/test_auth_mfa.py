"""Web 2FA step and "Sign out everywhere" on a phone (375 px).

Uses a throwaway school + admin created for the test (never the demo
accounts: signing out everywhere would end the sessions the rest of the
suite shares) and removes them afterwards. The server under test must use
the same database as this process (local runs do).
"""

from __future__ import annotations

import asyncio
import threading
import uuid

import pytest

from tests.test_responsive.test_tap_targets import PHONE, SMALL_TARGETS_JS

pytestmark = pytest.mark.e2e

pyotp = pytest.importorskip("pyotp")

PASSWORD = "E2e-Throwaway-Pass-1"


def _run(coro):
    """Run DB work on its own thread + loop (Playwright's sync API owns
    this thread's loop)."""
    box: dict = {}

    def target():
        try:
            box["value"] = asyncio.run(coro)
        except BaseException as exc:  # noqa: BLE001
            box["error"] = exc

    t = threading.Thread(target=target)
    t.start()
    t.join()
    if "error" in box:
        raise box["error"]
    return box.get("value")


async def _create(totp: bool):
    from app.database import async_session_factory, engine
    from app.models import Tenant, User
    from app.models.user import Role
    from app.utils.security import hash_password

    tid = uuid.uuid4()
    secret = pyotp.random_base32() if totp else None
    email = f"e2e-auth-{tid.hex[:10]}@example.com"
    try:
        async with async_session_factory() as db:
            db.add(Tenant(
                id=tid, name=f"E2E Auth {tid.hex[:6]}", slug=f"e2e-auth-{tid.hex[:10]}",
                email=email, education_type="PRIMARY_SCHOOL", settings={}, is_active=True,
                onboarding_completed=True,
            ))
            await db.flush()
            db.add(User(
                id=uuid.uuid4(), tenant_id=tid, email=email, password_hash=hash_password(PASSWORD),
                first_name="Eve", last_name="Twofactor", role=Role.SCHOOL_ADMIN.value,
                is_active=True, language="en", totp_secret=secret, totp_enabled=bool(totp),
                totp_backup_codes=[],
            ))
            await db.commit()
    finally:
        await engine.dispose()
    return tid, email, secret


async def _delete(tid):
    from sqlalchemy import delete

    from app.database import async_session_factory, engine
    from app.models import AuditLog, Tenant

    try:
        async with async_session_factory() as db:
            await db.execute(delete(AuditLog).where(AuditLog.tenant_id == tid))
            await db.execute(delete(Tenant).where(Tenant.id == tid))
            await db.commit()
    finally:
        await engine.dispose()


@pytest.fixture
def throwaway(request):
    created = []

    def make(totp: bool = False):
        tid, email, secret = _run(_create(totp))
        created.append(tid)
        return email, secret

    yield make
    for tid in created:
        _run(_delete(tid))


@pytest.fixture
def phone_page(browser, base_url):
    ctx = browser.new_context(
        base_url=base_url, viewport={"width": PHONE[0], "height": PHONE[1]},
        is_mobile=True, has_touch=True, service_workers="block",
    )
    yield ctx.new_page()
    ctx.close()


def _login_form(page, email: str, next_path: str):
    page.goto(f"/login?next={next_path}", wait_until="domcontentloaded")
    page.fill("#email", email)
    page.fill("#password", PASSWORD)
    page.click("form[action='/login'] button[type=submit]")
    page.wait_for_load_state("load")


def test_web_login_mfa_step_at_375(phone_page, throwaway):
    email, secret = throwaway(totp=True)
    page = phone_page
    _login_form(page, email, "/profile")

    assert "/login/mfa" in page.url
    assert "next=/profile" in page.url
    names = {c["name"] for c in page.context.cookies()}
    assert "access_token" not in names and "refresh_token" not in names
    assert page.evaluate(SMALL_TARGETS_JS) == []
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

    page.fill("#mfa-code", "000000")
    page.click("#mfa-form button[type=submit]")
    page.wait_for_load_state("load")
    assert "/login/mfa" in page.url
    assert page.get_by_role("alert").inner_text().strip()
    assert "access_token" not in {c["name"] for c in page.context.cookies()}

    page.fill("#mfa-code", pyotp.TOTP(secret).now())
    page.click("#mfa-form button[type=submit]")
    page.wait_for_load_state("load")
    assert page.url.rstrip("/").endswith("/profile")
    assert "access_token" in {c["name"] for c in page.context.cookies()}


def test_profile_sign_out_everywhere_at_375(phone_page, browser, base_url, throwaway):
    email, _ = throwaway(totp=False)
    page = phone_page
    _login_form(page, email, "/profile")
    assert page.url.rstrip("/").endswith("/profile")

    # A second device signed in as the same user.
    other = browser.new_context(base_url=base_url, service_workers="block")
    try:
        assert other.request.post(
            "/api/v1/auth/login", data={"email": email, "password": PASSWORD},
        ).ok
        assert other.request.get("/api/v1/auth/me").status == 200

        btn = page.locator("#sign-out-everywhere-btn")
        btn.scroll_into_view_if_needed()
        box = btn.bounding_box()
        assert box and box["height"] >= 43.5 and box["width"] >= 43.5
        btn.click()
        page.click("#confirm-ok")
        page.wait_for_url("**/login**")

        # Both this phone and the other device are signed out.
        page.goto("/profile", wait_until="domcontentloaded")
        assert "/login" in page.url
        assert other.request.get("/api/v1/auth/me").status == 401
    finally:
        other.close()
