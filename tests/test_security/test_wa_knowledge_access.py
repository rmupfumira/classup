"""T9 security: the knowledge API and pages are for SCHOOL_ADMINs of the
school that owns the document, behind the ``whatsapp_ai_enabled`` feature.

- TEACHER and PARENT get 403 on every endpoint (and are sent away from
  the pages);
- another school's admin cannot see, change, submit, approve, publish,
  withdraw, archive or delete a document or version (404, the rows are
  untouched) nor find it through search;
- uploads that are not PDFs are refused before anything is stored.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager

import httpx
import pytest_asyncio
from sqlalchemy import select

from app.models.knowledge import KnowledgeDocument, KnowledgeDocumentVersion, KnowledgeSection
from app.utils.security import create_access_token
from tests.test_services import wa_c_support as s

BASE = "/api/v1/knowledge"
BODY = "Lunch boxes are labelled with the learner's name."


@asynccontextmanager
async def client_for(user):
    from app.main import app

    token = create_access_token(user.id, user.tenant_id, user.role, user.first_name)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        cookies={"access_token": token}, headers={"Authorization": f"Bearer {token}"},
    ) as client:
        yield client


@pytest_asyncio.fixture
async def school_a(db):
    fam = await s.make_family(db, ai=True, with_data=False)
    try:
        yield fam
    finally:
        await s.cleanup(fam)


@pytest_asyncio.fixture
async def school_b(db):
    fam = await s.make_family(db, ai=True, with_data=False)
    try:
        yield fam
    finally:
        await s.cleanup(fam)


async def _document(fam) -> dict:
    async with client_for(fam.admin) as c:
        r = await c.post(f"{BASE}/documents", json={"title": "Lunch boxes", "language": "en",
                                                    "body": BODY})
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        return {"doc": data["document_id"], "version": data["id"],
                "section": data["sections"][0]["id"]}


def _calls(ids: dict):
    pdf = {"file": ("policy.pdf", b"%PDF-1.4 not really", "application/pdf")}
    d, v, sec = ids["doc"], ids["version"], ids["section"]
    return [
        ("GET", f"{BASE}/documents", {}),
        ("POST", f"{BASE}/documents", {"json": {"title": "T", "body": "B", "language": "en"}}),
        ("POST", f"{BASE}/documents/upload", {"files": pdf, "data": {"language": "en"}}),
        ("GET", f"{BASE}/settings", {}),
        ("PUT", f"{BASE}/settings", {"json": {"require_second_approver": False}}),
        ("GET", f"{BASE}/search", {"params": {"q": "lunch"}}),
        ("GET", f"{BASE}/documents/{d}", {}),
        ("PUT", f"{BASE}/documents/{d}", {"json": {"title": "Renamed by an outsider"}}),
        ("POST", f"{BASE}/documents/{d}/versions", {"json": {}}),
        ("POST", f"{BASE}/documents/{d}/archive", {}),
        ("GET", f"{BASE}/versions/{v}", {}),
        ("PUT", f"{BASE}/versions/{v}", {"json": {"review_due_at": "2099-01-01"}}),
        ("PUT", f"{BASE}/versions/{v}/sections/{sec}", {"json": {"body": "Changed."}}),
        ("POST", f"{BASE}/versions/{v}/submit", {}),
        ("POST", f"{BASE}/versions/{v}/return", {}),
        ("POST", f"{BASE}/versions/{v}/approve", {}),
        ("POST", f"{BASE}/versions/{v}/publish", {}),
        ("POST", f"{BASE}/versions/{v}/withdraw", {"json": {"reason": "outsider"}}),
        ("POST", f"{BASE}/versions/{v}/countersign", {}),
        ("POST", f"{BASE}/versions/{v}/renew-review", {"json": {}}),
        ("POST", f"{BASE}/versions/{v}/retry", {}),
        ("DELETE", f"{BASE}/versions/{v}", {}),
    ]


async def _state(ids: dict) -> tuple:
    from app.database import async_session_factory

    async with async_session_factory() as fresh:   # what the API committed
        doc = await fresh.get(KnowledgeDocument, uuid.UUID(ids["doc"]))
        version = await fresh.get(KnowledgeDocumentVersion, uuid.UUID(ids["version"]))
        body = (await fresh.execute(select(KnowledgeSection.body).where(
            KnowledgeSection.id == uuid.UUID(ids["section"])))).scalar_one()
    return doc.title, doc.archived_at, version.status, version.deleted_at, body


UNTOUCHED = ("Lunch boxes", None, "EXTRACTED", None, BODY)


async def test_teacher_and_parent_get_403_everywhere(db, school_a):
    ids = await _document(school_a)
    for user in (school_a.teacher, school_a.parent):
        async with client_for(user) as c:
            for method, url, kw in _calls(ids):
                r = await c.request(method, url, **kw)
                assert r.status_code == 403, (user.role, method, url, r.status_code)
            for page in ("/settings/knowledge", "/settings/knowledge/new",
                         f"/settings/knowledge/{ids['doc']}"):
                r = await c.get(page, follow_redirects=False)
                assert r.status_code == 302 and r.headers["location"] == "/dashboard"
    assert await _state(ids) == UNTOUCHED


async def test_other_schools_admin_cannot_reach_a_document(db, school_a, school_b):
    ids = await _document(school_a)
    async with client_for(school_b.admin) as c:
        for method, url, kw in _calls(ids):
            if ids["doc"] not in url and ids["version"] not in url:
                continue
            r = await c.request(method, url, **kw)
            assert r.status_code == 404, (method, url, r.status_code)
        listed = (await c.get(f"{BASE}/documents")).json()["data"]
        assert ids["doc"] not in {d["id"] for d in listed}
        # The library UI answers another school's ids with 404 (no hint
        # that the document exists), for the document link and the version page.
        page = await c.get(f"/settings/knowledge/{ids['doc']}", follow_redirects=False)
        assert page.status_code == 404
        page = await c.get(f"/settings/knowledge/versions/{ids['version']}", follow_redirects=False)
        assert page.status_code == 404
        # A new upload "into" the other school's document is refused too.
        r = await c.post(f"{BASE}/documents/upload", data={"document_id": ids["doc"]},
                         files={"file": ("p.pdf", b"%PDF-1.4 x", "application/pdf")})
        assert r.status_code == 404
    assert await _state(ids) == UNTOUCHED


async def test_published_document_is_not_searchable_by_another_school(db, school_a, school_b):
    ids = await _document(school_a)
    async with client_for(school_a.admin) as c:
        assert (await c.post(f"{BASE}/versions/{ids['version']}/submit")).status_code == 200
        r = await c.post(f"{BASE}/versions/{ids['version']}/approve")
        if r.status_code == 403:            # a second approver is required
            from app.models import User
            from app.models.user import Role
            from app.utils.security import hash_password

            second = User(id=uuid.uuid4(), tenant_id=school_a.tenant_id,
                          email=f"adm2-{uuid.uuid4().hex[:8]}@t9.test",
                          password_hash=hash_password("x"), first_name="Bo", last_name="Two",
                          role=Role.SCHOOL_ADMIN.value, is_active=True)
            db.add(second)
            await db.commit()
            async with client_for(second) as c2:
                r = await c2.post(f"{BASE}/versions/{ids['version']}/approve")
        assert r.status_code == 200, r.text
        assert (await c.post(f"{BASE}/versions/{ids['version']}/publish")).status_code == 200
        own = (await c.get(f"{BASE}/search", params={"q": "lunch boxes labelled",
                                                     "language": "en"})).json()["data"]
        assert own["no_answer"] is False
    async with client_for(school_b.admin) as c:
        other = (await c.get(f"{BASE}/search", params={"q": "lunch boxes labelled",
                                                       "language": "en"})).json()["data"]
        assert other["no_answer"] is True and other["hits"] == []
        assert other["reason"] == "NO_CONTENT"


async def test_non_pdf_upload_is_refused(db, school_a):
    async with client_for(school_a.admin) as c:
        for name, content in (("evil.pdf", b"<script>alert(1)</script>"),
                              ("doc.exe", b"MZ\x90\x00binary")):
            r = await c.post(f"{BASE}/documents/upload", data={"language": "en"},
                             files={"file": (name, content, "application/pdf")})
            assert r.status_code == 422, r.text
        assert (await c.get(f"{BASE}/documents")).json()["data"] == []


async def test_feature_off_is_402(db):
    fam = await s.make_family(db, ai=False, with_data=False)
    try:
        async with client_for(fam.admin) as c:
            assert (await c.get(f"{BASE}/documents")).status_code == 402
    finally:
        await s.cleanup(fam)
