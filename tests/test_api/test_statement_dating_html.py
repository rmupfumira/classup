"""/billing/statement HTML for the parent ledger (§5.5 acceptance 7).

Charges dated by issue date in the school's timezone, no minus signs
("in credit" instead), the ledger's last balance equals the footer, and
draft / cancelled invoice payments never appear for the parent.
"""

from __future__ import annotations

import re
import uuid
from datetime import date, timedelta
from decimal import Decimal

import httpx
import pytest_asyncio
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.main import app
from app.middleware import subscription as sub_mw
from app.models import Tenant
from app.models.subscription import SubscriptionPlan, TenantSubscription
from app.services import audit_service
from app.utils.security import create_access_token
from tests.test_services.test_statement_dating import build_family


@pytest_asyncio.fixture
async def school(db: AsyncSession, test_tenant: Tenant):
    plan = SubscriptionPlan(
        id=uuid.uuid4(), name=f"Stmt plan {uuid.uuid4().hex[:6]}",
        price_monthly=Decimal("10.00"), trial_days=30, is_active=False,
        features={"billing": True, "messaging": True, "attendance_tracking": True},
    )
    db.add(plan)
    await db.flush()
    sub = TenantSubscription(
        id=uuid.uuid4(), tenant_id=test_tenant.id, plan_id=plan.id, status="ACTIVE",
        current_period_start=date.today(), current_period_end=date.today() + timedelta(days=30),
    )
    db.add(sub)
    await db.commit()
    data = await build_family(db, test_tenant)
    sub_mw.invalidate_subscription_cache()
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
        await db.commit()


async def _get(user, path: str) -> httpx.Response:
    token = create_access_token(user.id, user.tenant_id, user.role, f"{user.first_name} {user.last_name}")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        cookies={"access_token": token},
    ) as client:
        return await client.get(path)


def _ledger(html: str) -> list[tuple[str, str]]:
    """(date, balance) per ledger row of the "Show full statement" table."""
    body = html.split("Show full statement", 1)[1]
    rows = re.findall(r"<tr>(.*?)</tr>", body, re.S)
    out = []
    for row in rows:
        d = re.search(r"cu-stack-primary\">\s*<span[^>]*>([^<]*)</span>", row)
        bal = re.search(r'data-label="Balance"[^>]*>([^<]*)</td>', row)
        if d and bal:
            out.append((d.group(1).strip(), bal.group(1).strip()))
    return out


def _footer(html: str) -> str:
    return re.search(r"Balance ([^<]+)</span>", html.split("Show full statement", 1)[1]).group(1).strip()


class TestParentStatementHtml:
    async def test_paid_up_child(self, school):
        resp = await _get(school["parent"], f"/billing/statement?child_id={school['Tatenda'].id}")
        assert resp.status_code == 200
        ledger = _ledger(resp.text)
        assert ledger == [
            ("29 Jan 2026", "$1,100.00"), ("23 Feb 2026", "$0.00"),
            ("28 Apr 2026", "$1,100.00"), ("23 May 2026", "$0.00"),
            ("29 Jul 2026", "$1,100.00"), ("23 Aug 2026", "$0.00"),
        ]
        assert _footer(resp.text) == "$0.00"

    async def test_owing_child_matches_footer_and_family(self, school):
        resp = await _get(school["parent"], f"/billing/statement?child_id={school['Rudo'].id}")
        ledger = _ledger(resp.text)
        assert [b for _, b in ledger] == ["$1,100.00", "$600.00", "$1,700.00", "$1,200.00", "$2,300.00"]
        assert _footer(resp.text) == "$2,300.00"
        assert school["draft"].invoice_number not in resp.text
        assert school["cancelled"].invoice_number not in resp.text
        assert "-$" not in resp.text

    async def test_prepayment_reads_in_credit(self, school):
        resp = await _get(school["parent"], f"/billing/statement?child_id={school['Pia'].id}")
        ledger = _ledger(resp.text)
        assert ledger == [("20 Feb 2026", "$1,500.00 in credit"), ("10 Mar 2026", "$500.00 in credit")]
        assert _footer(resp.text) == "$500.00 in credit"
        assert "-$" not in resp.text

    async def test_other_family_not_shown(self, school):
        resp = await _get(school["parent"], f"/billing/statement?child_id={school['Stranger'].id}")
        assert resp.status_code == 200
        assert "Stranger" not in resp.text


class TestStatementApi:
    async def test_staff_api_same_ordering(self, school):
        staff = (await _get(school["admin"], f"/api/v1/billing/students/{school['Tatenda'].id}/statement")).json()
        parent = (await _get(school["parent"], f"/api/v1/billing/students/{school['Tatenda'].id}/statement")).json()
        assert staff["data"]["entries"] == parent["data"]["entries"]
        assert [e["date"] for e in staff["data"]["entries"]][:2] == ["2026-01-29", "2026-02-23"]

    async def test_parent_api_other_child_not_found(self, school):
        resp = await _get(school["parent"], f"/api/v1/billing/students/{school['Stranger'].id}/statement")
        assert resp.status_code == 404
