"""Knowledge API and pages through the real app: SCHOOL_ADMIN only, feature
gate, full authoring flow, search preview, PDF import, settings."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager

import httpx
import pytest_asyncio
from sqlalchemy.orm.attributes import flag_modified

from app.models import Tenant, User
from app.models.user import Role
from app.utils.security import create_access_token, hash_password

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


async def _user(db, tenant_id, role) -> User:
    user = User(id=uuid.uuid4(), tenant_id=tenant_id, email=f"kbapi-{uuid.uuid4().hex[:10]}@test.local",
                password_hash=hash_password("x-Password-1"), first_name="Kb", last_name=role.title(),
                role=role, is_active=True, language="en")
    db.add(user)
    await db.commit()
    return user


@pytest_asyncio.fixture
async def ai_school(db, test_tenant, test_admin):
    tenant = await db.get(Tenant, test_tenant.id)
    settings = dict(tenant.settings or {})
    settings["features"] = {**settings.get("features", {}), "whatsapp_ai_enabled": True}
    tenant.settings = settings
    flag_modified(tenant, "settings")
    await db.commit()
    return test_tenant


async def test_non_admins_get_403(db, ai_school, test_teacher):
    parent = await _user(db, ai_school.id, Role.PARENT.value)
    for user in (test_teacher, parent):
        async with client_for(user) as c:
            assert (await c.get(BASE)).status_code == 403
            r = await c.post(BASE, json={"title": "T", "body": "B", "language": "en"})
            assert r.status_code == 403
            assert (await c.get(f"{BASE}/search", params={"q": "uniform"})).status_code == 403
            assert (await c.put(f"{BASE}/settings",
                                json={"require_second_approver": False})).status_code == 403
            page = await c.get("/settings/knowledge", follow_redirects=False)
            assert page.status_code == 302 and page.headers["location"] == "/dashboard"


async def test_feature_gate(db, test_tenant, test_admin):
    async with client_for(test_admin) as c:
        assert (await c.get(BASE)).status_code == 402


async def test_unauthenticated_page_keeps_next(ai_school):
    from app.main import app

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://testserver") as c:
        r = await c.get("/settings/knowledge?status=DRAFT", follow_redirects=False)
    assert r.status_code in (302, 303, 307)
    assert "/login" in r.headers["location"]


async def test_admin_flow(db, ai_school, test_admin):
    async with client_for(test_admin) as c:
        r = await c.post(BASE, json={"title": "Sun protection", "language": "en",
                                     "body": "A school hat is compulsory at break in term one.",
                                     "category": "Health"})
        assert r.status_code == 200, r.text
        art = r.json()["data"]
        assert art["status"] == "DRAFT" and art["served"] is False and art["author_name"]
        aid = art["id"]

        r = await c.put(f"{BASE}/{aid}", json={"body": "A school hat is compulsory at every break."})
        assert r.status_code == 200 and "every break" in r.json()["data"]["body"]
        assert (await c.post(f"{BASE}/{aid}/approve")).status_code == 409  # not in review
        assert (await c.post(f"{BASE}/{aid}/submit")).json()["data"]["status"] == "IN_REVIEW"
        r = await c.post(f"{BASE}/{aid}/approve")
        assert r.status_code == 200 and r.json()["data"]["served"] is True

        r = await c.get(f"{BASE}/search", params={"q": "is a hat compulsory", "language": "en"})
        data = r.json()["data"]
        assert data["no_answer"] is False and data["hits"][0]["title"] == "Sun protection"
        r = await c.get(f"{BASE}/search", params={"q": "swimming gala dates", "language": "en"})
        assert r.json()["data"]["no_answer"] is True

        v2 = (await c.post(f"{BASE}/{aid}/new-version")).json()["data"]
        assert v2["version"] == 2 and v2["status"] == "DRAFT"
        versions = (await c.get(f"{BASE}/{v2['id']}/versions")).json()["data"]
        assert [v["version"] for v in versions] == [2, 1]
        assert (await c.delete(f"{BASE}/{aid}")).status_code == 409
        assert (await c.delete(f"{BASE}/{v2['id']}")).status_code == 200

        listed = (await c.get(BASE)).json()["data"]
        assert [a["id"] for a in listed] == [aid]
        assert (await c.get(BASE, params={"status": "DRAFT"})).json()["data"] == []
        r = await c.post(f"{BASE}/{aid}/renew-review", json={})
        assert r.status_code == 200 and r.json()["data"]["stale_reason"] is None
        assert (await c.post(f"{BASE}/{aid}/archive")).json()["data"]["status"] == "ARCHIVED"

        assert (await c.post(BASE, json={"title": "x", "body": "y", "language": "fr"})).status_code == 422
        assert (await c.get(f"{BASE}/{uuid.uuid4()}")).status_code == 404

        page = await c.get("/settings/knowledge")
        assert page.status_code == 200 and "Sun protection" in page.text
        assert 'id="kb-import-form"' in page.text and "nonce=" in page.text
        detail = await c.get(f"/settings/knowledge/{aid}")
        assert detail.status_code == 200 and "Edit as new version" in detail.text
        assert "onclick=" not in detail.text.replace("data-onclick=", "")
        new = await c.get("/settings/knowledge/new")
        assert new.status_code == 200 and 'id="kb-article-form"' in new.text
        dash = await c.get("/settings/knowledge")
        assert 'href="/settings/knowledge"' in dash.text  # sidebar link


async def test_second_approver_via_api(db, ai_school, test_admin):
    other = await _user(db, ai_school.id, Role.SCHOOL_ADMIN.value)
    async with client_for(test_admin) as c:
        rule = (await c.get(f"{BASE}/settings")).json()["data"]
        assert rule["second_approver_required"] is True
        aid = (await c.post(BASE, json={"title": "Phones", "body": "Phones are handed in.",
                                        "language": "en"})).json()["data"]["id"]
        await c.post(f"{BASE}/{aid}/submit")
        assert (await c.post(f"{BASE}/{aid}/approve")).status_code == 403
        page = await c.get(f"/settings/knowledge/{aid}")
        assert 'id="kb-self-review"' in page.text
    async with client_for(other) as c:
        r = await c.post(f"{BASE}/{aid}/approve")
        assert r.status_code == 200 and r.json()["data"]["approver_name"] == "Kb School_Admin"
        r = await c.put(f"{BASE}/settings", json={"require_second_approver": False})
        assert r.json()["data"]["second_approver_required"] is False


async def test_import_pdf_endpoint(db, ai_school, test_admin, monkeypatch):
    from fpdf import FPDF

    from app.services.file_service import FileService

    async def fake_put(self, path, content, content_type):
        assert content_type == "application/pdf" and path.startswith(str(ai_school.id))

    monkeypatch.setattr(FileService, "put_object", fake_put)  # R2 is external
    pdf = FPDF()
    pdf.set_font("Helvetica", size=10)
    for text in ("First page about uniforms.", "Second page about homework."):
        pdf.add_page()
        pdf.multi_cell(0, 5, text)
    content = bytes(pdf.output())
    async with client_for(test_admin) as c:
        r = await c.post(f"{BASE}/import-pdf",
                         files={"file": ("policy.pdf", content, "application/pdf")},
                         data={"language": "en", "category": "Policy"})
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        assert data["pages"] == 2 and len(data["drafts"]) == 2  # one draft per page
        drafts = sorted(data["drafts"], key=lambda d: d["source_pages"]["first"])
        assert [d["source_pages"] for d in drafts] == [{"first": 1, "last": 1},
                                                       {"first": 2, "last": 2}]
        draft = drafts[0]
        assert draft["source_file_name"] == "policy.pdf" and draft["status"] == "DRAFT"
        sources = (await c.get(f"{BASE}/sources")).json()["data"]
        assert [s["file_id"] for s in sources] == [data["file_id"]]
        bad = await c.post(f"{BASE}/import-pdf",
                           files={"file": ("x.pdf", b"not a pdf", "application/pdf")},
                           data={"language": "en"})
        assert bad.status_code == 422
