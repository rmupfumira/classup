"""Parent portal native-app redesign (docs/parent-portal-mobile-redesign.md).

Covers:

* the WhatsApp assistant invite rules (``app/services/parent_assistant``):
  hidden without school WhatsApp, chat / paused / connect / reconnect
  states, no ``wa.me`` link without a business number, no personal data
  in the link;
* the parent messaging presentation helpers (times, day separators,
  Sent / Seen receipt);
* rendered pages: parents get the app layer (body class, Messages tab,
  thread list, full-screen chat, invite placements) and staff pages keep
  their existing markup.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import unquote
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Tenant, User
from app.services import parent_assistant as pa
from app.services import whatsapp_verification as wa_verify
from app.web import _parent_messages as pm
from tests.contact_fixtures import (  # noqa: F401  (fixtures)
    call, contact, cschool, fakes, school,
)

BUSINESS = "27820001111"
UTC = ZoneInfo("UTC")


# ---------------------------------------------------------------------------
# wa.me link
# ---------------------------------------------------------------------------

class TestWaMeLink:
    def test_digits_only_and_encoded_greeting(self):
        link = pa.wa_me_link("+27 82 000 1111", pa.GREETING)
        assert link.startswith(f"https://wa.me/{BUSINESS}?text=")
        assert unquote(link.split("?text=", 1)[1]) == pa.GREETING
        assert " " not in link

    def test_no_number_no_link(self):
        assert pa.wa_me_link("", pa.GREETING) is None
        assert pa.wa_me_link(None, pa.GREETING) is None

    def test_greeting_is_generic(self):
        # No placeholders: nothing personal can be interpolated into the URL.
        assert "{" not in pa.GREETING and "@" not in pa.GREETING
        assert pa.RESUME_TEXT == "START"


# ---------------------------------------------------------------------------
# Invite states (service, with the gates mocked)
# ---------------------------------------------------------------------------

def _parent(**kw):
    base = dict(id=uuid.uuid4(), tenant_id=uuid.uuid4(), role="PARENT",
                whatsapp_phone="+27831234567", whatsapp_opted_in=True,
                whatsapp_verified_at=datetime.now(timezone.utc),
                email="pam@example.com", first_name="Pam")
    base.update(kw)
    return SimpleNamespace(**base)


class _FakeDb:
    def __init__(self, tenant):
        self._tenant = tenant

    async def get(self, model, _id):
        return self._tenant


def _patched(available=True, business=BUSINESS, ai=False):
    return (
        patch.object(wa_verify, "whatsapp_available", AsyncMock(return_value=available)),
        patch.object(wa_verify, "business_number_digits", AsyncMock(return_value=business)),
        patch.object(pa, "_bot_is_ai", AsyncMock(return_value=ai)),
    )


async def _invite(user, **kw):
    tenant = SimpleNamespace(id=user.tenant_id, name="Lions School", settings={})
    p1, p2, p3 = _patched(**kw)
    with p1, p2, p3:
        return await pa.whatsapp_assistant_invite(_FakeDb(tenant), user)


class TestInviteStates:
    async def test_staff_never_get_an_invite(self):
        assert await _invite(_parent(role="TEACHER")) is None
        assert await _invite(_parent(role="SCHOOL_ADMIN")) is None

    async def test_hidden_when_school_has_no_whatsapp(self):
        assert await _invite(_parent(), available=False) is None

    async def test_connected_parent_gets_chat_link(self):
        user = _parent()
        inv = await _invite(user)
        assert inv["state"] == "chat"
        assert inv["wa_link"] == pa.wa_me_link(BUSINESS, pa.GREETING)
        # Nothing about the parent in the URL.
        for secret in (user.whatsapp_phone, "831234567", user.email, user.first_name, str(user.id)):
            assert secret not in unquote(inv["wa_link"])

    async def test_connected_without_business_number_shows_nothing(self):
        assert await _invite(_parent(), business="") is None

    async def test_stop_means_paused_with_start_text(self):
        inv = await _invite(_parent(whatsapp_opted_in=False))
        assert inv["state"] == "paused"
        assert unquote(inv["wa_link"]).endswith("?text=START")

    async def test_unverified_gets_connect_path_not_wa_me(self):
        inv = await _invite(_parent(whatsapp_verified_at=None))
        assert inv["state"] == "connect"
        assert inv["wa_link"] is None
        assert inv["connect_url"] == "/profile#whatsapp-section"

    async def test_unverified_connect_does_not_need_business_number(self):
        inv = await _invite(_parent(whatsapp_verified_at=None), business="")
        assert inv["state"] == "connect"

    async def test_old_verification_needs_reconnect(self):
        old = datetime.now(timezone.utc) - timedelta(days=400)
        inv = await _invite(_parent(whatsapp_verified_at=old))
        assert inv["state"] == "reconnect" and inv["wa_link"] is None

    async def test_ai_flag_passed_through(self):
        assert (await _invite(_parent(), ai=True))["is_ai"] is True
        assert (await _invite(_parent(), ai=False))["is_ai"] is False

    async def test_failure_means_no_invite(self):
        user = _parent()
        with patch.object(wa_verify, "whatsapp_available", AsyncMock(side_effect=RuntimeError("boom"))):
            assert await pa.whatsapp_assistant_invite(_FakeDb(None), user) is None


# ---------------------------------------------------------------------------
# Messaging presentation helpers
# ---------------------------------------------------------------------------

class TestParentMessageHelpers:
    today = date(2026, 12, 5)  # a Saturday

    def _at(self, d: date, h=9, m=30):
        return datetime(d.year, d.month, d.day, h, m, tzinfo=timezone.utc)

    def test_when_label(self):
        t = self.today
        assert pm.when_label(self._at(t, 14, 5), UTC, t) == "14:05"
        assert pm.when_label(self._at(t - timedelta(days=1)), UTC, t) == "Yesterday"
        assert pm.when_label(self._at(t - timedelta(days=3)), UTC, t) == "Wed"
        assert pm.when_label(self._at(date(2026, 11, 20)), UTC, t) == "20 Nov"
        assert pm.when_label(self._at(date(2025, 11, 20)), UTC, t) == "20 Nov 2025"
        assert pm.when_label(None, UTC, t) == ""

    def test_when_label_uses_school_timezone(self):
        # 23:30 UTC on the 4th is already the 5th in Harare (UTC+2).
        dt = datetime(2026, 12, 4, 23, 30, tzinfo=timezone.utc)
        assert pm.when_label(dt, ZoneInfo("Africa/Harare"), self.today) == "01:30"

    def test_day_label(self):
        t = self.today
        assert pm.day_label(t, t) == "Today"
        assert pm.day_label(t - timedelta(days=1), t) == "Yesterday"
        assert pm.day_label(date(2026, 11, 28), t) == "Sat 28 Nov"

    def test_initials(self):
        assert pm.initials("Tess Lions") == "TL"
        assert pm.initials("School office") == "SO"
        assert pm.initials("") == "?"

    def _msg(self, sender, when, read=False):
        return SimpleNamespace(sender_id=sender, created_at=when,
                               recipients=[SimpleNamespace(is_read=read)])

    def test_thread_items_separators_and_receipt(self):
        me, them = uuid.uuid4(), uuid.uuid4()
        t = self.today
        msgs = [
            self._msg(them, self._at(t - timedelta(days=1), 8)),
            self._msg(me, self._at(t, 9)),
            self._msg(me, self._at(t, 10), read=True),
        ]
        items = pm.thread_items(msgs, me, UTC, t)
        assert [i["label"] for i in items if i["kind"] == "day"] == ["Yesterday", "Today"]
        receipts = [i["receipt"] for i in items if i["kind"] == "msg"]
        assert receipts == [None, None, "seen"]

    def test_receipt_sent_when_unread(self):
        me = uuid.uuid4()
        items = pm.thread_items([self._msg(me, self._at(self.today), read=False)], me, UTC, self.today)
        assert items[-1]["receipt"] == "sent"

    def test_no_receipt_when_school_replied_last(self):
        me, them = uuid.uuid4(), uuid.uuid4()
        t = self.today
        items = pm.thread_items(
            [self._msg(me, self._at(t, 9)), self._msg(them, self._at(t, 10))], me, UTC, t)
        assert all(i.get("receipt") is None for i in items)

    def test_decorate_marks_office_rows(self):
        rows = pm.decorate_conversations([
            {"is_contact": True, "other_user_id": None, "other_user_name": "School office",
             "last_message_at": self._at(self.today)},
            {"is_contact": False, "other_user_id": uuid.uuid4(), "other_user_name": "Tess Lions",
             "last_message_at": self._at(self.today)},
        ], UTC, self.today)
        assert [r["is_office"] for r in rows] == [True, False]
        assert rows[1]["initials"] == "TL" and rows[0]["when"] == "09:30"


# ---------------------------------------------------------------------------
# Rendered pages: parents get the app layer, staff keep theirs
# ---------------------------------------------------------------------------

def _business_number(digits=BUSINESS):
    return patch.object(wa_verify, "business_number_digits", AsyncMock(return_value=digits))


def _body_class(html: str) -> str:
    return html.split("<body", 1)[1].split(">", 1)[0]


class TestParentShell:
    async def test_body_class_only_for_parents(self, cschool):
        parent = (await call(cschool["parent"], "GET", "/dashboard")).text
        admin = (await call(cschool["admin"], "GET", "/dashboard")).text
        teacher = (await call(cschool["teacher"], "GET", "/dashboard")).text
        assert "cu-parent" in _body_class(parent)
        assert "cu-parent" not in _body_class(admin)
        assert "cu-parent" not in _body_class(teacher)

    async def test_parent_tab_bar_has_messages_with_count(self, cschool):
        html = (await call(cschool["parent"], "GET", "/dashboard")).text
        tabbar = html.split('aria-label="Quick navigation"', 1)[1].split("</nav>", 1)[0]
        hrefs = [chunk.split('"', 1)[0] for chunk in tabbar.split('href="')[1:]]
        assert hrefs[:3] == ["/dashboard", "/messages", "/reports"]
        assert 'id="mobile-msg-count-parent"' in tabbar

    async def test_staff_tab_bars_unchanged(self, cschool):
        for role, expected in (("admin", ["/dashboard", "/students", "/attendance", "/messages"]),
                               ("teacher", ["/dashboard", "/attendance", "/students", "/messages"])):
            html = (await call(cschool[role], "GET", "/dashboard")).text
            tabbar = html.split('aria-label="Quick navigation"', 1)[1].split("</nav>", 1)[0]
            hrefs = [chunk.split('"', 1)[0] for chunk in tabbar.split('href="')[1:]]
            assert hrefs == expected, role
            assert "mobile-msg-count-parent" not in tabbar
            assert 'id="mobile-msg-badge"' in tabbar


class TestParentMessaging:
    async def test_parent_inbox_is_the_app_list(self, cschool):
        resp = await contact(cschool["parent"], student=cschool["leo"])
        assert resp.status_code == 200, resp.text
        html = (await call(cschool["parent"], "GET", "/messages")).text
        assert 'class="cu-thread-list"' in html and "cu-fab" in html
        assert "School office" in html and "cu-hero" not in html

    async def test_staff_inbox_unchanged(self, cschool):
        await contact(cschool["parent"], student=cschool["leo"])
        html = (await call(cschool["admin"], "GET", "/messages")).text
        assert "cu-hero" in html and 'id="tab-school-contact"' in html
        assert "cu-thread-list" not in html and "cu-fab" not in html
        assert "data-wa-assistant" not in html

    async def test_parent_thread_is_full_screen_chat_with_receipt(self, cschool):
        tid = (await contact(cschool["parent"], student=cschool["leo"])).json()["data"]["id"]
        html = (await call(cschool["parent"], "GET", f"/messages/thread/{tid}")).text
        assert "cu-chat-screen" in _body_class(html)
        assert 'id="reply-form"' in html and 'id="chat-messages"' in html
        assert 'data-receipt="sent"' in html
        # Staff open it (marks read) → parent now sees "Seen".
        await call(cschool["admin"], "GET", f"/messages/thread/{tid}")
        html = (await call(cschool["parent"], "GET", f"/messages/thread/{tid}")).text
        assert 'data-receipt="seen"' in html

    async def test_staff_thread_unchanged(self, cschool):
        tid = (await contact(cschool["parent"], student=cschool["leo"])).json()["data"]["id"]
        html = (await call(cschool["admin"], "GET", f"/messages/thread/{tid}")).text
        assert "cu-chat-screen" not in _body_class(html)
        assert "cu-chat" not in html and 'id="reply-form"' in html
        assert 'id="contact-status"' in html


class TestWhatsAppInvitePlacements:
    async def test_connected_parent_sees_chat_link_on_home_messages_compose(self, cschool):
        with _business_number():
            for path in ("/dashboard", "/messages", "/messages/compose"):
                html = (await call(cschool["parent"], "GET", path)).text
                assert "data-wa-assistant" in html, path
                assert f"https://wa.me/{BUSINESS}?text=" in html, path
                assert cschool["parent"].whatsapp_phone not in html.split("https://wa.me/", 1)[1][:120]
        # MENU mode wording (plan has no AI): "<School> on WhatsApp".
        assert "on WhatsApp" in html

    async def test_no_business_number_no_chat_link(self, cschool):
        with _business_number(""):
            html = (await call(cschool["parent"], "GET", "/dashboard")).text
        assert "https://wa.me/" not in html and "data-wa-assistant" not in html

    async def test_unverified_parent_gets_connect_prompt(self, db: AsyncSession, cschool):
        pam = await db.get(User, cschool["parent"].id)
        pam.whatsapp_verified_at = None
        await db.commit()
        with _business_number():
            html = (await call(cschool["parent"], "GET", "/dashboard")).text
        assert 'id="wa-connect-prompt"' in html
        assert 'href="/profile#whatsapp-section"' in html
        assert "https://wa.me/" not in html

    async def test_school_without_whatsapp_shows_nothing(self, db: AsyncSession, cschool):
        tenant = await db.get(Tenant, cschool["tenant"].id)
        settings = dict(tenant.settings or {})
        settings["features"] = {**(settings.get("features") or {}), "whatsapp_enabled": False}
        tenant.settings = settings
        await db.commit()
        with _business_number():
            for path in ("/dashboard", "/messages", "/messages/compose"):
                html = (await call(cschool["parent"], "GET", path)).text
                assert "data-wa-assistant" not in html, path

    async def test_staff_never_see_the_invite(self, cschool):
        with _business_number():
            for role in ("admin", "teacher"):
                for path in ("/dashboard", "/messages", "/messages/compose"):
                    html = (await call(cschool[role], "GET", path)).text
                    assert "data-wa-assistant" not in html, (role, path)
