"""Payment integrity (audit F-02, F-03, F-06, F-07).

Race tests use real Postgres concurrency: requests run concurrently through
the ASGI app with asyncio.gather, so each one gets its own session and
connection from ``get_db`` — no mocks around the database.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
import uuid
from datetime import date, timedelta
from decimal import Decimal
from urllib.parse import urlencode

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import async_session_factory
from app.main import app
from app.middleware import subscription as sub_mw
from app.models import (
    BillingFeeItem,
    BillingInvoice,
    BillingPayment,
    SchoolClass,
    Student,
    Tenant,
    User,
)
from app.models.accounting import AccountingTransaction
from app.models.subscription import (
    PaymentEventRecord,
    PlatformInvoice,
    PlatformInvoiceStatus,
    SubscriptionPlan,
    TenantSubscription,
)
from app.services import gateway_service
from app.services.gateway_service import GatewayConfig, PayNowProvider
from app.utils.security import create_access_token

from tests.test_services.test_gateway_service import _VALID_SECRET, _sign_yoco

PAYSTACK_SECRET = "sk_test_payment_integrity"
PAYNOW_KEY = "3e9fed89-60e1-4ce5-ab6e-6b1eb2d4f977"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest_asyncio.fixture
async def world(db: AsyncSession, test_tenant: Tenant, test_admin: User, test_class: SchoolClass):
    """An ACTIVE subscription (plan: 100.00 ZAR/month, 1000.00/year) whose
    period ends in 5 days, a PENDING gateway invoice, and two students."""
    today = date.today()
    test_tenant.settings = {
        **(test_tenant.settings or {}),
        "features": {**((test_tenant.settings or {}).get("features") or {}), "billing": True},
    }
    plan = SubscriptionPlan(
        id=uuid.uuid4(), name=f"Integrity {uuid.uuid4().hex[:6]}", price_monthly=Decimal("100.00"),
        price_annually=Decimal("1000.00"), currency="ZAR", trial_days=14, is_active=False,
        features={"billing": True},
    )
    db.add(plan)
    await db.flush()
    sub = TenantSubscription(
        id=uuid.uuid4(), tenant_id=test_tenant.id, plan_id=plan.id, status="ACTIVE",
        billing_frequency="MONTHLY", current_period_start=today - timedelta(days=25),
        current_period_end=today + timedelta(days=5),
    )
    db.add(sub)
    await db.flush()
    pending = PlatformInvoice(
        id=uuid.uuid4(), tenant_id=test_tenant.id, subscription_id=sub.id,
        amount=Decimal("100.00"), currency="ZAR", status=PlatformInvoiceStatus.PENDING.value,
        billing_period_start=today + timedelta(days=5),
        billing_period_end=today + timedelta(days=35),
    )
    kids = [
        Student(id=uuid.uuid4(), tenant_id=test_tenant.id, first_name=f"Kid{i}",
                last_name="Integrity", class_id=test_class.id, is_active=True)
        for i in range(3)
    ]
    db.add_all([pending, *kids])
    sub_id, plan_id = sub.id, plan.id
    await db.commit()
    sub_mw.invalidate_subscription_cache()
    try:
        yield {"tenant": test_tenant, "admin": test_admin, "plan": plan, "sub": sub,
               "pending": pending, "kids": kids, "class": test_class}
    finally:
        sub_mw.invalidate_subscription_cache()
        await db.rollback()
        # F-20: platform invoices no longer cascade from the subscription.
        from sqlalchemy import delete as _sa_delete
        from app.models.subscription import PlatformInvoice as _PlatformInvoice
        await db.execute(_sa_delete(_PlatformInvoice).where(_PlatformInvoice.subscription_id == sub_id))
        await db.execute(delete(TenantSubscription).where(TenantSubscription.id == sub_id))
        await db.execute(delete(SubscriptionPlan).where(SubscriptionPlan.id == plan_id))
        await db.commit()


def _client(user: User | None = None) -> httpx.AsyncClient:
    cookies = {}
    if user is not None:
        cookies["access_token"] = create_access_token(
            user.id, user.tenant_id, user.role, f"{user.first_name} {user.last_name}",
        )
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", cookies=cookies,
    )


async def _fresh(model, pk):
    """Read a row in a new session (what other connections see)."""
    async with async_session_factory() as s:
        return await s.get(model, pk)


async def _scalar(stmt):
    async with async_session_factory() as s:
        return (await s.execute(stmt)).scalar()


async def _paid_platform_invoices(tenant_id) -> int:
    return await _scalar(select(func.count()).select_from(PlatformInvoice).where(
        PlatformInvoice.tenant_id == tenant_id,
        PlatformInvoice.status == PlatformInvoiceStatus.PAID.value,
    ))


# ---------------------------------------------------------------------------
# Paystack (F-02, F-03)
# ---------------------------------------------------------------------------

def _paystack_body(tenant_id, reference, amount_cents=10000, currency="ZAR", event="charge.success"):
    return json.dumps({
        "event": event,
        "data": {
            "id": 99, "reference": reference, "amount": amount_cents, "currency": currency,
            "metadata": {"tenant_id": str(tenant_id)},
            "authorization": {}, "customer": {},
        },
    }).encode()


def _paystack_sig(body: bytes, secret: str = PAYSTACK_SECRET) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha512).hexdigest()


@pytest.fixture
def paystack_on(monkeypatch):
    monkeypatch.setattr(settings, "paystack_secret_key", PAYSTACK_SECRET)
    monkeypatch.setattr(settings, "paystack_webhook_secret", "")


async def _post_paystack(body: bytes, sig: str | None = None):
    headers = {"content-type": "application/json"}
    headers["x-paystack-signature"] = _paystack_sig(body) if sig is None else sig
    async with _client() as c:
        return await c.post("/api/v1/paystack/webhook", content=body, headers=headers)


class TestPaystackWebhook:
    async def test_unconfigured_rejects_forged_charge(self, world, monkeypatch):
        monkeypatch.setattr(settings, "paystack_secret_key", "")
        monkeypatch.setattr(settings, "paystack_webhook_secret", "")
        body = _paystack_body(world["tenant"].id, f"forged-{uuid.uuid4().hex}")
        resp = await _post_paystack(body, sig="")
        assert 400 <= resp.status_code < 500
        assert await _paid_platform_invoices(world["tenant"].id) == 0
        sub = await _fresh(TenantSubscription, world["sub"].id)
        assert sub.current_period_end == world["sub"].current_period_end

    async def test_bad_signature_rejected(self, world, paystack_on):
        body = _paystack_body(world["tenant"].id, f"ref-{uuid.uuid4().hex}")
        resp = await _post_paystack(body, sig="deadbeef")
        assert resp.status_code == 400
        assert await _paid_platform_invoices(world["tenant"].id) == 0

    async def test_bad_tenant_uuid_is_400(self, world, paystack_on):
        body = _paystack_body("not-a-uuid", f"ref-{uuid.uuid4().hex}")
        resp = await _post_paystack(body)
        assert resp.status_code == 400

    async def test_amount_mismatch_not_credited(self, world, paystack_on):
        ref = f"ref-{uuid.uuid4().hex}"
        resp = await _post_paystack(_paystack_body(world["tenant"].id, ref, amount_cents=500))
        assert resp.status_code == 200
        assert resp.json()["outcome"] == "rejected"
        assert await _paid_platform_invoices(world["tenant"].id) == 0
        sub = await _fresh(TenantSubscription, world["sub"].id)
        assert sub.current_period_end == world["sub"].current_period_end
        outcome = await _scalar(select(PaymentEventRecord.outcome).where(
            PaymentEventRecord.provider == "paystack",
            PaymentEventRecord.event_key == f"success:{ref}",
        ))
        assert outcome == "REJECTED"

    async def test_currency_mismatch_not_credited(self, world, paystack_on):
        resp = await _post_paystack(
            _paystack_body(world["tenant"].id, f"ref-{uuid.uuid4().hex}", currency="NGN"))
        assert resp.json()["outcome"] == "rejected"
        assert await _paid_platform_invoices(world["tenant"].id) == 0

    async def test_valid_charge_extends_once(self, world, paystack_on):
        body = _paystack_body(world["tenant"].id, f"ref-{uuid.uuid4().hex}")
        first = await _post_paystack(body)
        second = await _post_paystack(body)  # Paystack retry
        assert first.json()["outcome"] == "credited"
        assert second.json()["outcome"] == "duplicate"
        assert await _paid_platform_invoices(world["tenant"].id) == 1
        sub = await _fresh(TenantSubscription, world["sub"].id)
        assert sub.current_period_end == world["sub"].current_period_end + timedelta(days=30)

    async def test_annual_amount_gives_a_year(self, world, paystack_on):
        resp = await _post_paystack(
            _paystack_body(world["tenant"].id, f"ref-{uuid.uuid4().hex}", amount_cents=100000))
        assert resp.json()["outcome"] == "credited"
        sub = await _fresh(TenantSubscription, world["sub"].id)
        assert sub.current_period_end == world["sub"].current_period_end + timedelta(days=365)

    async def test_concurrent_duplicate_extends_once(self, world, paystack_on):
        body = _paystack_body(world["tenant"].id, f"ref-{uuid.uuid4().hex}")
        results = await asyncio.gather(*[_post_paystack(body) for _ in range(4)])
        assert all(r.status_code == 200 for r in results)
        outcomes = sorted(r.json()["outcome"] for r in results)
        assert outcomes == ["credited", "duplicate", "duplicate", "duplicate"]
        assert await _paid_platform_invoices(world["tenant"].id) == 1
        sub = await _fresh(TenantSubscription, world["sub"].id)
        assert sub.current_period_end == world["sub"].current_period_end + timedelta(days=30)

    async def test_initialised_invoice_is_the_one_credited(self, world, paystack_on, db):
        ref = f"init-{uuid.uuid4().hex}"
        world["pending"].paystack_reference = ref
        await db.commit()
        resp = await _post_paystack(_paystack_body(world["tenant"].id, ref))
        assert resp.json()["outcome"] == "credited"
        inv = await _fresh(PlatformInvoice, world["pending"].id)
        assert inv.status == PlatformInvoiceStatus.PAID.value
        assert await _paid_platform_invoices(world["tenant"].id) == 1
        sub = await _fresh(TenantSubscription, world["sub"].id)
        assert sub.current_period_end == inv.billing_period_end

    async def test_initialised_invoice_amount_mismatch(self, world, paystack_on, db):
        ref = f"init-{uuid.uuid4().hex}"
        world["pending"].paystack_reference = ref
        world["pending"].amount = Decimal("250.00")
        await db.commit()
        resp = await _post_paystack(_paystack_body(world["tenant"].id, ref))
        assert resp.json()["outcome"] == "rejected"
        inv = await _fresh(PlatformInvoice, world["pending"].id)
        assert inv.status == PlatformInvoiceStatus.PENDING.value

    async def test_reference_of_another_school_rejected(self, world, paystack_on, db):
        """The charge's metadata names this school, but the reference was
        initialised for a different school's invoice."""
        other_tid = uuid.uuid4()
        db.add(Tenant(id=other_tid, name="Other", slug=f"other-{other_tid.hex[:8]}",
                      email=f"o@{other_tid.hex[:8]}.test", education_type="PRIMARY_SCHOOL",
                      settings={}, is_active=True, onboarding_completed=True))
        await db.flush()
        other_sub = TenantSubscription(id=uuid.uuid4(), tenant_id=other_tid,
                                       plan_id=world["plan"].id, status="TRIALING")
        db.add(other_sub)
        await db.flush()
        ref = f"init-{uuid.uuid4().hex}"
        db.add(PlatformInvoice(
            id=uuid.uuid4(), tenant_id=other_tid, subscription_id=other_sub.id,
            amount=Decimal("100.00"), currency="ZAR", status="PENDING",
            billing_period_start=date.today(), billing_period_end=date.today(),
            paystack_reference=ref,
        ))
        await db.commit()
        try:
            resp = await _post_paystack(_paystack_body(world["tenant"].id, ref))
            assert resp.json()["outcome"] == "rejected"
            assert await _paid_platform_invoices(world["tenant"].id) == 0
        finally:
            await db.execute(delete(Tenant).where(Tenant.id == other_tid))
            await db.commit()

    async def test_failed_charge_counted_once(self, world, paystack_on):
        body = _paystack_body(world["tenant"].id, f"fail-{uuid.uuid4().hex}", event="charge.failed")
        await asyncio.gather(_post_paystack(body), _post_paystack(body))
        await _post_paystack(body)
        sub = await _fresh(TenantSubscription, world["sub"].id)
        assert sub.failed_payment_count == 1


# ---------------------------------------------------------------------------
# Yoco + Paynow (F-03)
# ---------------------------------------------------------------------------

@pytest.fixture
def gateway(monkeypatch):
    """Point the webhook route at an in-memory gateway config (no global
    system_settings row is written)."""
    def use(provider_id: str):
        creds = (
            {"secret_key": "sk_test", "webhook_secret": _VALID_SECRET}
            if provider_id == "yoco" else
            {"integration_id": "1201", "integration_key": PAYNOW_KEY}
        )

        async def fake_get_config(db):
            return GatewayConfig(provider_id=provider_id, is_enabled=True, credentials=creds)

        monkeypatch.setattr(gateway_service, "get_config", fake_get_config)
    return use


def _yoco_request(invoice, payment_id, amount_cents=10000, currency="ZAR"):
    body = json.dumps({
        "id": f"evt_{payment_id}", "type": "payment.succeeded",
        "payload": {"id": payment_id, "amount": amount_cents, "currency": currency,
                    "status": "succeeded",
                    "metadata": {"invoice_id": str(invoice.id), "tenant_id": str(invoice.tenant_id)}},
    }).encode()
    ts = str(int(time.time()))
    headers = {"webhook-id": f"msg_{payment_id}", "webhook-timestamp": ts,
               "webhook-signature": _sign_yoco(f"msg_{payment_id}", ts, body),
               "content-type": "application/json"}
    return body, headers


def _paynow_request(invoice, paynow_ref, amount="100.00", status="Paid"):
    fields = {"reference": str(invoice.id), "paynowreference": paynow_ref, "amount": amount,
              "status": status, "pollurl": f"https://www.paynow.co.zw/poll/{paynow_ref}"}
    fields["hash"] = PayNowProvider({"integration_key": PAYNOW_KEY})._hash_fields(fields)
    return urlencode(fields).encode(), {"content-type": "application/x-www-form-urlencoded"}


async def _post(path, body, headers):
    async with _client() as c:
        return await c.post(path, content=body, headers=headers)


async def _events_for(invoice_id) -> list[str]:
    async with async_session_factory() as s:
        return list((await s.execute(select(PaymentEventRecord.outcome).where(
            PaymentEventRecord.platform_invoice_id == invoice_id))).scalars())


class TestGatewayWebhooks:
    @pytest.mark.parametrize("provider", ["yoco", "paynow"])
    async def test_sequential_duplicate_extends_once(self, world, gateway, provider):
        gateway(provider)
        inv = world["pending"]
        ref = f"pay_{uuid.uuid4().hex}"
        body, headers = (_yoco_request(inv, ref) if provider == "yoco" else _paynow_request(inv, ref))
        first = await _post(f"/api/v1/{provider}/webhook", body, headers)
        paid = await _fresh(PlatformInvoice, inv.id)
        second = await _post(f"/api/v1/{provider}/webhook", body, headers)
        assert first.status_code == second.status_code == 200
        assert first.json()["invoice_marked_paid"] is True
        again = await _fresh(PlatformInvoice, inv.id)
        assert again.status == "PAID" and again.paid_at == paid.paid_at
        assert await _events_for(inv.id) == ["CREDITED"]
        sub = await _fresh(TenantSubscription, world["sub"].id)
        assert sub.current_period_end == inv.billing_period_end

    @pytest.mark.parametrize("provider", ["yoco", "paynow"])
    async def test_concurrent_duplicate_extends_once(self, world, gateway, provider):
        gateway(provider)
        inv = world["pending"]
        ref = f"pay_{uuid.uuid4().hex}"
        body, headers = (_yoco_request(inv, ref) if provider == "yoco" else _paynow_request(inv, ref))
        results = await asyncio.gather(
            *[_post(f"/api/v1/{provider}/webhook", body, headers) for _ in range(4)])
        assert all(r.status_code == 200 for r in results)
        assert await _events_for(inv.id) == ["CREDITED"]
        assert (await _fresh(PlatformInvoice, inv.id)).status == "PAID"
        sub = await _fresh(TenantSubscription, world["sub"].id)
        assert sub.current_period_end == inv.billing_period_end

    @pytest.mark.parametrize("provider", ["yoco", "paynow"])
    async def test_two_different_payments_credit_once(self, world, gateway, provider):
        """Two distinct gateway payments for one invoice (customer paid
        twice) race: the invoice is credited once, the other is logged."""
        gateway(provider)
        inv = world["pending"]
        reqs = [
            (_yoco_request(inv, f"pay_{uuid.uuid4().hex}") if provider == "yoco"
             else _paynow_request(inv, f"pay_{uuid.uuid4().hex}"))
            for _ in range(2)
        ]
        await asyncio.gather(*[_post(f"/api/v1/{provider}/webhook", b, h) for b, h in reqs])
        assert sorted(await _events_for(inv.id)) == ["CREDITED", "IGNORED"]

    @pytest.mark.parametrize("provider", ["yoco", "paynow"])
    async def test_amount_mismatch_not_credited(self, world, gateway, provider):
        gateway(provider)
        inv = world["pending"]
        ref = f"pay_{uuid.uuid4().hex}"
        body, headers = (_yoco_request(inv, ref, amount_cents=100) if provider == "yoco"
                         else _paynow_request(inv, ref, amount="1.00"))
        resp = await _post(f"/api/v1/{provider}/webhook", body, headers)
        assert resp.status_code == 200 and resp.json()["invoice_marked_paid"] is False
        assert (await _fresh(PlatformInvoice, inv.id)).status == "PENDING"
        assert await _events_for(inv.id) == ["REJECTED"]
        sub = await _fresh(TenantSubscription, world["sub"].id)
        assert sub.current_period_end == world["sub"].current_period_end

    async def test_yoco_currency_mismatch_not_credited(self, world, gateway):
        gateway("yoco")
        inv = world["pending"]
        body, headers = _yoco_request(inv, f"pay_{uuid.uuid4().hex}", currency="USD")
        await _post("/api/v1/yoco/webhook", body, headers)
        assert (await _fresh(PlatformInvoice, inv.id)).status == "PENDING"


# ---------------------------------------------------------------------------
# School fee payments (F-06)
# ---------------------------------------------------------------------------

async def _make_invoice(db, world, kid_index=0, total="300.00", number=None) -> BillingInvoice:
    total_d = Decimal(total)
    inv = BillingInvoice(
        id=uuid.uuid4(), tenant_id=world["tenant"].id, student_id=world["kids"][kid_index].id,
        invoice_number=number or f"INV-PI-{uuid.uuid4().hex[:8]}",
        due_date=date.today() + timedelta(days=7), subtotal=total_d, total_amount=total_d,
        amount_paid=Decimal("0"), balance=total_d, status="SENT", created_by=world["admin"].id,
    )
    db.add(inv)
    await db.commit()
    return inv


def _payment_body(inv, amount="300.00", **extra):
    return {"invoice_id": str(inv.id), "amount": amount, "payment_method": "EFT",
            "payment_date": date.today().isoformat(), **extra}


async def _pay(world, body):
    async with _client(world["admin"]) as c:
        return await c.post("/api/v1/billing/payments", json=body)


async def _live_payments(invoice_id) -> list[BillingPayment]:
    async with async_session_factory() as s:
        return list((await s.execute(select(BillingPayment).where(
            BillingPayment.invoice_id == invoice_id,
            BillingPayment.deleted_at.is_(None)))).scalars())


async def _assert_consistent(invoice_id):
    inv = await _fresh(BillingInvoice, invoice_id)
    paid = sum((p.amount for p in await _live_payments(invoice_id)), Decimal("0"))
    assert inv.amount_paid == paid
    assert inv.balance == max(inv.total_amount - paid, Decimal("0"))
    return inv


class TestFeePayments:
    async def test_same_idempotency_key_twice_records_once(self, db, world):
        inv = await _make_invoice(db, world)
        body = _payment_body(inv, "100.00", idempotency_key=str(uuid.uuid4()))
        first = await _pay(world, body)
        second = await _pay(world, body)
        assert first.status_code == second.status_code == 200
        assert first.json()["data"]["id"] == second.json()["data"]["id"]
        assert second.json()["message"] == "Payment already recorded."
        assert len(await _live_payments(inv.id)) == 1
        await _assert_consistent(inv.id)

    async def test_concurrent_double_submit_records_once(self, db, world):
        inv = await _make_invoice(db, world)
        body = _payment_body(inv, "300.00", idempotency_key=str(uuid.uuid4()))
        results = await asyncio.gather(*[_pay(world, body) for _ in range(3)])
        assert [r.status_code for r in results] == [200, 200, 200]
        assert len({r.json()["data"]["id"] for r in results}) == 1
        payments = await _live_payments(inv.id)
        assert len(payments) == 1
        tx_count = await _scalar(select(func.count()).select_from(AccountingTransaction).where(
            AccountingTransaction.billing_payment_id == payments[0].id))
        assert tx_count <= 1
        assert (await _assert_consistent(inv.id)).status == "PAID"

    async def test_reused_key_for_other_amount_is_409(self, db, world):
        inv = await _make_invoice(db, world)
        key = str(uuid.uuid4())
        assert (await _pay(world, _payment_body(inv, "100.00", idempotency_key=key))).status_code == 200
        resp = await _pay(world, _payment_body(inv, "50.00", idempotency_key=key))
        assert resp.status_code == 409

    async def test_concurrent_full_balance_payments(self, db, world):
        inv = await _make_invoice(db, world)
        results = await asyncio.gather(
            _pay(world, _payment_body(inv, "300.00")), _pay(world, _payment_body(inv, "300.00")))
        assert sorted(r.status_code for r in results) == [200, 422]
        assert len(await _live_payments(inv.id)) == 1
        inv_now = await _assert_consistent(inv.id)
        assert inv_now.status == "PAID" and inv_now.balance == Decimal("0.00")
        # Accounting auto-link stays one per payment.
        tx = await _scalar(select(func.count()).select_from(AccountingTransaction).where(
            AccountingTransaction.tenant_id == world["tenant"].id,
            AccountingTransaction.billing_payment_id.is_not(None),
            AccountingTransaction.deleted_at.is_(None)))
        assert tx == 1

    async def test_concurrent_partial_payments_sum_correctly(self, db, world):
        inv = await _make_invoice(db, world)
        results = await asyncio.gather(*[_pay(world, _payment_body(inv, "100.00")) for _ in range(3)])
        assert all(r.status_code == 200 for r in results)
        inv_now = await _assert_consistent(inv.id)
        assert inv_now.amount_paid == Decimal("300.00") and inv_now.status == "PAID"

    async def test_duplicate_reference_is_409(self, db, world):
        a = await _make_invoice(db, world, 0)
        b = await _make_invoice(db, world, 1)
        ref = f"BANK-{uuid.uuid4().hex[:8]}"
        assert (await _pay(world, _payment_body(a, "100.00", reference_number=ref))).status_code == 200
        resp = await _pay(world, _payment_body(b, "100.00", reference_number=ref))
        assert resp.status_code == 409
        assert len(await _live_payments(b.id)) == 0
        await _assert_consistent(b.id)

    async def test_concurrent_duplicate_reference_on_two_invoices(self, db, world):
        a = await _make_invoice(db, world, 0)
        b = await _make_invoice(db, world, 1)
        ref = f"BANK-{uuid.uuid4().hex[:8]}"
        results = await asyncio.gather(
            _pay(world, _payment_body(a, "100.00", reference_number=ref)),
            _pay(world, _payment_body(b, "100.00", reference_number=ref)))
        assert sorted(r.status_code for r in results) == [200, 409]
        await _assert_consistent(a.id)
        await _assert_consistent(b.id)

    async def test_reference_free_again_after_delete(self, db, world):
        inv = await _make_invoice(db, world)
        ref = f"BANK-{uuid.uuid4().hex[:8]}"
        first = await _pay(world, _payment_body(inv, "100.00", reference_number=ref))
        async with _client(world["admin"]) as c:
            assert (await c.delete(f"/api/v1/billing/payments/{first.json()['data']['id']}")).status_code == 200
        assert (await _pay(world, _payment_body(inv, "100.00", reference_number=ref))).status_code == 200

    async def test_delete_payment_recomputes(self, db, world):
        inv = await _make_invoice(db, world)
        p1 = (await _pay(world, _payment_body(inv, "100.00"))).json()["data"]["id"]
        await _pay(world, _payment_body(inv, "200.00"))
        assert (await _assert_consistent(inv.id)).status == "PAID"
        async with _client(world["admin"]) as c:
            resp = await c.delete(f"/api/v1/billing/payments/{p1}")
        assert resp.status_code == 200
        inv_now = await _assert_consistent(inv.id)
        assert inv_now.amount_paid == Decimal("200.00")
        assert inv_now.balance == Decimal("100.00")
        assert inv_now.status == "PARTIALLY_PAID"
        # Its auto-linked income goes with it.
        live_tx = await _scalar(select(func.count()).select_from(AccountingTransaction).where(
            AccountingTransaction.billing_payment_id == uuid.UUID(p1),
            AccountingTransaction.deleted_at.is_(None)))
        assert live_tx == 0

    async def test_delete_ignores_stale_denormalised_total(self, db, world):
        """Balance comes from the payment rows, not from adding/subtracting
        on a possibly-stale amount_paid."""
        inv = await _make_invoice(db, world)
        p1 = (await _pay(world, _payment_body(inv, "100.00"))).json()["data"]["id"]
        inv_db = await db.get(BillingInvoice, inv.id, populate_existing=True)
        inv_db.amount_paid = Decimal("999.00")  # corrupt the denormalised field
        await db.commit()
        async with _client(world["admin"]) as c:
            await c.delete(f"/api/v1/billing/payments/{p1}")
        inv_now = await _assert_consistent(inv.id)
        assert inv_now.amount_paid == Decimal("0") and inv_now.status == "SENT"


# ---------------------------------------------------------------------------
# Invoice numbers (F-07)
# ---------------------------------------------------------------------------

class TestInvoiceNumbers:
    async def test_concurrent_single_creates_get_unique_sequential_numbers(self, world):
        async def create(i):
            async with _client(world["admin"]) as c:
                return await c.post("/api/v1/billing/invoices", json={
                    "student_id": str(world["kids"][i % 3].id),
                    "due_date": (date.today() + timedelta(days=7)).isoformat(),
                    "items": [{"description": "Tuition", "unit_amount": "100.00"}],
                })

        results = await asyncio.gather(*[create(i) for i in range(6)])
        assert [r.status_code for r in results] == [200] * 6
        numbers = sorted(r.json()["data"]["invoice_number"] for r in results)
        year = date.today().year
        assert numbers == [f"INV-{year}-{n:04d}" for n in range(1, 7)]

    async def test_concurrent_bulk_generation(self, db, world):
        fee = BillingFeeItem(
            id=uuid.uuid4(), tenant_id=world["tenant"].id, name="Tuition", amount=Decimal("50.00"),
            frequency="MONTHLY", applies_to="ALL", is_active=True, display_order=0,
        )
        db.add(fee)
        await db.commit()

        async def generate(month: int):
            async with _client(world["admin"]) as c:
                return await c.post("/api/v1/billing/invoices/generate", json={
                    "class_id": str(world["class"].id),
                    "student_ids": [str(k.id) for k in world["kids"]],
                    "fee_item_ids": [str(fee.id)],
                    "billing_period_start": date(2027, month, 1).isoformat(),
                    "due_date": (date.today() + timedelta(days=7)).isoformat(),
                })

        # Three different months at once: 9 invoices, numbers unique and
        # gap-free.
        results = await asyncio.gather(generate(1), generate(2), generate(3))
        assert [r.status_code for r in results] == [200, 200, 200]
        async with async_session_factory() as s:
            numbers = sorted((await s.execute(select(BillingInvoice.invoice_number).where(
                BillingInvoice.tenant_id == world["tenant"].id))).scalars())
        year = date.today().year
        assert numbers == [f"INV-{year}-{n:04d}" for n in range(1, 10)]

    async def test_concurrent_runs_for_the_same_month_bill_once(self, db, world):
        fee = BillingFeeItem(
            id=uuid.uuid4(), tenant_id=world["tenant"].id, name="Tuition", amount=Decimal("50.00"),
            frequency="MONTHLY", applies_to="ALL", is_active=True, display_order=0,
        )
        db.add(fee)
        await db.commit()

        async def generate():
            async with _client(world["admin"]) as c:
                return await c.post("/api/v1/billing/invoices/generate", json={
                    "class_id": str(world["class"].id),
                    "student_ids": [str(k.id) for k in world["kids"]],
                    "fee_item_ids": [str(fee.id)],
                    "billing_period_start": "2027-02-01",
                    "due_date": (date.today() + timedelta(days=7)).isoformat(),
                })

        results = await asyncio.gather(generate(), generate(), generate())
        assert [r.status_code for r in results] == [200, 200, 200]
        assert sorted(r.json()["data"]["invoices_created"] for r in results) == [0, 0, 3]
        async with async_session_factory() as s:
            count = len((await s.execute(select(BillingInvoice.id).where(
                BillingInvoice.tenant_id == world["tenant"].id))).scalars().all())
        assert count == 3

    async def test_counter_continues_after_existing_numbers(self, db, world):
        """A number already in the table (imported / pre-counter data) is
        never handed out again."""
        year = date.today().year
        await _make_invoice(db, world, number=f"INV-{year}-0041")
        async with _client(world["admin"]) as c:
            resp = await c.post("/api/v1/billing/invoices", json={
                "student_id": str(world["kids"][0].id),
                "due_date": (date.today() + timedelta(days=7)).isoformat(),
                "items": [{"description": "Tuition", "unit_amount": "10.00"}],
            })
        assert resp.json()["data"]["invoice_number"] == f"INV-{year}-0042"
