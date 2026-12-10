"""A parent opens a thread whose newest message is their own (staging
500: the Sent / Seen receipt lazy-loaded the message's recipients)."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import update

from app.main import app
from app.models import ParentStudent, Student, User
from app.models.message import Message, MessageRecipient
from app.models.user import Role
from app.utils.security import create_access_token, hash_password


def _client(user: User) -> httpx.AsyncClient:
    token = create_access_token(user.id, user.tenant_id, user.role, f"{user.first_name} {user.last_name}")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                             cookies={"access_token": token})


async def test_parent_thread_with_own_last_message(db, test_tenant, test_teacher, test_class):
    parent = User(id=uuid.uuid4(), tenant_id=test_tenant.id, email=f"p-{uuid.uuid4().hex[:6]}@thread.test",
                  password_hash=hash_password("x"), first_name="Pat", last_name="Parent",
                  role=Role.PARENT.value, is_active=True)
    kid = Student(id=uuid.uuid4(), tenant_id=test_tenant.id, first_name="Kid", last_name="Parent",
                  class_id=test_class.id, is_active=True)
    db.add_all([parent, kid])
    await db.flush()
    db.add(ParentStudent(id=uuid.uuid4(), parent_id=parent.id, student_id=kid.id,
                         relationship_type="PARENT", is_primary=True))
    now = datetime.now(timezone.utc)
    root = Message(id=uuid.uuid4(), tenant_id=test_tenant.id, sender_id=test_teacher.id,
                   message_type="STUDENT_MESSAGE", subject="Homework", body="Please check the homework.",
                   student_id=kid.id, created_at=now - timedelta(hours=2))
    reply = Message(id=uuid.uuid4(), tenant_id=test_tenant.id, sender_id=parent.id,
                    message_type="REPLY", subject="Re: Homework", body="Thanks, will do.",
                    student_id=kid.id, parent_message_id=root.id, created_at=now - timedelta(hours=1))
    db.add_all([root, reply])
    await db.flush()
    db.add_all([
        MessageRecipient(id=uuid.uuid4(), message_id=root.id, user_id=parent.id),
        MessageRecipient(id=uuid.uuid4(), message_id=reply.id, user_id=test_teacher.id),
    ])
    await db.commit()

    async with _client(parent) as c:
        page = await c.get(f"/messages/thread/{root.id}")
    assert page.status_code == 200, page.text[:500]
    assert 'data-receipt="sent"' in page.text

    await db.execute(update(MessageRecipient).where(MessageRecipient.message_id == reply.id)
                     .values(is_read=True))
    await db.commit()
    async with _client(parent) as c:
        page = await c.get(f"/messages/thread/{root.id}")
    assert page.status_code == 200
    assert 'data-receipt="seen"' in page.text
