"""Tests for the BillingFrequency enum + subscription activation on
paid invoice — the pieces that make the "opt out of trial + choose
frequency" flow work.

We don't hit the initialize-payment HTTP endpoint here (needs a full
test app + DB); the tests below cover the pure-logic bits so the
happy path (activate subscription when a paid invoice's webhook
lands) is protected.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete

from app.models.subscription import (
    BillingFrequency, PlatformInvoice, PlatformInvoiceStatus, SubscriptionPlan,
    SubscriptionStatus, TenantSubscription,
)
from app.services import gateway_service


class TestBillingFrequencyEnum:
    def test_monthly_period_is_30_days(self):
        assert BillingFrequency.MONTHLY.period_days == 30

    def test_annual_period_is_365_days(self):
        assert BillingFrequency.ANNUALLY.period_days == 365

    def test_values_match_strings(self):
        """String enum values are what get stored in the DB column;
        pinning them prevents accidental renames breaking migrations."""
        assert BillingFrequency.MONTHLY.value == "MONTHLY"
        assert BillingFrequency.ANNUALLY.value == "ANNUALLY"

    def test_parse_from_string(self):
        assert BillingFrequency("MONTHLY") is BillingFrequency.MONTHLY
        assert BillingFrequency("ANNUALLY") is BillingFrequency.ANNUALLY

    def test_invalid_raises(self):
        with pytest.raises(ValueError):
            BillingFrequency("QUARTERLY")


class TestSubscriptionActivationOnPaidInvoice:
    """When a payment webhook lands and marks an invoice PAID, the
    linked TenantSubscription must flip TRIALING → ACTIVE with the
    invoice's coverage window as its new current_period. Without this
    the tenant paid but stays trialing — which is exactly the bug we
    just fixed."""

    @pytest_asyncio.fixture
    async def paid_setup(self, db, test_tenant):
        """A TRIALING subscription (3 failed payments, in grace) and a
        PENDING 100.00 ZAR invoice for 2026-09-10 → 2026-10-10."""
        plan = SubscriptionPlan(
            id=uuid4(), name=f"Freq {uuid4().hex[:6]}", price_monthly=Decimal("100.00"),
            currency="ZAR", trial_days=14, is_active=False, features={},
        )
        db.add(plan)
        await db.flush()
        sub = TenantSubscription(
            id=uuid4(), tenant_id=test_tenant.id, plan_id=plan.id,
            status=SubscriptionStatus.TRIALING.value, failed_payment_count=3,
            grace_period_end=date(2026, 9, 20),
        )
        db.add(sub)
        await db.flush()
        invoice = PlatformInvoice(
            id=uuid4(), tenant_id=test_tenant.id, subscription_id=sub.id,
            amount=Decimal("100.00"), currency="ZAR",
            status=PlatformInvoiceStatus.PENDING.value,
            billing_period_start=date(2026, 9, 10), billing_period_end=date(2026, 10, 10),
        )
        db.add(invoice)
        sub_id, plan_id = sub.id, plan.id
        await db.commit()
        try:
            yield {"sub": sub, "invoice": invoice}
        finally:
            await db.rollback()
            # F-20: platform invoices no longer cascade from the subscription.
            from sqlalchemy import delete as _sa_delete
            from app.models.subscription import PlatformInvoice as _PlatformInvoice
            await db.execute(_sa_delete(_PlatformInvoice).where(_PlatformInvoice.subscription_id == sub_id))
            await db.execute(delete(TenantSubscription).where(TenantSubscription.id == sub_id))
            await db.execute(delete(SubscriptionPlan).where(SubscriptionPlan.id == plan_id))
            await db.commit()

    @staticmethod
    def _event(invoice, ref):
        return gateway_service.PaymentEvent(
            invoice_id=invoice.id, succeeded=True, provider_reference=ref,
            payment_method="paynow_ecocash", failure_reason=None, raw={},
            amount=Decimal("100.00"),
        )

    async def test_paid_invoice_activates_subscription(self, db, paid_setup):
        """apply_payment_event on a succeeded event runs the activation
        helper: TRIALING → ACTIVE with the invoice's coverage window."""
        invoice, sub = paid_setup["invoice"], paid_setup["sub"]
        with patch(
            "app.services.subscription_service.get_subscription_service"
        ) as mock_svc:
            mock_svc.return_value.sync_tenant_features = AsyncMock()
            result = await gateway_service.apply_payment_event(
                db, self._event(invoice, f"paynow-{uuid4().hex}"), provider_id="paynow")
            await db.commit()

        assert result.id == invoice.id
        await db.refresh(invoice)
        await db.refresh(sub)
        assert invoice.status == PlatformInvoiceStatus.PAID.value
        assert sub.status == SubscriptionStatus.ACTIVE.value
        assert sub.current_period_start == date(2026, 9, 10)
        assert sub.current_period_end == date(2026, 10, 10)
        assert sub.failed_payment_count == 0
        assert sub.grace_period_end is None
        assert mock_svc.return_value.sync_tenant_features.call_count == 1

    async def test_duplicate_webhook_is_noop_and_doesnt_reactivate(self, db, paid_setup):
        """PayNow retries up to 10 times if we return non-2xx. A repeat of
        an already-applied payment must not trigger a second activation."""
        invoice = paid_setup["invoice"]
        event = self._event(invoice, f"dup-{uuid4().hex}")
        with patch(
            "app.services.subscription_service.get_subscription_service"
        ) as mock_svc:
            mock_svc.return_value.sync_tenant_features = AsyncMock()
            await gateway_service.apply_payment_event(db, event, provider_id="paynow")
            await db.commit()
            await gateway_service.apply_payment_event(db, event, provider_id="paynow")
            await db.commit()

        assert mock_svc.return_value.sync_tenant_features.call_count == 1

    async def test_activation_failure_doesnt_lose_the_payment(self, db, paid_setup):
        """The payment status is authoritative — if the follow-on
        subscription-activation code crashes, the invoice must still be PAID."""
        invoice = paid_setup["invoice"]
        with patch(
            "app.services.subscription_service.get_subscription_service"
        ) as mock_svc:
            mock_svc.return_value.sync_tenant_features = AsyncMock(
                side_effect=RuntimeError("simulated failure inside activation"))
            result = await gateway_service.apply_payment_event(
                db, self._event(invoice, f"ok-{uuid4().hex}"), provider_id="paynow")
            await db.commit()
        assert result.id == invoice.id
        await db.refresh(invoice)
        assert invoice.status == PlatformInvoiceStatus.PAID.value

    async def test_failed_event_does_not_activate(self):
        """A failed payment leaves the invoice PENDING (tenant can retry)
        and must not activate the subscription."""
        invoice = MagicMock()
        invoice.id = uuid4()
        invoice.subscription_id = uuid4()
        invoice.status = PlatformInvoiceStatus.PENDING.value

        db = AsyncMock()
        db.get = AsyncMock(return_value=invoice)
        db.flush = AsyncMock()

        with patch(
            "app.services.subscription_service.get_subscription_service"
        ) as mock_svc:
            mock_svc.return_value.sync_tenant_features = AsyncMock()

            event = gateway_service.PaymentEvent(
                invoice_id=invoice.id, succeeded=False,
                provider_reference=None, payment_method="paynow_visa",
                failure_reason="Cancelled by user", raw={},
            )
            await gateway_service.apply_payment_event(db, event)

        # No activation should have happened
        assert mock_svc.return_value.sync_tenant_features.call_count == 0
        # Invoice stays PENDING so the tenant can try again
        assert invoice.status == PlatformInvoiceStatus.PENDING.value
