"""Contact the school on WhatsApp — MENU flow, AI tool, reply delivery.

Drives ``whatsapp_bot.handle_inbound_message`` (what the webhook calls
after signature + dedupe) with the fake WhatsApp service from
``tests.contact_fixtures`` — nothing reaches Meta, R2 or an SMTP server.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Tenant, User, WhatsAppInboundMessage
from app.models.message import Message, MessageAttachment, MessageRecipient
from app.models.notification import Notification
from app.models.subscription import TenantSubscription
from app.services import contact_service, whatsapp_contact_flow
from app.services.whatsapp_bot import BotMode, handle_inbound_message
from app.services.whatsapp_menu_bot import ButtonReply, ListReply, MultiReply, TextReply
from app.services.whatsapp_service import WhatsAppService
from tests.contact_fixtures import (  # noqa: F401  (fixtures)
    EXE, GIF, JPEG, PDF, PNG, call, contact, cschool, fakes, school,
)


async def _say(db, cs, user, text="", button=None, media=None):
    tenant = await db.get(Tenant, user.tenant_id)
    user = await db.get(User, user.id)
    mode, reply = await handle_inbound_message(
        db=db, tenant=tenant, user=user, from_phone=user.whatsapp_phone or "27000",
        text=text, interactive_id=button, media=media,
    )
    return mode, reply


def _ids(reply) -> list[str]:
    if isinstance(reply, ListReply):
        return [r["id"] for s in reply.sections for r in s["rows"]]
    if isinstance(reply, ButtonReply):
        return [b["id"] for b in reply.buttons]
    return []


async def _threads(db, user) -> list[Message]:
    return list((await db.execute(select(Message).where(
        Message.sender_id == user.id, Message.message_type == "SCHOOL_CONTACT",
    ).order_by(Message.created_at))).scalars())


@pytest.fixture(autouse=True)
def _fresh_sessions():
    whatsapp_contact_flow._store = None
    yield
    whatsapp_contact_flow._store = None


# ---------------------------------------------------------------------------
# Menu entry
# ---------------------------------------------------------------------------

class TestMenuEntry:
    async def test_main_menu_has_contact_row_for_parents(self, db, cschool):
        _, reply = await _say(db, cschool, cschool["nia"], text="hi")
        assert "menu:contact" in _ids(reply)

    async def test_not_shown_when_feature_off(self, db, cschool):
        tenant = cschool["tenant"]
        tenant.settings = {**tenant.settings, "features": {
            **tenant.settings["features"], "whatsapp_contact_school": False}}
        await db.commit()
        _, reply = await _say(db, cschool, cschool["nia"], text="hi")
        assert "menu:contact" not in _ids(reply)
        _, reply = await _say(db, cschool, cschool["nia"], button="menu:contact")
        assert isinstance(reply, TextReply) and "isn't available" in reply.body

    async def test_teacher_cannot_start(self, db, cschool):
        tess = await db.get(User, cschool["teacher"].id)
        tess.whatsapp_phone, tess.whatsapp_opted_in = "27719990001", True
        tess.whatsapp_verified_at = datetime.now(timezone.utc)
        await db.commit()
        _, reply = await _say(db, cschool, tess, button="menu:contact")
        # Staff never reach the bot or Contact the school (F-05).
        from app.services.whatsapp_identity import STAFF_TEXT
        assert isinstance(reply, TextReply) and reply.body == STAFF_TEXT

    async def test_multi_child_picker_has_whole_family(self, db, cschool):
        _, reply = await _say(db, cschool, cschool["parent"], button="menu:contact")
        ids = _ids(reply)
        assert f"pick:contact:{cschool['leo'].id}" in ids and "contact:family" in ids

    async def test_suspended_tenant_gets_no_service(self, db, cschool):
        sub = (await db.execute(select(TenantSubscription).where(
            TenantSubscription.tenant_id == cschool["tenant"].id))).scalar_one()
        sub.status = "SUSPENDED"
        await db.commit()
        mode, reply = await _say(db, cschool, cschool["nia"], button="menu:contact")
        assert mode is BotMode.OFF and reply is None
        assert await _threads(db, cschool["nia"]) == []

    async def test_inactive_tenant_gets_no_service(self, db, cschool):
        tenant = await db.get(Tenant, cschool["tenant"].id)
        tenant.is_active = False
        await db.commit()
        try:
            mode, reply = await _say(db, cschool, cschool["nia"], button="menu:contact")
            assert mode is BotMode.OFF and reply is None
        finally:
            tenant.is_active = True
            await db.commit()


# ---------------------------------------------------------------------------
# The flow
# ---------------------------------------------------------------------------

class TestFlow:
    async def _to_compose(self, db, cs, user, topic="ABSENCE"):
        _, reply = await _say(db, cs, user, button="menu:contact")
        assert isinstance(reply, ListReply), reply
        assert f"contact:topic:{topic}" in _ids(reply)
        _, reply = await _say(db, cs, user, button=f"contact:topic:{topic}")
        assert isinstance(reply, TextReply) and "Send *cancel* to stop" in reply.body
        return reply

    async def test_happy_path_sends_after_confirm(self, db, cschool):
        nia = cschool["nia"]
        prompt = await self._to_compose(db, cschool, nia, topic="LEARNING")
        assert "you can add one photo or PDF" in prompt.body
        _, reply = await _say(db, cschool, nia, text="Zoe lost her reading book.")
        assert isinstance(reply, ButtonReply)
        assert _ids(reply) == ["contact:send", "contact:edit", "contact:cancel"]
        assert "Zoe lost her reading book." in reply.body and "Learning & homework" in reply.body
        assert await _threads(db, nia) == []          # nothing sent before Send
        _, reply = await _say(db, cschool, nia, button="contact:send")
        assert isinstance(reply, TextReply)
        assert reply.body.startswith("✅ Sent to the school office. Ref C-")
        assert "Zoe's class has no class teacher yet" in reply.body
        assert "For emergencies please call +263 24 2000 111." in reply.body
        [t] = await _threads(db, nia)
        assert t.source == "WHATSAPP" and t.topic == "LEARNING" and t.body == "Zoe lost her reading book."
        assert not await whatsapp_contact_flow.has_session(nia.id)

    async def test_ack_names_teacher_for_child_with_one(self, db, cschool):
        pam = cschool["parent"]
        await _say(db, cschool, pam, button="menu:contact")
        await _say(db, cschool, pam, button=f"pick:contact:{cschool['leo'].id}")
        await _say(db, cschool, pam, button="contact:topic:ABSENCE")
        await _say(db, cschool, pam, text="Leo is sick")
        _, reply = await _say(db, cschool, pam, button="contact:send")
        assert "Tess Lions (Leo's class teacher)" in reply.body
        assert "the school office" in reply.body  # two admins → "the school office"

    async def test_edit_returns_to_compose(self, db, cschool):
        nia = cschool["nia"]
        await self._to_compose(db, cschool, nia)
        await _say(db, cschool, nia, text="first draft")
        _, reply = await _say(db, cschool, nia, button="contact:edit")
        assert isinstance(reply, TextReply) and "Type your message" in reply.body
        _, reply = await _say(db, cschool, nia, text="second draft")
        assert "second draft" in reply.body
        await _say(db, cschool, nia, button="contact:send")
        [t] = await _threads(db, nia)
        assert t.body == "second draft"

    async def test_cancel_button_sends_nothing(self, db, cschool):
        nia = cschool["nia"]
        await self._to_compose(db, cschool, nia)
        await _say(db, cschool, nia, text="draft")
        _, reply = await _say(db, cschool, nia, button="contact:cancel")
        assert "Nothing was sent" in reply.body
        assert await _threads(db, nia) == []

    async def test_typed_cancel_exits_flow_without_unsubscribing(self, db, cschool):
        nia = cschool["nia"]
        await self._to_compose(db, cschool, nia)
        _, reply = await _say(db, cschool, nia, text="Cancel")
        assert "Nothing was sent" in reply.body
        assert (await db.get(User, nia.id, populate_existing=True)).whatsapp_opted_in is True
        assert not await whatsapp_contact_flow.has_session(nia.id)

    async def test_cancel_outside_flow_still_unsubscribes(self, db, cschool):
        nia = cschool["nia"]
        _, reply = await _say(db, cschool, nia, text="cancel")
        assert "unsubscribed" in reply.body
        assert (await db.get(User, nia.id, populate_existing=True)).whatsapp_opted_in is False

    async def test_send_without_confirm_state_does_nothing(self, db, cschool):
        _, reply = await _say(db, cschool, cschool["nia"], button="contact:send")
        assert "nothing waiting to send" in reply.body
        assert await _threads(db, cschool["nia"]) == []

    async def test_oversized_text_hint(self, db, cschool):
        nia = cschool["nia"]
        await self._to_compose(db, cschool, nia)
        _, reply = await _say(db, cschool, nia, text="x" * 2001)
        assert isinstance(reply, TextReply) and "under 2,000 characters" in reply.body
        # Still composing: a shorter message is accepted.
        _, reply = await _say(db, cschool, nia, text="short")
        assert isinstance(reply, ButtonReply)

    async def test_free_text_outside_flow_goes_to_bot(self, db, cschool):
        _, reply = await _say(db, cschool, cschool["nia"], text="hello there")
        assert isinstance(reply, ListReply) and "menu:contact" in _ids(reply)
        assert await _threads(db, cschool["nia"]) == []

    async def test_family_option(self, db, cschool):
        pam = cschool["parent"]
        await _say(db, cschool, pam, button="menu:contact")
        await _say(db, cschool, pam, button="contact:family")
        await _say(db, cschool, pam, button="contact:topic:OTHER")
        _, reply = await _say(db, cschool, pam, text="We are moving house")
        assert "About: the family" in reply.body
        await _say(db, cschool, pam, button="contact:send")
        [t] = await _threads(db, pam)
        assert contact_service.is_family_thread(t)

    async def test_rate_limit_stores_nothing(self, db, cschool):
        nia = cschool["nia"]
        for i in range(5):
            r = await contact(nia, student=cschool["zoe"], body=f"m{i}")
            assert r.status_code == 200
        _, reply = await _say(db, cschool, nia, button="menu:contact")
        assert isinstance(reply, TextReply) and "5 conversations" in reply.body
        assert len(await _threads(db, nia)) == 5

    async def test_safeguarding_word_marks_urgent(self, db, cschool):
        nia = cschool["nia"]
        await self._to_compose(db, cschool, nia, topic="WELLBEING")
        await _say(db, cschool, nia, text="Someone at school hurt Zoe")
        _, reply = await _say(db, cschool, nia, button="contact:send")
        assert "in danger right now" in reply.body
        [t] = await _threads(db, nia)
        assert t.is_urgent is True


class TestIdempotentSend:
    """v2 pipeline: a replayed *Send* for the same inbound message (the
    first attempt was cut off after the thread was created) never starts
    a second thread."""

    async def _confirm_state(self, db, cs, user):
        await TestFlow()._to_compose(db, cs, user, topic="LEARNING")
        _, reply = await _say(db, cs, user, text="Zoe lost her reading book.")
        assert isinstance(reply, ButtonReply)

    async def _send(self, db, user, key):
        tenant = await db.get(Tenant, user.tenant_id)
        user = await db.get(User, user.id)
        return await whatsapp_contact_flow.handle(db, tenant, user, "", "contact:send",
                                                  idempotency_key=key)

    async def test_replayed_send_acknowledges_the_existing_thread(self, db, cschool, monkeypatch):
        nia = cschool["nia"]
        await self._confirm_state(db, cschool, nia)
        store = whatsapp_contact_flow.get_contact_session_store()
        real_clear = store.clear

        async def crash(user_id):
            raise RuntimeError("worker died before the session was cleared")

        monkeypatch.setattr(store, "clear", crash)
        key = str(uuid.uuid4())
        with pytest.raises(RuntimeError):
            await self._send(db, nia, key)
        [thread] = await _threads(db, nia)
        monkeypatch.setattr(store, "clear", real_clear)

        reply = await self._send(db, nia, key)
        assert isinstance(reply, TextReply)
        assert reply.body.startswith(f"✅ Sent to the school office. Ref {thread.reference}.")
        assert len(await _threads(db, nia)) == 1
        assert not await whatsapp_contact_flow.has_session(nia.id)

    async def test_replay_after_a_failure_before_the_thread_sends_once(self, db, cschool,
                                                                        monkeypatch):
        nia = cschool["nia"]
        await self._confirm_state(db, cschool, nia)
        real = contact_service.start_thread

        async def fail(*args, **kwargs):
            raise RuntimeError("database blip before the insert")

        monkeypatch.setattr(contact_service, "start_thread", fail)
        key = str(uuid.uuid4())
        with pytest.raises(RuntimeError):
            await self._send(db, nia, key)
        assert await _threads(db, nia) == []
        monkeypatch.setattr(contact_service, "start_thread", real)
        reply = await self._send(db, nia, key)
        assert reply.body.startswith("✅ Sent to the school office. Ref C-")
        assert len(await _threads(db, nia)) == 1

    async def test_without_a_key_the_legacy_behaviour_is_unchanged(self, db, cschool):
        nia = cschool["nia"]
        await self._confirm_state(db, cschool, nia)
        _, reply = await _say(db, cschool, nia, button="contact:send")
        assert reply.body.startswith("✅ Sent to the school office. Ref C-")
        session = await whatsapp_contact_flow.get_contact_session_store().get(nia.id)
        assert session is None and len(await _threads(db, nia)) == 1


# ---------------------------------------------------------------------------
# Attachments
# ---------------------------------------------------------------------------

class TestMedia:
    async def _compose(self, db, cs):
        nia = cs["nia"]
        await _say(db, cs, nia, button="menu:contact")
        await _say(db, cs, nia, button="contact:topic:ABSENCE")
        return nia

    async def test_photo_with_caption_is_one_message(self, db, cschool):
        nia = await self._compose(db, cschool)
        cschool["fakes"].wa.media["m1"] = (JPEG, "image/jpeg", len(JPEG))
        _, reply = await _say(db, cschool, nia, text="Doctor's note",
                              media={"id": "m1", "kind": "image", "mime_type": "image/jpeg"})
        assert isinstance(reply, ButtonReply) and "📎 photo attached" in reply.body
        await _say(db, cschool, nia, button="contact:send")
        [t] = await _threads(db, nia)
        assert t.body == "Doctor's note"
        att = (await db.execute(select(MessageAttachment).where(
            MessageAttachment.message_id == t.id))).scalars().all()
        assert len(att) == 1 and att[0].file_entity.content_type == "image/jpeg"
        assert len(cschool["fakes"].r2) == 1

    async def test_pdf_without_caption(self, db, cschool):
        nia = await self._compose(db, cschool)
        cschool["fakes"].wa.media["d1"] = (PDF, "application/pdf", len(PDF))
        _, reply = await _say(db, cschool, nia, media={"id": "d1", "kind": "document",
                                                       "filename": "note.pdf"})
        assert "📎 PDF attached" in reply.body
        await _say(db, cschool, nia, button="contact:send")
        [t] = await _threads(db, nia)
        assert t.body == "(attachment)"

    @pytest.mark.parametrize("content", [GIF, EXE])
    async def test_disallowed_types_refused(self, db, cschool, content):
        nia = await self._compose(db, cschool)
        cschool["fakes"].wa.media["bad"] = (content, "image/jpeg", len(content))  # lies about type
        _, reply = await _say(db, cschool, nia, media={"id": "bad", "kind": "image"})
        assert isinstance(reply, TextReply) and "only take a photo (JPEG or PNG) or a PDF" in reply.body
        assert cschool["fakes"].r2 == {}
        assert (await whatsapp_contact_flow.get_contact_session_store().get(nia.id))["state"] == \
            whatsapp_contact_flow.STATE_COMPOSE

    async def test_oversized_media_refused(self, db, cschool):
        nia = await self._compose(db, cschool)
        cschool["fakes"].wa.media["big"] = (None, "application/pdf", 11 * 1024 * 1024)
        _, reply = await _say(db, cschool, nia, media={"id": "big", "kind": "document"})
        assert "too big" in reply.body
        big_png = PNG + b"\x00" * (5 * 1024 * 1024)
        cschool["fakes"].wa.media["bigpng"] = (big_png, "image/png", len(big_png))
        _, reply = await _say(db, cschool, nia, media={"id": "bigpng", "kind": "image"})
        assert "too big" in reply.body
        assert cschool["fakes"].r2 == {}

    async def test_cancel_drops_captured_file(self, db, cschool):
        nia = await self._compose(db, cschool)
        cschool["fakes"].wa.media["m2"] = (PNG, "image/png", len(PNG))
        await _say(db, cschool, nia, media={"id": "m2", "kind": "image"})
        await _say(db, cschool, nia, button="contact:cancel")
        from app.models import FileEntity
        files = (await db.execute(select(FileEntity).where(
            FileEntity.uploaded_by == nia.id))).scalars().all()
        assert files and all(f.deleted_at is not None for f in files)

    def test_webhook_parser_keeps_media_id(self):
        svc = WhatsAppService()
        body = {"entry": [{"changes": [{"value": {"messages": [
            {"from": "2771", "id": "w1", "type": "image",
             "image": {"id": "MEDIA1", "mime_type": "image/jpeg", "caption": "note"}},
            {"from": "2771", "id": "w2", "type": "document",
             "document": {"id": "MEDIA2", "mime_type": "application/pdf", "filename": "a.pdf"}},
        ]}}]}]}
        a, b = svc.parse_webhook_message(body)
        assert a["text"] == "note" and a["media"]["id"] == "MEDIA1" and a["media"]["kind"] == "image"
        assert b["text"] == "" and b["media"]["filename"] == "a.pdf"


# ---------------------------------------------------------------------------
# Staff reply → parent on WhatsApp
# ---------------------------------------------------------------------------

async def _inbound(db, user, hours_ago: float):
    db.add(WhatsAppInboundMessage(
        id=uuid.uuid4(), tenant_id=user.tenant_id, matched_user_id=user.id,
        from_phone=user.whatsapp_phone, message_type="text", text="hi",
        meta_message_id=f"wamid.{uuid.uuid4().hex}",
        created_at=datetime.now(timezone.utc) - timedelta(hours=hours_ago),
    ))
    await db.commit()


class TestReplyDelivery:
    async def _thread_and_reply(self, cs, body="Thanks, we've noted it.") -> str:
        r = await contact(cs["parent"], student=cs["leo"], body="Leo is sick")
        tid = r.json()["data"]["id"]
        cs["fakes"].wa.calls.clear()
        rr = await call(cs["teacher"], "POST", f"/api/v1/messages/thread/{tid}/reply", json={"body": body})
        assert rr.status_code == 200, rr.text
        return tid

    async def test_inside_24h_full_text_with_reply_button(self, db, cschool):
        await _inbound(db, cschool["parent"], hours_ago=2)
        tid = await self._thread_and_reply(cschool)
        [call_] = [c for c in cschool["fakes"].wa.calls if c[0] == "buttons"]
        _, to, body, buttons = call_
        assert to == cschool["parent"].whatsapp_phone
        assert body.startswith("*Tess Lions (class teacher)* about Leo:")
        assert "Thanks, we've noted it." in body and "Ref C-" in body
        assert buttons == [{"id": f"reply:{tid}", "title": "Reply"}]
        assert "template" not in cschool["fakes"].wa.kinds()

    async def test_outside_24h_sends_school_reply_template(self, db, cschool):
        await _inbound(db, cschool["parent"], hours_ago=30)
        tid = await self._thread_and_reply(cschool)
        [t] = [c for c in cschool["fakes"].wa.calls if c[0] == "template"]
        _, to, school_name, child, thread_id, lang = t
        assert school_name == cschool["tenant"].name and child == "Leo Parentkid"
        assert thread_id == tid and lang == "en_US"
        assert "buttons" not in cschool["fakes"].wa.kinds()

    async def test_no_inbound_ever_uses_template(self, db, cschool):
        await self._thread_and_reply(cschool)
        assert cschool["fakes"].wa.kinds() == ["template"]

    async def test_other_number_does_not_open_window(self, db, cschool):
        pam = await db.get(User, cschool["parent"].id)
        db.add(WhatsAppInboundMessage(
            id=uuid.uuid4(), tenant_id=pam.tenant_id, matched_user_id=pam.id,
            from_phone="27715550000", message_type="text", text="hi",
            meta_message_id=f"wamid.{uuid.uuid4().hex}", created_at=datetime.now(timezone.utc),
        ))
        await db.commit()
        await self._thread_and_reply(cschool)
        assert cschool["fakes"].wa.kinds() == ["template"]

    async def test_link_only_setting_forces_template(self, db, cschool):
        tenant = cschool["tenant"]
        tenant.settings = {**tenant.settings, "contact_school": {
            **tenant.settings["contact_school"], "replies_as_link_only": True}}
        await db.commit()
        await _inbound(db, cschool["parent"], hours_ago=1)
        await self._thread_and_reply(cschool)
        assert cschool["fakes"].wa.kinds() == ["template"]

    async def test_gate_fail_means_in_app_and_email_only(self, db, cschool):
        pam = await db.get(User, cschool["parent"].id)
        pam.whatsapp_opted_in = False
        await db.commit()
        await _inbound(db, pam, hours_ago=1)
        tid = await self._thread_and_reply(cschool)
        assert cschool["fakes"].wa.calls == []
        n = (await db.execute(select(Notification).where(
            Notification.user_id == pam.id, Notification.reference_id == uuid.UUID(tid)))).scalars().all()
        assert len(n) == 1
        mails = [e for e in cschool["fakes"].emails if e["to"] == pam.email]
        assert mails and mails[-1]["context"]["thread_url"].endswith(f"/messages/thread/{tid}")

    async def test_template_not_approved_fails_gracefully(self, db, cschool):
        cschool["fakes"].wa.template_ok = False
        tid = await self._thread_and_reply(cschool)
        n = (await db.execute(select(Notification).where(
            Notification.user_id == cschool["parent"].id,
            Notification.reference_id == uuid.UUID(tid)))).scalars().all()
        assert len(n) == 1

    async def test_staff_attachment_sent_as_native_media(self, db, cschool):
        await _inbound(db, cschool["parent"], hours_ago=1)
        r = await contact(cschool["parent"], student=cschool["leo"], body="hello")
        tid = r.json()["data"]["id"]
        up = await call(cschool["teacher"], "POST", "/api/v1/messages/contact-attachments",
                        files={"file": ("form.pdf", PDF, "application/pdf")})
        fid = up.json()["data"]["id"]
        cschool["fakes"].wa.calls.clear()
        rr = await call(cschool["teacher"], "POST", f"/api/v1/messages/thread/{tid}/reply",
                        json={"body": "Please sign this form", "attachment_file_ids": [fid]})
        assert rr.status_code == 200, rr.text
        assert cschool["fakes"].wa.kinds() == ["buttons", "document"]

    async def test_outbound_is_logged(self, db, cschool):
        from app.models.whatsapp_outbound import WhatsAppOutboundMessage
        await _inbound(db, cschool["parent"], hours_ago=1)
        await self._thread_and_reply(cschool)
        rows = (await db.execute(select(WhatsAppOutboundMessage).where(
            WhatsAppOutboundMessage.target_user_id == cschool["parent"].id))).scalars().all()
        assert any(r.message_type == "interactive_buttons" and r.sent_by_user_id == cschool["teacher"].id
                   for r in rows)


class TestReplyButton:
    async def test_reply_button_continues_thread(self, db, cschool):
        await _inbound(db, cschool["parent"], hours_ago=1)
        r = await contact(cschool["parent"], student=cschool["leo"], body="Leo is sick")
        tid = r.json()["data"]["id"]
        ref = r.json()["data"]["reference"]
        await call(cschool["teacher"], "POST", f"/api/v1/messages/thread/{tid}/reply", json={"body": "Get well"})
        pam = cschool["parent"]
        _, reply = await _say(db, cschool, pam, button=f"reply:{tid}")
        assert isinstance(reply, TextReply) and f"Type your reply to {ref}" in reply.body
        _, reply = await _say(db, cschool, pam, text="Thank you, he is better.")
        assert reply.body == f"✅ Added to {ref}. The school will see it in ClassUp."
        msgs = (await db.execute(select(Message).where(
            Message.parent_message_id == uuid.UUID(tid)).order_by(Message.created_at))).scalars().all()
        last = msgs[-1]
        assert last.sender_id == pam.id and last.source == "WHATSAPP"
        rec = set((await db.execute(select(MessageRecipient.user_id).where(
            MessageRecipient.message_id == last.id))).scalars())
        assert rec == {cschool["admin"].id, cschool["abe"].id, cschool["teacher"].id}
        # The next free text goes back to the bot, not the thread.
        _, reply = await _say(db, cschool, pam, text="menu")
        assert isinstance(reply, ListReply)

    async def test_reply_button_for_someone_elses_thread(self, db, cschool):
        r = await contact(cschool["parent"], student=cschool["leo"], body="x")
        tid = r.json()["data"]["id"]
        cara = cschool["cara"]
        _, reply = await _say(db, cschool, cara, button=f"reply:{tid}")
        assert "isn't available" in reply.body
        assert not await whatsapp_contact_flow.has_session(cara.id)

    async def test_typed_cancel_in_reply_state(self, db, cschool):
        r = await contact(cschool["parent"], student=cschool["leo"], body="x")
        tid = r.json()["data"]["id"]
        pam = cschool["parent"]
        await _say(db, cschool, pam, button=f"reply:{tid}")
        _, reply = await _say(db, cschool, pam, text="cancel")
        assert "Nothing was sent" in reply.body
        n = (await db.execute(select(Message).where(
            Message.parent_message_id == uuid.UUID(tid)))).scalars().all()
        assert n == []


# ---------------------------------------------------------------------------
# AI mode: the tool only drafts
# ---------------------------------------------------------------------------

class TestAiTool:
    async def test_contact_school_tool_requires_confirm(self, db, cschool):
        from app.services.whatsapp_ai_bot import _run_tool, _tool_schemas

        assert "contact_school" in {s["name"] for s in _tool_schemas()}
        pending: list = []
        result = await _run_tool(db, cschool["parent"].id, "contact_school", {
            "child_id": str(cschool["leo"].id), "topic": "ABSENCE",
            "message": "Leo will be absent tomorrow for a dentist visit.",
        }, pending_attachments=pending)
        assert result["drafted"] is True and result["requires_confirmation"] is True
        assert await _threads(db, cschool["parent"]) == []
        [confirm] = pending
        assert isinstance(confirm, ButtonReply) and _ids(confirm)[0] == "contact:send"
        _, reply = await _say(db, cschool, cschool["parent"], button="contact:send")
        assert reply.body.startswith("✅ Sent to")
        [t] = await _threads(db, cschool["parent"])
        assert t.source == "WHATSAPP" and t.topic == "ABSENCE"

    async def test_tool_refuses_other_child_and_bad_topic(self, db, cschool):
        from app.services.whatsapp_ai_bot import _run_tool

        pending: list = []
        r = await _run_tool(db, cschool["parent"].id, "contact_school", {
            "child_id": str(cschool["lara"].id), "topic": "ABSENCE", "message": "x"},
            pending_attachments=pending)
        assert r.get("error") == "not_allowed" and pending == []
        r = await _run_tool(db, cschool["parent"].id, "contact_school", {
            "child_id": str(cschool["leo"].id), "topic": "GOSSIP", "message": "x"},
            pending_attachments=pending)
        assert r["drafted"] is False and pending == []
