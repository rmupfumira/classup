"""Knowledge API and pages through the real app (K1): SCHOOL_ADMIN only,
feature gate, and every document / version endpoint — list, create,
upload (+ job), get, rename, new version, archive, version detail, dates,
delete, section edit, submit / return / approve / publish / withdraw /
countersign / renew review / retry, search preview, settings."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.orm.attributes import flag_modified

from app import jobs
from app.models import Tenant, User
from app.models.user import Role
from app.utils.security import create_access_token, hash_password
from tests.knowledge_helpers import FakeR2, make_pdf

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


@pytest.fixture
def r2(monkeypatch):
    return FakeR2().install(monkeypatch)


def _all_routes(doc_id, version_id, section_id):
    """(method, path, json) for every endpoint."""
    d, v, s = doc_id, version_id, section_id
    return [
        ("GET", f"{BASE}/documents", None),
        ("POST", f"{BASE}/documents", {"title": "T", "body": "B", "language": "en"}),
        ("POST", f"{BASE}/documents/upload", None),
        ("GET", f"{BASE}/settings", None),
        ("PUT", f"{BASE}/settings", {"require_second_approver": False}),
        ("GET", f"{BASE}/search?q=uniform", None),
        ("GET", f"{BASE}/documents/{d}", None),
        ("PUT", f"{BASE}/documents/{d}", {"title": "X"}),
        ("POST", f"{BASE}/documents/{d}/versions", {}),
        ("POST", f"{BASE}/documents/{d}/archive", None),
        ("GET", f"{BASE}/versions/{v}", None),
        ("PUT", f"{BASE}/versions/{v}", {}),
        ("DELETE", f"{BASE}/versions/{v}", None),
        ("PUT", f"{BASE}/versions/{v}/sections/{s}", {"body": "x"}),
        ("POST", f"{BASE}/versions/{v}/submit", None),
        ("POST", f"{BASE}/versions/{v}/return", None),
        ("POST", f"{BASE}/versions/{v}/approve", None),
        ("POST", f"{BASE}/versions/{v}/publish", None),
        ("POST", f"{BASE}/versions/{v}/withdraw", {"reason": "r"}),
        ("POST", f"{BASE}/versions/{v}/countersign", None),
        ("POST", f"{BASE}/versions/{v}/renew-review", {}),
        ("POST", f"{BASE}/versions/{v}/retry", None),
        ("GET", f"{BASE}/versions/{v}/similar", None),
        ("GET", f"{BASE}/documents/{d}/events", None),
    ]


async def test_non_admins_get_403_everywhere(db, ai_school, test_teacher):
    parent = await _user(db, ai_school.id, Role.PARENT.value)
    ids = (uuid.uuid4(), uuid.uuid4(), uuid.uuid4())
    for user in (test_teacher, parent):
        async with client_for(user) as c:
            for method, path, body in _all_routes(*ids):
                if path.endswith("/upload"):
                    r = await c.post(path, files={"file": ("x.pdf", b"%PDF-1.4", "application/pdf")},
                                     data={"language": "en"})
                else:
                    r = await c.request(method, path, json=body)
                assert r.status_code == 403, (user.role, method, path, r.status_code)
            page = await c.get("/settings/knowledge", follow_redirects=False)
            assert page.status_code == 302 and page.headers["location"] == "/dashboard"


async def test_feature_gate(db, test_tenant, test_admin):
    async with client_for(test_admin) as c:
        for method, path, body in _all_routes(uuid.uuid4(), uuid.uuid4(), uuid.uuid4())[:6]:
            if path.endswith("/upload"):
                continue
            assert (await c.request(method, path, json=body)).status_code == 402, path


async def test_unauthenticated_page_keeps_next(ai_school):
    from app.main import app

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://testserver") as c:
        r = await c.get("/settings/knowledge?status=IN_REVIEW", follow_redirects=False)
    assert r.status_code in (302, 303, 307)
    assert "/login" in r.headers["location"] and "next=" in r.headers["location"]


async def test_authored_document_flow(db, ai_school, test_admin):
    async with client_for(test_admin) as c:
        r = await c.post(f"{BASE}/documents", json={
            "title": "Sun protection", "language": "en", "category": "Health",
            "body": "A school hat is compulsory at break in term one."})
        assert r.status_code == 200, r.text
        v = r.json()["data"]
        assert v["status"] == "EXTRACTED" and v["served"] is False and v["created_by_name"]
        assert v["document"]["origin"] == "AUTHORED" and v["chunks"] == 1
        assert [e["event"] for e in v["events"]] == ["CREATED"]
        vid, did, sid = v["id"], v["document_id"], v["sections"][0]["id"]

        r = await c.put(f"{BASE}/versions/{vid}/sections/{sid}",
                        json={"body": "A school hat is compulsory at every break."})
        assert r.status_code == 200 and "every break" in r.json()["data"]["body"]
        r = await c.put(f"{BASE}/versions/{vid}", json={"review_due_at": "2099-01-01"})
        assert r.status_code == 200 and r.json()["data"]["review_due_at"] == "2099-01-01"
        assert (await c.post(f"{BASE}/versions/{vid}/approve")).status_code == 409
        assert (await c.post(f"{BASE}/versions/{vid}/submit")).json()["data"]["status"] == "IN_REVIEW"
        r = await c.post(f"{BASE}/versions/{vid}/return", json={"reason": "typo"})
        assert r.json()["data"]["status"] == "EXTRACTED"
        await c.post(f"{BASE}/versions/{vid}/submit")
        r = await c.post(f"{BASE}/versions/{vid}/approve")
        assert r.status_code == 200 and r.json()["data"]["self_approved"] is True
        assert r.json()["data"]["served"] is False
        r = await c.post(f"{BASE}/versions/{vid}/publish")
        assert r.status_code == 200 and r.json()["data"]["served"] is True

        r = await c.get(f"{BASE}/search", params={"q": "is a hat compulsory", "language": "en"})
        data = r.json()["data"]
        assert data["no_answer"] is False and data["reason"] == "OK"
        assert data["strategy"] == "keyword"
        hit = data["hits"][0]
        assert hit["title"] == "Sun protection" and hit["version_id"] == vid
        assert set(hit["scores"]) == {"keyword", "coverage"}
        r = await c.get(f"{BASE}/search", params={"q": "swimming gala dates", "language": "en"})
        assert r.json()["data"]["no_answer"] is True

        r = await c.put(f"{BASE}/documents/{did}", json={"title": "Sun and hats"})
        assert r.json()["data"]["title"] == "Sun and hats"
        v2 = (await c.post(f"{BASE}/documents/{did}/versions", json={})).json()["data"]
        assert v2["version_no"] == 2 and v2["status"] == "EXTRACTED"
        doc = (await c.get(f"{BASE}/documents/{did}")).json()["data"]
        assert [x["version_no"] for x in doc["versions"]] == [2, 1]
        assert doc["published"]["id"] == vid and doc["latest"]["id"] == v2["id"]
        assert (await c.delete(f"{BASE}/versions/{vid}")).status_code == 409
        assert (await c.delete(f"{BASE}/versions/{v2['id']}")).status_code == 200

        listed = (await c.get(f"{BASE}/documents")).json()["data"]
        assert [d["id"] for d in listed] == [did] and listed[0]["needs_countersign"] is True
        assert (await c.get(f"{BASE}/documents", params={"status": "IN_REVIEW"})).json()["data"] == []
        r = await c.post(f"{BASE}/versions/{vid}/renew-review", json={})
        assert r.status_code == 200 and r.json()["data"]["stale_reason"] is None
        detail = (await c.get(f"{BASE}/versions/{vid}")).json()["data"]
        assert [e["event"] for e in detail["events"]][-1] == "REVIEW_RENEWED"
        assert detail["events"][0]["actor_name"]
        r = await c.post(f"{BASE}/versions/{vid}/withdraw", json={"reason": "Outdated"})
        assert r.json()["data"]["status"] == "WITHDRAWN"
        assert (await c.post(f"{BASE}/versions/{vid}/withdraw",
                             json={"reason": "again"})).status_code == 409
        r = await c.post(f"{BASE}/documents/{did}/archive")
        assert r.json()["data"]["archived"] is True

        bad = await c.post(f"{BASE}/documents", json={"title": "x", "body": "y", "language": "fr"})
        assert bad.status_code == 422
        assert (await c.get(f"{BASE}/documents/{uuid.uuid4()}")).status_code == 404
        assert (await c.get(f"{BASE}/versions/{uuid.uuid4()}")).status_code == 404

        page = await c.get("/settings/knowledge")
        assert page.status_code == 200 and "Sun and hats" in page.text
        assert 'id="kb-search-form"' in page.text and "nonce=" in page.text
        upload = await c.get("/settings/knowledge/upload")
        assert upload.status_code == 200 and 'id="kb-upload-form"' in upload.text
        detail_page = await c.get(f"/settings/knowledge/{did}", follow_redirects=True)
        assert detail_page.status_code == 200 and "Sun and hats" in detail_page.text
        assert "onclick=" not in detail_page.text.replace("data-onclick=", "")
        jump = await c.get(f"/settings/knowledge/{did}?version={vid}")
        assert jump.headers["location"] == f"/settings/knowledge/versions/{vid}"
        new = await c.get("/settings/knowledge/new")
        assert new.status_code == 200 and 'id="kb-document-form"' in new.text
        missing = await c.get(f"/settings/knowledge/{uuid.uuid4()}", follow_redirects=False)
        assert missing.status_code == 404


async def test_upload_flow_and_retry(db, ai_school, test_admin, r2):
    content = make_pdf(["1. Uniform\nNavy blazers every day.\n2. Hats\nHats at break."])
    async with client_for(test_admin) as c:
        r = await c.post(f"{BASE}/documents/upload",
                         files={"file": ("handbook.pdf", content, "application/pdf")},
                         data={"language": "en", "category": "Policy", "title": "Handbook"})
        assert r.status_code == 200, r.text
        v = r.json()["data"]
        assert v["status"] == "UPLOADED" and v["source_file_name"] == "handbook.pdf"
        await jobs.drain_inline()
        detail = (await c.get(f"{BASE}/versions/{v['id']}")).json()["data"]
        assert detail["status"] == "EXTRACTED" and detail["page_count"] == 1
        assert [s["heading"] for s in detail["sections"]] == ["1. Uniform", "2. Hats"]
        assert detail["extraction_report"]["pages"][0]["chars"] > 0
        assert detail["chunks"] == 2
        page = await c.get(f"/settings/knowledge/{v['document_id']}", follow_redirects=True)
        assert page.status_code == 200 and "1. Uniform" in page.text

        dup = await c.post(f"{BASE}/documents/upload",
                           files={"file": ("again.pdf", content, "application/pdf")},
                           data={"language": "en"})
        assert dup.status_code == 409 and "Handbook v1" in dup.json()["message"]
        bad = await c.post(f"{BASE}/documents/upload",
                           files={"file": ("x.docx", b"PK\x03\x04", "application/pdf")},
                           data={"language": "en"})
        assert bad.status_code == 422
        # Retry is for failed extraction only.
        assert (await c.post(f"{BASE}/versions/{v['id']}/retry")).status_code == 409
        scan = await c.post(f"{BASE}/documents/upload",
                            files={"file": ("scan.pdf", make_pdf([None], image_pages=(1,)),
                                            "application/pdf")},
                            data={"language": "en"})
        sv = scan.json()["data"]
        await jobs.drain_inline()
        failed = (await c.get(f"{BASE}/versions/{sv['id']}")).json()["data"]
        assert failed["status"] == "EXTRACTION_FAILED" and failed["failure"]["code"] == "NO_TEXT"
        r = await c.post(f"{BASE}/versions/{sv['id']}/retry")
        assert r.status_code == 200
        await jobs.drain_inline()
        listed = (await c.get(f"{BASE}/documents",
                              params={"status": "EXTRACTION_FAILED"})).json()["data"]
        assert [d["id"] for d in listed] == [sv["document_id"]]

        # A new upload version of the handbook: refused while v1 is open,
        # accepted once v1 is published.
        v2_file = {"file": ("v2.pdf", make_pdf(["Navy blazers, from 2027."]), "application/pdf")}
        r = await c.post(f"{BASE}/documents/upload", files=v2_file,
                         data={"document_id": v["document_id"]})
        assert r.status_code == 409 and "still being prepared" in r.json()["message"]
        for step in ("submit", "approve", "publish"):
            assert (await c.post(f"{BASE}/versions/{v['id']}/{step}")).status_code == 200
        r = await c.post(f"{BASE}/documents/upload", files=v2_file,
                         data={"document_id": v["document_id"]})
        assert r.status_code == 200 and r.json()["data"]["version_no"] == 2
        await jobs.drain_inline()


async def test_second_approver_and_countersign_via_api(db, ai_school, test_admin):
    other = await _user(db, ai_school.id, Role.SCHOOL_ADMIN.value)
    async with client_for(test_admin) as c:
        rule = (await c.get(f"{BASE}/settings")).json()["data"]
        assert rule["second_approver_required"] is True and rule["allow_self_approval"] is True
        v = (await c.post(f"{BASE}/documents", json={
            "title": "Phones", "body": "Phones are handed in.", "language": "en"})).json()["data"]
        await c.post(f"{BASE}/versions/{v['id']}/submit")
        assert (await c.post(f"{BASE}/versions/{v['id']}/approve")).status_code == 403
    async with client_for(other) as c:
        r = await c.post(f"{BASE}/versions/{v['id']}/approve")
        assert r.status_code == 200 and r.json()["data"]["approved_by_name"] == "Kb School_Admin"
        assert r.json()["data"]["self_approved"] is False
        assert (await c.post(f"{BASE}/versions/{v['id']}/countersign")).status_code == 409
        r = await c.put(f"{BASE}/settings", json={"require_second_approver": False})
        assert r.json()["data"]["second_approver_required"] is False
    async with client_for(test_admin) as c:
        v2 = (await c.post(f"{BASE}/documents", json={
            "title": "Bags", "body": "Bags stay in class.", "language": "en"})).json()["data"]
        await c.post(f"{BASE}/versions/{v2['id']}/submit")
        r = await c.post(f"{BASE}/versions/{v2['id']}/approve")
        assert r.status_code == 200 and r.json()["data"]["self_approved"] is True
        assert (await c.post(f"{BASE}/versions/{v2['id']}/countersign")).status_code == 403
        r = await c.put(f"{BASE}/settings", json={"allow_self_approval": False})
        assert r.json()["data"]["allow_self_approval"] is False
        assert r.json()["data"]["second_approver_required"] is True
    async with client_for(other) as c:
        r = await c.post(f"{BASE}/versions/{v2['id']}/countersign")
        assert r.status_code == 200 and r.json()["data"]["countersigned_by"] == str(other.id)
        assert (await c.post(f"{BASE}/versions/{v2['id']}/publish")).status_code == 200


async def test_other_schools_ids_are_404(db, ai_school, test_admin):
    from tests.test_services.test_knowledge_service import _admin

    tid = uuid.uuid4()
    db.add(Tenant(id=tid, name="Elsewhere", slug=f"kb-api-{tid.hex[:8]}", email="e@x.test",
                  education_type="PRIMARY_SCHOOL",
                  settings={"features": {"whatsapp_ai_enabled": True}},
                  is_active=True, onboarding_completed=True))
    await db.commit()
    try:
        stranger = await _admin(db, tid)
        async with client_for(test_admin) as c:
            v = (await c.post(f"{BASE}/documents", json={
                "title": "Mine", "body": "Our text.", "language": "en"})).json()["data"]
        async with client_for(stranger) as c:
            for method, path, body in _all_routes(v["document_id"], v["id"],
                                                  v["sections"][0]["id"])[6:]:
                r = await c.request(method, path, json=body)
                assert r.status_code == 404, (method, path, r.status_code)
            listed = (await c.get(f"{BASE}/documents")).json()["data"]
            assert listed == []
    finally:
        from sqlalchemy import delete

        await db.execute(delete(Tenant).where(Tenant.id == tid))
        await db.commit()
