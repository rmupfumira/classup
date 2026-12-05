"""B4: accounting dashboard query budget and unchanged figures.

The dashboard used to fetch each bank and run four sums per bank (so it
grew by five statements per bank), ran the profit-and-loss query once per
transaction type and re-ran the "defaults seeded?" check on every load.
Bank balances now come from one grouped query, the P&L from one query, and
the seed check runs once per school per process.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from decimal import Decimal

import httpx
import pytest
from sqlalchemy.orm.attributes import flag_modified

from app.api.v1 import accounting as accounting_api
from app.models import Tenant, User
from app.services.accounting_service import get_accounting_service
from app.utils.security import create_access_token
from app.utils.tenant_context import _tenant_id

TODAY = date.today()
_QUERIES = re.compile(r'desc="(\d+) queries')

DASHBOARD = "/api/v1/accounting/dashboard"
CASH = "/api/v1/accounting/reports/cash-position"
BANKS = "/api/v1/accounting/banks?with_balance=true&active_only=false"
# Warm count on the fixture books (3 banks) + 1. Before B4: 24, 18 and 17,
# growing by 5 per bank.
BUDGET = {DASHBOARD: 6, CASH: 5, BANKS: 4}


def _client(user: User) -> httpx.AsyncClient:
    from app.main import app

    token = create_access_token(user.id, user.tenant_id, user.role, user.first_name)
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        cookies={"access_token": token}, headers={"Authorization": f"Bearer {token}"},
    )


async def _get(user: User, path: str) -> tuple[dict, int]:
    async with _client(user) as c:
        await c.get(path)  # warm
        resp = await c.get(path)
    assert resp.status_code == 200, (path, resp.status_code, resp.text[:300])
    m = _QUERIES.search(resp.headers.get("server-timing", ""))
    assert m, resp.headers.get("server-timing")
    return resp.json()["data"], int(m.group(1))


class _Books:
    """Several banks with income, expenses, transfers both ways, an old and
    a future-dated row, a soft-deleted row and a second currency."""

    def __init__(self, db, tenant: Tenant, admin: User):
        self.db, self.tenant, self.admin = db, tenant, admin
        self.svc = get_accounting_service()
        self.banks = []

    async def setup(self):
        t = self.tenant
        t.settings = {**(t.settings or {}), "billing_currency": "ZAR",
                      "features": {**(t.settings or {}).get("features", {}), "accounting": True}}
        flag_modified(t, "settings")
        await self.db.commit()
        _tenant_id.set(t.id)
        await self.svc.seed_defaults_for_tenant(self.db, t.id)
        await self.db.commit()
        self.fees = await self.svc.get_account_by_code(self.db, "4030")
        self.rent = await self.svc.get_account_by_code(self.db, "5010")
        self.banks = [(await self.svc.list_bank_accounts(self.db))[0]]
        await self.add_banks(2)

    async def add_banks(self, count: int):
        _tenant_id.set(self.tenant.id)  # a request in between resets the context
        svc, db = self.svc, self.db
        for _ in range(count):
            n = len(self.banks)
            bank = await svc.create_bank_account(
                db, name=f"B4 bank {n}", opening_balance=Decimal(f"{n}00.10"),
                currency="USD" if n % 3 == 2 else "ZAR",
            )
            self.banks.append(bank)
            await svc.record_income(db, date_=TODAY, amount=Decimal("123.45"),
                                    account_id=self.fees.id, bank_account_id=bank.id,
                                    description=f"Fees B4 {n}")
            await svc.record_income(db, date_=TODAY - timedelta(days=40), amount=Decimal("10.01"),
                                    account_id=self.fees.id, bank_account_id=bank.id,
                                    description=f"Old fees B4 {n}")
            await svc.record_expense(db, date_=TODAY, amount=Decimal("20.02"),
                                     account_id=self.rent.id, bank_account_id=bank.id,
                                     description=f"Rent B4 {n}")
            future = await svc.record_expense(db, date_=TODAY + timedelta(days=3),
                                              amount=Decimal("7.00"), account_id=self.rent.id,
                                              bank_account_id=bank.id, description=f"Later B4 {n}")
            gone = await svc.record_income(db, date_=TODAY, amount=Decimal("999.99"),
                                           account_id=self.fees.id, bank_account_id=bank.id,
                                           description=f"Deleted B4 {n}")
            await svc.delete_transaction(db, gone.id)
            # Transfer from a same-currency bank, both directions.
            peer = next((b for b in self.banks[:-1] if b.currency == bank.currency), None)
            if peer is not None:
                await svc.record_transfer(db, date_=TODAY, amount=Decimal("5.55"),
                                          from_bank_id=peer.id, to_bank_id=bank.id,
                                          description=f"Move B4 {n}")
                await svc.record_transfer(db, date_=TODAY, amount=Decimal("1.11"),
                                          from_bank_id=bank.id, to_bank_id=peer.id,
                                          description=f"Back B4 {n}")
            assert future.id
        await db.commit()


@pytest.fixture
async def books(db, test_tenant, test_admin):
    b = _Books(db, test_tenant, test_admin)
    await b.setup()
    return b


@pytest.mark.parametrize("path", list(BUDGET))
async def test_within_budget_and_flat_with_more_banks(books, path):
    _, before = await _get(books.admin, path)
    assert before <= BUDGET[path], f"{path}: {before} queries (budget {BUDGET[path]})"
    await books.add_banks(4)
    _, after = await _get(books.admin, path)
    assert after <= before, f"{path}: {before} -> {after} queries with 4 more banks"


async def _per_bank_reference(svc, db, banks, as_of):
    """The balances the old code produced: one bank at a time, five
    statements each (kept as the slow, obviously-right reference)."""
    from sqlalchemy import func, select

    from app.models.accounting import AccountingTransaction as T

    out = {}
    for b in banks:
        bal = Decimal(b.opening_balance or 0)
        for col, ttype, sign in ((T.bank_account_id, "INCOME", 1), (T.bank_account_id, "EXPENSE", -1),
                                 (T.bank_account_id, "TRANSFER", -1),
                                 (T.transfer_to_bank_account_id, "TRANSFER", 1)):
            q = select(func.coalesce(func.sum(T.amount), 0)).where(
                col == b.id, T.type == ttype, T.deleted_at.is_(None))
            if as_of:
                q = q.where(T.date <= as_of)
            bal += sign * Decimal((await db.execute(q)).scalar() or 0)
        out[str(b.id)] = bal
    return out


async def test_figures_match_the_per_bank_calculation(books, db):
    _tenant_id.set(books.tenant.id)
    svc = get_accounting_service()
    banks = await svc.list_bank_accounts(db, active_only=False)
    assert len(banks) == 3
    for as_of in (TODAY, TODAY + timedelta(days=5), TODAY - timedelta(days=30)):
        expected = await _per_bank_reference(svc, db, banks, as_of)
        cp = await svc.cash_position(db, as_of)
        assert {b["bank_account_id"]: b["balance"] for b in cp["banks"]} == expected
        for b in banks:
            assert await svc.get_bank_balance(db, b.id, as_of=as_of) == expected[str(b.id)]
    # No cutoff at all (get_bank_balance's default) includes the future row.
    expected = await _per_bank_reference(svc, db, banks, None)
    for b in banks:
        assert await svc.get_bank_balance(db, b.id) == expected[str(b.id)]

    # The dashboard numbers are exactly what the parts say.
    summary = await svc.dashboard_summary(db)
    first = TODAY.replace(day=1)
    month_end = (first + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    pl = await svc.profit_and_loss(db, first, month_end)
    cash = await svc.cash_position(db, TODAY)
    assert summary["income_this_month"] == pl["income_total"]
    assert summary["expense_this_month"] == pl["expense_total"]
    assert summary["net_this_month"] == pl["net_profit"]
    assert summary["cash_total"] == cash["total"] and summary["banks"] == cash["banks"]
    assert summary["currency"] == "ZAR"
    zar = next(t for t in summary["totals"] if t["currency"] == "ZAR")
    usd = next(t for t in summary["totals"] if t["currency"] == "USD")
    today = await _per_bank_reference(svc, db, banks, TODAY)
    assert summary["totals"][0]["currency"] == "ZAR"
    assert zar["cash_total"] == sum(today[str(b.id)] for b in banks if b.currency == "ZAR")
    assert usd["cash_total"] == sum(today[str(b.id)] for b in banks if b.currency == "USD")
    assert zar["income_this_month"] == pl["totals"][0]["income_total"]


async def test_profit_and_loss_rows(books, db):
    _tenant_id.set(books.tenant.id)
    svc = get_accounting_service()
    pl = await svc.profit_and_loss(db, TODAY - timedelta(days=60), TODAY + timedelta(days=10))
    # Income: 4030 in ZAR (two banks' worth minus the USD one) and USD.
    inc = {(r["code"], r["currency"]): r["total"] for r in pl["income"]}
    exp = {(r["code"], r["currency"]): r["total"] for r in pl["expense"]}
    assert inc == {("4030", "ZAR"): Decimal("133.46"), ("4030", "USD"): Decimal("133.46")}
    assert exp == {("5010", "ZAR"): Decimal("27.02"), ("5010", "USD"): Decimal("27.02")}
    assert [r["code"] for r in pl["income"]] == sorted(r["code"] for r in pl["income"])
    assert pl["income_total"] == Decimal("133.46") and pl["net_profit"] == Decimal("106.44")
    assert [t["currency"] for t in pl["totals"]] == ["ZAR", "USD"]


async def test_seed_check_runs_once_per_school(books, monkeypatch):
    calls = []
    real = type(books.svc).seed_defaults_for_tenant

    async def counting(self, db, tenant_id):
        calls.append(tenant_id)
        return await real(self, db, tenant_id)

    monkeypatch.setattr(type(books.svc), "seed_defaults_for_tenant", counting)
    accounting_api._seeded_tenants.discard(books.tenant.id)
    await _get(books.admin, DASHBOARD)
    await _get(books.admin, DASHBOARD)
    assert calls == [books.tenant.id]
