"""Accounting money is always in its bank's currency and never added
across currencies."""

from datetime import date, timedelta
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm.attributes import flag_modified

from app.exceptions import ValidationException
from app.models import AccountingTransaction, BankAccount, Tenant
from app.services.accounting_service import get_accounting_service
from app.utils.security import create_access_token
from tests.test_services.test_accounting_service import billing_payment  # noqa: F401

TODAY = date.today()
RANGE = dict(from_date=TODAY - timedelta(days=1), to_date=TODAY + timedelta(days=1))


async def _school(db, tenant: Tenant, currency="ZAR"):
    tenant.settings = {**(tenant.settings or {}), "billing_currency": currency,
                       "features": {**(tenant.settings or {}).get("features", {}), "accounting": True}}
    flag_modified(tenant, "settings")
    await db.commit()
    svc = get_accounting_service()
    await svc.seed_defaults_for_tenant(db, tenant.id)
    await db.commit()
    home = (await svc.list_bank_accounts(db))[0]
    usd = await svc.create_bank_account(db, name="Dollar account", currency="USD",
                                        opening_balance=Decimal("100"))
    await db.flush()
    return svc, home, usd


async def test_seeded_and_new_banks_take_the_school_currency(db, test_tenant):
    svc, home, _ = await _school(db, test_tenant, "ZAR")
    assert home.currency == "ZAR"
    other = await svc.create_bank_account(db, name="Petty cash")
    assert other.currency == "ZAR"


async def test_transactions_take_their_bank_currency(db, test_tenant):
    svc, home, usd = await _school(db, test_tenant)
    rent = await svc.get_account_by_code(db, "5010")
    donations = await svc.get_account_by_code(db, "4030")
    e = await svc.record_expense(db, date_=TODAY, amount=Decimal("10"),
                                 account_id=rent.id, bank_account_id=usd.id)
    i = await svc.record_income(db, date_=TODAY, amount=Decimal("20"),
                                account_id=donations.id, bank_account_id=home.id)
    assert (e.currency, i.currency) == ("USD", "ZAR")

    moved = await svc.update_transaction(db, e.id, bank_account_id=home.id)
    assert moved.currency == "ZAR"


async def test_transfer_between_currencies_is_refused(db, test_tenant):
    svc, home, usd = await _school(db, test_tenant)
    with pytest.raises(ValidationException):
        await svc.record_transfer(db, date_=TODAY, amount=Decimal("5"),
                                  from_bank_id=home.id, to_bank_id=usd.id)
    other = await svc.create_bank_account(db, name="Savings")
    tx = await svc.record_transfer(db, date_=TODAY, amount=Decimal("5"),
                                   from_bank_id=home.id, to_bank_id=other.id)
    assert tx.currency == "ZAR"
    # and the receiving bank can't then switch currency under the transfer
    with pytest.raises(ValidationException):
        await svc.update_bank_account(db, other.id, currency="USD")


async def test_correcting_a_bank_currency_relabels_its_transactions(db, test_tenant):
    svc, home, _ = await _school(db, test_tenant)
    rent = await svc.get_account_by_code(db, "5010")
    tx = await svc.record_expense(db, date_=TODAY, amount=Decimal("7"),
                                  account_id=rent.id, bank_account_id=home.id)
    await svc.update_bank_account(db, home.id, currency="usd")
    await db.refresh(tx)
    assert tx.currency == "USD" and tx.amount == Decimal("7")


async def test_reports_never_add_currencies(db, test_tenant):
    svc, home, usd = await _school(db, test_tenant)
    rent = await svc.get_account_by_code(db, "5010")
    donations = await svc.get_account_by_code(db, "4030")
    await svc.record_income(db, date_=TODAY, amount=Decimal("1000"),
                            account_id=donations.id, bank_account_id=home.id)
    await svc.record_expense(db, date_=TODAY, amount=Decimal("300"),
                             account_id=rent.id, bank_account_id=home.id)
    await svc.record_expense(db, date_=TODAY, amount=Decimal("40"),
                             account_id=rent.id, bank_account_id=usd.id)
    await db.flush()

    pl = await svc.profit_and_loss(db, **RANGE)
    assert pl["currency"] == "ZAR"
    assert (pl["income_total"], pl["expense_total"], pl["net_profit"]) == (1000, 300, 700)
    by = {t["currency"]: t for t in pl["totals"]}
    assert [t["currency"] for t in pl["totals"]] == ["ZAR", "USD"]
    assert by["USD"]["expense_total"] == 40 and by["USD"]["net_profit"] == -40
    assert sorted((r["currency"], r["total"]) for r in pl["expense"]) == [("USD", 40), ("ZAR", 300)]

    cats = await svc.expenses_by_category(db, **RANGE)
    assert sorted((r["currency"], r["total"]) for r in cats) == [("USD", 40), ("ZAR", 300)]

    cash = await svc.cash_position(db)
    assert cash["total"] == 700  # ZAR only: 0 + 1000 - 300
    assert {t["currency"]: t["total"] for t in cash["totals"]} == {"ZAR": 700, "USD": 60}

    dash = await svc.dashboard_summary(db)
    assert dash["cash_total"] == 700 and dash["expense_this_month"] == 300
    usd_line = next(t for t in dash["totals"] if t["currency"] == "USD")
    assert usd_line["expense_this_month"] == 40 and usd_line["cash_total"] == 60


async def test_fee_payments_land_in_a_bank_holding_the_fees_currency(
    db, test_tenant, billing_payment,  # noqa: F811
):
    svc, home, usd = await _school(db, test_tenant, "ZAR")
    # The default bank is in dollars; a rand account exists too.
    await svc.update_bank_account(db, usd.id, is_default=True)
    tx = await svc.link_billing_payment(db, billing_payment)
    assert tx.bank_account_id == home.id and tx.currency == "ZAR"


async def test_fee_payment_with_no_matching_bank_uses_default(
    db, test_tenant, billing_payment,  # noqa: F811
):
    svc, home, usd = await _school(db, test_tenant, "GBP")
    tx = await svc.link_billing_payment(db, billing_payment)
    bank = await db.get(BankAccount, tx.bank_account_id)
    assert tx.currency == bank.currency


async def test_api_reports_and_csv_split_currencies(db, test_tenant, test_admin):
    from app.main import app

    svc, home, usd = await _school(db, test_tenant)
    rent = await svc.get_account_by_code(db, "5010")
    await svc.record_expense(db, date_=TODAY, amount=Decimal("300"),
                             account_id=rent.id, bank_account_id=home.id)
    await svc.record_expense(db, date_=TODAY, amount=Decimal("40"),
                             account_id=rent.id, bank_account_id=usd.id)
    await db.commit()

    token = create_access_token(test_admin.id, test_admin.tenant_id, test_admin.role,
                                test_admin.first_name)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        cookies={"access_token": token}, headers={"Authorization": f"Bearer {token}"},
    ) as c:
        q = f"from_date={RANGE['from_date']}&to_date={RANGE['to_date']}"
        pl = (await c.get(f"/api/v1/accounting/reports/profit-loss?{q}")).json()["data"]
        assert pl["expense_total"] == 300.0
        assert {t["currency"]: t["expense_total"] for t in pl["totals"]} == {"ZAR": 300.0, "USD": 40.0}

        dash = (await c.get("/api/v1/accounting/dashboard")).json()["data"]
        assert dash["currency"] == "ZAR" and len(dash["totals"]) == 2

        cash = (await c.get("/api/v1/accounting/reports/cash-position")).json()["data"]
        assert {t["currency"] for t in cash["totals"]} == {"ZAR", "USD"}

        csv = (await c.get(f"/api/v1/accounting/reports/profit-loss.csv?{q}")).text
        assert "Spending total,,,ZAR,300" in csv and "Spending total,,,USD,40" in csv
        csv = (await c.get(f"/api/v1/accounting/reports/expenses-by-category.csv?{q}")).text
        assert ",Total,,ZAR,300" in csv and ",Total,,USD,40" in csv

        page = await c.get("/accounting/banks")
        assert page.status_code == 200 and '"ZAR"' in page.text and 'id="b-currency"' in page.text

        created = (await c.post("/api/v1/accounting/banks", json={"name": "Fees"})).json()["data"]
        assert created["currency"] == "ZAR"

    rows = (await db.execute(select(AccountingTransaction.currency).where(
        AccountingTransaction.tenant_id == test_tenant.id))).scalars().all()
    assert sorted(rows) == ["USD", "ZAR"]
