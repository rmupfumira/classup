"""The accounting pages carry their first screen in the HTML.

Dashboard, expenses, income, banks and chart of accounts embed the data
their JS would otherwise fetch on load (``<script id="acct-initial">``),
built by the same API functions, so it must match the API exactly. The
feature gate, the admin-only rule and tenant isolation still hold.
"""

import json
import re
import uuid
from datetime import date
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import delete
from sqlalchemy.orm.attributes import flag_modified

from app.models import AuditLog, Tenant, User
from app.models.user import Role
from app.services.accounting_service import get_accounting_service
from app.utils.security import create_access_token, hash_password
from app.utils.tenant_context import _tenant_id

TODAY = date.today()
INITIAL_RE = re.compile(r'<script type="application/json" id="acct-initial">(.*?)</script>', re.S)


def _initial(html: str):
    m = INITIAL_RE.search(html)
    assert m, "first-screen data block missing"
    return json.loads(m.group(1))


def _client(user: User) -> httpx.AsyncClient:
    from app.main import app

    token = create_access_token(user.id, user.tenant_id, user.role, user.first_name)
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        cookies={"access_token": token}, headers={"Authorization": f"Bearer {token}"},
    )


async def _enable(db, tenant: Tenant, on: bool = True, currency: str = "ZAR"):
    tenant.settings = {**(tenant.settings or {}), "billing_currency": currency,
                       "features": {**(tenant.settings or {}).get("features", {}), "accounting": on}}
    flag_modified(tenant, "settings")
    await db.commit()


async def _books(db, tenant: Tenant):
    """ZAR home bank + a USD bank, with an expense and an income in each."""
    await _enable(db, tenant)
    svc = get_accounting_service()
    await svc.seed_defaults_for_tenant(db, tenant.id)
    await db.commit()
    home = (await svc.list_bank_accounts(db))[0]
    usd = await svc.create_bank_account(db, name="Dollar account", currency="USD",
                                        opening_balance=Decimal("100"))
    vendor = await svc.create_vendor(db, name="Stationery Hub")
    rent = await svc.get_account_by_code(db, "5010")
    donations = await svc.get_account_by_code(db, "4030")
    await svc.record_expense(db, date_=TODAY, amount=Decimal("1234.5"), account_id=rent.id,
                             bank_account_id=home.id, vendor_id=vendor.id, description="Rand rent")
    await svc.record_expense(db, date_=TODAY, amount=Decimal("40"), account_id=rent.id,
                             bank_account_id=usd.id, description="Dollar rent")
    await svc.record_income(db, date_=TODAY, amount=Decimal("5000"), account_id=donations.id,
                            bank_account_id=home.id, description="Rand donation")
    await svc.record_income(db, date_=TODAY, amount=Decimal("75"), account_id=donations.id,
                            bank_account_id=usd.id, description="Dollar donation")
    await db.commit()


# (page, {initial key: matching API URL})
PAGES = [
    ("/accounting", {"dashboard": "/api/v1/accounting/dashboard"}),
    ("/accounting/expenses", {
        "transactions": "/api/v1/accounting/transactions?type=EXPENSE&page_size=100",
        "accounts": "/api/v1/accounting/accounts?type=EXPENSE&active_only=true",
        "banks": "/api/v1/accounting/banks?active_only=true",
        "vendors": "/api/v1/accounting/vendors?active_only=true",
    }),
    ("/accounting/income", {
        "transactions": "/api/v1/accounting/transactions?type=INCOME&page_size=100",
        "accounts": "/api/v1/accounting/accounts?type=INCOME&active_only=true",
        "banks": "/api/v1/accounting/banks?active_only=true",
    }),
    ("/accounting/banks", {"banks": "/api/v1/accounting/banks?with_balance=true"}),
    ("/accounting/accounts", {"accounts": "/api/v1/accounting/accounts?active_only=false"}),
]


@pytest.mark.parametrize("path,keys", PAGES, ids=[p for p, _ in PAGES])
async def test_first_screen_matches_the_api(db, test_tenant, test_admin, path, keys):
    await _books(db, test_tenant)
    async with _client(test_admin) as c:
        page = await c.get(path)
        assert page.status_code == 200
        initial = _initial(page.text)
        assert set(initial) == set(keys)
        for key, url in keys.items():
            api = (await c.get(url)).json()["data"]
            assert initial[key] == api, key
        # Nothing left to load, so no loading placeholder.
        assert "Loading..." not in page.text.split('id="acct-initial"')[0]


async def test_dashboard_totals_in_html_per_currency(db, test_tenant, test_admin):
    await _books(db, test_tenant)
    async with _client(test_admin) as c:
        d = _initial((await c.get("/accounting")).text)["dashboard"]
    assert d["currency"] == "ZAR"
    assert (d["income_this_month"], d["expense_this_month"]) == (5000.0, 1234.5)
    assert d["net_this_month"] == 3765.5
    by = {t["currency"]: t for t in d["totals"]}
    # Dollars are never added into rand.
    assert [t["currency"] for t in d["totals"]] == ["ZAR", "USD"]
    assert by["USD"]["income_this_month"] == 75.0 and by["USD"]["expense_this_month"] == 40.0
    assert by["USD"]["cash_total"] == 135.0
    assert {b["name"]: (b["currency"], b["balance"]) for b in d["banks"]}["Dollar account"] == ("USD", 135.0)


async def test_rows_keep_their_own_currency(db, test_tenant, test_admin):
    await _books(db, test_tenant)
    async with _client(test_admin) as c:
        exp = _initial((await c.get("/accounting/expenses")).text)
        inc = _initial((await c.get("/accounting/income")).text)
        banks = _initial((await c.get("/accounting/banks")).text)["banks"]
    assert {(t["description"], t["currency"], t["amount"]) for t in exp["transactions"]} == {
        ("Rand rent", "ZAR", 1234.5), ("Dollar rent", "USD", 40.0)}
    assert {(t["description"], t["currency"]) for t in inc["transactions"]} == {
        ("Rand donation", "ZAR"), ("Dollar donation", "USD")}
    assert {t["vendor_name"] for t in exp["transactions"]} == {"Stationery Hub", None}
    assert {b["name"]: b["currency"] for b in banks}["Dollar account"] == "USD"
    # The page formats each amount with its own row's currency.
    assert "fmt(t.amount, t.currency)" in (await _page_text(test_admin, "/accounting/expenses"))


async def _page_text(user, path):
    async with _client(user) as c:
        return (await c.get(path)).text


async def test_feature_off_redirects_to_subscription(db, test_tenant, test_admin):
    await _enable(db, test_tenant, on=False)
    async with _client(test_admin) as c:
        for path, _ in PAGES:
            r = await c.get(path)
            assert r.status_code in (302, 303, 307), path
            assert r.headers["location"] == "/subscription?locked=accounting"
            assert "acct-initial" not in r.text


async def test_non_admins_are_blocked(db, test_tenant, test_teacher):
    await _books(db, test_tenant)
    parent = User(
        id=uuid.uuid4(), tenant_id=test_tenant.id, email=f"parent-{uuid.uuid4().hex[:8]}@test.local",
        password_hash=hash_password("testpass123"), first_name="Pat", last_name="Parent",
        role=Role.PARENT.value, is_active=True, language="en",
    )
    db.add(parent)
    await db.commit()
    for user in (test_teacher, parent):
        async with _client(user) as c:
            for path, _ in PAGES:
                r = await c.get(path)
                assert r.status_code == 403, (user.role, path, r.status_code)
                assert "acct-initial" not in r.text and "Rand rent" not in r.text


@pytest.fixture
async def other_tenant(db):
    tid = uuid.uuid4()
    t = Tenant(id=tid, name=f"Other School {tid.hex[:6]}", slug=f"other-{tid.hex[:8]}",
               email=f"admin@other-{tid.hex[:8]}.test", education_type="PRIMARY_SCHOOL",
               settings={"features": {"accounting": True}}, is_active=True,
               onboarding_completed=True)
    db.add(t)
    await db.commit()
    yield t
    await db.execute(delete(AuditLog).where(AuditLog.tenant_id == tid))
    await db.execute(delete(Tenant).where(Tenant.id == tid))
    await db.commit()


async def test_other_tenants_books_never_appear(db, test_tenant, test_admin, other_tenant):
    # Books for the other school, written under its own tenant context.
    token = _tenant_id.set(other_tenant.id)
    try:
        svc = get_accounting_service()
        await svc.seed_defaults_for_tenant(db, other_tenant.id)
        await db.commit()
        bank = (await svc.list_bank_accounts(db))[0]
        await svc.update_bank_account(db, bank.id, name="OTHER SCHOOL BANK")
        await svc.create_bank_account(db, name="OTHER SCHOOL SAVINGS")
        await svc.create_vendor(db, name="OTHER SCHOOL VENDOR")
        await svc.create_chart_account(db, code="5990", name="OTHER SCHOOL CATEGORY", type_="EXPENSE")
        rent = await svc.get_account_by_code(db, "5010")
        donations = await svc.get_account_by_code(db, "4030")
        await svc.record_expense(db, date_=TODAY, amount=Decimal("999"), account_id=rent.id,
                                 bank_account_id=bank.id, description="OTHER SCHOOL EXPENSE")
        await svc.record_income(db, date_=TODAY, amount=Decimal("888"), account_id=donations.id,
                                bank_account_id=bank.id, description="OTHER SCHOOL INCOME")
        await db.commit()
    finally:
        _tenant_id.reset(token)

    await _books(db, test_tenant)
    async with _client(test_admin) as c:
        for path, _ in PAGES:
            html = (await c.get(path)).text
            assert "OTHER SCHOOL" not in html, path
        dash = _initial((await c.get("/accounting")).text)["dashboard"]
    assert dash["income_this_month"] == 5000.0  # not 5000 + 888


async def test_falls_back_to_fetching_when_the_first_screen_fails(
    db, test_tenant, test_admin, monkeypatch,
):
    from app.api.v1 import accounting as api

    await _books(db, test_tenant)

    async def boom(**_):
        raise RuntimeError("db hiccup")

    monkeypatch.setattr(api, "dashboard_summary", boom)
    async with _client(test_admin) as c:
        r = await c.get("/accounting")
    assert r.status_code == 200
    assert _initial(r.text) is None
    # The page shows its loading state and fetches as before.
    assert "Loading..." in r.text and "/api/v1/accounting/dashboard" in r.text
