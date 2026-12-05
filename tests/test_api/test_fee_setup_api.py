"""Fee setup API: categories, learner fee arrangements, discounts and
bursaries (school-finance phase 2)."""

import uuid
from decimal import Decimal

import httpx
from sqlalchemy.orm.attributes import flag_modified

from app.models import Student, Tenant, User
from app.models.billing import BillingFeeItem
from app.utils.security import create_access_token

API = "/api/v1/billing"


def _client(user: User) -> httpx.AsyncClient:
    from app.main import app

    token = create_access_token(user.id, user.tenant_id, user.role, user.first_name)
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        cookies={"access_token": token}, headers={"Authorization": f"Bearer {token}"},
    )


async def _billing_on(db, tenant: Tenant):
    """Billing on for the school and on its own plan (no reliance on plans
    other tests left behind)."""
    from datetime import date, timedelta

    from app.middleware import subscription as sub_mw
    from app.models.subscription import SubscriptionPlan, TenantSubscription

    tenant.settings = {**(tenant.settings or {}),
                       "features": {**(tenant.settings or {}).get("features", {}), "billing": True}}
    flag_modified(tenant, "settings")
    plan = SubscriptionPlan(id=uuid.uuid4(), name=f"Fees {uuid.uuid4().hex[:6]}",
                            price_monthly=Decimal("100.00"), price_annually=Decimal("1000.00"),
                            currency="ZAR", trial_days=14, is_active=False,
                            features={"billing": True})
    db.add(plan)
    await db.flush()
    today = date.today()
    db.add(TenantSubscription(id=uuid.uuid4(), tenant_id=tenant.id, plan_id=plan.id,
                              status="ACTIVE", billing_frequency="MONTHLY",
                              current_period_start=today - timedelta(days=1),
                              current_period_end=today + timedelta(days=30)))
    await db.commit()
    sub_mw.invalidate_subscription_cache()


async def _fee(db, tenant, name="Tuition", amount="3000"):
    f = BillingFeeItem(id=uuid.uuid4(), tenant_id=tenant.id, name=name, description="",
                       amount=Decimal(amount), frequency="MONTHLY", applies_to="ALL",
                       is_active=True, display_order=0)
    db.add(f)
    await db.commit()
    return f


async def test_categories_seeded_and_editable(db, test_tenant, test_admin):
    await _billing_on(db, test_tenant)
    async with _client(test_admin) as c:
        r = await c.get(f"{API}/fee-categories")
        assert r.status_code == 200, r.text
        names = [x["name"] for x in r.json()["data"]]
        assert "Tuition fees" in names and "Aftercare fees" in names
        r = await c.post(f"{API}/fee-categories", json={"name": "Boarding fees"})
        assert r.status_code == 200, r.text
        dup = await c.post(f"{API}/fee-categories", json={"name": "boarding FEES"})
        assert dup.status_code == 409


async def test_learner_arrangement_replaces_previous(db, test_tenant, test_admin, test_class):
    await _billing_on(db, test_tenant)
    s = Student(id=uuid.uuid4(), tenant_id=test_tenant.id, first_name="Nyasha",
                last_name="Dube", class_id=test_class.id, is_active=True)
    db.add(s)
    await db.commit()
    fee = await _fee(db, test_tenant)
    async with _client(test_admin) as c:
        url = f"{API}/students/{s.id}/fee-arrangements"
        r = await c.post(url, json={"fee_item_id": str(fee.id), "kind": "OVERRIDE",
                                    "amount": "1500.00", "reason": "Staff child"})
        assert r.status_code == 200, r.text
        r = await c.post(url, json={"fee_item_id": str(fee.id), "kind": "EXEMPT"})
        assert r.status_code == 200
        rows = (await c.get(url)).json()["data"]
        assert [x["kind"] for x in rows] == ["EXEMPT"]
        bad = await c.post(url, json={"fee_item_id": str(fee.id), "kind": "OVERRIDE"})
        assert bad.status_code == 422


async def test_discount_rules(db, test_tenant, test_admin):
    await _billing_on(db, test_tenant)
    async with _client(test_admin) as c:
        r = await c.post(f"{API}/fee-adjustments", json={
            "name": "Second child", "kind": "SIBLING", "method": "PERCENT", "value": "10",
            "sibling_position": 2})
        assert r.status_code == 200, r.text
        assert r.json()["data"]["summary"] == "10% off, for the 2nd child and younger"
        over = await c.post(f"{API}/fee-adjustments", json={
            "name": "Too much", "kind": "OTHER", "method": "PERCENT", "value": "150"})
        assert over.status_code == 422
        no_target = await c.post(f"{API}/fee-adjustments", json={
            "name": "Bursary", "kind": "BURSARY", "method": "PERCENT", "value": "50",
            "scope": "STUDENT"})
        assert no_target.status_code == 422


async def test_teacher_and_other_school_refused(db, test_tenant, test_teacher, test_admin):
    await _billing_on(db, test_tenant)
    async with _client(test_teacher) as c:
        assert (await c.get(f"{API}/fee-adjustments")).status_code in (403, 404)
        assert (await c.get(f"{API}/fee-categories")).status_code in (403, 404)
    # A learner from another school can't be given an arrangement.
    other = Tenant(id=uuid.uuid4(), name="Elsewhere", slug=f"e-{uuid.uuid4().hex[:6]}",
                   email="e@example.com", settings={})
    db.add(other)
    await db.commit()
    stranger = Student(id=uuid.uuid4(), tenant_id=other.id, first_name="X", last_name="Y",
                       is_active=True)
    db.add(stranger)
    await db.commit()
    fee = await _fee(db, test_tenant)
    async with _client(test_admin) as c:
        r = await c.post(f"{API}/students/{stranger.id}/fee-arrangements",
                         json={"fee_item_id": str(fee.id), "kind": "EXEMPT"})
        assert r.status_code == 404


async def test_fees_pages_render_in_school_words(db, test_tenant, test_admin, test_class):
    await _billing_on(db, test_tenant)
    s = Student(id=uuid.uuid4(), tenant_id=test_tenant.id, first_name="Tari",
                last_name="Ncube", class_id=test_class.id, is_active=True)
    db.add(s)
    await db.commit()
    fee = await _fee(db, test_tenant, "Tuition", "3000")
    async with _client(test_admin) as c:
        await c.post(f"{API}/fee-adjustments", json={
            "name": "Tari bursary", "kind": "BURSARY", "method": "PERCENT", "value": "25",
            "scope": "STUDENT", "student_id": str(s.id)})
        page = await c.get("/billing/fee-items")
        assert page.status_code == 200, page.text[:500]
        assert "Discounts and bursaries" in page.text and "Tuition" in page.text
        assert "25% off, for one learner" in page.text

        learner = await c.get(f"/billing/students/{s.id}/fees")
        assert learner.status_code == 200, learner.text[:500]
        # Preview applies the bursary: 3000 - 25% = 2250.
        assert "2,250.00" in learner.text and "Tari bursary" in learner.text

        gen = await c.get("/billing/invoices/generate")
        assert gen.status_code == 200
        assert "Save as drafts to check first" in gen.text
    assert fee.id


async def test_learner_fees_page_is_admin_only_and_tenant_scoped(db, test_tenant, test_teacher,
                                                                  test_admin):
    await _billing_on(db, test_tenant)
    other = Tenant(id=uuid.uuid4(), name="Elsewhere", slug=f"e-{uuid.uuid4().hex[:6]}",
                   email="e@example.com", settings={})
    db.add(other)
    await db.commit()
    stranger = Student(id=uuid.uuid4(), tenant_id=other.id, first_name="X", last_name="Y",
                       is_active=True)
    db.add(stranger)
    await db.commit()
    async with _client(test_admin) as c:
        r = await c.get(f"/billing/students/{stranger.id}/fees")
        assert r.status_code == 404
    async with _client(test_teacher) as c:
        r = await c.get(f"/billing/students/{stranger.id}/fees", follow_redirects=False)
        assert r.status_code in (302, 303, 403)
