"""Contact the school (P-DASH-06 + WhatsApp design) — web/API side.

Owner rulings pinned here:
- Fees / Transport → office team only; every other topic → office team
  AND the child's class teacher(s). A subject teacher is not a class teacher.
- No class teacher → office only, and the acknowledgement says so.
- Office team = tenant.settings.office_inbox_user_ids, default all admins.
- Q-M1 always about a child ("Whole family" stores the first child).
- Q-M3 a parent can always choose the office. Q-M4 co-parents don't see
  each other's threads.
- The server ignores any client recipient_id for school messages.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.main import app
from app.models import Tenant, User
from app.models.message import Message, MessageAttachment, MessageRecipient
from app.models.notification import Notification
from app.models.user import Role
from app.services import contact_service
from tests.contact_fixtures import (  # noqa: F401  (fixtures)
    EXE, GIF, PDF, PNG, call, contact, cschool, fakes, school, token, user_row,
)

_QUERIES = re.compile(r'desc="(\d+) queries')


async def _recipients(db: AsyncSession, message_id) -> set[uuid.UUID]:

    return set((await db.execute(
        select(MessageRecipient.user_id).where(MessageRecipient.message_id == message_id)
    )).scalars())


async def _send(cs, **kw) -> dict:
    resp = await contact(cs.get("sender") or cs["parent"], **kw)
    assert resp.status_code == 200, resp.text
    return resp.json()


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------

class TestRouting:
    @pytest.mark.parametrize("topic,teacher_too", [
        ("ABSENCE", True), ("LEARNING", True), ("WELLBEING", True), ("OTHER", True),
        ("FEES", False), ("TRANSPORT", False),
    ])
    async def test_topic_routing(self, db, cschool, topic, teacher_too):
        resp = await contact(cschool["parent"], student=cschool["leo"], topic=topic)
        assert resp.status_code == 200, resp.text
        got = await _recipients(db, uuid.UUID(resp.json()["data"]["id"]))
        admins = {cschool["admin"].id, cschool["abe"].id}
        expected = admins | ({cschool["teacher"].id} if teacher_too else set())
        assert got == expected
        # Never the subject teacher, never another class's teacher.
        assert cschool["sam"].id not in got and cschool["other_teacher"].id not in got

    async def test_no_class_teacher_goes_to_office_and_ack_says_so(self, db, cschool):
        resp = await contact(cschool["nia"], student=cschool["zoe"], topic="LEARNING",
                             body="Zoe needs a reading book.")
        assert resp.status_code == 200, resp.text
        body = resp.json()["data"]
        assert await _recipients(db, uuid.UUID(body["id"])) == {cschool["admin"].id, cschool["abe"].id}
        assert "Zoe's class has no class teacher yet, so the school office will reply." in body["ack"]

    async def test_configured_office_team(self, db, cschool):
        tenant = cschool["tenant"]
        tenant.settings = {**tenant.settings, "office_inbox_user_ids": [str(cschool["abe"].id)]}
        await db.commit()
        resp = await contact(cschool["parent"], student=cschool["leo"], topic="FEES")
        assert await _recipients(db, uuid.UUID(resp.json()["data"]["id"])) == {cschool["abe"].id}
        resp = await contact(cschool["parent"], student=cschool["leo"], topic="ABSENCE")
        assert await _recipients(db, uuid.UUID(resp.json()["data"]["id"])) == {
            cschool["abe"].id, cschool["teacher"].id}

    async def test_client_recipient_id_is_ignored(self, db, cschool):
        resp = await contact(cschool["parent"], student=cschool["leo"], topic="FEES",
                             recipient_id=str(cschool["other_teacher"].id))
        assert resp.status_code == 200
        got = await _recipients(db, uuid.UUID(resp.json()["data"]["id"]))
        assert got == {cschool["admin"].id, cschool["abe"].id}

    async def test_parent_cannot_write_about_someone_elses_child(self, cschool):
        resp = await contact(cschool["parent"], student=cschool["lara"])
        assert resp.status_code == 403

    async def test_staff_cannot_use_school_contact(self, cschool):
        resp = await contact(cschool["teacher"], student=cschool["leo"])
        assert resp.status_code == 403

    async def test_family_option_stores_first_child_and_goes_to_office(self, db, cschool):
        resp = await contact(cschool["parent"], family=True, topic="OTHER", body="Family trip")
        assert resp.status_code == 200, resp.text
        msg = await db.get(Message, uuid.UUID(resp.json()["data"]["id"]))
        assert msg.subject.startswith(contact_service.FAMILY_PREFIX)
        assert msg.student_id == cschool["leo"].id  # first child alphabetically
        assert await _recipients(db, msg.id) == {cschool["admin"].id, cschool["abe"].id}

    async def test_teacher_compose_unchanged(self, db, cschool):
        """Q-M3 regression: choosing the teacher behaves exactly as before."""
        resp = await call(cschool["parent"], "POST", "/api/v1/messages", json={
            "student_id": str(cschool["leo"].id), "recipient_id": str(cschool["teacher"].id),
            "subject": "Hello", "body": "Hi Tess"})
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["message_type"] == "STUDENT_MESSAGE" and data["reference"] is None
        assert await _recipients(db, uuid.UUID(data["id"])) == {cschool["teacher"].id}

    async def test_disabled_school_refuses(self, db, cschool):
        tenant = cschool["tenant"]
        tenant.settings = {**tenant.settings, "contact_school": {"enabled": False}}
        await db.commit()
        resp = await contact(cschool["parent"], student=cschool["leo"])
        assert resp.status_code == 403


# ---------------------------------------------------------------------------
# Visibility + replies
# ---------------------------------------------------------------------------

class TestVisibilityAndReplies:
    async def _thread(self, cschool, topic="ABSENCE") -> str:
        resp = await contact(cschool["parent"], student=cschool["leo"], topic=topic)
        assert resp.status_code == 200, resp.text
        return resp.json()["data"]["id"]

    async def test_other_class_teacher_cannot_see_or_reply(self, cschool):
        tid = await self._thread(cschool)
        tom = cschool["other_teacher"]
        assert (await call(tom, "GET", f"/api/v1/messages/thread/{tid}")).status_code == 404
        r = await call(tom, "POST", f"/api/v1/messages/thread/{tid}/reply", json={"body": "hi"})
        assert r.status_code == 404
        listed = await call(tom, "GET", "/api/v1/messages/contact-threads")
        assert listed.status_code == 200 and listed.json()["data"] == []
        assert (await call(tom, "GET", "/api/v1/messages/contact-threads?scope=all")).status_code == 403

    async def test_subject_teacher_cannot_see(self, cschool):
        tid = await self._thread(cschool)
        assert (await call(cschool["sam"], "GET", f"/api/v1/messages/thread/{tid}")).status_code == 404

    async def test_fees_thread_hidden_from_class_teacher(self, cschool):
        tid = await self._thread(cschool, topic="FEES")
        assert (await call(cschool["teacher"], "GET", f"/api/v1/messages/thread/{tid}")).status_code == 404

    async def test_parent_lists_are_staff_only(self, cschool):
        assert (await call(cschool["parent"], "GET", "/api/v1/messages/contact-threads")).status_code == 403

    async def test_other_family_and_coparent_get_404(self, cschool):
        tid = await self._thread(cschool)
        for u in (cschool["other_parent"], cschool["cara"]):
            assert (await call(u, "GET", f"/api/v1/messages/thread/{tid}")).status_code == 404
            r = await call(u, "POST", f"/api/v1/messages/thread/{tid}/reply", json={"body": "x"})
            assert r.status_code == 404
        inbox = await call(cschool["cara"], "GET", "/api/v1/messages")
        assert all(c["thread_id"] != tid for c in inbox.json()["data"])

    async def test_staff_reply_goes_to_parent_only_and_answered_by(self, db, cschool):
        tid = await self._thread(cschool)
        r = await call(cschool["teacher"], "POST", f"/api/v1/messages/thread/{tid}/reply",
                       json={"body": "Thanks, noted."})
        assert r.status_code == 200, r.text
        assert await _recipients(db, uuid.UUID(r.json()["data"]["id"])) == {cschool["parent"].id}
        # A second admin sees "Answered by Tess Lions".
        rows = (await call(cschool["abe"], "GET", "/api/v1/messages/contact-threads")).json()["data"]
        row = next(x for x in rows if x["thread_id"] == tid)
        assert row["status"]["state"] == "answered"
        assert row["status"]["label"] == "Answered by Tess Lions"
        # Earlier messages are now read for every staff member ("someone's got it").
        assert row["unread_count"] == 0

    async def test_parent_follow_up_fans_out_to_current_staff(self, db, cschool):
        tid = await self._thread(cschool)
        await call(cschool["admin"], "POST", f"/api/v1/messages/thread/{tid}/reply", json={"body": "Ok"})
        r = await call(cschool["parent"], "POST", f"/api/v1/messages/thread/{tid}/reply",
                       json={"body": "Also, he has a doctor's note."})
        assert r.status_code == 200, r.text
        assert await _recipients(db, uuid.UUID(r.json()["data"]["id"])) == {
            cschool["admin"].id, cschool["abe"].id, cschool["teacher"].id}
        rows = (await call(cschool["admin"], "GET", "/api/v1/messages/contact-threads")).json()["data"]
        row = next(x for x in rows if x["thread_id"] == tid)
        assert row["status"]["state"] == "waiting"
        assert row["status"]["label"].startswith("Waiting for reply · ")

    async def test_parent_reply_blocked_after_child_left(self, db, cschool):
        tid = await self._thread(cschool)
        leo = await db.get(type(cschool["leo"]), cschool["leo"].id)
        leo.deleted_at = datetime.now(timezone.utc)
        await db.commit()
        try:
            r = await call(cschool["parent"], "POST", f"/api/v1/messages/thread/{tid}/reply",
                           json={"body": "Hello?"})
            assert r.status_code == 403
            assert "no longer at the school" in r.json()["message"]
        finally:
            leo.deleted_at = None
            await db.commit()

    async def test_admin_sees_all_teacher_sees_own(self, cschool):
        t_leo = await self._thread(cschool)
        nia = await contact(cschool["nia"], student=cschool["zoe"], body="Zoe's homework")
        t_zoe = nia.json()["data"]["id"]
        admin_rows = (await call(cschool["admin"], "GET",
                                 "/api/v1/messages/contact-threads?scope=all")).json()["data"]
        assert {t_leo, t_zoe} <= {r["thread_id"] for r in admin_rows}
        tess_rows = (await call(cschool["teacher"], "GET",
                                "/api/v1/messages/contact-threads")).json()["data"]
        assert [r["thread_id"] for r in tess_rows] == [t_leo]
        row = tess_rows[0]
        assert row["student_name"] == "Leo Parentkid" and row["class_name"] == "Lions WP6"
        assert row["topic_label"] == "Absence / late" and row["source"] == "WEB"
        assert row["parent_name"] == "Pam Parent"
        assert "phone" not in str(row).lower()

    async def test_parent_sees_school_office_not_staff_names_in_inbox(self, cschool):
        tid = await self._thread(cschool)
        rows = (await call(cschool["parent"], "GET", "/api/v1/messages")).json()["data"]
        row = next(r for r in rows if r["thread_id"] == tid)
        assert row["other_user_name"] == "School office" and row["other_user_id"] is None
        assert row["is_contact"] is True and row["contact"]["reference"].startswith("C-")

    async def test_parent_thread_page_labels_replies(self, cschool):
        tid = await self._thread(cschool)
        await call(cschool["teacher"], "POST", f"/api/v1/messages/thread/{tid}/reply", json={"body": "Hi"})
        await call(cschool["admin"], "POST", f"/api/v1/messages/thread/{tid}/reply", json={"body": "Ok"})
        html = (await call(cschool["parent"], "GET", f"/messages/thread/{tid}")).text
        assert "Tess Lions (class teacher)" in html
        assert "Ada Admin (school office)" in html
        assert "School office" in html
        assert cschool["teacher"].email not in html and cschool["admin"].email not in html

    async def test_staff_never_see_parent_phone(self, cschool):
        tid = await self._thread(cschool)
        html = (await call(cschool["admin"], "GET", f"/messages/thread/{tid}")).text
        assert cschool["parent"].whatsapp_phone not in html
        listed = (await call(cschool["admin"], "GET", "/messages?tab=school")).text
        assert cschool["parent"].whatsapp_phone not in listed


# ---------------------------------------------------------------------------
# Guardrails
# ---------------------------------------------------------------------------

class TestGuardrails:
    async def test_five_new_threads_per_day(self, db, cschool):
        for i in range(5):
            r = await contact(cschool["parent"], student=cschool["leo"], body=f"Message {i}")
            assert r.status_code == 200, r.text
        r = await contact(cschool["parent"], student=cschool["leo"], body="Sixth")
        assert r.status_code == 429
        count = (await db.execute(select(Message).where(
            Message.sender_id == cschool["parent"].id,
            Message.message_type == "SCHOOL_CONTACT"))).scalars().all()
        assert len(count) == 5

    async def test_thirty_messages_per_thread_per_day(self, db, cschool):
        r = await contact(cschool["parent"], student=cschool["leo"])
        tid = r.json()["data"]["id"]
        # 29 follow-ups written directly (the root is the 30th message today).
        root = await db.get(Message, uuid.UUID(tid))
        for i in range(29):
            db.add(Message(tenant_id=root.tenant_id, sender_id=cschool["parent"].id,
                           message_type="REPLY", body=f"f{i}", student_id=root.student_id,
                           parent_message_id=root.id, status="SENT"))
        await db.commit()
        r = await call(cschool["parent"], "POST", f"/api/v1/messages/thread/{tid}/reply",
                       json={"body": "one more"})
        assert r.status_code == 429

    async def test_oversized_text_rejected(self, cschool):
        r = await contact(cschool["parent"], student=cschool["leo"], body="x" * 2001)
        assert r.status_code == 422
        assert "2,000" in r.json()["message"]

    async def test_safeguarding_marks_urgent_and_sorts_first(self, db, cschool):
        calm = await contact(cschool["parent"], student=cschool["leo"], body="Homework question")
        scary = await contact(cschool["parent"], student=cschool["leo"], topic="WELLBEING",
                              body="Leo says he is being bullied at break.")
        assert scary.json()["data"]["is_urgent"] is True
        assert calm.json()["data"]["is_urgent"] is False
        assert "in danger right now" in scary.json()["data"]["ack"]
        newer = await contact(cschool["parent"], student=cschool["leo"], body="Another calm one")
        rows = (await call(cschool["admin"], "GET", "/api/v1/messages/contact-threads")).json()["data"]
        assert rows[0]["thread_id"] == scary.json()["data"]["id"]
        assert rows[1]["thread_id"] == newer.json()["data"]["id"]
        html = (await call(cschool["admin"], "GET", "/messages?tab=school")).text
        assert 'data-urgent="true"' in html and "Urgent" in html
        # Staff email subject carries the flag.
        subjects = [e["subject"] for e in cschool["fakes"].emails]
        assert any(s.startswith("Urgent: New message from Leo Parentkid's parent") for s in subjects)

    async def test_office_hours_ack(self, db, cschool):
        tenant = cschool["tenant"]
        tenant.settings = {**tenant.settings, "contact_school": {
            "office_hours": {"days": [], "start": "07:30", "end": "16:00"},
            "reply_expectation_text": "We reply within 2 school days.",
            "emergency_phone": "0800 111 222"}}
        await db.commit()
        ack = (await contact(cschool["parent"], student=cschool["leo"])).json()["data"]["ack"]
        assert "The school is closed now; we'll reply on the next school day." in ack
        assert "We reply within 2 school days." in ack
        assert "For emergencies please call 0800 111 222." in ack

    async def test_office_hours_helper(self, cschool):
        tenant = cschool["tenant"]
        tenant.settings = {**tenant.settings, "timezone": "Africa/Harare", "contact_school": {
            "office_hours": {"days": [0, 1, 2, 3, 4], "start": "07:30", "end": "16:00"}}}
        # Monday 2026-11-30 10:00 Harare (08:00 UTC) open; 18:00 closed; Saturday closed.
        assert contact_service.is_office_open(tenant, datetime(2026, 11, 30, 8, 0, tzinfo=timezone.utc))
        assert not contact_service.is_office_open(tenant, datetime(2026, 11, 30, 16, 0, tzinfo=timezone.utc))
        assert not contact_service.is_office_open(tenant, datetime(2026, 11, 28, 8, 0, tzinfo=timezone.utc))

    async def test_reference_numbering_per_tenant(self, db, cschool):
        a = (await contact(cschool["parent"], student=cschool["leo"])).json()["data"]["reference"]
        b = (await contact(cschool["nia"], student=cschool["zoe"])).json()["data"]["reference"]
        assert (a, b) == ("C-1001", "C-1002")
        other = Tenant(id=uuid.uuid4(), name="Ref Other", slug=f"ref-{uuid.uuid4().hex[:8]}",
                       email="o@ref.test", education_type="PRIMARY_SCHOOL", settings={},
                       is_active=True, onboarding_completed=True)
        other_id = other.id
        db.add(other)
        await db.commit()
        try:
            assert await contact_service.next_reference(db, other_id) == "C-1001"
            await db.commit()
        finally:
            await db.execute(delete(Tenant).where(Tenant.id == other_id))
            await db.commit()


# ---------------------------------------------------------------------------
# Notifications + emails
# ---------------------------------------------------------------------------

class TestFanOut:
    async def test_new_thread_notifies_and_emails_each_recipient(self, db, cschool):
        body = "Leo has a cold today and will stay home. " * 10
        r = await contact(cschool["parent"], student=cschool["leo"], body=body)
        tid = uuid.UUID(r.json()["data"]["id"])
        notes = (await db.execute(select(Notification).where(
            Notification.reference_id == tid))).scalars().all()
        assert {n.user_id for n in notes} == {cschool["admin"].id, cschool["abe"].id,
                                               cschool["teacher"].id}
        assert all(n.notification_type == "MESSAGE_RECEIVED" and n.student_id == cschool["leo"].id
                   and n.reference_type == "message_thread" for n in notes)
        mails = [e for e in cschool["fakes"].emails if e["template"] == "school_contact.html"]
        assert {e["to"] for e in mails} == {cschool["admin"].email, cschool["abe"].email,
                                             cschool["teacher"].email}
        m = mails[0]
        assert m["subject"] == "New message from Leo Parentkid's parent (Absence / late)"
        assert len(m["context"]["preview"]) == 200 and m["context"]["truncated"] is True
        assert m["context"]["thread_url"].endswith(f"/messages/thread/{tid}")
        # Email renders (signed unsubscribe stays in EmailService.send).
        from app.services.email_service import EmailService
        html = EmailService()._render_template("school_contact.html", m["context"])
        assert "Reply in ClassUp" in html and body[:200] in html and body not in html

    async def test_staff_who_opted_out_of_message_email_skipped(self, db, cschool):
        abe = await db.get(User, cschool["abe"].id)
        abe.notification_prefs = {"messages": {"email": False}}
        await db.commit()
        await contact(cschool["parent"], student=cschool["leo"])
        to = {e["to"] for e in cschool["fakes"].emails if e["template"] == "school_contact.html"}
        assert cschool["abe"].email not in to and cschool["admin"].email in to

    async def test_parent_badge_counts_staff_reply(self, db, cschool):
        r = await contact(cschool["parent"], student=cschool["leo"])
        tid = r.json()["data"]["id"]
        await call(cschool["teacher"], "POST", f"/api/v1/messages/thread/{tid}/reply", json={"body": "Hi"})
        n = (await db.execute(select(Notification).where(
            Notification.user_id == cschool["parent"].id,
            Notification.reference_id == uuid.UUID(tid)))).scalars().all()
        assert len(n) == 1 and n[0].student_id == cschool["leo"].id
        assert n[0].title == "Reply from Tess Lions (class teacher)"


# ---------------------------------------------------------------------------
# Attachments
# ---------------------------------------------------------------------------

class TestAttachments:
    async def _upload(self, user, content, name="x.png"):
        return await call(user, "POST", "/api/v1/messages/contact-attachments",
                          files={"file": (name, content, "application/octet-stream")})

    @pytest.mark.parametrize("content,mime", [(PNG, "image/png"), (PDF, "application/pdf")])
    async def test_allowed(self, cschool, content, mime):
        r = await self._upload(cschool["parent"], content)
        assert r.status_code == 200, r.text
        assert r.json()["data"]["content_type"] == mime

    @pytest.mark.parametrize("content", [GIF, EXE, b"hello world"])
    async def test_denied_types(self, cschool, content):
        r = await self._upload(cschool["parent"], content, name="photo.png")
        assert r.status_code == 415

    async def test_oversized_photo(self, cschool):
        r = await self._upload(cschool["parent"], PNG + b"\x00" * (5 * 1024 * 1024))
        assert r.status_code == 413

    async def test_attach_to_message_and_thread_shows_it(self, db, cschool):
        fid = (await self._upload(cschool["parent"], PDF, "note.pdf")).json()["data"]["id"]
        r = await contact(cschool["parent"], student=cschool["leo"], attachment_file_ids=[fid])
        assert r.status_code == 200, r.text
        mid = uuid.UUID(r.json()["data"]["id"])
        rows = (await db.execute(select(MessageAttachment).where(
            MessageAttachment.message_id == mid))).scalars().all()
        assert [str(a.file_entity_id) for a in rows] == [fid]
        html = (await call(cschool["teacher"], "GET", f"/messages/thread/{mid}")).text
        assert f'data-file-id="{fid}"' in html and "note.pdf" in html
        # The class teacher can open it (thread participant); another teacher can't.
        assert (await call(cschool["teacher"], "GET", f"/api/v1/files/{fid}")).status_code == 200
        assert (await call(cschool["other_teacher"], "GET", f"/api/v1/files/{fid}")).status_code == 404

    async def test_cannot_attach_someone_elses_file(self, cschool):
        fid = (await self._upload(cschool["nia"], PNG)).json()["data"]["id"]
        r = await contact(cschool["parent"], student=cschool["leo"], attachment_file_ids=[fid])
        assert r.status_code == 422


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

class TestSettings:
    async def test_get_put_roundtrip(self, db, cschool):
        admin = cschool["admin"]
        r = await call(admin, "PUT", "/api/v1/messages/contact-settings", json={
            "enabled": True, "office_inbox_user_ids": [str(cschool["abe"].id)],
            "office_days": [0, 1, 2], "office_start": "08:00", "office_end": "15:00",
            "reply_expectation_text": "Within 2 days.", "emergency_phone": "0800",
            "replies_as_link_only": True, "whatsapp_enabled": False})
        assert r.status_code == 200, r.text
        data = (await call(admin, "GET", "/api/v1/messages/contact-settings")).json()["data"]
        assert data["office_inbox_user_ids"] == [str(cschool["abe"].id)]
        assert data["replies_as_link_only"] is True and data["whatsapp_enabled"] is False

        tenant = await db.get(Tenant, cschool["tenant"].id, populate_existing=True)
        assert tenant.settings["office_inbox_user_ids"] == [str(cschool["abe"].id)]
        assert contact_service.whatsapp_contact_enabled(tenant) is False

    async def test_rejects_unknown_or_parent_ids(self, cschool):
        r = await call(cschool["admin"], "PUT", "/api/v1/messages/contact-settings", json={
            "office_inbox_user_ids": [str(cschool["parent"].id)]})
        assert r.status_code == 422

    async def test_teacher_and_parent_forbidden(self, cschool):
        for u in (cschool["teacher"], cschool["parent"]):
            assert (await call(u, "GET", "/api/v1/messages/contact-settings")).status_code == 403

    async def test_settings_page(self, cschool):
        html = (await call(cschool["admin"], "GET", "/settings/messaging")).text
        assert 'id="messaging-settings"' in html and "Office team" in html
        assert "Abe Second" in html and "Pam Parent" not in html
        r = await call(cschool["teacher"], "GET", "/settings/messaging")
        assert r.status_code == 302


# ---------------------------------------------------------------------------
# Web pages
# ---------------------------------------------------------------------------

class TestWebPages:
    async def test_compose_offers_both_options_for_child_with_teacher(self, cschool):
        html = (await call(cschool["parent"], "GET",
                           f"/messages/compose?student_id={cschool['leo'].id}")).text
        assert 'id="to-teacher"' in html and 'id="to-school"' in html
        for label in ("Absence / late", "Learning &amp; homework", "Wellbeing / concern",
                      "Fees", "Transport", "Other"):
            assert label in html
        assert '<option value="family"' in html  # two children → Whole family option

    async def test_compose_single_child_no_family(self, cschool):
        html = (await call(cschool["nia"], "GET", "/messages/compose")).text
        assert '<option value="family"' not in html and 'id="to-school"' in html

    async def test_staff_compose_has_no_school_option(self, cschool):
        html = (await call(cschool["teacher"], "GET", "/messages/compose")).text
        assert 'id="to-school"' not in html

    async def test_contact_tab_for_staff_only(self, cschool):
        await contact(cschool["parent"], student=cschool["leo"])
        admin_html = (await call(cschool["admin"], "GET", "/messages?tab=school")).text
        assert 'id="contact-inbox"' in admin_html and "Leo Parentkid" in admin_html
        assert "Waiting for reply" in admin_html
        parent_html = (await call(cschool["parent"], "GET", "/messages?tab=school")).text
        assert 'id="contact-inbox"' not in parent_html and 'id="tab-school-contact"' not in parent_html

    async def test_staff_thread_composer_clears_the_tab_bar(self, cschool):
        """Android tablet report (2026-12-11): the composer sat under the
        floating tab bar. Below md the staff thread is a full-screen chat
        (tab bar hidden); from md up it is sized from the real header."""
        r = await contact(cschool["parent"], student=cschool["leo"])
        tid = r.json()["data"]["id"]
        html = (await call(cschool["teacher"], "GET", f"/messages/thread/{tid}")).text
        assert "cu-thread-screen" in html and 'class="cu-thread flex flex-col"' in html
        assert "cu-thread-composer" in html and "100vh-48px" not in html
        from pathlib import Path
        css = Path("app/static/css/app.css").read_text(encoding="utf-8")
        assert "body.cu-thread-screen .cu-tabbar" in css
        assert "calc(100dvh - 7rem)" in css

    async def test_deep_link_preserves_next(self, cschool):
        r = await contact(cschool["parent"], student=cschool["leo"])
        tid = r.json()["data"]["id"]
        resp = await call(None, "GET", f"/messages/thread/{tid}")
        assert resp.status_code == 302
        assert resp.headers["location"] == f"/login?next=/messages/thread/{tid}"


# ---------------------------------------------------------------------------
# Query budgets for the staff contact inbox
# ---------------------------------------------------------------------------

BUDGET = {
    ("admin", "/messages?tab=school"): 10,
    ("teacher", "/messages?tab=school"): 13,
    ("admin", "/api/v1/messages/contact-threads"): 9,
    ("teacher", "/api/v1/messages/contact-threads"): 9,
}


async def _count(user, path) -> int:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        cookies={"access_token": token(user)},
    ) as client:
        await client.get(path)
        resp = await client.get(path)
    assert resp.status_code == 200, (path, resp.status_code)
    m = _QUERIES.search(resp.headers.get("server-timing", ""))
    assert m, resp.headers.get("server-timing")
    return int(m.group(1))


class TestQueryBudgets:
    @pytest.mark.parametrize("role,path", sorted(BUDGET))
    async def test_within_budget(self, cschool, role, path):
        for i in range(2):
            await contact(cschool["parent"], student=cschool["leo"], body=f"m{i}")
        user = {"admin": cschool["admin"], "teacher": cschool["teacher"]}[role]
        n = await _count(user, path)
        assert n <= BUDGET[(role, path)], f"{role} {path}: {n} queries > {BUDGET[(role, path)]}"

    async def test_does_not_grow_with_threads(self, cschool):
        await contact(cschool["parent"], student=cschool["leo"], body="first")
        few = await _count(cschool["admin"], "/messages?tab=school")
        for i in range(4):
            await contact(cschool["nia"], student=cschool["zoe"], body=f"z{i}")
        many = await _count(cschool["admin"], "/messages?tab=school")
        assert many == few
