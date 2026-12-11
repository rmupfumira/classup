"""School calendar items: /api/v1/school-calendar/items."""

from __future__ import annotations

import uuid
from datetime import date, timedelta

import httpx
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.main import app
from app.models import Tenant, User
from app.models.school_calendar import CalendarItem
from app.models.user import Role
from app.utils.security import create_access_token, hash_password

URL = "/api/v1/school-calendar/items"


def _client(user: User) -> httpx.AsyncClient:
    token = create_access_token(user.id, user.tenant_id, user.role, f"{user.first_name} {user.last_name}")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                             cookies={"access_token": token})


@pytest_asyncio.fixture
async def parent(db: AsyncSession, test_tenant: Tenant) -> User:
    u = User(id=uuid.uuid4(), tenant_id=test_tenant.id, email=f"p-{uuid.uuid4().hex[:8]}@ci.test",
             password_hash=hash_password("x"), first_name="Pat", last_name="P",
             role=Role.PARENT.value, is_active=True)
    db.add(u)
    await db.commit()
    return u


async def _create(c, **over):
    body = {"kind": "HOLIDAY", "title": "Founders' day", "start_date": "2027-05-14", **over}
    return await c.post(URL, json=body)


async def test_admin_adds_changes_and_removes_a_date(test_admin, db):
    async with _client(test_admin) as c:
        r = await _create(c)
        assert r.status_code == 201, r.text
        item = r.json()["data"]
        assert item["end_date"] == "2027-05-14"
        assert item["closes_school"] is True          # a holiday closes the school by default
        r = await c.put(f"{URL}/{item['id']}", json={"title": "Founders' Day", "end_date": "2027-05-15"})
        assert r.status_code == 200, r.text
        assert r.json()["data"]["title"] == "Founders' Day"
        r = await c.get(URL, params={"start": "2027-01-01", "end": "2027-12-31"})
        assert [i["title"] for i in r.json()["data"]] == ["Founders' Day"]
        assert (await c.delete(f"{URL}/{item['id']}")).status_code == 200
        r = await c.get(URL, params={"start": "2027-01-01", "end": "2027-12-31"})
        assert r.json()["data"] == []
    row = (await db.execute(select(CalendarItem).where(CalendarItem.id == uuid.UUID(item["id"])))).scalar_one()
    assert row.deleted_at is not None                  # soft delete


async def test_exam_week_does_not_close_school(test_admin):
    async with _client(test_admin) as c:
        r = await _create(c, kind="EXAM_PERIOD", title="Exams", end_date="2027-06-04")
    assert r.status_code == 201 and r.json()["data"]["closes_school"] is False


async def test_bad_input_is_refused(test_admin):
    async with _client(test_admin) as c:
        assert (await _create(c, kind="PARTY")).status_code == 422
        assert (await _create(c, title="  ")).status_code == 422
        assert (await _create(c, end_date="2027-05-01")).status_code == 422
        assert (await _create(c, end_date="2029-05-01")).status_code == 422
        assert (await c.get(URL, params={"start": "2027-01-01", "end": "2030-01-01"})).status_code == 422


async def test_teachers_and_parents_cannot_write(test_admin, test_teacher, parent):
    async with _client(test_admin) as c:
        item = (await _create(c)).json()["data"]
    for user in (test_teacher, parent):
        async with _client(user) as c:
            assert (await _create(c)).status_code == 403
            assert (await c.put(f"{URL}/{item['id']}", json={"title": "x"})).status_code == 403
            assert (await c.delete(f"{URL}/{item['id']}")).status_code == 403


async def test_parents_see_only_dates_meant_for_them(test_admin, test_teacher, parent):
    async with _client(test_admin) as c:
        await _create(c, title="Open day")
        await _create(c, title="Staff planning", visible_to_parents=False)
    rng = {"start": "2027-01-01", "end": "2027-12-31"}
    async with _client(parent) as c:
        assert [i["title"] for i in (await c.get(URL, params=rng)).json()["data"]] == ["Open day"]
    async with _client(test_teacher) as c:
        assert len((await c.get(URL, params=rng)).json()["data"]) == 2


async def test_other_schools_dates_are_invisible(test_admin, db):
    other = Tenant(id=uuid.uuid4(), name="Other", slug=f"o-{uuid.uuid4().hex[:6]}",
                   email="o@o.test", education_type="PRIMARY_SCHOOL", settings={})
    db.add(other)
    await db.flush()
    theirs = CalendarItem(tenant_id=other.id, kind="HOLIDAY", title="Theirs",
                          start_date=date(2027, 5, 14),
                          end_date=date(2027, 5, 14))
    db.add(theirs)
    await db.commit()
    try:
        async with _client(test_admin) as c:
            r = await c.get(URL, params={"start": "2027-01-01", "end": "2027-12-31"})
            assert r.json()["data"] == []
            assert (await c.put(f"{URL}/{theirs.id}", json={"title": "Mine"})).status_code == 404
            assert (await c.delete(f"{URL}/{theirs.id}")).status_code == 404
    finally:
        await db.delete(other)
        await db.commit()


async def test_calendar_page_lists_dates_and_admin_controls(test_admin, parent):
    soon = (date.today() + timedelta(days=20)).isoformat()
    async with _client(test_admin) as c:
        await _create(c, title="Open day", start_date=soon)
        await _create(c, title="Staff planning", start_date=soon, visible_to_parents=False)
        page = await c.get("/school-calendar")
    assert page.status_code == 200
    assert "Open day" in page.text and "Staff planning" in page.text
    assert "Add a date" in page.text and "js/school-calendar.js" in page.text
    async with _client(parent) as c:
        page = await c.get("/school-calendar")
    assert page.status_code == 200
    assert "Open day" in page.text and "Staff planning" not in page.text
    assert "Add a date" not in page.text and "school-calendar.js" not in page.text
