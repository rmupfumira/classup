"""Subscription management service for tenant billing."""

import copy
import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import MappingProxyType
from typing import Any

from sqlalchemy import select, func, and_
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.student import Student
from app.models.subscription import (
    BillingFrequency,
    ChargeModel,
    EftPaymentStatus,
    PlatformEftPayment,
    PlatformInvoice,
    PlatformInvoiceStatus,
    SubscriptionPlan,
    SubscriptionStatus,
    TenantSubscription,
)
from app.models.system_settings import SystemSettings
from app.models.tenant import Tenant
from app.services.paystack_service import get_paystack_service

# Key under which platform banking details are stored in system_settings.
PLATFORM_BANKING_KEY = "platform_banking"

logger = logging.getLogger(__name__)

GRACE_PERIOD_DAYS = 7
MAX_FAILED_PAYMENTS = 3


@dataclass(frozen=True)
class PlanSnapshot:
    """Read-only copy of a subscription plan, safe to share across requests
    (the catalogue is platform-wide; it never holds tenant data)."""

    id: uuid.UUID
    name: str
    currency: str
    max_students: int | None
    max_staff: int | None
    trial_days: int
    is_active: bool
    deleted: bool
    features: Mapping[str, Any]

    @classmethod
    def from_plan(cls, plan: SubscriptionPlan) -> "PlanSnapshot":
        return cls(
            id=plan.id,
            name=plan.name,
            currency=plan.currency,
            max_students=plan.max_students,
            max_staff=plan.max_staff,
            trial_days=plan.trial_days,
            is_active=bool(plan.is_active),
            deleted=getattr(plan, "deleted_at", None) is not None,
            features=MappingProxyType(copy.deepcopy(dict(plan.features or {}))),
        )


async def get_plan_snapshot(db: AsyncSession, plan_id: uuid.UUID | None) -> PlanSnapshot | None:
    """The plan as an immutable snapshot, cached process-wide for 5 minutes
    (``app.services.config_cache.plan_cache``). Saving or deleting a plan
    drops the cache in this process at once and, via Redis, in the others.
    Use it where only the plan's catalogue fields are needed (feature
    gates); code that changes a plan loads the ORM row as before."""
    if plan_id is None:
        return None
    from app.services.config_cache import plan_cache

    async def load() -> PlanSnapshot | None:
        plan = await db.get(SubscriptionPlan, plan_id)
        return PlanSnapshot.from_plan(plan) if plan is not None else None

    return await plan_cache.get(str(plan_id), load, db=db)


@dataclass(frozen=True)
class SubscriptionAccess:
    """What the WhatsApp / feature gates read: the tenant's current
    subscription status (always read fresh, never cached) plus its plan
    snapshot. Duck-types the fields ``subscription_block_reason`` and
    ``sub.plan.features`` callers use."""

    status: str
    trial_end: date | None
    grace_period_end: date | None
    plan_id: uuid.UUID | None
    plan: PlanSnapshot | None


class SubscriptionService:
    """Manages subscription plans, tenant subscriptions, and billing."""

    async def get_access_snapshot(
        self, db: AsyncSession, tenant_id: uuid.UUID
    ) -> SubscriptionAccess | None:
        """The tenant's current subscription status + cached plan, in one
        light query (no ORM row, no eager-loaded plan / tenant). Same row as
        ``get_tenant_subscription``. The verdict itself is not cached: the
        status is read on every call, so a suspension bites at once."""
        row = (await db.execute(
            select(
                TenantSubscription.status,
                TenantSubscription.trial_end,
                TenantSubscription.grace_period_end,
                TenantSubscription.plan_id,
            )
            .where(TenantSubscription.tenant_id == tenant_id)
            .order_by(TenantSubscription.created_at.desc())
            .limit(1)
        )).first()
        if row is None:
            return None
        return SubscriptionAccess(
            status=row.status,
            trial_end=row.trial_end,
            grace_period_end=row.grace_period_end,
            plan_id=row.plan_id,
            plan=await get_plan_snapshot(db, row.plan_id),
        )

    # ── Plans ──────────────────────────────────────────────────

    async def list_plans(self, db: AsyncSession, active_only: bool = True) -> list[SubscriptionPlan]:
        stmt = select(SubscriptionPlan)
        if active_only:
            stmt = stmt.where(
                SubscriptionPlan.is_active == True,
                SubscriptionPlan.deleted_at == None,
            )
        else:
            stmt = stmt.where(SubscriptionPlan.deleted_at == None)
        stmt = stmt.order_by(SubscriptionPlan.display_order)
        result = await db.execute(stmt)
        return list(result.scalars().all())

    async def get_plan(self, db: AsyncSession, plan_id: uuid.UUID) -> SubscriptionPlan | None:
        return await db.get(SubscriptionPlan, plan_id)

    async def create_plan(
        self, db: AsyncSession, name: str, price_monthly: Decimal,
        description: str | None = None, max_students: int | None = None,
        max_staff: int | None = None, trial_days: int = 30,
        price_annually: Decimal | None = None, features: dict | None = None,
        currency: str | None = None,
    ) -> SubscriptionPlan:
        # currency=None keeps the model's SQL default (ZAR). Passing a
        # non-None value lets the API set it from platform defaults so
        # a USD/KES instance creates non-ZAR plans out of the box.
        kwargs = dict(
            name=name,
            description=description,
            price_monthly=price_monthly,
            price_annually=price_annually,
            max_students=max_students,
            max_staff=max_staff,
            trial_days=trial_days,
            features=features,
        )
        if currency:
            kwargs["currency"] = currency
        plan = SubscriptionPlan(**kwargs)

        # Create plan on Paystack if configured
        paystack = get_paystack_service()
        if paystack.is_configured:
            try:
                ps_plan = await paystack.create_plan(
                    name=name,
                    amount_cents=paystack.rands_to_cents(price_monthly),
                    interval="monthly",
                    description=description,
                )
                plan.paystack_plan_code = ps_plan.get("plan_code")
            except Exception:
                logger.exception("Failed to create Paystack plan")

        db.add(plan)
        await db.flush()
        return plan

    async def update_plan(
        self, db: AsyncSession, plan_id: uuid.UUID, **kwargs
    ) -> SubscriptionPlan | None:
        plan = await db.get(SubscriptionPlan, plan_id)
        if not plan:
            return None
        for key, value in kwargs.items():
            if hasattr(plan, key):
                setattr(plan, key, value)
        await db.flush()
        return plan

    async def delete_plan(self, db: AsyncSession, plan_id: uuid.UUID) -> bool:
        plan = await db.get(SubscriptionPlan, plan_id)
        if not plan:
            return False
        plan.deleted_at = datetime.now(timezone.utc)
        plan.is_active = False
        await db.flush()
        return True

    # ── Subscriptions ──────────────────────────────────────────

    async def get_tenant_subscription(
        self, db: AsyncSession, tenant_id: uuid.UUID
    ) -> TenantSubscription | None:
        """Get the current (most recent) subscription for a tenant."""
        stmt = (
            select(TenantSubscription)
            .where(TenantSubscription.tenant_id == tenant_id)
            .order_by(TenantSubscription.created_at.desc())
            .limit(1)
        )
        result = await db.execute(stmt)
        return result.scalar_one_or_none()

    async def start_trial(
        self, db: AsyncSession, tenant_id: uuid.UUID, plan_id: uuid.UUID
    ) -> TenantSubscription:
        """Start a free trial for a tenant."""
        plan = await db.get(SubscriptionPlan, plan_id)
        if not plan:
            raise ValueError("Plan not found")

        today = date.today()
        trial_end = today + timedelta(days=plan.trial_days)

        subscription = TenantSubscription(
            tenant_id=tenant_id,
            plan_id=plan_id,
            status=SubscriptionStatus.TRIALING.value,
            trial_start=today,
            trial_end=trial_end,
            current_period_start=today,
            current_period_end=trial_end,
        )
        db.add(subscription)
        await db.flush()

        # Sync plan features to tenant settings
        await self.sync_tenant_features(db, tenant_id, plan)

        logger.info(
            f"Started trial for tenant {tenant_id} on plan {plan.name}, "
            f"expires {trial_end}"
        )
        return subscription

    async def extend_trial(
        self, db: AsyncSession, subscription_id: uuid.UUID, days: int
    ) -> TenantSubscription:
        """Extend a tenant's trial period by a given number of days (super admin)."""
        sub = await db.get(TenantSubscription, subscription_id)
        if not sub:
            raise ValueError("Subscription not found")

        if days < 1 or days > 365:
            raise ValueError("Extension must be between 1 and 365 days")

        # If suspended/cancelled trial, reactivate it
        if sub.status in (SubscriptionStatus.SUSPENDED.value, SubscriptionStatus.CANCELLED.value):
            sub.status = SubscriptionStatus.TRIALING.value

        new_trial_end = (sub.trial_end or date.today()) + timedelta(days=days)
        sub.trial_end = new_trial_end
        sub.current_period_end = new_trial_end
        await db.flush()

        logger.info(
            f"Extended trial for subscription {subscription_id} by {days} days, "
            f"new end date: {new_trial_end}"
        )
        return sub

    async def activate_subscription(
        self, db: AsyncSession, tenant_id: uuid.UUID,
        paystack_authorization_code: str | None = None,
        paystack_customer_code: str | None = None,
    ) -> TenantSubscription | None:
        """Activate a subscription after successful payment/card capture."""
        sub = await self.get_tenant_subscription(db, tenant_id)
        if not sub:
            return None

        today = date.today()
        sub.status = SubscriptionStatus.ACTIVE.value
        sub.current_period_start = today
        sub.current_period_end = today + timedelta(days=30)
        sub.failed_payment_count = 0
        sub.grace_period_end = None

        if paystack_authorization_code:
            sub.paystack_authorization_code = paystack_authorization_code
        if paystack_customer_code:
            sub.paystack_customer_code = paystack_customer_code

        await db.flush()

        # Sync plan features to tenant settings
        if sub.plan:
            await self.sync_tenant_features(db, tenant_id, sub.plan)

        return sub

    async def _lock_subscription(
        self, db: AsyncSession, sub_id: uuid.UUID,
    ) -> TenantSubscription | None:
        """Re-read a subscription row FOR UPDATE (held until commit)."""
        return (await db.execute(
            select(TenantSubscription)
            .where(TenantSubscription.id == sub_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )).scalar_one_or_none()

    async def handle_payment_success(
        self, db: AsyncSession, tenant_id: uuid.UUID,
        paystack_reference: str, paystack_transaction_id: str,
        amount_cents: int, authorization_code: str | None = None,
        customer_code: str | None = None,
        currency: str | None = None,
        payload: bytes | dict | None = None,
    ) -> str:
        """Credit a successful Paystack charge. Returns the outcome
        (a ``PaymentEventOutcome`` value, or "DUPLICATE").

        - Deduped on (paystack, "success:<reference>") — the webhook, its
          retries and /verify-payment for the same charge credit once.
        - The subscription row is locked FOR UPDATE before the period moves.
        - Amount and currency must match: the PENDING platform invoice that
          was initialised with this reference when there is one (and it must
          belong to ``tenant_id``), otherwise one cycle of the tenant's plan
          (monthly or annual). A mismatch is logged and nothing is credited.
        """
        from app.models.subscription import PaymentEventOutcome
        from app.services.payment_event_service import claim_payment_event, mark

        reference = (paystack_reference or "").strip()
        if not reference:
            logger.warning("Paystack charge for tenant %s has no reference — ignored", tenant_id)
            return PaymentEventOutcome.IGNORED.value

        sub = await self.get_tenant_subscription(db, tenant_id)
        if not sub:
            logger.warning(f"No subscription found for tenant {tenant_id}")
            return PaymentEventOutcome.IGNORED.value

        paystack = get_paystack_service()
        try:
            amount = paystack.cents_to_rands(int(amount_cents)).quantize(Decimal("0.01"))
        except (TypeError, ValueError, ArithmeticError):
            amount = None
        cur = (currency or "").strip().upper()

        record = await claim_payment_event(
            db, provider="paystack", event_key=f"success:{reference}",
            event_type="charge.success", tenant_id=tenant_id,
            amount=amount, currency=cur or None, payload=payload,
        )
        if record is None:
            return "DUPLICATE"

        def reject(problem: str) -> str:
            logger.warning(
                "Paystack charge %s for tenant %s NOT credited: %s",
                reference, tenant_id, problem,
            )
            mark(record, PaymentEventOutcome.REJECTED, problem)
            return PaymentEventOutcome.REJECTED.value

        sub = await self._lock_subscription(db, sub.id)
        if amount is None:
            await db.flush()
            return reject("charge carries no amount")

        today = date.today()
        # The invoice initialised with this reference, if any (locked).
        invoice = (await db.execute(
            select(PlatformInvoice)
            .where(PlatformInvoice.paystack_reference == reference)
            .with_for_update()
            .execution_options(populate_existing=True)
        )).scalars().first()

        if invoice is not None:
            record.platform_invoice_id = invoice.id
            problem = None
            if invoice.tenant_id != tenant_id:
                problem = "reference belongs to another school's invoice"
            elif invoice.status == PlatformInvoiceStatus.PAID.value:
                problem = "invoice for this reference is already paid"
            elif amount != Decimal(invoice.amount).quantize(Decimal("0.01")):
                problem = f"paid {amount} but invoice is {invoice.amount}"
            elif cur != (invoice.currency or "").upper():
                problem = f"paid in {cur or 'no currency'} but invoice is in {invoice.currency}"
            if problem:
                await db.flush()
                return reject(problem)
            invoice.status = PlatformInvoiceStatus.PAID.value
            invoice.paid_at = datetime.now(timezone.utc)
            invoice.paystack_transaction_id = paystack_transaction_id
            invoice.payment_method = "paystack"
            invoice.failure_reason = None
        else:
            plan = sub.plan
            if plan is None:
                await db.flush()
                return reject("subscription has no plan to price the charge against")
            if cur != (plan.currency or "").upper():
                await db.flush()
                return reject(f"paid in {cur or 'no currency'} but plan is in {plan.currency}")
            count = await self.count_active_students(db, tenant_id)
            preferred = (sub.billing_frequency or BillingFrequency.MONTHLY.value).upper()
            freqs = [preferred] + [
                f.value for f in BillingFrequency if f.value != preferred
            ]
            freq = next(
                (f for f in freqs if self.compute_cycle_amount(plan, f, count) == amount),
                None,
            )
            if freq is None:
                await db.flush()
                return reject(
                    f"paid {amount} but {plan.name} costs "
                    f"{self.compute_cycle_amount(plan, preferred, count)} per cycle"
                )
            start = (
                sub.current_period_end
                if sub.current_period_end and sub.current_period_end > today
                else today
            )
            invoice = PlatformInvoice(
                tenant_id=tenant_id,
                subscription_id=sub.id,
                amount=amount,
                currency=plan.currency or cur,
                status=PlatformInvoiceStatus.PAID.value,
                billing_period_start=start,
                billing_period_end=start + timedelta(days=BillingFrequency(freq).period_days),
                paystack_reference=reference,
                paystack_transaction_id=paystack_transaction_id,
                payment_method="paystack",
                paid_at=datetime.now(timezone.utc),
            )
            db.add(invoice)
            await db.flush()
            record.platform_invoice_id = invoice.id

        # Extend the subscription period
        sub.status = SubscriptionStatus.ACTIVE.value
        sub.current_period_start = invoice.billing_period_start
        sub.current_period_end = invoice.billing_period_end
        sub.failed_payment_count = 0
        sub.grace_period_end = None

        if authorization_code:
            sub.paystack_authorization_code = authorization_code
        if customer_code:
            sub.paystack_customer_code = customer_code

        mark(record, PaymentEventOutcome.CREDITED)
        await db.flush()

        # Sync plan features to tenant settings
        if sub.plan:
            await self.sync_tenant_features(db, tenant_id, sub.plan)

        logger.info(f"Payment recorded for tenant {tenant_id}: {amount} {cur}")
        return PaymentEventOutcome.CREDITED.value

    async def handle_payment_failure(
        self, db: AsyncSession, tenant_id: uuid.UUID,
        paystack_reference: str | None = None,
        failure_reason: str | None = None,
    ) -> None:
        """Handle a failed payment from Paystack webhook. A repeated
        delivery of the same failed charge counts once."""
        from app.models.subscription import PaymentEventOutcome
        from app.services.payment_event_service import claim_payment_event, mark

        sub = await self.get_tenant_subscription(db, tenant_id)
        if not sub:
            return

        if paystack_reference:
            record = await claim_payment_event(
                db, provider="paystack", event_key=f"failed:{paystack_reference}",
                event_type="charge.failed", tenant_id=tenant_id,
            )
            if record is None:
                return
            mark(record, PaymentEventOutcome.RECORDED)
        sub = await self._lock_subscription(db, sub.id)

        sub.failed_payment_count += 1
        today = date.today()

        if sub.failed_payment_count >= MAX_FAILED_PAYMENTS:
            sub.status = SubscriptionStatus.SUSPENDED.value
            logger.warning(
                f"Tenant {tenant_id} suspended after {MAX_FAILED_PAYMENTS} failed payments"
            )
        elif sub.status != SubscriptionStatus.PAST_DUE.value:
            sub.status = SubscriptionStatus.PAST_DUE.value
            sub.grace_period_end = today + timedelta(days=GRACE_PERIOD_DAYS)

        # Record failed invoice
        if paystack_reference:
            invoice = PlatformInvoice(
                tenant_id=tenant_id,
                subscription_id=sub.id,
                amount=sub.plan.price_monthly if sub.plan else Decimal("0"),
                status=PlatformInvoiceStatus.FAILED.value,
                billing_period_start=sub.current_period_end or today,
                billing_period_end=(sub.current_period_end or today) + timedelta(days=30),
                paystack_reference=paystack_reference,
                failure_reason=failure_reason,
            )
            db.add(invoice)

        await db.flush()

    async def cancel_subscription(
        self, db: AsyncSession, tenant_id: uuid.UUID
    ) -> TenantSubscription | None:
        """Cancel a tenant's subscription."""
        sub = await self.get_tenant_subscription(db, tenant_id)
        if not sub:
            return None

        sub.status = SubscriptionStatus.CANCELLED.value
        sub.cancelled_at = datetime.now(timezone.utc)

        # Disable on Paystack
        paystack = get_paystack_service()
        if (
            paystack.is_configured
            and sub.paystack_subscription_code
            and sub.paystack_email_token
        ):
            try:
                await paystack.disable_subscription(
                    sub.paystack_subscription_code,
                    sub.paystack_email_token,
                )
            except Exception:
                logger.exception("Failed to disable Paystack subscription")

        await db.flush()
        return sub

    # ── Status checks ──────────────────────────────────────────

    async def is_subscription_active(
        self, db: AsyncSession, tenant_id: uuid.UUID
    ) -> bool:
        """Check if a tenant has an active or trialing subscription."""
        sub = await self.get_tenant_subscription(db, tenant_id)
        return self.subscription_grants_access(sub)

    @staticmethod
    def subscription_grants_access(sub: TenantSubscription | None) -> bool:
        """Pure status check on an already-loaded subscription row.

        Lets callers that already hold the row (the request middleware)
        decide without running the lookup query a second time.
        """
        if not sub:
            return False

        today = date.today()

        if sub.status == SubscriptionStatus.TRIALING.value:
            return sub.trial_end is not None and sub.trial_end >= today

        if sub.status == SubscriptionStatus.ACTIVE.value:
            return True

        if sub.status == SubscriptionStatus.PAST_DUE.value:
            return sub.grace_period_end is not None and sub.grace_period_end >= today

        return False

    async def check_expired_trials(self, db: AsyncSession) -> list[uuid.UUID]:
        """Find and suspend tenants with expired trials (no payment method)."""
        today = date.today()
        stmt = select(TenantSubscription).where(
            TenantSubscription.status == SubscriptionStatus.TRIALING.value,
            TenantSubscription.trial_end < today,
            TenantSubscription.paystack_authorization_code == None,
        )
        result = await db.execute(stmt)
        expired = list(result.scalars().all())

        suspended_tenant_ids = []
        for sub in expired:
            sub.status = SubscriptionStatus.SUSPENDED.value
            suspended_tenant_ids.append(sub.tenant_id)
            logger.info(f"Trial expired for tenant {sub.tenant_id}")

        if suspended_tenant_ids:
            await db.flush()

        return suspended_tenant_ids

    async def check_past_due_subscriptions(self, db: AsyncSession) -> list[uuid.UUID]:
        """Suspend subscriptions that have exceeded the grace period."""
        today = date.today()
        stmt = select(TenantSubscription).where(
            TenantSubscription.status == SubscriptionStatus.PAST_DUE.value,
            TenantSubscription.grace_period_end < today,
        )
        result = await db.execute(stmt)
        past_due = list(result.scalars().all())

        suspended_ids = []
        for sub in past_due:
            sub.status = SubscriptionStatus.SUSPENDED.value
            suspended_ids.append(sub.tenant_id)

        if suspended_ids:
            await db.flush()

        return suspended_ids

    # ── Invoices ───────────────────────────────────────────────

    async def get_tenant_invoices(
        self, db: AsyncSession, tenant_id: uuid.UUID
    ) -> list[PlatformInvoice]:
        stmt = (
            select(PlatformInvoice)
            .where(PlatformInvoice.tenant_id == tenant_id)
            .order_by(PlatformInvoice.created_at.desc())
        )
        result = await db.execute(stmt)
        return list(result.scalars().all())

    async def get_all_invoices(
        self, db: AsyncSession, page: int = 1, page_size: int = 20,
        status: str | None = None,
    ) -> tuple[list[PlatformInvoice], int]:
        """Get all platform invoices (super admin)."""
        stmt = select(PlatformInvoice)
        count_stmt = select(func.count(PlatformInvoice.id))

        if status:
            stmt = stmt.where(PlatformInvoice.status == status)
            count_stmt = count_stmt.where(PlatformInvoice.status == status)

        total = (await db.execute(count_stmt)).scalar() or 0

        stmt = stmt.order_by(PlatformInvoice.created_at.desc())
        stmt = stmt.offset((page - 1) * page_size).limit(page_size)
        result = await db.execute(stmt)
        return list(result.scalars().all()), total

    # ── Revenue stats ──────────────────────────────────────────

    async def get_revenue_stats(self, db: AsyncSession) -> dict:
        """Get platform revenue statistics (super admin)."""
        today = date.today()
        month_start = today.replace(day=1)

        # Total revenue
        total_result = await db.execute(
            select(func.sum(PlatformInvoice.amount)).where(
                PlatformInvoice.status == PlatformInvoiceStatus.PAID.value
            )
        )
        total_revenue = total_result.scalar() or Decimal("0")

        # Monthly revenue
        monthly_result = await db.execute(
            select(func.sum(PlatformInvoice.amount)).where(
                PlatformInvoice.status == PlatformInvoiceStatus.PAID.value,
                PlatformInvoice.paid_at >= datetime(month_start.year, month_start.month, month_start.day, tzinfo=timezone.utc),
            )
        )
        monthly_revenue = monthly_result.scalar() or Decimal("0")

        # Subscription counts by status
        status_counts = {}
        for status in SubscriptionStatus:
            count = (
                await db.execute(
                    select(func.count(TenantSubscription.id)).where(
                        TenantSubscription.status == status.value
                    )
                )
            ).scalar() or 0
            status_counts[status.value.lower()] = count

        # MRR (monthly recurring revenue) = active subscriptions * plan price
        mrr_result = await db.execute(
            select(func.sum(SubscriptionPlan.price_monthly))
            .select_from(TenantSubscription)
            .join(SubscriptionPlan, TenantSubscription.plan_id == SubscriptionPlan.id)
            .where(TenantSubscription.status == SubscriptionStatus.ACTIVE.value)
        )
        mrr = mrr_result.scalar() or Decimal("0")

        return {
            "total_revenue": float(total_revenue),
            "monthly_revenue": float(monthly_revenue),
            "mrr": float(mrr),
            "subscriptions": status_counts,
            "total_tenants": sum(status_counts.values()),
        }

    # ── Feature sync ─────────────────────────────────────────

    async def sync_tenant_features(
        self, db: AsyncSession, tenant_id: uuid.UUID, plan: SubscriptionPlan
    ) -> None:
        """Copy plan feature flags to the tenant's settings.

        Features defined in the plan override the tenant's current feature
        settings.  Features *not* mentioned in the plan dict are left as-is,
        so only features explicitly listed in the plan are enforced.

        Exception: opt-in features (WhatsApp / AI bot) — the plan flag gates
        AVAILABILITY, but the tenant chooses when to actually enable them.
        Never auto-enable them from a plan sync. If the plan later drops the
        entitlement, force the tenant off.
        """
        if not plan.features:
            return

        # Shared with settings.py + admin.py via whatsapp_bot.OPTIN_FEATURES.
        from app.services.whatsapp_bot import OPTIN_FEATURES as optin_features

        tenant = await db.get(Tenant, tenant_id)
        if not tenant:
            return

        settings = dict(tenant.settings or {})
        features = dict(settings.get("features", {}))

        for key, enabled in plan.features.items():
            if key in optin_features:
                # Only force OFF if the plan drops the entitlement;
                # never force ON — that's the tenant admin's decision.
                if not enabled:
                    features[key] = False
                continue
            features[key] = enabled

        settings["features"] = features
        tenant.settings = settings
        await db.flush()

        logger.info(
            f"Synced features for tenant {tenant_id} from plan '{plan.name}': "
            f"{plan.features}"
        )

    # ── Auto-enroll legacy tenants ──────────────────────────

    async def auto_enroll_trial(
        self, db: AsyncSession, tenant_id: uuid.UUID
    ) -> TenantSubscription:
        """Auto-enroll a legacy tenant (no subscription) into a free trial.

        Uses the first active plan. Called from middleware when a tenant
        with no subscription record is detected.
        """
        plans = await self.list_plans(db)
        if not plans:
            raise ValueError("No subscription plans available for auto-enrollment")

        plan = plans[0]
        tenant = await db.get(Tenant, tenant_id)
        if not tenant:
            raise ValueError(f"Tenant {tenant_id} not found")

        sub = await self.start_trial(db, tenant_id, plan.id)
        logger.info(
            f"Auto-enrolled legacy tenant {tenant_id} ({tenant.name}) "
            f"into trial on plan '{plan.name}'"
        )
        return sub

    # ── Initialize subscription for new tenant ─────────────────

    async def initialize_tenant_subscription(
        self, db: AsyncSession, tenant_id: uuid.UUID, tenant_email: str,
        tenant_name: str, plan_id: uuid.UUID | None = None,
    ) -> TenantSubscription:
        """Set up a new tenant with a trial subscription.

        If no plan_id given, uses the first active plan.
        """
        if not plan_id:
            plans = await self.list_plans(db)
            if not plans:
                raise ValueError("No subscription plans available")
            plan_id = plans[0].id

        # Create Paystack customer if configured
        paystack = get_paystack_service()
        customer_code = None
        if paystack.is_configured:
            try:
                customer = await paystack.create_customer(
                    email=tenant_email,
                    first_name=tenant_name,
                    last_name="",
                    metadata={"tenant_id": str(tenant_id)},
                )
                customer_code = customer.get("customer_code")
            except Exception:
                logger.exception("Failed to create Paystack customer")

        sub = await self.start_trial(db, tenant_id, plan_id)
        if customer_code:
            sub.paystack_customer_code = customer_code
            await db.flush()

        return sub


    # =========================================================================
    # Platform banking details (for manual EFT payments)
    # =========================================================================

    async def get_platform_banking(self, db: AsyncSession) -> dict:
        """Return the platform's banking details for tenants to pay into.

        Empty dict if the super admin hasn't set them yet.
        """
        result = await db.execute(
            select(SystemSettings).where(SystemSettings.key == PLATFORM_BANKING_KEY)
        )
        row = result.scalar_one_or_none()
        return row.value if row and row.value else {}

    async def update_platform_banking(
        self, db: AsyncSession, banking: dict
    ) -> dict:
        """Update the platform's banking details (super admin)."""
        # Whitelist of expected keys
        allowed = {
            "bank_name",
            "account_holder",
            "account_number",
            "branch_code",
            "account_type",
            "swift_code",
            "reference_instructions",
            "notify_email",
        }
        clean = {k: v for k, v in banking.items() if k in allowed and v is not None}

        result = await db.execute(
            select(SystemSettings).where(SystemSettings.key == PLATFORM_BANKING_KEY)
        )
        row = result.scalar_one_or_none()
        if row:
            row.value = clean
        else:
            row = SystemSettings(key=PLATFORM_BANKING_KEY, value=clean)
            db.add(row)
        await db.flush()
        await db.refresh(row)
        return row.value

    # =========================================================================
    # Manual EFT payments
    # =========================================================================

    async def submit_eft_payment(
        self,
        db: AsyncSession,
        tenant_id: uuid.UUID,
        amount: Decimal,
        reference: str,
        pop_file_id: uuid.UUID,
        notes: str | None = None,
        currency: str = "USD",
    ) -> PlatformEftPayment:
        """Tenant submits proof of payment. Status starts PENDING."""
        if amount <= 0:
            raise ValueError("Amount must be greater than zero")
        if not reference or not reference.strip():
            raise ValueError("Reference is required")

        # Attach the tenant's current subscription if any
        sub = await self.get_tenant_subscription(db, tenant_id)

        payment = PlatformEftPayment(
            tenant_id=tenant_id,
            subscription_id=sub.id if sub else None,
            amount=amount,
            currency=currency or "USD",
            reference=reference.strip(),
            notes=notes,
            pop_file_id=pop_file_id,
            status=EftPaymentStatus.PENDING.value,
        )
        db.add(payment)
        await db.flush()
        await db.refresh(payment)
        logger.info(
            f"EFT payment submitted: tenant={tenant_id} amount={amount} ref={reference}"
        )
        return payment

    async def get_eft_payment(
        self, db: AsyncSession, payment_id: uuid.UUID
    ) -> PlatformEftPayment | None:
        result = await db.execute(
            select(PlatformEftPayment).where(PlatformEftPayment.id == payment_id)
        )
        return result.scalar_one_or_none()

    async def list_eft_payments(
        self,
        db: AsyncSession,
        tenant_id: uuid.UUID | None = None,
        status: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[PlatformEftPayment], int]:
        """List EFT payments with optional filters."""
        stmt = select(PlatformEftPayment)
        if tenant_id is not None:
            stmt = stmt.where(PlatformEftPayment.tenant_id == tenant_id)
        if status:
            stmt = stmt.where(PlatformEftPayment.status == status.upper())

        count_stmt = select(func.count()).select_from(stmt.subquery())
        total = (await db.execute(count_stmt)).scalar() or 0

        stmt = stmt.order_by(PlatformEftPayment.submitted_at.desc())
        stmt = stmt.offset((page - 1) * page_size).limit(page_size)

        result = await db.execute(stmt)
        return list(result.scalars().all()), total

    async def approve_eft_payment(
        self,
        db: AsyncSession,
        payment_id: uuid.UUID,
        reviewer_id: uuid.UUID,
        extend_period_days: int | None = None,
    ) -> PlatformEftPayment:
        """Super admin approves an EFT payment.

        Effects:
        - Marks the payment APPROVED
        - Activates the linked subscription and extends its period_end
          by `extend_period_days` (defaults to plan cycle length, 30 days)
        - Records a PlatformInvoice marked PAID for audit/revenue tracking
        - Syncs plan features to the tenant settings
        """
        payment = await self.get_eft_payment(db, payment_id)
        if not payment:
            raise ValueError(f"EFT payment {payment_id} not found")
        if payment.status != EftPaymentStatus.PENDING.value:
            raise ValueError(
                f"Cannot approve payment with status {payment.status}"
            )

        payment.status = EftPaymentStatus.APPROVED.value
        payment.reviewed_at = datetime.now(timezone.utc)
        payment.reviewed_by = reviewer_id

        # Default to 30 days if not specified
        days = extend_period_days or 30
        payment.extend_period_days = days

        # Activate / extend the subscription
        sub = None
        if payment.subscription_id:
            sub = await db.get(TenantSubscription, payment.subscription_id)
        if not sub:
            sub = await self.get_tenant_subscription(db, payment.tenant_id)

        period_end: date | None = None
        if sub:
            today = date.today()
            base = sub.current_period_end if sub.current_period_end and sub.current_period_end > today else today
            period_end = base + timedelta(days=days)

            sub.status = SubscriptionStatus.ACTIVE.value
            sub.current_period_start = today
            sub.current_period_end = period_end
            sub.failed_payment_count = 0
            if sub.trial_end is None or sub.trial_end < today:
                sub.trial_end = today  # end any residual trial

            # Sync plan features to tenant settings (plan -> tenant)
            if sub.plan:
                await self.sync_tenant_features(db, payment.tenant_id, sub.plan)

        # Record a platform invoice marked PAID (for revenue tracking)
        invoice = PlatformInvoice(
            tenant_id=payment.tenant_id,
            subscription_id=sub.id if sub else None,
            amount=payment.amount,
            currency=payment.currency,
            status=PlatformInvoiceStatus.PAID.value,
            billing_period_start=date.today(),
            billing_period_end=period_end or (date.today() + timedelta(days=days)),
            paid_at=datetime.now(timezone.utc),
            payment_method="EFT",
        )
        db.add(invoice)
        await db.flush()
        await db.refresh(invoice)

        payment.platform_invoice_id = invoice.id
        await db.flush()
        await db.refresh(payment)

        logger.info(
            f"EFT payment {payment_id} APPROVED by {reviewer_id}; "
            f"subscription extended {days} days"
        )
        return payment

    async def reject_eft_payment(
        self,
        db: AsyncSession,
        payment_id: uuid.UUID,
        reviewer_id: uuid.UUID,
        reason: str,
    ) -> PlatformEftPayment:
        """Super admin rejects an EFT payment with a reason."""
        if not reason or not reason.strip():
            raise ValueError("Rejection reason is required")

        payment = await self.get_eft_payment(db, payment_id)
        if not payment:
            raise ValueError(f"EFT payment {payment_id} not found")
        if payment.status != EftPaymentStatus.PENDING.value:
            raise ValueError(
                f"Cannot reject payment with status {payment.status}"
            )

        payment.status = EftPaymentStatus.REJECTED.value
        payment.reviewed_at = datetime.now(timezone.utc)
        payment.reviewed_by = reviewer_id
        payment.rejection_reason = reason.strip()
        await db.flush()
        await db.refresh(payment)

        logger.info(f"EFT payment {payment_id} REJECTED: {reason[:100]}")
        return payment

    # ==================== CHARGE-MODEL BILLING ====================
    #
    # Charge-model aware cycle amount computation. Called when
    # generating a subscription invoice OR when previewing "what this
    # plan would cost you right now" on the subscription page.
    #
    # Keeping the math as a pure function + a tiny DB counter means
    # it's trivial to unit-test, and the UI can call it from Python
    # or re-derive it in JS the same way.

    async def count_active_students(
        self, db: AsyncSession, tenant_id: uuid.UUID,
    ) -> int:
        """How many active students live on this tenant RIGHT NOW.

        'Active' = ``is_active=True`` AND ``deleted_at IS NULL``.
        Soft-deleted and deactivated students are excluded — the
        tenant isn't using them for the cycle so we don't charge
        for them.
        """
        count = (await db.execute(
            select(func.count(Student.id)).where(
                Student.tenant_id == tenant_id,
                Student.deleted_at.is_(None),
                Student.is_active.is_(True),
            )
        )).scalar() or 0
        return int(count)

    @staticmethod
    def compute_cycle_amount(
        plan: SubscriptionPlan,
        billing_frequency: str,
        active_student_count: int,
    ) -> Decimal:
        """Return the money ClassUp charges the tenant for one cycle.

        The three charge models:
          - **FLAT**: ``price_monthly`` (or ``price_annually``) only.
            per_student_amount ignored.
          - **PER_STUDENT**: ``per_student_amount × student_count``.
            Base price ignored entirely. If per_student_amount is
            NULL (misconfigured plan) → 0.
          - **HYBRID**: base + (per_student_amount × student_count).

        For ANNUALLY frequency, the base comes from price_annually
        when set (admins can discount annual), otherwise 12×monthly.
        The per-student rate is NOT auto-scaled — the admin configures
        the plan's per_student_amount as "per student per cycle",
        so a $12 annual per-student rate ≈ $1/month-equivalent.
        This matches how our Paystack / PayNow integrations already
        charge "once per cycle" and avoids the admin needing a
        separate monthly vs annual per-student field.

        Returns a Decimal rounded to 2 places. Negative counts
        (shouldn't happen) are clamped to 0.
        """
        if plan is None:
            return Decimal("0.00")

        count = max(0, int(active_student_count or 0))
        model = (plan.charge_model or ChargeModel.FLAT.value).upper()
        is_annual = (billing_frequency or "").upper() == BillingFrequency.ANNUALLY.value

        # Resolve base price for the cycle.
        if is_annual and plan.price_annually is not None:
            base = Decimal(plan.price_annually)
        elif is_annual:
            base = Decimal(plan.price_monthly) * Decimal(12)
        else:
            base = Decimal(plan.price_monthly or 0)

        per_student = Decimal(plan.per_student_amount or 0)

        if model == ChargeModel.PER_STUDENT.value:
            total = per_student * Decimal(count)
        elif model == ChargeModel.HYBRID.value:
            total = base + (per_student * Decimal(count))
        else:  # FLAT (or unknown model — fail safe)
            total = base

        # Round to cents. ``Decimal.quantize`` with 0.01 would also
        # work; ``round(..., 2)`` returns a float. Keep it in Decimal.
        from decimal import ROUND_HALF_UP
        return total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    async def preview_cycle_amount(
        self,
        db: AsyncSession,
        tenant_id: uuid.UUID,
        plan: SubscriptionPlan,
        billing_frequency: str,
    ) -> dict:
        """"What would this plan cost right now?" — for UI preview.

        Returns a dict the subscription page's JS can render:
            {
                "charge_model": "HYBRID",
                "base_amount": "20.00",
                "per_student_amount": "1.00",
                "student_count": 45,
                "total_amount": "65.00",
                "currency": "USD",
                "billing_frequency": "MONTHLY",
            }

        FLAT plans still return ``student_count`` (zero contribution)
        so the UI template can share one shape across all plan types.
        """
        count = await self.count_active_students(db, tenant_id)
        total = self.compute_cycle_amount(plan, billing_frequency, count)

        base = Decimal("0.00")
        if (plan.charge_model or ChargeModel.FLAT.value).upper() != ChargeModel.PER_STUDENT.value:
            is_annual = (billing_frequency or "").upper() == BillingFrequency.ANNUALLY.value
            if is_annual and plan.price_annually is not None:
                base = Decimal(plan.price_annually)
            elif is_annual:
                base = Decimal(plan.price_monthly) * Decimal(12)
            else:
                base = Decimal(plan.price_monthly or 0)

        return {
            "charge_model": (plan.charge_model or ChargeModel.FLAT.value).upper(),
            "base_amount": str(base.quantize(Decimal("0.01"))),
            "per_student_amount": str(
                Decimal(plan.per_student_amount or 0).quantize(Decimal("0.01"))
            ),
            "student_count": count,
            "total_amount": str(total),
            "currency": plan.currency,
            "billing_frequency": (
                billing_frequency or BillingFrequency.MONTHLY.value
            ).upper(),
        }



# ── Service gate for channels outside SubscriptionMiddleware ──────────
#
# The WhatsApp bot and parent notifications run without a web request,
# so the middleware never sees them. These pure helpers apply the same
# rule so a suspended / lapsed / deactivated school stops getting
# WhatsApp service too.


def tenant_block_reason(tenant) -> str | None:
    """Reason a tenant row itself must not be served, or None."""
    if tenant is None:
        return "no-tenant"
    if not getattr(tenant, "is_active", True):
        return "tenant-inactive"
    if getattr(tenant, "deleted_at", None) is not None:
        return "tenant-deleted"
    return None


def subscription_block_reason(sub) -> str | None:
    """Reason a subscription does not grant access, or None.

    Same predicate as ``SubscriptionMiddleware``: TRIALING with
    trial_end >= today, ACTIVE, or PAST_DUE within grace.
    """
    if sub is None:
        return "no-subscription"
    if not SubscriptionService.subscription_grants_access(sub):
        status = str(getattr(sub, "status", None) or "unknown").lower()
        return f"subscription-{status}"
    return None


def tenant_access_block_reason(tenant, sub) -> str | None:
    """Combined tenant + subscription gate. None means "may be served"."""
    return tenant_block_reason(tenant) or subscription_block_reason(sub)


def get_subscription_service() -> SubscriptionService:
    """Get subscription service instance."""
    return SubscriptionService()
