"""Admin dashboard banners: "School setup complete!" shows once, and the
plan banner only warns, or shows for a week after a plan change."""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import delete

from app.main import app
from app.middleware import subscription as sub_mw
from app.models import Tenant, User
from app.models.subscription import SubscriptionPlan, TenantSubscription
from app.services import academic_service
from app.utils.security import create_access_token


def _client(user: User) -> httpx.AsyncClient:
    token = create_access_token(user.id, user.tenant_id, user.role, f"{user.first_name} {user.last_name}")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                             cookies={"access_token": token})


async def _plan(db, tenant: Tenant, status: str, started: date):
    plan = SubscriptionPlan(id=uuid.uuid4(), name=f"Basic {uuid.uuid4().hex[:6]}",
                            price_monthly=Decimal("100.00"), price_annually=Decimal("1000.00"),
                            currency="ZAR", trial_days=14, is_active=False, features={})
    db.add(plan)
    await db.flush()
    db.add(TenantSubscription(id=uuid.uuid4(), tenant_id=tenant.id, plan_id=plan.id, status=status,
                              billing_frequency="MONTHLY", current_period_start=started,
                              current_period_end=started + timedelta(days=30),
                              grace_period_end=date.today() + timedelta(days=7)))
    await db.commit()
    sub_mw.invalidate_subscription_cache()
    return plan


@pytest.fixture
def setup_done(monkeypatch):
    async def complete(self, db):
        return {"items": [], "completed_count": 4, "total_items": 4, "percentage": 100,
                "is_complete": True}

    monkeypatch.setattr(academic_service.AcademicService, "get_setup_status", complete)


@pytest.fixture
async def cleanup_plans(db):
    plans = []
    yield plans
    for p in plans:
        await db.execute(delete(TenantSubscription).where(TenantSubscription.plan_id == p.id))
        await db.execute(delete(SubscriptionPlan).where(SubscriptionPlan.id == p.id))
    await db.commit()
    sub_mw.invalidate_subscription_cache()


async def test_setup_complete_banner_shows_once(db, test_tenant, test_admin, setup_done):
    async with _client(test_admin) as c:
        first = await c.get("/dashboard")
        second = await c.get("/dashboard")
    assert first.status_code == 200
    assert "School setup complete!" in first.text
    assert "School setup complete!" not in second.text
    await db.refresh(test_tenant)
    assert test_tenant.settings.get("setup_complete_shown_at")


@pytest.mark.parametrize("status,started_days_ago,shown", [
    ("ACTIVE", 40, False),        # running plan: no banner
    ("ACTIVE", 2, True),          # renewed / upgraded / switched this week
    ("PAST_DUE", 40, True),       # warnings always show
])
async def test_plan_banner_only_when_it_matters(db, test_tenant, test_admin, cleanup_plans,
                                                status, started_days_ago, shown):
    cleanup_plans.append(await _plan(db, test_tenant, status, date.today() - timedelta(days=started_days_ago)))
    async with _client(test_admin) as c:
        page = (await c.get("/dashboard")).text
    assert ("plan active" in page) == (shown and status == "ACTIVE")
    assert ("Payment Past Due" in page) == (status == "PAST_DUE")
