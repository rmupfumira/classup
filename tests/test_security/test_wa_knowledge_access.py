"""T9 security: the knowledge API and pages are for SCHOOL_ADMINs of the
school that owns the article, behind the ``whatsapp_ai_enabled`` feature.

- TEACHER and PARENT get 403 on every endpoint (and are sent away from
  the pages);
- another school's admin cannot see, change, approve, archive or delete
  an article (404, the row is untouched) nor find it through search;
- uploads that are not PDFs are refused before anything is stored.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager

import httpx
import pytest_asyncio
from sqlalchemy import select

from app.models.knowledge_article import KnowledgeArticle
from app.utils.security import create_access_token
from tests.test_services import wa_c_support as s

BASE = "/api/v1/knowledge"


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


async def _article(fam) -> str:
    async with client_for(fam.admin) as c:
        r = await c.post(BASE, json={"title": "Lunch boxes", "language": "en",
                                     "body": "Lunch boxes are labelled with the learner's name."})
        assert r.status_code == 200, r.text
        return r.json()["data"]["id"]


def _calls(aid: str):
    pdf = {"file": ("policy.pdf", b"%PDF-1.4 not really", "application/pdf")}
    return [
        ("GET", BASE, {}), ("POST", BASE, {"json": {"title": "T", "body": "B", "language": "en"}}),
        ("GET", f"{BASE}/settings", {}),
        ("PUT", f"{BASE}/settings", {"json": {"require_second_approver": False}}),
        ("GET", f"{BASE}/search", {"params": {"q": "lunch"}}),
        ("GET", f"{BASE}/sources", {}),
        ("POST", f"{BASE}/import-pdf", {"files": pdf, "data": {"language": "en"}}),
        ("GET", f"{BASE}/{aid}", {}), ("GET", f"{BASE}/{aid}/versions", {}),
        ("PUT", f"{BASE}/{aid}", {"json": {"body": "Changed by an outsider."}}),
        ("POST", f"{BASE}/{aid}/submit", {}), ("POST", f"{BASE}/{aid}/return-to-draft", {}),
        ("POST", f"{BASE}/{aid}/approve", {}), ("POST", f"{BASE}/{aid}/archive", {}),
        ("POST", f"{BASE}/{aid}/new-version", {}),
        ("POST", f"{BASE}/{aid}/renew-review", {"json": {}}),
        ("DELETE", f"{BASE}/{aid}", {}),
    ]


async def _body(db, aid: str) -> tuple[str, str]:
    from app.database import async_session_factory

    async with async_session_factory() as fresh:   # what the API committed
        row = (await fresh.execute(select(KnowledgeArticle.body, KnowledgeArticle.status)
                                   .where(KnowledgeArticle.id == uuid.UUID(aid)))).one()
    return row.body, row.status


async def test_teacher_and_parent_get_403_everywhere(db, school_a):
    aid = await _article(school_a)
    for user in (school_a.teacher, school_a.parent):
        async with client_for(user) as c:
            for method, url, kw in _calls(aid):
                r = await c.request(method, url, **kw)
                assert r.status_code == 403, (user.role, method, url, r.status_code)
            for page in ("/settings/knowledge", "/settings/knowledge/new",
                         f"/settings/knowledge/{aid}"):
                r = await c.get(page, follow_redirects=False)
                assert r.status_code == 302 and r.headers["location"] == "/dashboard"
    assert await _body(db, aid) == ("Lunch boxes are labelled with the learner's name.",
                                    "DRAFT")


async def test_other_schools_admin_cannot_reach_an_article(db, school_a, school_b):
    aid = await _article(school_a)
    async with client_for(school_b.admin) as c:
        for method, url, kw in _calls(aid):
            if aid not in url:
                continue
            r = await c.request(method, url, **kw)
            assert r.status_code == 404, (method, url, r.status_code)
        listed = (await c.get(BASE)).json()["data"]
        assert aid not in {a["id"] for a in listed}
        page = await c.get(f"/settings/knowledge/{aid}", follow_redirects=False)
        assert page.status_code == 302 and page.headers["location"] == "/settings/knowledge"
    assert await _body(db, aid) == ("Lunch boxes are labelled with the learner's name.",
                                    "DRAFT")


async def test_published_article_is_not_searchable_by_another_school(db, school_a, school_b):
    aid = await _article(school_a)
    async with client_for(school_a.admin) as c:
        assert (await c.post(f"{BASE}/{aid}/submit")).status_code == 200
        r = await c.post(f"{BASE}/{aid}/approve")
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
                r = await c2.post(f"{BASE}/{aid}/approve")
        assert r.status_code == 200, r.text
        own = (await c.get(f"{BASE}/search", params={"q": "lunch boxes labelled",
                                                     "language": "en"})).json()["data"]
        assert own["no_answer"] is False
    async with client_for(school_b.admin) as c:
        other = (await c.get(f"{BASE}/search", params={"q": "lunch boxes labelled",
                                                       "language": "en"})).json()["data"]
        assert other["no_answer"] is True and other["hits"] == []


async def test_non_pdf_upload_is_refused(db, school_a):
    async with client_for(school_a.admin) as c:
        for name, content in (("evil.pdf", b"<script>alert(1)</script>"),
                              ("doc.exe", b"MZ\x90\x00binary")):
            r = await c.post(f"{BASE}/import-pdf", data={"language": "en"},
                             files={"file": (name, content, "application/pdf")})
            assert r.status_code == 422, r.text
        sources = (await c.get(f"{BASE}/sources")).json()["data"]
        assert sources == []


async def test_feature_off_is_402(db):
    fam = await s.make_family(db, ai=False, with_data=False)
    try:
        async with client_for(fam.admin) as c:
            assert (await c.get(BASE)).status_code == 402
    finally:
        await s.cleanup(fam)
