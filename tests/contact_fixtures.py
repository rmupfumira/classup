"""Shared fixtures for the Contact-the-school tests (web/API and WhatsApp).

Built on the WP6 school (``tests.test_api.test_route_speed_wp6.school``):

* admin Ada (office team by default), a second admin Abe
* teacher Tess = class teacher of Lions; Tom = class teacher of Tigers
* Sam = subject teacher on Lions (ClassSubjectTeacher, NOT a class teacher)
* parent Pam: Leo (Lions) + Tia (Tigers); co-parent Cara also linked to Leo
* other family Otto: Lara (Lions) + Toby (Tigers)
* parent Nia: one child, Zoe, in Zebras — a class with no class teacher

WhatsApp is on for the tenant and the plan; Pam, Nia and Cara have a
WhatsApp number and are opted in. Nothing here talks to Meta, R2 or an
email server: the WhatsApp service, R2 storage and EmailService.send
are replaced with in-memory fakes.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from dataclasses import dataclass, field
from unittest.mock import patch

import httpx
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.main import app
from app.models import (
    ClassSubject, FileEntity, ParentStudent, SchoolClass, Student, Subject, TeacherClass,
    User, WhatsAppInboundMessage,
)
from app.models.academic import ClassSubjectTeacher
from app.models.subscription import TenantSubscription
from app.models.user import Role
from app.models.whatsapp_outbound import WhatsAppOutboundMessage
from app.utils.security import create_access_token, hash_password
from tests.test_api.test_route_speed_wp6 import school  # noqa: F401  (fixture)

def _image(fmt: str) -> bytes:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (4, 4), (200, 10, 10)).save(buf, fmt)
    return buf.getvalue()


PNG = _image("PNG")
JPEG = _image("JPEG")
PDF = b"%PDF-1.4\n" + b"0" * 64
GIF = b"GIF89a" + b"\x00" * 64
EXE = b"MZ\x90\x00" + b"\x00" * 64


def user_row(tenant_id, first, last, role, **kw) -> User:
    return User(
        id=uuid.uuid4(), tenant_id=tenant_id,
        email=f"{first.lower()}-{uuid.uuid4().hex[:8]}@contact.test",
        password_hash=hash_password("x"), first_name=first, last_name=last,
        role=role, is_active=True, language="en", **kw,
    )


def wa_phone() -> str:
    return "2771" + str(uuid.uuid4().int)[:7]


@dataclass
class FakeWhatsApp:
    """Stands in for WhatsAppService; records every send."""

    is_configured: bool = True
    template_ok: bool = True
    calls: list = field(default_factory=list)
    media: dict = field(default_factory=dict)

    def _ok(self):
        return {"messages": [{"id": f"wamid.{uuid.uuid4().hex[:10]}"}]}

    async def send_text_message(self, to_phone, body, preview_url=False):
        self.calls.append(("text", to_phone, body))
        return self._ok()

    async def send_interactive_buttons(self, to_phone, body, buttons, header=None, footer=None):
        self.calls.append(("buttons", to_phone, body, buttons))
        return self._ok()

    async def send_interactive_list(self, to_phone, body, button_text, sections, header=None, footer=None):
        self.calls.append(("list", to_phone, body, sections))
        return self._ok()

    async def send_school_reply(self, to_phone, school_name=None, child_name=None,
                                thread_id=None, language="en_US"):
        self.calls.append(("template", to_phone, school_name, child_name, thread_id, language))
        return self._ok() if self.template_ok else None

    async def send_announcement(self, *a, **kw):
        self.calls.append(("announcement", a, kw))
        return self._ok()

    async def send_image_from_bytes(self, to_phone, image_bytes, mime_type, caption=None):
        self.calls.append(("image", to_phone, mime_type))
        return self._ok()

    async def send_document_from_bytes(self, to_phone, file_bytes, mime_type, filename, caption=None):
        self.calls.append(("document", to_phone, filename))
        return self._ok()

    async def download_media(self, media_id):
        return self.media.get(media_id)

    def kinds(self) -> list[str]:
        return [c[0] for c in self.calls]


@dataclass
class Fakes:
    wa: FakeWhatsApp
    emails: list
    r2: dict


@pytest_asyncio.fixture
async def fakes():
    wa = FakeWhatsApp()
    emails: list = []
    r2: dict = {}

    async def fake_send(self, to, subject, template_name, context, **kw):
        emails.append({"to": to, "subject": subject, "template": template_name, "context": context})
        return "fake-id"

    async def fake_put(self, storage_path, content, content_type):
        r2[storage_path] = (content, content_type)

    async def fake_read(self, entity):
        return r2.get(entity.storage_path, (b"", None))[0]

    async def fake_svc(_db):
        return wa

    with patch("app.services.email_service.EmailService.send", fake_send), \
         patch("app.services.file_service.FileService.put_object", fake_put), \
         patch("app.services.file_service.FileService.read_bytes", fake_read), \
         patch("app.services.whatsapp_service.get_whatsapp_service_from_db", fake_svc), \
         patch("app.services.parent_notifier.get_whatsapp_service_from_db", fake_svc):
        yield Fakes(wa=wa, emails=emails, r2=r2)


@pytest_asyncio.fixture
async def cschool(db: AsyncSession, school, fakes):  # noqa: F811
    tid = school["tenant"].id
    tenant = school["tenant"]
    tenant.phone = "+263 24 2000 111"
    tenant.settings = {
        **(tenant.settings or {}),
        "features": {**((tenant.settings or {}).get("features") or {}), "whatsapp_enabled": True},
        # Always open so acknowledgements are stable; office-hours tests override.
        "contact_school": {"office_hours": {"days": [0, 1, 2, 3, 4, 5, 6],
                                            "start": "00:00", "end": "23:59"}},
    }
    sub = (await db.execute(select(TenantSubscription).where(
        TenantSubscription.tenant_id == tid))).scalar_one()
    plan = sub.plan
    plan.features = {**(plan.features or {}), "whatsapp_enabled": True}

    zebras = SchoolClass(id=uuid.uuid4(), tenant_id=tid, name="Zebras C", is_active=True,
                         grade_level="Grade 3")
    abe = user_row(tid, "Abe", "Second", Role.SCHOOL_ADMIN.value)
    sam = user_row(tid, "Sam", "Subject", Role.TEACHER.value)
    # Pam, Nia and Cara have connected their numbers (F-02 verification);
    # tests of the unverified path clear whatsapp_verified_at themselves.
    verified = datetime.now(timezone.utc)
    cara = user_row(tid, "Cara", "Coparent", Role.PARENT.value,
                    whatsapp_phone=wa_phone(), whatsapp_opted_in=True,
                    whatsapp_verified_at=verified)
    nia = user_row(tid, "Nia", "Single", Role.PARENT.value,
                   whatsapp_phone=wa_phone(), whatsapp_opted_in=True,
                   whatsapp_verified_at=verified)
    db.add_all([zebras, abe, sam, cara, nia])
    pam = school["parent"]
    pam.whatsapp_phone = wa_phone()
    pam.whatsapp_opted_in = True
    pam.whatsapp_verified_at = verified
    await db.flush()
    zoe = Student(id=uuid.uuid4(), tenant_id=tid, first_name="Zoe", last_name="Zebra",
                  class_id=zebras.id, is_active=True)
    subject = Subject(id=uuid.uuid4(), tenant_id=tid, name="Art", code=f"ART-{uuid.uuid4().hex[:4]}",
                      is_active=True)
    db.add_all([zoe, subject])
    await db.flush()
    db.add_all([
        ParentStudent(id=uuid.uuid4(), parent_id=nia.id, student_id=zoe.id,
                      relationship_type="PARENT", is_primary=True),
        ParentStudent(id=uuid.uuid4(), parent_id=cara.id, student_id=school["leo"].id,
                      relationship_type="PARENT", is_primary=False),
        ClassSubject(id=uuid.uuid4(), class_id=school["lions"].id, subject_id=subject.id,
                     is_compulsory=True, display_order=0),
    ])
    await db.flush()
    db.add(ClassSubjectTeacher(id=uuid.uuid4(), class_id=school["lions"].id,
                               subject_id=subject.id, teacher_id=sam.id))
    await db.commit()
    data = {**school, "zebras": zebras, "zoe": zoe, "abe": abe, "sam": sam, "cara": cara,
            "nia": nia, "fakes": fakes}
    try:
        yield data
    finally:
        # Commit, not rollback: a rollback expires the WP6 fixture's objects
        # before its own teardown reads them.
        await db.commit()
        user_ids = [u.id for u in (school["parent"], cara, nia, school["other_parent"])]
        await db.execute(delete(WhatsAppInboundMessage).where(
            WhatsAppInboundMessage.matched_user_id.in_(user_ids)))
        await db.execute(delete(WhatsAppOutboundMessage).where(
            WhatsAppOutboundMessage.tenant_id == tid))
        await db.execute(delete(FileEntity).where(FileEntity.tenant_id == tid))
        await db.commit()


def token(user) -> str:
    return create_access_token(user.id, user.tenant_id, user.role, f"{user.first_name} {user.last_name}")


async def call(user, method: str, path: str, **kw) -> httpx.Response:
    cookies = {"access_token": token(user)} if user is not None else {}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", cookies=cookies,
    ) as client:
        return await client.request(method, path, **kw)


async def contact(user, *, student=None, topic="ABSENCE", body="Leo has a cold today.", **extra):
    payload = {"to": "school", "topic": topic, "body": body, **extra}
    if student is not None:
        payload["student_id"] = str(student.id)
    return await call(user, "POST", "/api/v1/messages", json=payload)
