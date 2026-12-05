"""WhatsApp number verification (security finding F-02).

- link codes: issue, hash at rest, expiry, single use, rate limit, brute force
- redeem from the webhook: success, wrong number, wrong / expired / reused
  code, another tenant's code
- the step-up gate on every bot data path, PDFs, photos, Contact the school
- staff replies to an unverified parent go out as the link-only template
- admin edit / profile edit clear verification; E.164 on admin edit
- Meta number-change system events
- the legacy migration rule (90-day inbound) and the 12-month expiry
- STOP still works for an unverified sender

Nothing reaches Meta: the webhook sees a fake service that records sends.
"""

from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy import text as sql_text
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db_context
from app.models import Tenant, User, WhatsAppInboundMessage
from app.models.user import Role
from app.models.whatsapp_link_code import WhatsAppLinkCode
from app.services import whatsapp_contact_flow
from app.services import whatsapp_verification as wa
from app.services.whatsapp_bot import handle_inbound_message
from app.services.whatsapp_menu_bot import (
    DocumentReply, ImageReply, ListReply, TextReply,
)
from app.services.whatsapp_service import WhatsAppConfig, WhatsAppService
from app.utils.security import create_access_token, hash_password
from tests.contact_fixtures import (  # noqa: F401  (fixtures)
    call, contact, cschool, fakes, school,
)

APP_SECRET = "meta-app-secret-for-wa-verify-tests"
WEBHOOK = "/api/v1/whatsapp/webhook"
NOW = datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Helpers + fixtures
# ---------------------------------------------------------------------------

def _phone() -> str:
    return "+2783" + str(uuid.uuid4().int)[:7]


def _digits(p: str) -> str:
    return "".join(ch for ch in p if ch.isdigit())


async def _make_parent(db: AsyncSession, *, phone: str | None = None, **kw) -> User:
    tid = uuid.uuid4()
    slug = f"waver-{tid.hex[:8]}"
    db.add(Tenant(
        id=tid, name=f"WA Verify {tid.hex[:6]}", slug=slug, email=f"a@{slug}.test",
        education_type="PRIMARY_SCHOOL", settings={"features": {"whatsapp_enabled": True}},
        is_active=True, onboarding_completed=True,
    ))
    await db.flush()
    phone = phone or _phone()
    user = User(
        id=uuid.uuid4(), tenant_id=tid, email=f"p-{tid.hex[:6]}@waver.test",
        password_hash=hash_password("x"), first_name="Thandi", last_name="Nkosi",
        role=Role.PARENT.value, is_active=True, phone=phone,
        whatsapp_phone=phone, whatsapp_opted_in=True, **kw,
    )
    db.add(user)
    await db.commit()
    return user


@pytest_asyncio.fixture
async def parents(db: AsyncSession):
    """Two parents, each on their own tenant, each with a WhatsApp number."""
    a = await _make_parent(db)
    b = await _make_parent(db)
    keys = [(u.tenant_id, u.whatsapp_phone) for u in (a, b)]
    try:
        yield SimpleNamespace(a=a, b=b)
    finally:
        # Drop anything a test left uncommitted (it would hold row locks
        # the cleanup session below waits on).
        await db.rollback()
        async with get_db_context() as s:
            for tid, phone in keys:
                await s.execute(sql_text(
                    "DELETE FROM whatsapp_inbound_messages WHERE tenant_id = :t "
                    "OR from_phone = :p OR from_phone = :p2"),
                    {"t": tid, "p": _digits(phone), "p2": phone})
                await s.execute(sql_text("DELETE FROM tenants WHERE id = :t"), {"t": tid})
            await s.commit()


async def _reload(user: User) -> User:
    async with get_db_context() as s:
        return await s.get(User, user.id)


class RecordingWhatsApp(WhatsAppService):
    """Real signature check + parser; sends are recorded, never made."""

    def __init__(self):
        super().__init__(WhatsAppConfig(
            phone_number_id="1555000", business_account_id="999",
            access_token="EAAG-test", verify_token="vt", app_secret=APP_SECRET,
        ))
        self.sent: list[tuple[str, str]] = []

    async def send_text_message(self, to_phone, body, preview_url=False):
        self.sent.append((to_phone, body))
        return {"messages": [{"id": "wamid.out"}]}


@pytest.fixture
def wa_svc():
    svc = RecordingWhatsApp()

    async def _get(_db):
        return svc

    with patch("app.api.v1.whatsapp.get_whatsapp_service_from_db", new=_get):
        yield svc


def _body(from_phone: str, message: dict) -> bytes:
    return json.dumps({
        "object": "whatsapp_business_account",
        "entry": [{"id": "waba", "changes": [{"field": "messages", "value": {
            "messaging_product": "whatsapp",
            "metadata": {"phone_number_id": "1555000"},
            "messages": [{"from": from_phone, "id": f"wamid.T{uuid.uuid4().hex}",
                          "timestamp": "1700000000", **message}],
        }}]}],
    }).encode()


async def _post(body: bytes) -> httpx.Response:
    from app.main import app

    sig = "sha256=" + hmac.new(APP_SECRET.encode(), body, hashlib.sha256).hexdigest()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver",
    ) as c:
        response = await c.post(WEBHOOK, content=body, headers={"X-Hub-Signature-256": sig})
    # The bot work is queued; without Redis it runs in this process.
    from app.jobs import drain_inline

    await drain_inline()
    return response


async def _send_text(from_phone: str, text: str) -> httpx.Response:
    return await _post(_body(_digits(from_phone), {"type": "text", "text": {"body": text}}))


# ---------------------------------------------------------------------------
# Codes
# ---------------------------------------------------------------------------

class TestIssueCode:
    async def test_six_digits_hashed_fifteen_minutes(self, db, parents):
        issued = await wa.issue_code(db, parents.a, parents.a.whatsapp_phone)
        await db.commit()
        assert len(issued.code) == 6 and issued.code.isdigit()
        assert issued.message == f"LINK CLASSUP {issued.code}"
        assert timedelta(minutes=14) < issued.expires_at - datetime.now(timezone.utc) <= timedelta(minutes=15)
        [row] = (await db.execute(select(WhatsAppLinkCode).where(
            WhatsAppLinkCode.user_id == parents.a.id))).scalars().all()
        # Only a keyed hash is stored — never the code itself.
        assert row.code_hash != issued.code and issued.code not in row.code_hash
        assert len(row.code_hash) == 64
        assert row.phone_digits == _digits(parents.a.whatsapp_phone)
        assert row.tenant_id == parents.a.tenant_id

    async def test_wa_link_uses_business_number(self, db, parents):
        with patch.object(wa, "business_number_digits", AsyncMock(return_value="27215550100")):
            issued = await wa.issue_code(db, parents.a, parents.a.whatsapp_phone)
        assert issued.wa_link == f"https://wa.me/27215550100?text=LINK%20CLASSUP%20{issued.code}"

    async def test_no_business_number_means_text_only(self, db, parents):
        with patch.object(wa, "business_number_digits", AsyncMock(return_value="")):
            issued = await wa.issue_code(db, parents.a, parents.a.whatsapp_phone)
        assert issued.wa_link is None

    async def test_rejects_non_e164(self, db, parents):
        with pytest.raises(wa.LinkCodeError) as e:
            await wa.issue_code(db, parents.a, "0712345678")
        assert e.value.status_code == 422

    async def test_rate_limit_five_per_hour(self, db, parents):
        for _ in range(wa.MAX_CODES_PER_HOUR):
            await wa.issue_code(db, parents.a, parents.a.whatsapp_phone)
        await db.commit()
        with pytest.raises(wa.LinkCodeError) as e:
            await wa.issue_code(db, parents.a, parents.a.whatsapp_phone)
        assert e.value.status_code == 429

    async def test_new_code_retires_the_old_one(self, db, parents):
        first = await wa.issue_code(db, parents.a, parents.a.whatsapp_phone)
        await wa.issue_code(db, parents.a, parents.a.whatsapp_phone)
        await db.commit()
        assert await wa.redeem(db, parents.a.whatsapp_phone, first.code) is None

    def test_parse_link_message(self):
        assert wa.parse_link_message("LINK CLASSUP 123456") == "123456"
        assert wa.parse_link_message("  link classup 123456 ") == "123456"
        assert wa.parse_link_message("Link  ClassUp\n123 456") == "123456"
        assert wa.parse_link_message("LINKCLASSUP123456") == "123456"
        assert wa.parse_link_message("please LINK CLASSUP 123456") is None
        assert wa.parse_link_message("LINK CLASSUP 12345") is None
        assert wa.parse_link_message("LINK CLASSUP 1234567") is None
        assert wa.parse_link_message("") is None


class TestRedeem:
    async def test_success_links_and_records_consent(self, db, parents):
        u = parents.a
        u.whatsapp_opted_in = False
        await db.commit()
        issued = await wa.issue_code(db, u, u.whatsapp_phone)
        await db.commit()
        linked = await wa.redeem(db, _digits(u.whatsapp_phone), issued.code)
        await db.commit()
        assert linked is not None and linked.id == u.id
        await db.refresh(u)
        assert u.whatsapp_verified_at is not None and u.whatsapp_opted_in is True
        assert u.whatsapp_phone == "+" + _digits(issued.phone)
        assert u.whatsapp_consent_source == "PARENT_VERIFIED"
        assert u.whatsapp_consent_version == wa.CONSENT_VERSION
        assert u.whatsapp_consent_at is not None
        assert wa.is_verified_for(u, _digits(u.whatsapp_phone))

    async def test_single_use(self, db, parents):
        issued = await wa.issue_code(db, parents.a, parents.a.whatsapp_phone)
        await db.commit()
        assert await wa.redeem(db, parents.a.whatsapp_phone, issued.code) is not None
        await db.commit()
        assert await wa.redeem(db, parents.a.whatsapp_phone, issued.code) is None

    async def test_expired(self, db, parents):
        issued = await wa.issue_code(db, parents.a, parents.a.whatsapp_phone)
        row = (await db.execute(select(WhatsAppLinkCode).where(
            WhatsAppLinkCode.user_id == parents.a.id))).scalar_one()
        row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await db.commit()
        assert await wa.redeem(db, parents.a.whatsapp_phone, issued.code) is None
        await db.refresh(parents.a)
        assert parents.a.whatsapp_verified_at is None

    async def test_wrong_number(self, db, parents):
        issued = await wa.issue_code(db, parents.a, parents.a.whatsapp_phone)
        await db.commit()
        assert await wa.redeem(db, _phone(), issued.code) is None
        await db.refresh(parents.a)
        assert parents.a.whatsapp_verified_at is None

    async def test_wrong_code_burns_after_five(self, db, parents):
        issued = await wa.issue_code(db, parents.a, parents.a.whatsapp_phone)
        await db.commit()
        wrong = f"{(int(issued.code) + 1) % 1_000_000:06d}"
        for _ in range(wa.MAX_FAILED_ATTEMPTS):
            assert await wa.redeem(db, parents.a.whatsapp_phone, wrong) is None
            await db.commit()
        # The right code no longer works: guessing is capped.
        assert await wa.redeem(db, parents.a.whatsapp_phone, issued.code) is None

    async def test_another_tenants_code_does_not_link(self, db, parents):
        """B's code (for B's number) sent from A's number links nobody."""
        b_code = await wa.issue_code(db, parents.b, parents.b.whatsapp_phone)
        await wa.issue_code(db, parents.a, parents.a.whatsapp_phone)
        await db.commit()
        assert await wa.redeem(db, parents.a.whatsapp_phone, b_code.code) is None
        await db.commit()
        for u in (parents.a, parents.b):
            await db.refresh(u)
            assert u.whatsapp_verified_at is None

    async def test_shared_number_links_only_the_code_owner(self, db, parents):
        """Same number on two tenants: the code links only its own user."""
        parents.b.whatsapp_phone = parents.a.whatsapp_phone
        await db.commit()
        a_code = await wa.issue_code(db, parents.a, parents.a.whatsapp_phone)
        await wa.issue_code(db, parents.b, parents.b.whatsapp_phone)
        await db.commit()
        linked = await wa.redeem(db, parents.a.whatsapp_phone, a_code.code)
        await db.commit()
        assert linked.id == parents.a.id
        await db.refresh(parents.b)
        assert parents.b.whatsapp_verified_at is None

    async def test_inactive_user_not_linked(self, db, parents):
        issued = await wa.issue_code(db, parents.a, parents.a.whatsapp_phone)
        parents.a.is_active = False
        await db.commit()
        assert await wa.redeem(db, parents.a.whatsapp_phone, issued.code) is None


# ---------------------------------------------------------------------------
# Webhook
# ---------------------------------------------------------------------------

class TestWebhookLink:
    async def test_link_success(self, db, parents, wa_svc):
        issued = await wa.issue_code(db, parents.a, parents.a.whatsapp_phone)
        await db.commit()
        r = await _send_text(parents.a.whatsapp_phone, f"link classup {issued.code}")
        assert r.status_code == 200
        u = await _reload(parents.a)
        assert u.whatsapp_verified_at is not None
        assert wa_svc.sent == [(_digits(u.whatsapp_phone), "✅ WhatsApp connected to your ClassUp account.")]
        # The code isn't kept in the inbound log.
        async with get_db_context() as s:
            texts = (await s.execute(select(WhatsAppInboundMessage.text).where(
                WhatsAppInboundMessage.matched_user_id == u.id))).scalars().all()
        assert texts == ["LINK CLASSUP ******"]

    async def test_wrong_number_neutral_reply(self, db, parents, wa_svc):
        issued = await wa.issue_code(db, parents.a, parents.a.whatsapp_phone)
        await db.commit()
        other = parents.b.whatsapp_phone
        await _send_text(other, f"LINK CLASSUP {issued.code}")
        assert (await _reload(parents.a)).whatsapp_verified_at is None
        assert (await _reload(parents.b)).whatsapp_verified_at is None
        [(to, body)] = wa_svc.sent
        assert body == "That code didn't work — get a new one in the ClassUp app."
        assert "Thandi" not in body

    async def test_wrong_code_neutral_reply(self, db, parents, wa_svc):
        await wa.issue_code(db, parents.a, parents.a.whatsapp_phone)
        await db.commit()
        await _send_text(parents.a.whatsapp_phone, "LINK CLASSUP 000000")
        assert (await _reload(parents.a)).whatsapp_verified_at is None
        assert wa_svc.sent[-1][1] == wa.LINK_FAIL_TEXT

    async def test_unregistered_number_is_told_so(self, db, parents, wa_svc):
        # The code was issued for the number on the profile; the parent
        # messages from a different number ClassUp has never seen.
        issued = await wa.issue_code(db, parents.a, parents.a.whatsapp_phone)
        await db.commit()
        await _send_text("+263719000555", f"LINK CLASSUP {issued.code}")
        assert (await _reload(parents.a)).whatsapp_verified_at is None
        [(to, body)] = wa_svc.sent
        assert to == "263719000555"
        assert body == wa.LINK_UNKNOWN_NUMBER_TEXT
        assert "isn't registered on ClassUp" in body
        assert "Thandi" not in body

    async def test_link_fail_text_known_vs_unknown(self, db, parents):
        assert await wa.link_fail_text(db, "+263719000555") == wa.LINK_UNKNOWN_NUMBER_TEXT
        # A number on an account, even with no code, is not "unregistered".
        assert await wa.link_fail_text(db, parents.b.whatsapp_phone) == wa.LINK_FAIL_TEXT
        # A number with an open code is not "unregistered" either.
        await wa.issue_code(db, parents.a, "+263719000777")
        await db.flush()
        assert await wa.link_fail_text(db, "+263719000777") == wa.LINK_FAIL_TEXT

    async def test_reused_code_via_webhook(self, db, parents, wa_svc):
        issued = await wa.issue_code(db, parents.a, parents.a.whatsapp_phone)
        await db.commit()
        await _send_text(parents.a.whatsapp_phone, f"LINK CLASSUP {issued.code}")
        await _send_text(parents.a.whatsapp_phone, f"LINK CLASSUP {issued.code}")
        assert [b for _, b in wa_svc.sent] == [wa.LINK_OK_TEXT, wa.LINK_FAIL_TEXT]

    async def test_stop_works_unverified(self, db, parents, wa_svc):
        assert parents.a.whatsapp_verified_at is None
        await _send_text(parents.a.whatsapp_phone, "STOP")
        assert (await _reload(parents.a)).whatsapp_opted_in is False


class TestNumberChange:
    @pytest.mark.parametrize("kind", ["user_changed_number", "customer_changed_number",
                                      "customer_identity_changed"])
    async def test_system_event_ends_link(self, db, parents, wa_svc, kind):
        u = parents.a
        u.whatsapp_verified_at = datetime.now(timezone.utc)
        await db.commit()
        body = _body(_digits(u.whatsapp_phone), {"type": "system", "system": {
            "body": "User changed number", "type": kind, "new_wa_id": "27830000000"}})
        r = await _post(body)
        assert r.status_code == 200
        u = await _reload(u)
        assert u.whatsapp_verified_at is None and u.whatsapp_opted_in is False
        assert wa_svc.sent == []  # never answered, never sent to the bot

    def test_parser_surfaces_system_messages(self):
        svc = RecordingWhatsApp()
        [m] = svc.parse_webhook_message(json.loads(_body("2783111", {
            "type": "system", "system": {"type": "user_changed_number", "new_wa_id": "2783222"}})))
        assert m["message_type"] == "system"
        assert m["system"] == {"type": "user_changed_number", "new_wa_id": "2783222"}

    async def test_number_change_log_is_masked(self, db, parents, wa_svc, caplog):
        import logging
        caplog.set_level(logging.INFO)
        u = parents.a
        await _post(_body(_digits(u.whatsapp_phone), {"type": "system", "system": {
            "type": "user_changed_number"}}))
        lines = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("app."))
        assert "user_changed_number" in lines
        assert _digits(u.whatsapp_phone) not in lines


# ---------------------------------------------------------------------------
# The step-up gate
# ---------------------------------------------------------------------------

async def _say(db, user, text="", button=None):
    tenant = await db.get(Tenant, user.tenant_id)
    user = await db.get(User, user.id)
    return await handle_inbound_message(
        db=db, tenant=tenant, user=user, from_phone=user.whatsapp_phone,
        text=text, interactive_id=button,
    )


@pytest.fixture(autouse=True)
def _fresh_contact_sessions():
    whatsapp_contact_flow._store = None
    yield
    whatsapp_contact_flow._store = None


class TestStepUpGate:
    @pytest_asyncio.fixture
    async def unverified(self, db, cschool):
        nia = await db.get(User, cschool["nia"].id)
        nia.whatsapp_verified_at = None
        await db.commit()
        return cschool

    def _buttons(self, cs) -> list[tuple[str, str | None]]:
        zoe = cs["zoe"].id
        return [
            ("hi", None),                                # main menu (greets by name)
            ("", "menu:balance"), ("", "menu:attendance"), ("", "menu:reports"),
            ("", "menu:teacher"), ("", "menu:announcements"), ("", "menu:help"),
            ("", f"pick:balance:{zoe}"), ("", f"pick:attendance:{zoe}"),
            ("", f"pick:reports:{zoe}"), ("", f"pick:teacher:{zoe}"),
            ("", "menu:contact"), ("", "contact:topic:ABSENCE"), ("", "contact:send"),
            ("", f"reply:{uuid.uuid4()}"),
            ("what is my balance?", None), ("send me the report card PDF", None),
            ("show me photos", None),
        ]

    async def test_every_path_gets_the_connect_prompt(self, db, unverified):
        nia = unverified["nia"]
        for text, button in self._buttons(unverified):
            _, reply = await _say(db, nia, text=text, button=button)
            assert isinstance(reply, TextReply), (text, button, reply)
            assert reply.body == (
                "To keep your children's information safe, connect this number in "
                "the ClassUp app first: Profile → WhatsApp → Connect."
            )
            assert "Nia" not in reply.body and "Zoe" not in reply.body

    @pytest.mark.parametrize("ai", [False, True])
    async def test_no_handler_runs_for_unverified(self, db, unverified, ai):
        """Menu, AI (balances, PDFs, photos) and Contact the school are
        never reached — not even to build a DocumentReply or ImageReply."""
        tenant = await db.get(Tenant, unverified["tenant"].id)
        if ai:
            tenant.settings = {**tenant.settings, "features": {
                **tenant.settings["features"], "whatsapp_ai_enabled": True}}
            await db.commit()
        doc = DocumentReply(file_bytes=b"%PDF", mime_type="application/pdf", filename="r.pdf")
        img = ImageReply(image_bytes=b"x", mime_type="image/jpeg")
        menu = AsyncMock(return_value=doc)
        ai_handler = AsyncMock(return_value=img)
        contact_flow = AsyncMock(return_value=TextReply(body="contact"))
        with patch("app.services.whatsapp_menu_bot.handle_menu_message", new=menu), \
             patch("app.services.whatsapp_ai_bot.handle_ai_message", new=ai_handler), \
             patch("app.services.whatsapp_contact_flow.handle", new=contact_flow):
            for text, button in self._buttons(unverified):
                _, reply = await _say(db, unverified["nia"], text=text, button=button)
                assert reply.body == wa.CONNECT_PROMPT_TEXT
        menu.assert_not_awaited()
        ai_handler.assert_not_awaited()
        contact_flow.assert_not_awaited()

    async def test_verified_parent_is_served(self, db, cschool):
        _, reply = await _say(db, cschool["nia"], text="hi")
        assert isinstance(reply, ListReply)

    async def test_other_number_than_verified_is_gated(self, db, cschool):
        nia = await db.get(User, cschool["nia"].id)
        tenant = await db.get(Tenant, nia.tenant_id)
        _, reply = await handle_inbound_message(
            db=db, tenant=tenant, user=nia, from_phone="27830000001",
            text="hi", interactive_id=None,
        )
        assert reply.body == wa.CONNECT_PROMPT_TEXT

    async def test_verification_older_than_a_year_is_gated(self, db, cschool):
        nia = await db.get(User, cschool["nia"].id)
        nia.whatsapp_verified_at = datetime.now(timezone.utc) - timedelta(days=366)
        await db.commit()
        _, reply = await _say(db, nia, text="hi")
        assert reply.body == wa.CONNECT_PROMPT_TEXT
        assert wa.verification_status(nia) is wa.Status.NEEDS_RECONNECT

    async def test_stop_and_start_work_unverified(self, db, unverified):
        nia = unverified["nia"]
        _, reply = await _say(db, nia, text="STOP")
        assert "unsubscribed" in reply.body
        assert (await db.get(User, nia.id)).whatsapp_opted_in is False
        _, reply = await _say(db, nia, text="START")
        assert "subscribed" in reply.body


class TestTwelveMonths:
    def _u(self, days_ago, phone="+27831234567"):
        return SimpleNamespace(
            whatsapp_phone=phone,
            whatsapp_verified_at=datetime.now(timezone.utc) - timedelta(days=days_ago),
        )

    def test_within_a_year(self):
        assert wa.is_verified_for(self._u(364), "27831234567")
        assert wa.verification_status(self._u(364)) is wa.Status.CONNECTED

    def test_older_than_a_year(self):
        assert not wa.is_verified_for(self._u(366))
        assert wa.verification_status(self._u(366)) is wa.Status.NEEDS_RECONNECT

    def test_missing_fields_fail_closed(self):
        assert not wa.is_verified_for(SimpleNamespace())
        assert not wa.is_verified_for(None)
        assert wa.verification_status(SimpleNamespace()) is wa.Status.NOT_CONNECTED


# ---------------------------------------------------------------------------
# Staff replies to an unverified parent
# ---------------------------------------------------------------------------

async def _inbound(db, user, hours_ago: float):
    db.add(WhatsAppInboundMessage(
        id=uuid.uuid4(), tenant_id=user.tenant_id, matched_user_id=user.id,
        from_phone=user.whatsapp_phone, message_type="text", text="hi",
        meta_message_id=f"wamid.{uuid.uuid4().hex}",
        created_at=datetime.now(timezone.utc) - timedelta(hours=hours_ago),
    ))
    await db.commit()


class TestStaffReply:
    async def _reply(self, cs) -> str:
        r = await contact(cs["parent"], student=cs["leo"], body="Leo is sick")
        tid = r.json()["data"]["id"]
        cs["fakes"].wa.calls.clear()
        rr = await call(cs["teacher"], "POST", f"/api/v1/messages/thread/{tid}/reply",
                        json={"body": "Private details about Leo"})
        assert rr.status_code == 200, rr.text
        return tid

    async def test_unverified_inside_window_gets_template_only(self, db, cschool):
        pam = await db.get(User, cschool["parent"].id)
        pam.whatsapp_verified_at = None
        await db.commit()
        await _inbound(db, pam, hours_ago=1)
        await self._reply(cschool)
        assert cschool["fakes"].wa.kinds() == ["template"]
        sent = repr(cschool["fakes"].wa.calls)
        assert "Private details" not in sent

    async def test_verified_inside_window_gets_full_text(self, db, cschool):
        await _inbound(db, cschool["parent"], hours_ago=1)
        await self._reply(cschool)
        assert cschool["fakes"].wa.kinds() == ["buttons"]


# ---------------------------------------------------------------------------
# Admin and profile edits
# ---------------------------------------------------------------------------

def _cookie(user) -> dict:
    return {"access_token": create_access_token(
        user.id, user.tenant_id, user.role, f"{user.first_name} {user.last_name}")}


async def _api(user, method, path, **kw) -> httpx.Response:
    from app.main import app

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        cookies=_cookie(user),
    ) as c:
        return await c.request(method, path, **kw)


class TestEdits:
    async def test_admin_change_clears_verification(self, db, cschool):
        pam = await db.get(User, cschool["parent"].id)
        r = await call(cschool["admin"], "PATCH", f"/api/v1/users/parents/{pam.id}",
                       json={"whatsapp_phone": "+27831112222"})
        assert r.status_code == 200 and r.json()["status"] == "success", r.text
        assert r.json()["data"]["whatsapp_verified"] is False
        await db.refresh(pam)
        assert pam.whatsapp_verified_at is None
        assert pam.whatsapp_consent_source == "ADMIN_ENTERED"

    async def test_admin_same_number_keeps_verification(self, db, cschool):
        pam = await db.get(User, cschool["parent"].id)
        r = await call(cschool["admin"], "PATCH", f"/api/v1/users/parents/{pam.id}",
                       json={"whatsapp_phone": "+" + _digits(pam.whatsapp_phone),
                             "first_name": "Pamela"})
        assert r.json()["data"]["whatsapp_verified"] is True
        await db.refresh(pam)
        assert pam.whatsapp_verified_at is not None

    async def test_admin_cannot_mark_verified(self, db, cschool):
        pam = await db.get(User, cschool["parent"].id)
        pam.whatsapp_verified_at = None
        await db.commit()
        r = await call(cschool["admin"], "PATCH", f"/api/v1/users/parents/{pam.id}",
                       json={"whatsapp_verified_at": datetime.now(timezone.utc).isoformat(),
                             "whatsapp_opted_in": True})
        assert r.status_code == 200
        await db.refresh(pam)
        assert pam.whatsapp_verified_at is None

    @pytest.mark.parametrize("bad", ["0712345678", "27712345678", "+0712345678", "phone"])
    async def test_admin_edit_requires_e164(self, db, cschool, bad):
        pam = await db.get(User, cschool["parent"].id)
        before = pam.whatsapp_phone
        r = await call(cschool["admin"], "PATCH", f"/api/v1/users/parents/{pam.id}",
                       json={"whatsapp_phone": bad})
        assert r.status_code == 422
        await db.refresh(pam)
        assert pam.whatsapp_phone == before

    async def test_admin_edit_empty_still_clears(self, db, cschool):
        pam = await db.get(User, cschool["parent"].id)
        r = await call(cschool["admin"], "PATCH", f"/api/v1/users/parents/{pam.id}",
                       json={"whatsapp_phone": ""})
        assert r.status_code == 200
        await db.refresh(pam)
        assert pam.whatsapp_phone is None and pam.whatsapp_verified_at is None

    async def test_enrolment_capture_is_admin_entered(self):
        user = User(whatsapp_phone=None, whatsapp_verified_at=NOW)
        wa.admin_set_whatsapp_phone(user, "+27831234567")
        assert user.whatsapp_verified_at is None
        assert user.whatsapp_consent_source == "ADMIN_ENTERED"

    async def test_profile_change_clears_verification(self, db, cschool):
        pam = cschool["parent"]
        r = await call(pam, "PUT", "/api/v1/auth/me", json={"whatsapp_phone": "+27839998888"})
        assert r.status_code == 200, r.text
        assert r.json()["data"]["whatsapp_verified_at"] is None
        u = await _reload(pam)
        assert u.whatsapp_verified_at is None and u.whatsapp_phone == "+27839998888"

    async def test_profile_save_same_number_keeps_verification(self, db, cschool):
        pam = cschool["parent"]
        same = "+" + _digits((await _reload(pam)).whatsapp_phone)
        r = await call(pam, "PUT", "/api/v1/auth/me", json={"whatsapp_phone": same})
        assert r.status_code == 200
        assert (await _reload(pam)).whatsapp_verified_at is not None


# ---------------------------------------------------------------------------
# Profile API
# ---------------------------------------------------------------------------

class TestProfileApi:
    async def test_status_code_and_disconnect(self, db, cschool):
        nia = cschool["nia"]
        r = await call(nia, "GET", "/api/v1/profile/whatsapp")
        assert r.status_code == 200
        d = r.json()["data"]
        assert d["connected"] is True and d["status"] == "connected"
        r = await call(nia, "POST", "/api/v1/profile/whatsapp/disconnect")
        assert r.json()["data"]["connected"] is False
        u = await _reload(nia)
        assert u.whatsapp_opted_in is False and u.whatsapp_verified_at is None

    async def test_code_endpoint(self, db, cschool):
        nia = cschool["nia"]
        r = await call(nia, "POST", "/api/v1/profile/whatsapp/code",
                       json={"phone": "+27834445555"})
        assert r.status_code == 200, r.text
        d = r.json()["data"]
        assert d["message"] == f"LINK CLASSUP {d['code']}" and d["phone"] == "+27834445555"

    async def test_code_endpoint_rejects_local_number(self, db, cschool):
        r = await call(cschool["nia"], "POST", "/api/v1/profile/whatsapp/code",
                       json={"phone": "0834445555"})
        assert r.status_code == 422

    async def test_code_refused_when_school_has_no_whatsapp(self, db, cschool):
        tenant = await db.get(Tenant, cschool["tenant"].id)
        tenant.settings = {**tenant.settings, "features": {
            **tenant.settings["features"], "whatsapp_enabled": False}}
        await db.commit()
        r = await call(cschool["nia"], "POST", "/api/v1/profile/whatsapp/code",
                       json={"phone": "+27834445555"})
        assert r.status_code == 409

    async def test_rate_limit_via_api(self, db, cschool):
        nia = cschool["nia"]
        codes = []
        for _ in range(wa.MAX_CODES_PER_HOUR):
            r = await call(nia, "POST", "/api/v1/profile/whatsapp/code", json={"phone": "+27834445555"})
            codes.append(r.status_code)
        r = await call(nia, "POST", "/api/v1/profile/whatsapp/code", json={"phone": "+27834445555"})
        assert codes == [200] * wa.MAX_CODES_PER_HOUR and r.status_code == 429

    async def test_requires_login(self):
        r = await call(None, "GET", "/api/v1/profile/whatsapp")
        assert r.status_code in (401, 403)

    async def test_profile_page_renders_whatsapp_section(self, db, cschool):
        r = await call(cschool["nia"], "GET", "/profile")
        assert r.status_code == 200
        assert 'id="whatsapp-section"' in r.text and "Connected ✓" in r.text
        nia = await db.get(User, cschool["nia"].id)
        nia.whatsapp_verified_at = None
        await db.commit()
        r = await call(cschool["nia"], "GET", "/profile")
        assert "Not connected" in r.text and 'id="wa-connect"' in r.text

    async def test_profile_requires_auth_keeps_next(self):
        r = await call(None, "GET", "/profile")
        assert r.status_code == 302 and r.headers["location"] == "/login?next=/profile"

    async def test_dashboard_prompt_only_when_unverified(self, db, cschool):
        r = await call(cschool["nia"], "GET", "/dashboard")
        assert 'id="wa-connect-prompt"' not in r.text
        nia = await db.get(User, cschool["nia"].id)
        nia.whatsapp_verified_at = None
        await db.commit()
        r = await call(cschool["nia"], "GET", "/dashboard")
        assert 'id="wa-connect-prompt"' in r.text

    async def test_admin_parent_views_show_status(self, db, cschool):
        r = await call(cschool["admin"], "GET", f"/parents/{cschool['nia'].id}")
        assert r.status_code == 200
        assert "WhatsApp: verified" in r.text
        r = await call(cschool["admin"], "GET", "/parents")
        assert "Verified" in r.text


# ---------------------------------------------------------------------------
# Legacy migration rule
# ---------------------------------------------------------------------------

def _legacy_sql() -> str:
    path = Path(__file__).resolve().parents[2] / "alembic" / "versions" / \
        "20261130_000001_whatsapp_verification.py"
    spec = importlib.util.spec_from_file_location("wa_verify_migration", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.revision == "20261130_000001"
    return mod.LEGACY_VERIFY_SQL


class TestLegacyRule:
    async def test_only_recent_inbound_from_exact_number(self, db: AsyncSession):
        recent = await _make_parent(db)
        stale = await _make_parent(db)
        other_number = await _make_parent(db)
        system_only = await _make_parent(db)
        never = await _make_parent(db)
        users = [recent, stale, other_number, system_only, never]
        tenant_ids = [u.tenant_id for u in users]
        now = datetime.now(timezone.utc)
        rows = [
            (recent, _digits(recent.whatsapp_phone), "text", now - timedelta(days=10)),
            (recent, _digits(recent.whatsapp_phone), "text", now - timedelta(days=40)),
            (stale, _digits(stale.whatsapp_phone), "text", now - timedelta(days=91)),
            (other_number, "27830000009", "text", now - timedelta(days=1)),
            (system_only, _digits(system_only.whatsapp_phone), "system", now - timedelta(days=1)),
        ]
        for u, phone, kind, at in rows:
            db.add(WhatsAppInboundMessage(
                id=uuid.uuid4(), tenant_id=u.tenant_id, matched_user_id=u.id, from_phone=phone,
                message_type=kind, text="hi", meta_message_id=f"wamid.{uuid.uuid4().hex}",
                created_at=at,
            ))
        await db.commit()
        try:
            await db.execute(sql_text(_legacy_sql()))
            got = {}
            for u in users:
                await db.refresh(u)
                got[u.id] = (u.whatsapp_verified_at, u.whatsapp_consent_source)
            # Rolled back below: the statement touched only this session.
            assert got[recent.id][1] == "LEGACY"
            assert abs((got[recent.id][0] - (now - timedelta(days=10))).total_seconds()) < 1
            for u in (stale, other_number, system_only, never):
                assert got[u.id] == (None, None), u
        finally:
            await db.rollback()
            async with get_db_context() as s:
                for tid in tenant_ids:
                    await s.execute(delete(WhatsAppInboundMessage).where(
                        WhatsAppInboundMessage.tenant_id == tid))
                    await s.execute(delete(Tenant).where(Tenant.id == tid))
                await s.commit()
