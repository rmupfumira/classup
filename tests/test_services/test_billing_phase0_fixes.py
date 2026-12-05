"""School-finance phase 0: regression tests for the billing bugs found in
the 2026-12-05 audit (docs/school-finance/enhancement-plan.md §3)."""

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import NotFoundException, ValidationException
from app.models import SchoolClass, Student, Tenant, User
from app.models.billing import BillingFeeItem, BillingInvoice, InvoiceStatus
from app.schemas.billing import (
    GenerateInvoicesRequest,
    InvoiceCreate,
    InvoiceItemCreate,
    InvoiceUpdate,
    PaymentCreate,
    PaymentMethod,
)
from app.services.billing_service import get_billing_service

svc = get_billing_service()


async def _fee(db, tenant, name="Tuition", amount="1000.00", **kw) -> BillingFeeItem:
    fi = BillingFeeItem(
        id=uuid.uuid4(), tenant_id=tenant.id, name=name, description="",
        amount=Decimal(amount), frequency="MONTHLY",
        applies_to=kw.pop("applies_to", "ALL"), is_active=kw.pop("is_active", True),
        display_order=0, **kw,
    )
    db.add(fi)
    await db.commit()
    return fi


async def _student(db, tenant, class_id, first="Ama") -> Student:
    s = Student(id=uuid.uuid4(), tenant_id=tenant.id, first_name=first,
                last_name="Learner", class_id=class_id, is_active=True)
    db.add(s)
    await db.commit()
    return s


@pytest_asyncio.fixture
async def other_class(db: AsyncSession, test_tenant: Tenant) -> SchoolClass:
    c = SchoolClass(id=uuid.uuid4(), tenant_id=test_tenant.id, name="Grade 5B",
                    is_active=True)
    db.add(c)
    await db.commit()
    return c


async def _generate(db, students, fees, due=None):
    invoices = await svc.generate_invoices(db, GenerateInvoicesRequest(
        class_id=students[0].class_id,
        student_ids=[s.id for s in students],
        fee_item_ids=[f.id for f in fees],
        due_date=due or (date.today() + timedelta(days=14)),
    ))
    await db.commit()
    return invoices


class TestGenerationScope:
    async def test_class_fee_only_billed_to_that_class(
        self, db, test_tenant, test_admin, test_class, other_class,
    ):
        in_class = await _student(db, test_tenant, test_class.id, "In")
        elsewhere = await _student(db, test_tenant, other_class.id, "Out")
        fee = await _fee(db, test_tenant, "Grade 4 outing", applies_to="CLASS",
                         class_id=test_class.id)
        invoices = await _generate(db, [in_class, elsewhere], [fee])
        assert [i.student_id for i in invoices] == [in_class.id]

    async def test_inactive_fee_is_not_billed(self, db, test_tenant, test_admin, test_class):
        s = await _student(db, test_tenant, test_class.id)
        live = await _fee(db, test_tenant, "Tuition")
        old = await _fee(db, test_tenant, "Old levy", is_active=False)
        [inv] = await _generate(db, [s], [live, old])
        assert inv.total_amount == Decimal("1000.00")


class TestSingleInvoice:
    async def test_learner_from_another_school_is_refused(
        self, db, test_tenant, test_admin,
    ):
        other = Tenant(id=uuid.uuid4(), name="Other School", slug=f"o-{uuid.uuid4().hex[:6]}",
                       email="o@example.com", settings={})
        db.add(other)
        await db.commit()
        stranger = Student(id=uuid.uuid4(), tenant_id=other.id, first_name="X",
                           last_name="Y", is_active=True)
        db.add(stranger)
        await db.commit()
        with pytest.raises(NotFoundException):
            await svc.create_invoice(db, InvoiceCreate(
                student_id=stranger.id, due_date=date.today(),
                items=[InvoiceItemCreate(description="Fee", unit_amount=Decimal("10"))],
            ))

    async def test_fee_from_another_school_is_refused(
        self, db, test_tenant, test_admin, test_class,
    ):
        s = await _student(db, test_tenant, test_class.id)
        with pytest.raises(ValidationException):
            await svc.create_invoice(db, InvoiceCreate(
                student_id=s.id, due_date=date.today(),
                items=[InvoiceItemCreate(fee_item_id=uuid.uuid4(), description="Fee",
                                         unit_amount=Decimal("10"))],
            ))


class TestOverdueStatus:
    async def test_part_payment_keeps_an_overdue_invoice_overdue(
        self, db, test_tenant, test_admin, test_class,
    ):
        s = await _student(db, test_tenant, test_class.id)
        fee = await _fee(db, test_tenant)
        [inv] = await _generate(db, [s], [fee], due=date.today() - timedelta(days=5))
        assert await svc.check_overdue_invoices(db) == 1
        await db.commit()
        await svc.record_payment(db, PaymentCreate(
            invoice_id=inv.id, amount=Decimal("300.00"),
            payment_method=PaymentMethod.CASH, payment_date=date.today(),
        ))
        await db.commit()
        refreshed = await svc.get_invoice(db, inv.id)
        assert refreshed.status == InvoiceStatus.OVERDUE.value
        # Nothing to re-mark, so no second overdue notice.
        assert await svc.check_overdue_invoices(db) == 0

    async def test_due_date_can_move_on_an_issued_invoice(
        self, db, test_tenant, test_admin, test_class,
    ):
        s = await _student(db, test_tenant, test_class.id)
        fee = await _fee(db, test_tenant)
        [inv] = await _generate(db, [s], [fee], due=date.today() - timedelta(days=2))
        await svc.check_overdue_invoices(db)
        await db.commit()
        updated = await svc.update_invoice(db, inv.id, InvoiceUpdate(
            due_date=date.today() + timedelta(days=10),
        ))
        assert updated.status == InvoiceStatus.SENT.value

    async def test_issued_invoice_period_cannot_be_edited(
        self, db, test_tenant, test_admin, test_class,
    ):
        s = await _student(db, test_tenant, test_class.id)
        fee = await _fee(db, test_tenant)
        [inv] = await _generate(db, [s], [fee])
        with pytest.raises(ValidationException):
            await svc.update_invoice(db, inv.id, InvoiceUpdate(
                billing_period_start=date.today(),
            ))

    async def test_resend_keeps_the_issue_date(
        self, db, test_tenant, test_admin, test_class,
    ):
        s = await _student(db, test_tenant, test_class.id)
        fee = await _fee(db, test_tenant)
        [inv] = await _generate(db, [s], [fee])
        first = datetime(2026, 1, 15, 8, 0, tzinfo=timezone.utc)
        inv.sent_at = first
        await db.commit()
        again = await svc.send_invoice(db, inv.id)
        assert again.sent_at == first


class TestArrearsBuckets:
    async def test_buckets_split_61_to_90_from_over_90(
        self, db, test_tenant, test_admin, test_class,
    ):
        fee = await _fee(db, test_tenant)
        days = {"a": 10, "b": 45, "c": 75, "d": 120}
        for first, ago in days.items():
            s = await _student(db, test_tenant, test_class.id, first)
            await _generate(db, [s], [fee], due=date.today() - timedelta(days=ago))
        rows = {r["student"].first_name: r for r in await svc.get_arrears_report(db)}
        assert rows["a"]["days_30"] == Decimal("1000.00")
        assert rows["b"]["days_60"] == Decimal("1000.00")
        assert rows["c"]["days_90"] == Decimal("1000.00")
        assert rows["c"]["days_90_plus"] == Decimal("0")
        assert rows["d"]["days_90_plus"] == Decimal("1000.00")


class TestSummary:
    async def test_collected_ignores_cancelled_and_draft_invoices(
        self, db, test_tenant, test_admin, test_class,
    ):
        s = await _student(db, test_tenant, test_class.id)
        fee = await _fee(db, test_tenant)
        [live] = await _generate(db, [s], [fee])
        await svc.record_payment(db, PaymentCreate(
            invoice_id=live.id, amount=Decimal("400.00"),
            payment_method=PaymentMethod.CASH, payment_date=date.today(),
        ))
        draft = await svc.create_invoice(db, InvoiceCreate(
            student_id=s.id, due_date=date.today(),
            items=[InvoiceItemCreate(description="Trip", unit_amount=Decimal("200"))],
        ))
        await svc.record_payment(db, PaymentCreate(
            invoice_id=draft.id, amount=Decimal("50.00"),
            payment_method=PaymentMethod.CASH, payment_date=date.today(),
        ))
        await db.commit()
        summary = await svc.get_billing_summary(db)
        assert summary.total_invoiced == Decimal("1000.00")
        assert summary.total_collected == Decimal("400.00")
        assert summary.payment_count == 1
