"""Profile → WhatsApp → Connect at 375px (F-02), end to end.

Builds its own school (WhatsApp on, active plan) and parent so the demo
school is never touched, then: open /profile on a phone, request a code,
send "LINK CLASSUP <code>" to the server's webhook signed with the Meta
app secret, and watch the page flip to Connected; then Disconnect.

Needs the server under test to have WhatsApp configured (e.g. started
with WHATSAPP_PHONE_NUMBER_ID / WHATSAPP_ACCESS_TOKEN /
WHATSAPP_VERIFY_TOKEN / WHATSAPP_APP_SECRET set) and the same
WHATSAPP_APP_SECRET in this process's environment; skips otherwise.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest

from tests.test_responsive.conftest import MOBILE_BREAKPOINT
from tests.test_responsive.test_tap_targets import SMALL_TARGETS_JS

pytestmark = pytest.mark.e2e

PHONE = (375, 812)
PASSWORD = "Connect-e2e-pass-1"
OVERFLOW_JS = "() => ({sw: document.documentElement.scrollWidth, iw: window.innerWidth})"


def _db(fn):
    """Run ``fn(session)`` on a fresh engine in its own thread + loop (the
    test thread may already have an event loop running)."""
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, _run_db(fn)).result()


async def _run_db(fn):
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    from app.config import get_settings

    engine = create_async_engine(get_settings().database_url, poolclass=NullPool)
    try:
        async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as s:
            return await fn(s)
    finally:
        await engine.dispose()


def _setup() -> dict:
    from app.models import Tenant, User
    from app.models.subscription import SubscriptionPlan, TenantSubscription
    from app.models.user import Role
    from app.utils.security import hash_password

    tid, plan_id, uid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    phone = "+2783" + str(uuid.uuid4().int)[:7]
    email = f"wa-e2e-{tid.hex[:8]}@wa-e2e.classup.example.com"

    async def go(s):
        s.add(Tenant(
            id=tid, name=f"WA Connect {tid.hex[:6]}", slug=f"wa-e2e-{tid.hex[:8]}",
            email=f"admin-{tid.hex[:6]}@wa-e2e.classup.example.com", education_type="PRIMARY_SCHOOL",
            settings={"features": {"whatsapp_enabled": True, "messaging": True}},
            is_active=True, onboarding_completed=True,
        ))
        s.add(SubscriptionPlan(
            id=plan_id, name=f"WA e2e {tid.hex[:6]}", price_monthly=Decimal("1.00"),
            trial_days=0, is_active=False, features={"whatsapp_enabled": True, "messaging": True},
        ))
        await s.flush()
        s.add(TenantSubscription(
            id=uuid.uuid4(), tenant_id=tid, plan_id=plan_id, status="ACTIVE",
            current_period_start=date.today(), current_period_end=date.today() + timedelta(days=30),
        ))
        s.add(User(
            id=uid, tenant_id=tid, email=email, password_hash=hash_password(PASSWORD),
            first_name="Connie", last_name="Connect", role=Role.PARENT.value,
            is_active=True, language="en", phone=phone,
        ))
        await s.commit()

    _db(go)
    return {"tenant_id": tid, "plan_id": plan_id, "user_id": uid, "email": email, "phone": phone}


def _teardown(ctx: dict) -> None:
    from sqlalchemy import text

    async def go(s):
        await s.execute(text("DELETE FROM whatsapp_inbound_messages WHERE tenant_id = :t "
                             "OR from_phone = :p"),
                        {"t": ctx["tenant_id"], "p": ctx["phone"].lstrip("+")})
        await s.execute(text("DELETE FROM whatsapp_outbound_messages WHERE tenant_id = :t "
                             "OR to_phone = :p"),
                        {"t": ctx["tenant_id"], "p": ctx["phone"].lstrip("+")})
        await s.execute(text("DELETE FROM tenants WHERE id = :t"), {"t": ctx["tenant_id"]})
        await s.execute(text("DELETE FROM subscription_plans WHERE id = :p"), {"p": ctx["plan_id"]})
        await s.commit()

    _db(go)


@pytest.fixture
def connect_parent():
    ctx = _setup()
    try:
        yield ctx
    finally:
        _teardown(ctx)


def _signed_link(phone_digits: str, text: str, secret: str,
                 phone_number_id: str) -> tuple[bytes, str]:
    body = json.dumps({
        "object": "whatsapp_business_account",
        "entry": [{"id": "waba", "changes": [{"field": "messages", "value": {
            "messaging_product": "whatsapp",
            # The webhook ignores messages to any other business number.
            "metadata": {"phone_number_id": phone_number_id},
            "messages": [{"from": phone_digits, "id": f"wamid.E2E{uuid.uuid4().hex}",
                          "timestamp": "1700000000", "type": "text", "text": {"body": text}}],
        }}]}],
    }).encode()
    return body, "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def test_profile_connect_whatsapp_375(browser, base_url, connect_parent):
    w, h = PHONE
    ctx = browser.new_context(
        base_url=base_url, viewport={"width": w, "height": h},
        is_mobile=w < MOBILE_BREAKPOINT, has_touch=w < MOBILE_BREAKPOINT,
        service_workers="block",
    )
    try:
        resp = ctx.request.post("/api/v1/auth/login",
                                data={"email": connect_parent["email"], "password": PASSWORD})
        assert resp.ok, resp.text()
        status = ctx.request.get("/api/v1/profile/whatsapp").json()["data"]
        if not status["available"]:
            pytest.skip("WhatsApp is not configured on the server under test")

        page = ctx.new_page()
        page.goto("/profile", wait_until="networkidle")
        section = page.locator("#whatsapp-section")
        assert section.is_visible()
        assert "Not connected" in section.inner_text()
        assert page.evaluate(SMALL_TARGETS_JS) == []
        m = page.evaluate(OVERFLOW_JS)
        assert m["sw"] <= m["iw"] + 1, m

        # The number field is prefilled from the phone on file.
        assert page.input_value("#wa-phone") == connect_parent["phone"]
        page.click("#wa-get-code")
        page.wait_for_selector("#wa-code-panel:not(.hidden)")
        message = page.inner_text("#wa-code-text").strip()
        assert message.startswith("LINK CLASSUP ") and len(message.split()[-1]) == 6
        assert page.evaluate(SMALL_TARGETS_JS) == []
        m = page.evaluate(OVERFLOW_JS)
        assert m["sw"] <= m["iw"] + 1, m

        secret = os.environ.get("WHATSAPP_APP_SECRET") or os.environ.get("CLASSUP_E2E_WA_APP_SECRET")
        if not secret:
            pytest.skip("WHATSAPP_APP_SECRET not set for this process; can't sign the webhook")
        number_id = (os.environ.get("WHATSAPP_PHONE_NUMBER_ID")
                     or os.environ.get("CLASSUP_E2E_WA_PHONE_NUMBER_ID"))
        if not number_id:
            pytest.skip("WHATSAPP_PHONE_NUMBER_ID not set for this process; can't address the webhook")
        body, sig = _signed_link(connect_parent["phone"].lstrip("+"), message.lower(),
                                 secret, number_id)
        r = ctx.request.post("/api/v1/whatsapp/webhook", data=body,
                             headers={"Content-Type": "application/json",
                                      "X-Hub-Signature-256": sig})
        assert r.status == 200, r.text()

        # The page polls the status endpoint and reloads once connected.
        page.wait_for_selector("#wa-connected", timeout=20000)
        assert "Connected ✓" in page.inner_text("#whatsapp-section")
        assert page.evaluate(SMALL_TARGETS_JS) == []

        # Disconnect via the in-app confirm dialog (no native dialogs).
        page.click("#wa-disconnect-btn")
        page.click("#confirm-ok")
        page.wait_for_selector("#wa-connect:not(.hidden)", timeout=10000)
        assert "Not connected" in page.inner_text("#whatsapp-section")
        final = ctx.request.get("/api/v1/profile/whatsapp").json()["data"]
        assert final["connected"] is False and final["opted_in"] is False
    finally:
        ctx.close()
