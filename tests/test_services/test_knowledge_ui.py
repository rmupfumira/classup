"""School knowledge library pages and the read endpoints they added
(knowledge UI): every page renders for a school admin, teachers and
parents are sent away, the feature gate holds, another school's ids are
404, and the "similar published content" + activity endpoints are
tenant-scoped."""

from __future__ import annotations

import uuid
from datetime import date, timedelta

import pytest_asyncio
from sqlalchemy import delete

from app.models import Tenant
from app.models.user import Role
from app.services.knowledge_service import get_knowledge_service, similarity_query
from tests.knowledge_helpers import acting_as, publish_authored
from tests.test_services.test_knowledge_api import BASE, _user, client_for

SICK = ("Sick children. A child with a fever, vomiting or diarrhoea must stay at home and may "
        "return to school 24 hours after the symptoms have cleared.")
SICK_NEW = ("Illness. A child with a fever, vomiting or diarrhoea must stay at home and may "
            "return to school 48 hours after the symptoms have cleared.")
UNIFORM = "Uniform. Navy blazers are worn every day from May to August."


@pytest_asyncio.fixture
async def ai_school(db, test_tenant, test_admin):
    from sqlalchemy.orm.attributes import flag_modified

    tenant = await db.get(Tenant, test_tenant.id)
    settings = dict(tenant.settings or {})
    settings["features"] = {**settings.get("features", {}), "whatsapp_ai_enabled": True}
    tenant.settings = settings
    flag_modified(tenant, "settings")
    await db.commit()
    return test_tenant


@pytest_asyncio.fixture
async def other_school(db):
    tid = uuid.uuid4()
    db.add(Tenant(id=tid, name="Elsewhere", slug=f"kb-ui-{tid.hex[:8]}", email="e@x.test",
                  education_type="PRIMARY_SCHOOL",
                  settings={"features": {"whatsapp_ai_enabled": True}},
                  is_active=True, onboarding_completed=True))
    await db.commit()
    try:
        yield tid
    finally:
        await db.execute(delete(Tenant).where(Tenant.id == tid))
        await db.commit()


async def _draft(c, title="Phones", body="Phones are handed in at the office.") -> dict:
    r = await c.post(f"{BASE}/documents", json={"title": title, "body": body, "language": "en"})
    assert r.status_code == 200, r.text
    return r.json()["data"]


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

PAGES = ("/settings/knowledge", "/settings/knowledge?state=attention",
         "/settings/knowledge?state=published&language=en", "/settings/knowledge/upload",
         "/settings/knowledge/new", "/settings/knowledge/approvals")


async def test_every_page_renders_for_a_school_admin(db, ai_school, test_admin):
    async with client_for(test_admin) as c:
        for path in PAGES:
            r = await c.get(path)
            assert r.status_code == 200, (path, r.status_code)
            assert 'data-kb-page="' in r.text and "js/knowledge.js" in r.text
            assert "knowledge." not in r.text.split("<main", 1)[1].split("</main>", 1)[0], path
        empty = await c.get("/settings/knowledge")
        assert 'id="kb-empty"' in empty.text

        v = await _draft(c)
        page = await c.get(f"/settings/knowledge/versions/{v['id']}")
        assert page.status_code == 200
        assert "Phones are handed in" in page.text and "Submit for review" in page.text
        assert "Draft" in page.text and "EXTRACTED" not in page.text.split("<main", 1)[1].replace(
            'data-status="EXTRACTED"', "")
        listing = await c.get("/settings/knowledge")
        assert "Phones" in listing.text and 'id="kb-empty"' not in listing.text
        upload = await c.get(f"/settings/knowledge/upload?document={v['document_id']}")
        assert upload.status_code == 200   # open version: not offered as "new version of"
        assert f'value="{v["document_id"]}"' not in upload.text


async def test_version_page_explains_a_blocked_approval(db, ai_school, test_admin):
    await _user(db, ai_school.id, Role.SCHOOL_ADMIN.value)   # two admins: second approver
    async with client_for(test_admin) as c:
        v = await _draft(c)
        await c.post(f"{BASE}/versions/{v['id']}/submit")
        page = await c.get(f"/settings/knowledge/versions/{v['id']}")
    assert "Another admin must approve this" in page.text
    assert 'data-kb-action="approve" disabled' in page.text


async def test_document_link_redirects_to_the_version_page(db, ai_school, test_admin):
    async with client_for(test_admin) as c:
        v = await _draft(c)
        r = await c.get(f"/settings/knowledge/{v['document_id']}", follow_redirects=False)
        assert r.status_code == 302
        assert r.headers["location"] == f"/settings/knowledge/versions/{v['id']}"


async def test_teachers_and_parents_are_sent_away(db, ai_school, test_admin, test_teacher):
    async with client_for(test_admin) as c:
        v = await _draft(c)
    parent = await _user(db, ai_school.id, Role.PARENT.value)
    for user in (test_teacher, parent):
        async with client_for(user) as c:
            for path in (*PAGES, f"/settings/knowledge/versions/{v['id']}",
                         f"/settings/knowledge/{v['document_id']}"):
                r = await c.get(path, follow_redirects=False)
                assert r.status_code == 302 and r.headers["location"] == "/dashboard", (
                    user.role, path, r.status_code)


async def test_feature_gate_on_pages(db, test_tenant, test_admin):
    async with client_for(test_admin) as c:
        for path in PAGES[3:]:
            r = await c.get(path, follow_redirects=False)
            assert r.status_code in (302, 303, 307), path
            assert "/subscription" in r.headers["location"]


async def test_deep_link_keeps_next(ai_school):
    import httpx

    from app.main import app

    vid = uuid.uuid4()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://testserver") as c:
        r = await c.get(f"/settings/knowledge/versions/{vid}", follow_redirects=False)
    assert r.status_code in (302, 303, 307)
    assert f"next=/settings/knowledge/versions/{vid}" in r.headers["location"]


async def test_another_schools_ids_are_404_on_pages(db, ai_school, test_admin, other_school):
    from tests.test_services.test_knowledge_service import _admin

    async with client_for(test_admin) as c:
        v = await _draft(c)
    stranger = await _admin(db, other_school)
    async with client_for(stranger) as c:
        for path in (f"/settings/knowledge/versions/{v['id']}",
                     f"/settings/knowledge/{v['document_id']}",
                     f"/settings/knowledge/versions/{uuid.uuid4()}"):
            r = await c.get(path, follow_redirects=False)
            assert r.status_code == 404, (path, r.status_code)
        listing = await c.get("/settings/knowledge")
        assert "Phones" not in listing.text


# ---------------------------------------------------------------------------
# Activity endpoint
# ---------------------------------------------------------------------------

async def test_document_events_endpoint(db, ai_school, test_admin, test_teacher, other_school):
    from tests.test_services.test_knowledge_service import _admin

    async with client_for(test_admin) as c:
        v = await _draft(c)
        await c.post(f"{BASE}/versions/{v['id']}/submit")
        r = await c.get(f"{BASE}/documents/{v['document_id']}/events")
        assert r.status_code == 200
        events = r.json()["data"]
        assert [e["event"] for e in events] == ["CREATED", "SUBMITTED"]
        assert events[0]["actor_name"] == "Test Admin" and events[0]["version_id"] == v["id"]
        assert (await c.get(f"{BASE}/documents/{uuid.uuid4()}/events")).status_code == 404
    async with client_for(test_teacher) as c:
        assert (await c.get(f"{BASE}/documents/{v['document_id']}/events")).status_code == 403
    async with client_for(await _admin(db, other_school)) as c:
        assert (await c.get(f"{BASE}/documents/{v['document_id']}/events")).status_code == 404


# ---------------------------------------------------------------------------
# Similar published content
# ---------------------------------------------------------------------------

def test_similarity_query():
    assert similarity_query("Sick children", "one two three") == "Sick children one two three"
    long = " ".join(f"w{i}" for i in range(100))
    q = similarity_query(None, long)
    assert q.split() == [f"w{i}" for i in range(25)]
    assert len(similarity_query("h" * 400, "x")) == 300


async def test_similar_published_content(db, ai_school, test_admin, other_school):
    from tests.test_services.test_knowledge_service import _admin

    yesterday = date.today() - timedelta(days=1)
    sick = await publish_authored(db, test_admin, title="Sick child policy", body=SICK,
                                  effective_from=yesterday)
    await publish_authored(db, test_admin, title="Uniform", body=UNIFORM,
                           effective_from=yesterday)
    # The same text in another school is never compared.
    stranger = await _admin(db, other_school)
    foreign = await publish_authored(db, stranger, title="Their sick policy", body=SICK,
                                     effective_from=yesterday)

    async with client_for(test_admin) as c:
        v = await _draft(c, title="Handbook: illness", body=SICK_NEW)
        r = await c.get(f"{BASE}/versions/{v['id']}/similar")
        assert r.status_code == 200, r.text
        rows = r.json()["data"]
        assert len(rows) == 1 and rows[0]["ordinal"] == 1
        hits = rows[0]["hits"]
        assert [h["document_id"] for h in hits] == [str(sick.document_id)]
        assert hits[0]["title"] == "Sick child policy" and "24 hours" in hits[0]["excerpt"]
        assert str(foreign.document_id) not in r.text

        # A new version of the sick policy itself is not "similar" to itself.
        nv = (await c.post(f"{BASE}/documents/{sick.document_id}/versions",
                           json={"body": SICK_NEW})).json()["data"]
        rows = (await c.get(f"{BASE}/versions/{nv['id']}/similar")).json()["data"]
        assert all(h["document_id"] != str(sick.document_id) for row in rows for h in row["hits"])

        unrelated = await _draft(c, title="Bags", body="Bags stay in the classroom cupboard.")
        assert (await c.get(f"{BASE}/versions/{unrelated['id']}/similar")).json()["data"] == []

    async with client_for(stranger) as c:
        assert (await c.get(f"{BASE}/versions/{v['id']}/similar")).status_code == 404


async def test_approval_check(db, ai_school, test_admin):
    svc = get_knowledge_service()
    async with client_for(test_admin) as c:
        v = await _draft(c)
        await c.post(f"{BASE}/versions/{v['id']}/submit")
    with acting_as(test_admin):
        version = await svc.get_version(db, uuid.UUID(v["id"]))
        check = await svc.approval_check(db, version)
    assert check == {"is_author": True, "allowed": True, "self_approval": True,
                     "reason": None, "can_countersign": False}
    other = await _user(db, ai_school.id, Role.SCHOOL_ADMIN.value)
    with acting_as(test_admin):
        assert (await svc.approval_check(db, version))["reason"] == "SECOND_APPROVER"
    with acting_as(other):
        check = await svc.approval_check(db, version)
    assert check["allowed"] and not check["self_approval"] and check["can_countersign"]
    with acting_as(test_admin):
        await svc.update_settings(db, require_second_approver=False, allow_self_approval=False)
        assert (await svc.approval_check(db, version))["reason"] == "SELF_APPROVAL_OFF"
