"""WP7 (billing hot spots) — query budgets and unchanged content.

Billing pages loaded each invoice's whole eager graph (student → class →
grade level, grading system, teachers, parents; creator; items → fee item;
payments → invoice, student, recorder) and the parent Fees page repeated
it per child (invoices, statement, balance, overdue count). On the demo
school the parent /billing/statement ran ~166 statements.

For each route this file pins a query budget (warm request, Server-Timing)
a little above today's number, that it does not grow with more children,
invoices and payments (no N+1), and the content each role sees.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.middleware import subscription as sub_mw
from app.models import (
    BillingInvoice,
    BillingInvoiceItem,
    BillingPayment,
    ParentStudent,
    SchoolClass,
    Student,
    Tenant,
)
from app.models.subscription import SubscriptionPlan, TenantSubscription
from app.models.user import Role
from app.services import audit_service
from tests.test_api.test_route_speed_wp6 import _get, _student, _user

# Budgets: today's warm count on the fixture school + 2. Keys use
# {leo_inv} / {toby_inv} placeholders for the invoice ids.
BUDGET = {
    ("parent", "/billing/statement"): 17,
    ("parent", "/billing/invoices/{leo_inv}"): 18,
    ("parent", "/api/v1/billing/invoices/{leo_inv}"): 14,
    ("parent", "/api/v1/billing/invoices"): 13,
    ("parent", "/api/v1/billing/my-children/balances"): 6,
    ("admin", "/billing/invoices/{toby_inv}"): 15,
    ("admin", "/billing/invoices"): 12,
    ("admin", "/billing/arrears"): 12,
    ("admin", "/billing/payments"): 12,
    ("admin", "/api/v1/billing/invoices"): 13,
    ("admin", "/api/v1/billing/payments"): 7,
}


def _path(school, template: str) -> str:
    return template.format(leo_inv=school["inv_leo"].id, toby_inv=school["inv_toby"].id)


def _invoice(tid, student, admin_id, status, desc, amount="100.00", paid="0.00"):
    total, paid_d = Decimal(amount), Decimal(paid)
    inv = BillingInvoice(
        id=uuid.uuid4(), tenant_id=tid, student_id=student.id,
        invoice_number=f"INV-WP7-{uuid.uuid4().hex[:6]}",
        billing_period_start=date.today() - timedelta(days=30),
        billing_period_end=date.today(), due_date=date.today() - timedelta(days=5),
        subtotal=total, total_amount=total, amount_paid=paid_d, balance=total - paid_d,
        status=status, created_by=admin_id,
    )
    item = BillingInvoiceItem(
        id=uuid.uuid4(), invoice_id=inv.id, description=desc, quantity=1,
        unit_amount=total, total_amount=total,
    )
    return inv, item


def _payment(tid, inv, student, admin_id, amount, ref):
    return BillingPayment(
        id=uuid.uuid4(), tenant_id=tid, invoice_id=inv.id, student_id=student.id,
        amount=Decimal(amount), payment_method="CASH", payment_date=date.today(),
        reference_number=ref, recorded_by=admin_id,
    )


@pytest_asyncio.fixture
async def school(db: AsyncSession, test_tenant: Tenant):
    """Parent Pam with Leo (Lions, overdue part-paid invoice + a draft) and
    Tia (Tigers, paid invoice); another family (Toby, sent invoice with a
    payment); and a second school with its own invoice."""
    tid = test_tenant.id
    test_tenant.settings = {
        **(test_tenant.settings or {}),
        "features": {**((test_tenant.settings or {}).get("features") or {}), "billing": True},
        "billing_currency": "USD",
    }
    plan = SubscriptionPlan(
        id=uuid.uuid4(), name=f"WP7 plan {uuid.uuid4().hex[:6]}",
        price_monthly=Decimal("10.00"), trial_days=30, is_active=False,
        features={"billing": True, "messaging": True, "attendance_tracking": True},
    )
    db.add(plan)
    await db.flush()
    sub = TenantSubscription(
        id=uuid.uuid4(), tenant_id=tid, plan_id=plan.id, status="ACTIVE",
        current_period_start=date.today(),
        current_period_end=date.today() + timedelta(days=30),
    )
    lions = SchoolClass(id=uuid.uuid4(), tenant_id=tid, name="Lions WP7", is_active=True)
    tigers = SchoolClass(id=uuid.uuid4(), tenant_id=tid, name="Tigers WP7", is_active=True)
    admin = _user(tid, "Ada", "Admin", Role.SCHOOL_ADMIN.value)
    parent = _user(tid, "Pam", "Parent", Role.PARENT.value)
    other_parent = _user(tid, "Otto", "Other", Role.PARENT.value)
    db.add_all([sub, lions, tigers, admin, parent, other_parent])
    await db.flush()
    leo = _student(tid, "Leo", "Parentkid", lions.id)
    tia = _student(tid, "Tia", "Parentkid", tigers.id)
    toby = _student(tid, "Toby", "Tigersonly", tigers.id)
    db.add_all([leo, tia, toby])
    await db.flush()
    db.add_all([
        ParentStudent(id=uuid.uuid4(), parent_id=parent.id, student_id=leo.id,
                      relationship_type="PARENT", is_primary=True),
        ParentStudent(id=uuid.uuid4(), parent_id=parent.id, student_id=tia.id,
                      relationship_type="PARENT", is_primary=True),
        ParentStudent(id=uuid.uuid4(), parent_id=other_parent.id, student_id=toby.id,
                      relationship_type="PARENT", is_primary=True),
    ])
    inv_leo, item_leo = _invoice(tid, leo, admin.id, "OVERDUE", "Leo tuition WP7", "100.00", "30.00")
    inv_draft, item_draft = _invoice(tid, leo, admin.id, "DRAFT", "Leo draft WP7", "999.00")
    inv_tia, item_tia = _invoice(tid, tia, admin.id, "PAID", "Tia tuition WP7", "50.00", "50.00")
    inv_toby, item_toby = _invoice(tid, toby, admin.id, "SENT", "Toby tuition WP7", "80.00", "10.00")
    db.add_all([inv_leo, inv_draft, inv_tia, inv_toby])
    await db.flush()
    db.add_all([item_leo, item_draft, item_tia, item_toby,
                _payment(tid, inv_leo, leo, admin.id, "30.00", "LEO-PAY-WP7"),
                _payment(tid, inv_tia, tia, admin.id, "50.00", "TIA-PAY-WP7"),
                _payment(tid, inv_toby, toby, admin.id, "10.00", "TOBY-PAY-WP7")])

    # A second school: its invoice must never show up here.
    other_tid = uuid.uuid4()
    other_tenant = Tenant(id=other_tid, name="Other WP7", slug=f"other-wp7-{other_tid.hex[:8]}",
                          email=f"x@{other_tid.hex[:8]}.test", education_type="PRIMARY_SCHOOL",
                          settings={}, is_active=True, onboarding_completed=True)
    db.add(other_tenant)
    await db.flush()
    other_admin = _user(other_tid, "Oz", "Elsewhere", Role.SCHOOL_ADMIN.value)
    other_cls = SchoolClass(id=uuid.uuid4(), tenant_id=other_tid, name="Elsewhere WP7", is_active=True)
    db.add_all([other_admin, other_cls])
    await db.flush()
    stranger = _student(other_tid, "Stan", "Stranger", other_cls.id)
    db.add(stranger)
    await db.flush()
    inv_other, item_other = _invoice(other_tid, stranger, other_admin.id, "OVERDUE", "Stranger WP7")
    db.add(inv_other)
    await db.flush()
    db.add(item_other)
    await db.commit()
    sub_mw.invalidate_subscription_cache()
    data = {
        "tenant": test_tenant, "lions": lions, "tigers": tigers, "admin": admin,
        "teacher": admin, "parent": parent, "other_parent": other_parent,
        "leo": leo, "tia": tia, "toby": toby,
        "inv_leo": inv_leo, "inv_draft": inv_draft, "inv_tia": inv_tia, "inv_toby": inv_toby,
        "inv_other": inv_other,
    }
    try:
        yield data
    finally:
        sub_mw.invalidate_subscription_cache()
        audit_service.invalidate_config_cache()
        await db.rollback()
        # F-20: platform invoices no longer cascade from the subscription.
        from sqlalchemy import delete as _sa_delete
        from app.models.subscription import PlatformInvoice as _PlatformInvoice
        await db.execute(_sa_delete(_PlatformInvoice).where(_PlatformInvoice.subscription_id == sub.id))
        await db.execute(delete(TenantSubscription).where(TenantSubscription.id == sub.id))
        await db.execute(delete(SubscriptionPlan).where(SubscriptionPlan.id == plan.id))
        await db.execute(delete(Tenant).where(Tenant.id == other_tid))
        await db.commit()


# ---------------------------------------------------------------------------
# Query budgets
# ---------------------------------------------------------------------------


class TestQueryBudgets:
    @pytest.mark.parametrize("role,template", sorted(BUDGET))
    async def test_route_within_budget(self, school, role: str, template: str):
        resp, queries = await _get(school, role, _path(school, template))
        assert resp.status_code == 200, (role, template, resp.status_code)
        assert queries <= BUDGET[(role, template)], (
            f"{role} {template}: {queries} queries > budget {BUDGET[(role, template)]}"
        )

    @pytest.mark.parametrize("role,template", sorted(BUDGET))
    async def test_queries_do_not_grow(self, db: AsyncSession, school, role: str, template: str):
        path = _path(school, template)
        _, before = await _get(school, role, path)
        tid, admin = school["tenant"].id, school["admin"]
        # Two more children for Pam, one more for Otto; each with invoices,
        # items and payments; plus extra invoices/payments on Leo's account.
        kids = [_student(tid, f"Extra{i}", "Kid", school["lions"].id) for i in range(3)]
        db.add_all(kids)
        await db.flush()
        for i, kid in enumerate(kids):
            db.add(ParentStudent(
                id=uuid.uuid4(), parent_id=(school["parent"] if i < 2 else school["other_parent"]).id,
                student_id=kid.id, relationship_type="PARENT", is_primary=True,
            ))
        rows = []
        for kid in [*kids, school["leo"], school["toby"]]:
            for n in range(2):
                inv, item = _invoice(tid, kid, admin.id, "OVERDUE", f"Extra fee {n}", "40.00", "5.00")
                rows.append((kid, inv, item))
        db.add_all([inv for _, inv, _ in rows])
        await db.flush()
        for kid, inv, item in rows:
            db.add(item)
            db.add(_payment(tid, inv, kid, admin.id, "5.00", None))
        # More payments on the invoice the detail pages open.
        for inv, kid in ((school["inv_leo"], school["leo"]), (school["inv_toby"], school["toby"])):
            db.add(_payment(tid, inv, kid, admin.id, "1.00", None))
        await db.commit()
        _, after = await _get(school, role, path)
        assert after <= before, f"{role} {template}: {before} -> {after} queries with more data"


# ---------------------------------------------------------------------------
# Same content, same scoping
# ---------------------------------------------------------------------------


class TestParentStatement:
    async def test_own_children_non_draft_invoices_only(self, school):
        # Opens on the child with overdue fees (Leo); Tia via ?child_id.
        html = (await _get(school, "parent", "/billing/statement", warm=False))[0].text
        assert school["inv_leo"].invoice_number in html
        assert "Leo tuition WP7" in html
        tia_html = (await _get(school, "parent", f"/billing/statement?child_id={school['tia'].id}",
                               warm=False))[0].text
        assert school["inv_tia"].invoice_number in tia_html
        assert school["inv_draft"].invoice_number not in tia_html
        assert school["inv_toby"].invoice_number not in tia_html
        assert school["inv_draft"].invoice_number not in html
        assert "Leo draft WP7" not in html
        assert school["inv_toby"].invoice_number not in html
        assert school["inv_other"].invoice_number not in html
        assert "Toby" not in html and "Stranger" not in html
        assert "LEO-PAY-WP7" in html or "TIA-PAY-WP7" in html  # payments list

    async def test_balances_api(self, school):
        resp, _ = await _get(school, "parent", "/api/v1/billing/my-children/balances", warm=False)
        data = {d["student_name"]: d for d in resp.json()["data"]}
        assert set(data) == {"Leo Parentkid", "Tia Parentkid"}
        leo, tia = data["Leo Parentkid"], data["Tia Parentkid"]
        # Draft (999) is not counted for a parent.
        assert Decimal(leo["total_invoiced"]) == Decimal("100.00")
        assert Decimal(leo["total_paid"]) == Decimal("30.00")
        assert Decimal(leo["balance"]) == Decimal("70.00")
        assert leo["overdue_count"] == 1
        assert Decimal(tia["balance"]) == Decimal("0.00") and tia["overdue_count"] == 0


class TestInvoiceDetail:
    async def test_parent_web_detail(self, school):
        resp, _ = await _get(school, "parent", f"/billing/invoices/{school['inv_leo'].id}", warm=False)
        assert resp.status_code == 200
        assert school["inv_leo"].invoice_number in resp.text and "Leo tuition WP7" in resp.text

    async def test_parent_api_detail(self, school):
        resp, _ = await _get(school, "parent", f"/api/v1/billing/invoices/{school['inv_leo'].id}",
                             warm=False)
        d = resp.json()["data"]
        assert d["student_name"] == "Leo Parentkid" and d["class_name"] == "Lions WP7"
        assert d["created_by_name"] == "Ada Admin"
        assert [i["description"] for i in d["items"]] == ["Leo tuition WP7"]
        assert [(p["reference_number"], p["invoice_number"], p["student_name"], p["recorded_by_name"])
                for p in d["payments"]] == [
            ("LEO-PAY-WP7", school["inv_leo"].invoice_number, "Leo Parentkid", "Ada Admin")]
        assert Decimal(d["balance"]) == Decimal("70.00")

    @pytest.mark.parametrize("key", ["inv_toby", "inv_draft", "inv_other"])
    async def test_parent_cannot_open_others(self, school, key):
        for path in (f"/billing/invoices/{school[key].id}", f"/api/v1/billing/invoices/{school[key].id}"):
            resp, _ = await _get(school, "parent", path, warm=False)
            assert resp.status_code in (403, 404), (path, resp.status_code)

    async def test_admin_detail_and_other_tenant(self, school):
        resp, _ = await _get(school, "admin", f"/billing/invoices/{school['inv_toby'].id}", warm=False)
        assert resp.status_code == 200
        assert "Toby" in resp.text and "Toby tuition WP7" in resp.text
        resp, _ = await _get(school, "admin", f"/api/v1/billing/invoices/{school['inv_other'].id}",
                             warm=False)
        assert resp.status_code == 404


class TestLists:
    async def test_parent_api_invoices(self, school):
        resp, _ = await _get(school, "parent", "/api/v1/billing/invoices", warm=False)
        numbers = {d["invoice_number"] for d in resp.json()["data"]}
        assert numbers == {school["inv_leo"].invoice_number, school["inv_tia"].invoice_number}

    async def test_admin_api_invoices_and_payments(self, school):
        resp, _ = await _get(school, "admin", "/api/v1/billing/invoices", warm=False)
        data = {d["invoice_number"]: d for d in resp.json()["data"]}
        assert set(data) == {school[k].invoice_number for k in ("inv_leo", "inv_draft", "inv_tia", "inv_toby")}
        toby = data[school["inv_toby"].invoice_number]
        assert toby["class_name"] == "Tigers WP7" and toby["payments"][0]["reference_number"] == "TOBY-PAY-WP7"
        resp, _ = await _get(school, "admin", "/api/v1/billing/payments", warm=False)
        refs = {(p["reference_number"], p["invoice_number"], p["student_name"]) for p in resp.json()["data"]}
        assert ("TOBY-PAY-WP7", school["inv_toby"].invoice_number, "Toby Tigersonly") in refs
        assert len(refs) == 3

    async def test_admin_web_lists(self, school):
        html = (await _get(school, "admin", "/billing/invoices", warm=False))[0].text
        for k in ("inv_leo", "inv_tia", "inv_toby"):
            assert school[k].invoice_number in html
        assert school["inv_other"].invoice_number not in html
        assert "Lions WP7" in html and "Elsewhere WP7" not in html  # class filter
        html = (await _get(school, "admin", "/billing/payments", warm=False))[0].text
        assert school["inv_toby"].invoice_number in html and "Toby Tigersonly" in html
        assert "Ada Admin" in html

    async def test_admin_arrears(self, school):
        html = (await _get(school, "admin", "/billing/arrears", warm=False))[0].text
        assert "Leo" in html and "Toby" in html and "Lions WP7" in html
        assert "Tia" not in html  # paid
        assert "Stranger" not in html
