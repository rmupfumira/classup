"""School calendar for parents: GET /api/v1/school-calendar, the
/school-calendar page and the dashboard card (with the next fee payment)."""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from app.main import app
from app.models import BillingInvoice, ParentStudent, SchoolClass, Student, Tenant, User
from app.models.user import Role
from app.services import calendar_service, school_year_view
from app.services.calendar_service import Calendar, Holiday, Term
from app.utils import tenant_dates
from app.utils.security import create_access_token, hash_password

TODAY = date(2026, 4, 10)  # Friday, between Term 1 and Term 2

CAL_2026 = Calendar(
    country_code="ZA", year=2026,
    terms=(
        Term(1, "Term 1", date(2026, 1, 13), date(2026, 4, 2)),
        Term(2, "Term 2", date(2026, 4, 28), date(2026, 8, 6)),
    ),
    holidays=(Holiday("Workers' Day", date(2026, 5, 1), date(2026, 5, 1), "PUBLIC"),),
)


@pytest.fixture
def frozen(monkeypatch):
    """The school's date is TODAY; the country calendar is CAL_2026 (or
    whatever the test puts in state["cals"])."""
    state = {"cals": {2026: CAL_2026}}

    async def fake_get_calendar(_db, _country, year):
        return state["cals"].get(year)

    monkeypatch.setattr(calendar_service, "get_calendar", fake_get_calendar)
    monkeypatch.setattr(tenant_dates, "tenant_today", lambda tenant, now=None: TODAY)
    return state


@pytest_asyncio.fixture
async def family(db: AsyncSession, test_tenant: Tenant, test_class: SchoolClass, test_admin: User):
    test_tenant.settings = {
        **(test_tenant.settings or {}),
        "features": {**((test_tenant.settings or {}).get("features") or {}), "billing": True},
        "billing_currency": "ZAR",
    }
    parent = User(id=uuid.uuid4(), tenant_id=test_tenant.id,
                  email=f"cal-{uuid.uuid4().hex[:8]}@cal.test", password_hash=hash_password("x"),
                  first_name="Pat", last_name="Parent", role=Role.PARENT.value, is_active=True)
    child = Student(id=uuid.uuid4(), tenant_id=test_tenant.id, first_name="Lulu", last_name="Parent",
                    class_id=test_class.id, is_active=True)
    db.add_all([parent, child])
    await db.flush()
    db.add(ParentStudent(id=uuid.uuid4(), parent_id=parent.id, student_id=child.id,
                         relationship_type="PARENT", is_primary=True))
    await db.commit()
    return {"tenant": test_tenant, "parent": parent, "child": child, "admin": test_admin}


def _client(user: User) -> httpx.AsyncClient:
    token = create_access_token(user.id, user.tenant_id, user.role, f"{user.first_name} {user.last_name}")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                             cookies={"access_token": token})


async def test_api_says_holidays_and_when_school_opens(family, frozen):
    async with _client(family["parent"]) as c:
        resp = await c.get("/api/v1/school-calendar")
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["published"] is True
    assert data["state"] == "HOLIDAYS"
    assert data["next_term"] == {"name": "Term 2", "start": "2026-04-28", "end": "2026-08-06"}
    assert data["days_until_open"] == 18
    assert data["summary"]["headline"] == "School holidays"
    assert data["summary"]["lines"][0] == "Term 2 opens Tue 28 Apr (in 18 days)"
    assert [o["name"] for o in data["upcoming"]] == ["Workers' Day"]
    assert [r["kind"] for r in data["year"]][:3] == ["TERM", "BREAK", "TERM"]


async def test_api_without_any_term_dates(family, frozen):
    frozen["cals"] = {}
    async with _client(family["parent"]) as c:
        resp = await c.get("/api/v1/school-calendar")
    assert resp.status_code == 200
    assert resp.json()["data"]["published"] is False


async def test_school_terms_fill_years_without_a_country_calendar(db, family, frozen):
    frozen["cals"] = {}
    tenant = family["tenant"]
    tenant.settings = {**tenant.settings, "academic_terms": [
        {"id": "t2-2026", "number": 2, "year": 2026, "label": "Term 2 2026",
         "start": "2026-04-20", "end": "2026-07-31"},
    ]}
    await db.commit()
    async with _client(family["parent"]) as c:
        data = (await c.get("/api/v1/school-calendar")).json()["data"]
    assert data["state"] == "BEFORE_YEAR"
    assert data["next_term"]["start"] == "2026-04-20"
    assert data["upcoming"] == []  # public holidays only come from the country calendar


async def test_api_needs_a_signed_in_user():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as c:
        resp = await c.get("/api/v1/school-calendar")
    assert resp.status_code in (401, 403)


async def test_page_lists_the_year(family, frozen):
    async with _client(family["parent"]) as c:
        resp = await c.get("/school-calendar")
    assert resp.status_code == 200, resp.text
    html = resp.text
    assert "School holidays" in html
    assert "Term 2 opens Tue 28 Apr (in 18 days)" in html
    assert "The year at a glance" in html
    assert "Workers&#39; Day" in html or "Workers' Day" in html
    assert 'aria-current="date"' in html


async def test_page_without_term_dates(family, frozen):
    frozen["cals"] = {}
    async with _client(family["parent"]) as c:
        resp = await c.get("/school-calendar")
    assert resp.status_code == 200
    assert "hasn&#39;t published its term dates" in resp.text or "hasn't published its term dates" in resp.text


async def test_page_redirects_to_login_with_next():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as c:
        resp = await c.get("/school-calendar")
    assert resp.status_code in (302, 303, 307)
    assert "next=%2Fschool-calendar" in resp.headers["location"] or "next=/school-calendar" in resp.headers["location"]


async def test_dashboard_card_in_holidays_with_next_fee_payment(db, family, frozen):
    due = date.today() + timedelta(days=20)
    db.add(BillingInvoice(
        id=uuid.uuid4(), tenant_id=family["tenant"].id, student_id=family["child"].id,
        invoice_number=f"INV-C-{uuid.uuid4().hex[:4]}",
        billing_period_start=date.today(), billing_period_end=due, due_date=due,
        subtotal=Decimal("4500.00"), total_amount=Decimal("4500.00"),
        amount_paid=Decimal("0.00"), balance=Decimal("4500.00"),
        status="SENT", created_by=family["admin"].id,
    ))
    await db.commit()
    async with _client(family["parent"]) as c:
        resp = await c.get("/dashboard")
    assert resp.status_code == 200, resp.text
    html = resp.text
    assert 'id="school-year-h"' in html
    assert "School holidays" in html
    assert "Term 2 opens Tue 28 Apr (in 18 days)" in html
    assert "Next payment: R4,500.00 due" in html
    assert f'/billing/statement?child_id={family["child"].id}' in html
    # Holidays: the card comes before the "Today" attendance card.
    assert html.index('id="school-year-h"') < html.index("See the school year") < len(html)


async def test_dashboard_card_in_term_without_billing(db, family, frozen, monkeypatch):
    monkeypatch.setattr(tenant_dates, "tenant_today", lambda tenant, now=None: date(2026, 4, 29))
    tenant = family["tenant"]
    tenant.settings = {**tenant.settings, "features": {**tenant.settings["features"], "billing": False}}
    await db.commit()
    async with _client(family["parent"]) as c:
        html = (await c.get("/dashboard")).text
    assert 'id="school-year-h"' in html
    assert ">Term 2</h2>" in html
    assert "Next break: Workers&#39; Day" in html or "Next break: Workers' Day" in html
    assert "Next payment" not in html


async def test_dashboard_survives_a_calendar_failure(family, monkeypatch):
    async def boom(*_a, **_k):
        raise RuntimeError("calendar store down")

    monkeypatch.setattr(school_year_view, "load_view", boom)
    async with _client(family["parent"]) as c:
        resp = await c.get("/dashboard")
    assert resp.status_code == 200
    assert 'id="school-year-h"' not in resp.text
