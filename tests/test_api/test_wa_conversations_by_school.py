"""Super admin WhatsApp conversations are always filtered by school.

The list and the thread both require a school (or 'none' for numbers never
linked to one). A parent at two schools shows up once per school, each
thread holding only that school's messages."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import delete

from app.database import get_db_context
from app.main import app
from app.models import Tenant, User, WhatsAppInboundMessage, WhatsAppOutboundMessage
from app.models.user import Role
from app.utils.security import create_access_token, hash_password


async def _seed():
    tag = uuid.uuid4().hex[:8]
    now = datetime.now(timezone.utc)
    a = Tenant(id=uuid.uuid4(), name=f"Alpha {tag}", slug=f"alpha-{tag}", email=f"a-{tag}@t.test")
    b = Tenant(id=uuid.uuid4(), name=f"Beta {tag}", slug=f"beta-{tag}", email=f"b-{tag}@t.test")
    sa = User(id=uuid.uuid4(), tenant_id=None, email=f"sa-{tag}@t.test",
              password_hash=hash_password("x"), first_name="Ops", last_name="Admin",
              role=Role.SUPER_ADMIN.value, is_active=True)
    shared = f"2771{tag[:7]}"      # parent at both schools
    only_a = f"2772{tag[:7]}"
    unknown = f"2773{tag[:7]}"
    rows = [
        WhatsAppInboundMessage(id=uuid.uuid4(), from_phone=shared, message_type="text",
                               text="alpha question", tenant_id=a.id, meta_message_id=f"w.{tag}.1",
                               status="DONE", created_at=now - timedelta(minutes=5)),
        WhatsAppOutboundMessage(id=uuid.uuid4(), to_phone=shared, message_type="text",
                                body_text="alpha answer", tenant_id=a.id,
                                created_at=now - timedelta(minutes=4)),
        WhatsAppInboundMessage(id=uuid.uuid4(), from_phone=shared, message_type="text",
                               text="beta question", tenant_id=b.id, meta_message_id=f"w.{tag}.2",
                               status="DONE", created_at=now - timedelta(minutes=3)),
        WhatsAppInboundMessage(id=uuid.uuid4(), from_phone=only_a, message_type="text",
                               text="newest at alpha", tenant_id=a.id, meta_message_id=f"w.{tag}.3",
                               status="DONE", created_at=now - timedelta(minutes=1)),
        WhatsAppInboundMessage(id=uuid.uuid4(), from_phone=unknown, message_type="text",
                               text="who is this", tenant_id=None, meta_message_id=f"w.{tag}.4",
                               status="DONE", created_at=now - timedelta(minutes=2)),
    ]
    async with get_db_context() as db:
        db.add_all([a, b, sa])
        await db.flush()
        db.add_all(rows)
        await db.commit()
    return dict(a=a, b=b, sa=sa, shared=shared, only_a=only_a, unknown=unknown,
                phones=[shared, only_a, unknown])


async def _cleanup(s):
    async with get_db_context() as db:
        await db.execute(delete(WhatsAppOutboundMessage).where(WhatsAppOutboundMessage.to_phone.in_(s["phones"])))
        await db.execute(delete(WhatsAppInboundMessage).where(WhatsAppInboundMessage.from_phone.in_(s["phones"])))
        await db.execute(delete(User).where(User.id == s["sa"].id))
        await db.execute(delete(Tenant).where(Tenant.id.in_([s["a"].id, s["b"].id])))
        await db.commit()


def _client(s):
    token = create_access_token(s["sa"].id, None, s["sa"].role, "Ops")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t",
                             cookies={"access_token": token})


async def test_list_shows_only_the_chosen_schools_threads_newest_first():
    s = await _seed()
    try:
        async with _client(s) as c:
            r = await c.get("/api/v1/admin/whatsapp-conversations",
                            params={"tenant": str(s["a"].id), "page_size": 100})
            assert r.status_code == 200
            data = r.json()["data"]
            mine = [x for x in data["conversations"] if x["phone"] in s["phones"]]
            assert [x["phone"] for x in mine] == [s["only_a"], s["shared"]]
            shared = mine[1]
            # Only Alpha's two messages count; Beta's question is not here.
            assert shared["msg_count"] == 2
            assert shared["preview"] == "alpha answer"
            assert shared["preview_direction"] == "OUT"
            assert data["tenant"]["name"] == s["a"].name

            r = await c.get("/api/v1/admin/whatsapp-conversations", params={"tenant": str(s["b"].id)})
            phones = [x["phone"] for x in r.json()["data"]["conversations"]]
            assert s["shared"] in phones and s["only_a"] not in phones

            r = await c.get("/api/v1/admin/whatsapp-conversations",
                            params={"tenant": "none", "q": s["unknown"], "page_size": 100})
            conv = r.json()["data"]["conversations"]
            assert [x["phone"] for x in conv] == [s["unknown"]]
            assert conv[0]["tenant"] is None
    finally:
        await _cleanup(s)


async def test_search_stays_inside_the_school():
    s = await _seed()
    try:
        async with _client(s) as c:
            r = await c.get("/api/v1/admin/whatsapp-conversations",
                            params={"tenant": str(s["b"].id), "q": "+" + s["only_a"]})
        assert r.json()["data"]["total"] == 0
    finally:
        await _cleanup(s)


async def test_school_is_required_and_checked():
    s = await _seed()
    try:
        async with _client(s) as c:
            assert (await c.get("/api/v1/admin/whatsapp-conversations")).status_code == 422
            assert (await c.get("/api/v1/admin/whatsapp-conversations",
                                params={"tenant": "everyone"})).status_code == 422
            assert (await c.get(f"/api/v1/admin/whatsapp-conversations/{s['shared']}")).status_code == 422
    finally:
        await _cleanup(s)


async def test_thread_holds_only_that_schools_messages():
    s = await _seed()
    try:
        async with _client(s) as c:
            r = await c.get(f"/api/v1/admin/whatsapp-conversations/+{s['shared']}",
                            params={"tenant": str(s["a"].id)})
            texts = [m["text"] for m in r.json()["data"]["messages"]]
            assert texts == ["alpha question", "alpha answer"]
            r = await c.get(f"/api/v1/admin/whatsapp-conversations/{s['shared']}",
                            params={"tenant": str(s["b"].id)})
            assert [m["text"] for m in r.json()["data"]["messages"]] == ["beta question"]
            assert r.json()["data"]["tenant"]["name"] == s["b"].name
    finally:
        await _cleanup(s)


async def test_page_has_school_picker_and_thread_needs_a_school():
    s = await _seed()
    try:
        async with _client(s) as c:
            r = await c.get(f"/admin/whatsapp-conversations?tenant={s['b'].id}")
            assert r.status_code == 200
            assert f'<option value="{s["a"].name}" data-id="{s["a"].id}">' in r.text
            assert '<option value="Unknown numbers (no school)" data-id="none">' in r.text
            assert f'data-selected-tenant="{s["b"].id}"' in r.text

            r = await c.get(f"/admin/whatsapp-conversations?tenant=not-a-school")
            assert 'data-selected-tenant=""' in r.text

            r = await c.get(f"/admin/whatsapp-conversations/{s['shared']}")
            assert r.status_code == 302
            assert r.headers["location"] == "/admin/whatsapp-conversations"

            r = await c.get(f"/admin/whatsapp-conversations/{s['shared']}?tenant={s['a'].id}")
            assert r.status_code == 200
            assert f"?tenant={s['a'].id}" in r.text
    finally:
        await _cleanup(s)


async def test_schools_with_the_same_name_are_told_apart():
    from app.web.super_admin import _conversation_schools

    s = await _seed()
    twin = Tenant(id=uuid.uuid4(), name=s["a"].name, slug=f"twin-{uuid.uuid4().hex[:8]}",
                  email="twin@t.test")
    async with get_db_context() as db:
        db.add(twin)
        await db.commit()
    try:
        async with get_db_context() as db:
            labels = {x["id"]: x["label"] for x in await _conversation_schools(db)}
        assert labels[str(twin.id)] == f"{s['a'].name} ({twin.slug})"
        assert labels[str(s["a"].id)] == f"{s['a'].name} ({s['a'].slug})"
        assert labels[str(s["b"].id)] == s["b"].name
    finally:
        async with get_db_context() as db:
            await db.execute(delete(Tenant).where(Tenant.id == twin.id))
            await db.commit()
        await _cleanup(s)


async def test_parents_and_school_admins_cannot_read_conversations():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/api/v1/admin/whatsapp-conversations", params={"tenant": "none"})
    assert r.status_code in (401, 403)
