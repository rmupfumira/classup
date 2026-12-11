"""Calendar automations API: /api/v1/automations, /api/v1/automation-runs."""

from __future__ import annotations

import uuid
from datetime import date, timedelta

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.main import app
from app.models import Tenant, User
from app.models.announcement import Announcement
from app.models.school_calendar import AutomationRun, CalendarItem
from app.services import calendar_service
from app.utils.security import create_access_token


def _client(user: User) -> httpx.AsyncClient:
    token = create_access_token(user.id, user.tenant_id, user.role, f"{user.first_name} {user.last_name}")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                             cookies={"access_token": token})


@pytest.fixture(autouse=True)
def no_country_calendar(monkeypatch):
    async def none(_db, _country, _year):
        return None
    monkeypatch.setattr(calendar_service, "get_calendar", none)


@pytest_asyncio.fixture
async def exams(db: AsyncSession, test_tenant: Tenant) -> str:
    """An exam week starting 20 days from now (inside the planning window)."""
    start = date.today() + timedelta(days=20)
    iid = uuid.uuid4()
    db.add(CalendarItem(id=iid, tenant_id=test_tenant.id, kind="EXAM_PERIOD", title="June exams",
                        start_date=start, end_date=start + timedelta(days=5)))
    await db.commit()
    return str(iid)


NOTICE = {
    "name": "Exam notice", "trigger_event": "exam_period.started", "offset_days": -7,
    "run_at_local": "08:00", "action": "comms.announce",
    "params": {"title": "{title}", "body": "Starts {start}.", "severity": "INFO"},
}


async def test_catalogue_lists_events_actions_and_templates(test_admin):
    async with _client(test_admin) as c:
        r = await c.get("/api/v1/automations/catalogue")
    assert r.status_code == 200
    data = r.json()["data"]
    assert {"term.ended", "exam_period.started", "fee_deadline.due"} <= {e["key"] for e in data["events"]}
    assert {"comms.announce", "staff.notify"} <= {a["key"] for a in data["actions"]}
    assert "marks_reminder" in {t["key"] for t in data["templates"]}


async def test_draft_preview_activate_and_plan(test_admin, exams):
    async with _client(test_admin) as c:
        r = await c.post("/api/v1/automations/preview", json=NOTICE)
        assert r.status_code == 200, r.text
        prev = r.json()["data"]
        assert prev["dates"][0]["occurrence_key"] == f"exam_period.started@item:{exams}"
        assert prev["effect"]["details"]["title"] == "June exams"

        r = await c.post("/api/v1/automations", json=NOTICE)
        assert r.status_code == 201, r.text
        auto = r.json()["data"]
        assert auto["status"] == "DRAFT" and auto["next_run"] is None

        r = await c.post(f"/api/v1/automations/{auto['id']}/activate")
        assert r.status_code == 200, r.text
        auto = r.json()["data"]
        assert auto["status"] == "ACTIVE"
        assert auto["next_run"]["status"] == "PLANNED"
        assert auto["next_run"]["milestone"]["title"] == "June exams"

        r = await c.get("/api/v1/automation-runs", params={"automation_id": auto["id"]})
        assert r.json()["pagination"]["total_items"] == 1


async def test_create_from_template(test_admin):
    async with _client(test_admin) as c:
        r = await c.post("/api/v1/automations", json={"template_key": "marks_reminder"})
    assert r.status_code == 201, r.text
    data = r.json()["data"]
    assert data["action"] == "staff.notify" and data["template_key"] == "marks_reminder"
    assert data["params"]["roles"] == ["TEACHER"]


@pytest.mark.parametrize("change, field", [
    ({"name": ""}, "name"),
    ({"trigger_event": "moon.rises"}, "trigger_event"),
    ({"offset_days": 400}, "offset_days"),
    ({"run_at_local": "25:00"}, "run_at_local"),
    ({"action": "billing.do_magic"}, "action"),
    ({"params": {"title": "", "body": "x"}}, "params.title"),
    ({"milestone_filter": {"term_numbers": [9]}}, "milestone_filter"),
    ({"conditions": [{"type": "full_moon"}]}, "conditions"),
])
async def test_bad_automation_is_refused(test_admin, change, field):
    async with _client(test_admin) as c:
        r = await c.post("/api/v1/automations", json={**NOTICE, **change})
    assert r.status_code == 422, r.text
    assert r.json()["errors"][0]["field"] == field


async def test_run_now_runs_once_then_refuses(test_admin, exams, db):
    async with _client(test_admin) as c:
        auto = (await c.post("/api/v1/automations", json=NOTICE)).json()["data"]
        auto = (await c.post(f"/api/v1/automations/{auto['id']}/activate")).json()["data"]
        run_id = auto["next_run"]["id"]
        r = await c.post(f"/api/v1/automation-runs/{run_id}/run-now")
        assert r.status_code == 200, r.text
        assert r.json()["data"]["status"] == "SUCCEEDED"
        assert r.json()["data"]["triggered_by"] == str(test_admin.id)
        r = await c.post(f"/api/v1/automation-runs/{run_id}/run-now")
        assert r.status_code == 409
    n = (await db.execute(select(Announcement).where(
        Announcement.automation_run_id == uuid.UUID(run_id)))).scalars().all()
    assert len(n) == 1


async def test_skip_and_pause_and_archive(test_admin, exams, db):
    async with _client(test_admin) as c:
        auto = (await c.post("/api/v1/automations", json=NOTICE)).json()["data"]
        auto = (await c.post(f"/api/v1/automations/{auto['id']}/activate")).json()["data"]
        run_id = auto["next_run"]["id"]
        r = await c.post(f"/api/v1/automation-runs/{run_id}/skip")
        assert r.status_code == 200 and r.json()["data"]["status"] == "CANCELLED"
        assert "Skipped by" in r.json()["data"]["note"]
        assert (await c.post(f"/api/v1/automation-runs/{run_id}/skip")).status_code == 409
        assert (await c.post(f"/api/v1/automations/{auto['id']}/pause")).json()["data"]["status"] == "PAUSED"
        assert (await c.post(f"/api/v1/automation-runs/{run_id}/run-now")).status_code == 409
        r = await c.post(f"/api/v1/automations/{auto['id']}/archive")
        assert r.json()["data"]["status"] == "ARCHIVED"
        assert (await c.put(f"/api/v1/automations/{auto['id']}", json={"name": "x"})).status_code == 409
        # Activating planned the school, which also adds the built-in
        # "school opens tomorrow" automation.
        def mine(resp):
            return [a for a in resp.json()["data"] if a["action"] != "comms.school_opens"]
        assert mine(await c.get("/api/v1/automations")) == []
        assert len(mine(await c.get("/api/v1/automations", params={"include_archived": True}))) == 1


async def test_changing_the_trigger_cancels_planned_runs(test_admin, exams, db):
    async with _client(test_admin) as c:
        auto = (await c.post("/api/v1/automations", json=NOTICE)).json()["data"]
        auto = (await c.post(f"/api/v1/automations/{auto['id']}/activate")).json()["data"]
        old = auto["next_run"]["id"]
        r = await c.put(f"/api/v1/automations/{auto['id']}", json={"trigger_event": "exam_period.ended",
                                                                    "offset_days": 1})
        assert r.status_code == 200, r.text
        assert r.json()["data"]["next_run"]["occurrence_key"].startswith("exam_period.ended@")
    run = (await db.execute(select(AutomationRun).where(AutomationRun.id == uuid.UUID(old)))).scalar_one()
    assert run.status == "CANCELLED"


async def test_teachers_and_parents_are_refused(test_teacher, test_admin, db, test_tenant):
    from app.models.user import Role
    from app.utils.security import hash_password

    parent = User(id=uuid.uuid4(), tenant_id=test_tenant.id, email=f"p-{uuid.uuid4().hex[:6]}@a.test",
                  password_hash=hash_password("x"), first_name="P", last_name="P",
                  role=Role.PARENT.value, is_active=True)
    db.add(parent)
    await db.commit()
    for user in (test_teacher, parent):
        async with _client(user) as c:
            assert (await c.get("/api/v1/automations")).status_code == 403
            assert (await c.post("/api/v1/automations", json=NOTICE)).status_code == 403
            assert (await c.get("/api/v1/automation-runs")).status_code == 403


async def test_other_schools_automations_are_invisible(test_admin, db):
    from app.models.school_calendar import Automation

    other = Tenant(id=uuid.uuid4(), name="Other", slug=f"o-{uuid.uuid4().hex[:6]}",
                   email="o@o.test", education_type="PRIMARY_SCHOOL", settings={})
    db.add(other)
    await db.flush()
    aid = uuid.uuid4()
    db.add(Automation(id=aid, tenant_id=other.id, name="Theirs", trigger_event="term.ended",
                      action="staff.notify", params={}, status="ACTIVE"))
    await db.commit()
    try:
        async with _client(test_admin) as c:
            assert (await c.get("/api/v1/automations")).json()["data"] == []
            assert (await c.get(f"/api/v1/automations/{aid}")).status_code == 404
            assert (await c.post(f"/api/v1/automations/{aid}/pause")).status_code == 404
    finally:
        await db.execute(delete(Tenant).where(Tenant.id == other.id))
        await db.commit()


# ---------------------------------------------------------------------------
# Settings pages (/settings/automations)
# ---------------------------------------------------------------------------

async def test_pages_render_for_admins(test_admin, exams):
    async with _client(test_admin) as c:
        page = await c.get("/settings/automations")
        assert page.status_code == 200
        assert "Ideas to start from" in page.text and "Tell families exams are coming" in page.text
        assert "Coming up on the calendar" in page.text and "June exams" in page.text
        new = await c.get("/settings/automations/new?template=exam_week_notice")
        assert new.status_code == 200 and 'id="automation-form"' in new.text
        assert "js/automations.js" in new.text
        made = (await c.post("/api/v1/automations", json={"template_key": "exam_week_notice"})).json()["data"]
        edit = await c.get(f"/settings/automations/{made['id']}")
        assert edit.status_code == 200 and made["name"] in edit.text
        listing = await c.get("/settings/automations")
        assert made["name"] in listing.text and "Draft" in listing.text
        activity = await c.get(f"/settings/automations/activity?automation_id={made['id']}")
        assert activity.status_code == 200 and "Nothing yet" in activity.text
        gone = await c.get(f"/settings/automations/{uuid.uuid4()}", follow_redirects=False)
        assert gone.status_code == 302


async def test_activity_lists_runs_with_actions(test_admin, exams):
    async with _client(test_admin) as c:
        made = (await c.post("/api/v1/automations", json={"template_key": "exam_week_notice"})).json()["data"]
        assert (await c.post(f"/api/v1/automations/{made['id']}/activate")).status_code == 200
        page = await c.get("/settings/automations/activity")
        assert page.status_code == 200
        assert "Planned" in page.text and "autoSkip(" in page.text and "autoRunNow(" in page.text


async def test_pages_are_admin_only(test_teacher):
    async with _client(test_teacher) as c:
        for path in ("/settings/automations", "/settings/automations/new", "/settings/automations/activity"):
            r = await c.get(path, follow_redirects=False)
            assert r.status_code == 302 and r.headers["location"] == "/dashboard"
