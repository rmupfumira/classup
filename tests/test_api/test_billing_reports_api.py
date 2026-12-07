"""Fee reports API and pages (school-finance phase 7): school admins only,
gated on the billing feature, JSON totals agree with /billing/summary,
every page renders with its CSV export, and the pages stay within a query
budget that does not grow with more invoices and payments.

Parent notifications are switched off (recording a payment would queue a
receipt)."""

from __future__ import annotations

import csv
import io
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy.orm.attributes import flag_modified

from app.models import ParentStudent, Student, User
from app.models.user import Role
from app.utils.security import hash_password
from tests.test_api.test_fee_setup_api import API, _billing_on, _client
from tests.test_api.test_route_speed_wp6 import _get
from tests.test_api.test_route_speed_wp7_billing import school  # noqa: F401  (fixture)
from tests.test_services import billing_scenario_support as bs

TODAY = date.today()
REPORTS = f"{API}/reports"
PAGES = ("", "/outstanding", "/invoices", "/payments", "/credits", "/discounts", "/monthly",
         "/arrangements")
CSV = ("overview", "outstanding", "invoices", "payments", "credits", "discounts", "monthly",
       "arrangements")
JSON = ("overview", "expected-income", "outstanding", "invoices", "payments", "credits",
        "discounts", "monthly", "arrangements")


@pytest_asyncio.fixture
async def setup(db, test_tenant, test_admin, test_teacher, test_class, monkeypatch):
    bs.silence_notifications(monkeypatch)
    await _billing_on(db, test_tenant)
    kids = [Student(id=uuid.uuid4(), tenant_id=test_tenant.id, first_name=n, last_name="Banda",
                    class_id=test_class.id, is_active=True) for n in ("Chipo", "Farai")]
    parent = User(id=uuid.uuid4(), tenant_id=test_tenant.id, email=f"p-{uuid.uuid4().hex[:6]}@x.test",
                  password_hash=hash_password("x"), first_name="Rumbi", last_name="Banda",
                  phone="+263 77 123 4567", role=Role.PARENT.value, is_active=True)
    db.add_all([*kids, parent])
    await db.flush()
    db.add_all([ParentStudent(id=uuid.uuid4(), parent_id=parent.id, student_id=k.id,
                              relationship_type="PARENT", is_primary=True) for k in kids])
    await db.commit()
    async with _client(test_admin) as c:
        invs = []
        for kid, amount in ((kids[0], "500.00"), (kids[1], "300.00")):
            r = await c.post(f"{API}/invoices", json={
                "student_id": str(kid.id), "due_date": (TODAY - timedelta(days=45)).isoformat(),
                "items": [{"description": "Tuition", "unit_amount": amount}]})
            assert r.status_code == 200, r.text
            inv = (await c.post(f"{API}/invoices/{r.json()['data']['id']}/send")).json()["data"]
            invs.append(inv)
        # Part-payment, an overpayment (credit), a credit note, a refund, a reversal.
        assert (await c.post(f"{API}/payments", json={
            "invoice_id": invs[0]["id"], "amount": "200.00", "payment_method": "EFT",
            "payment_date": TODAY.isoformat()})).status_code == 200
        assert (await c.post(f"{API}/payments", json={
            "invoice_id": invs[1]["id"], "amount": "350.00", "payment_method": "CASH",
            "payment_date": TODAY.isoformat()})).status_code == 200
        r = await c.post(f"{API}/payments", json={
            "invoice_id": invs[0]["id"], "amount": "50.00", "payment_method": "CHEQUE",
            "payment_date": TODAY.isoformat()})
        assert (await c.post(f"{API}/payments/{r.json()['data']['id']}/reverse",
                             json={"reason": "Bounced"})).status_code == 200
        assert (await c.post(f"{API}/invoices/{invs[0]['id']}/credit-notes", json={
            "amount": "25.00", "reason": "Sports cancelled"})).status_code == 200
        assert (await c.post(f"{API}/students/{kids[1].id}/refunds", json={
            "amount": "20.00", "reason": "Paid too much", "refund_date": TODAY.isoformat(),
            "payment_method": "EFT"})).status_code == 200
    return {"admin": test_admin, "teacher": test_teacher, "parent": parent, "kids": kids,
            "tenant": test_tenant}


async def test_admin_json_reports_agree_with_summary(setup):
    async with _client(setup["admin"]) as c:
        summary = (await c.get(f"{API}/summary")).json()["data"]
        for name in JSON:
            r = await c.get(f"{REPORTS}/{name}")
            assert r.status_code == 200, (name, r.text)
        ov = (await c.get(f"{REPORTS}/overview")).json()["data"]
        for mine, theirs in (("billed", "total_invoiced"), ("collected", "total_collected"),
                             ("outstanding", "total_outstanding"), ("overdue", "total_overdue"),
                             ("credited", "total_credited"), ("account_credit", "total_unmatched")):
            assert Decimal(ov[mine]) == Decimal(summary[theirs]), mine
        assert Decimal(ov["billed"]) == Decimal("800.00")
        assert Decimal(ov["collected"]) == Decimal("500.00")  # 200 + 300 matched
        assert Decimal(ov["refunds"]) == Decimal("20.00")
        assert Decimal(ov["account_credit"]) == Decimal("30.00")
        age = (await c.get(f"{REPORTS}/outstanding")).json()["data"]
        assert Decimal(age["totals"]["outstanding"]) == Decimal(summary["total_outstanding"])
        assert age["rows"][0]["parents"][0]["phone"] == "+263 77 123 4567"
        pays = (await c.get(f"{REPORTS}/payments", params={"method": "cheque"})).json()["data"]
        assert Decimal(pays["totals"]["reversed"]) == Decimal("50.00")
        assert Decimal(pays["totals"]["standing"]) == 0
        credits = (await c.get(f"{REPORTS}/credits")).json()["data"]
        assert Decimal(credits["totals"]["credit_notes"]) == Decimal("25.00")
        assert Decimal(credits["totals"]["refunds"]) == Decimal("20.00")
        monthly = (await c.get(f"{REPORTS}/monthly")).json()["data"]
        assert Decimal(monthly["closing"]) == Decimal(summary["total_outstanding"]) - Decimal("30.00")
        bad = await c.get(f"{REPORTS}/expected-income", params={"month": "2027-13"})
        assert bad.status_code == 422
        nxt = await c.get(f"{REPORTS}/expected-income", params={"month": "2027-01"})
        assert nxt.json()["data"]["label"] == "January 2027"


async def test_admin_pages_and_csv(setup):
    async with _client(setup["admin"]) as c:
        for path in PAGES:
            r = await c.get(f"/billing/reports{path}")
            assert r.status_code == 200, (path, r.status_code)
            assert "Fee reports" in r.text and "Download CSV" in r.text
        html = (await c.get("/billing/reports")).text
        for words in ("Fees billed", "Fees collected", "Fee collection rate", "Outstanding school fees",
                      "Overdue school fees", "Expected income", "Credit notes", "Refunds paid",
                      "Account credit held", "How is the school doing on fees?"):
            assert words in html, words
        html = (await c.get("/billing/reports/outstanding")).text
        assert "Chipo Banda" in html and "Rumbi Banda" in html and "Over 90 days overdue" in html
        # Empty filter fields from the form mean "any".
        r = await c.get("/billing/reports/invoices?date_from=&date_to=&class_id=&status=")
        assert r.status_code == 200 and "Chipo Banda" in r.text
        html = (await c.get("/billing/reports/payments")).text
        assert "Reversed payments" in html and "Bounced" in html
        for name in CSV:
            r = await c.get(f"/billing/reports/{name}/export.csv")
            assert r.status_code == 200, name
            assert r.headers["content-type"].startswith("text/csv")
            rows = list(csv.reader(io.StringIO(r.text)))
            assert rows and rows[0], name
        rows = list(csv.reader(io.StringIO((await c.get("/billing/reports/outstanding/export.csv")).text)))
        assert rows[0][:3] == ["Learner", "Class", "Grade"] and rows[-1][0] == "Totals"
        assert (await c.get("/billing/reports/nonsense/export.csv")).status_code == 404


@pytest.mark.parametrize("who", ["teacher", "parent"])
async def test_teachers_and_parents_refused(setup, who):
    async with _client(setup[who]) as c:
        for name in JSON:
            assert (await c.get(f"{REPORTS}/{name}")).status_code == 403, name
        for path in PAGES:
            r = await c.get(f"/billing/reports{path}")
            assert r.status_code == 403, (path, r.status_code)
            assert "Chipo" not in r.text
        r = await c.get("/billing/reports/outstanding/export.csv")
        assert r.status_code == 403 and "Chipo" not in r.text


async def test_billing_feature_off_locks_reports(db, setup):
    tenant = setup["tenant"]
    await db.refresh(tenant)
    tenant.settings = {**tenant.settings,
                       "features": {**tenant.settings["features"], "billing": False}}
    flag_modified(tenant, "settings")
    await db.commit()
    async with _client(setup["admin"]) as c:
        assert (await c.get(f"{REPORTS}/overview")).status_code == 402
        r = await c.get("/billing/reports")
        assert r.status_code in (302, 303) and "/subscription" in r.headers["location"]


# ---------------------------------------------------------------------------
# Query budget (the WP7 billing fixture school)
# ---------------------------------------------------------------------------

# Today's warm count on the fixture school + 2.
BUDGET = {
    "/billing/reports": 11,
    "/billing/reports/outstanding": 10,
    "/billing/reports/invoices": 10,
    "/billing/reports/payments": 10,
    "/billing/reports/credits": 12,
    "/billing/reports/discounts": 10,
    "/billing/reports/monthly": 9,
    "/billing/reports/arrangements": 9,
}
# The overview with fees set up runs the fee engine for expected income
# (today 17).
OVERVIEW_WITH_FEES_BUDGET = 19


class TestReportBudgets:
    @pytest.mark.parametrize("path", sorted(BUDGET))
    async def test_within_budget(self, school, path):  # noqa: F811
        resp, queries = await _get(school, "admin", path)
        assert resp.status_code == 200, (path, resp.status_code)
        assert queries <= BUDGET[path], f"{path}: {queries} queries > budget {BUDGET[path]}"

    @pytest.mark.parametrize("path", sorted(BUDGET))
    async def test_does_not_grow(self, db, school, path):  # noqa: F811
        from tests.test_api.test_route_speed_wp6 import _student
        from tests.test_api.test_route_speed_wp7_billing import _invoice, _payment

        _, before = await _get(school, "admin", path)
        tid, admin = school["tenant"].id, school["admin"]
        kids = [_student(tid, f"Extra{i}", "Kid", school["lions"].id) for i in range(3)]
        db.add_all(kids)
        await db.flush()
        rows = []
        for kid in kids:
            for n in range(2):
                inv, item = _invoice(tid, kid, admin.id, "OVERDUE", f"Extra fee {n}", "40.00", "5.00")
                rows.append((kid, inv, item))
        db.add_all([inv for _, inv, _ in rows])
        await db.flush()
        for kid, inv, item in rows:
            db.add(item)
            db.add(_payment(tid, inv, kid, admin.id, "5.00", None))
        await db.commit()
        _, after = await _get(school, "admin", path)
        assert after <= before, f"{path}: {before} -> {after} queries with more data"

    async def test_overview_with_fees_within_budget_and_flat(self, db, school):  # noqa: F811
        from app.models.billing import BillingFeeAdjustment, BillingFeeItem
        from tests.test_api.test_route_speed_wp6 import _student

        tid = school["tenant"].id
        fee = BillingFeeItem(id=uuid.uuid4(), tenant_id=tid, name="Tuition WP7R",
                             amount=Decimal("100.00"), frequency="MONTHLY", applies_to="ALL",
                             is_active=True)
        db.add(fee)
        await db.flush()
        db.add(BillingFeeAdjustment(id=uuid.uuid4(), tenant_id=tid, name="Sibling", kind="SIBLING",
                                    method="PERCENT", value=Decimal("10"), scope="ALL",
                                    sibling_position=2, is_active=True))
        await db.commit()
        resp, before = await _get(school, "admin", "/billing/reports")
        assert resp.status_code == 200
        assert before <= OVERVIEW_WITH_FEES_BUDGET, before
        db.add_all([_student(tid, f"More{i}", "Kid", school["tigers"].id) for i in range(4)])
        await db.commit()
        resp, after = await _get(school, "admin", "/billing/reports")
        assert after <= before, (before, after)
        # Leo, Tia, Toby + 4 more, 100 each, Tia's second-child discount 10.
        assert "690.00" in resp.text

    async def test_other_school_not_in_reports(self, school):  # noqa: F811
        for path in ("/billing/reports/invoices", "/billing/reports/outstanding"):
            html = (await _get(school, "admin", path, warm=False))[0].text
            assert "Stranger" not in html and school["inv_other"].invoice_number not in html
            assert "Toby" in html
