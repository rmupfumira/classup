"""School-finance phase 2: fee structures through invoice generation
(database-backed; the rules themselves are in test_fee_engine.py)."""

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.exceptions import ValidationException
from app.models import SchoolClass, Student, User
from app.models.billing import (
    BillingFeeAdjustment,
    BillingFeeAssignment,
    BillingFeeItem,
    BillingInvoiceItem,
)
from app.models.grade_level import GradeLevel
from app.models.student import ParentStudent
from app.models.user import Role
from app.schemas.billing import FeeItemCreate, FeeItemUpdate, GenerateInvoicesRequest
from app.services.billing_service import get_billing_service
from app.utils.security import hash_password

svc = get_billing_service()
FEB = date(2027, 2, 1)


async def _fee(db, tenant, name, amount, **kw):
    f = BillingFeeItem(id=uuid.uuid4(), tenant_id=tenant.id, name=name, description="",
                       amount=Decimal(amount), frequency=kw.pop("frequency", "MONTHLY"),
                       applies_to=kw.pop("applies_to", "ALL"), is_active=True,
                       display_order=0, **kw)
    db.add(f)
    await db.commit()
    return f


async def _learner(db, tenant, klass, first, dob=None):
    s = Student(id=uuid.uuid4(), tenant_id=tenant.id, first_name=first, last_name="Moyo",
                class_id=klass.id, is_active=True, date_of_birth=dob)
    db.add(s)
    await db.commit()
    return s


async def _run(db, students, fees, send=True, start=FEB):
    out = await svc.generate_invoices(db, GenerateInvoicesRequest(
        class_id=students[0].class_id, student_ids=[s.id for s in students],
        fee_item_ids=[f.id for f in fees], billing_period_start=start,
        billing_period_end=start.replace(day=28), due_date=start + timedelta(days=7),
        send=send,
    ))
    await db.commit()
    return out


async def test_second_run_for_the_same_month_bills_nothing(db, test_tenant, test_admin, test_class):
    s = await _learner(db, test_tenant, test_class, "Tendai")
    tuition = await _fee(db, test_tenant, "Tuition", "3000")
    first = await _run(db, [s], [tuition])
    again = await _run(db, [s], [tuition])
    assert len(first) == 1 and len(again) == 0
    assert again.skipped_duplicates == 1
    march = await _run(db, [s], [tuition], start=date(2027, 3, 1))
    assert len(march) == 1


async def test_cancelled_invoice_frees_the_month(db, test_tenant, test_admin, test_class):
    s = await _learner(db, test_tenant, test_class, "Rudo")
    tuition = await _fee(db, test_tenant, "Tuition", "3000")
    [inv] = await _run(db, [s], [tuition])
    await svc.cancel_invoice(db, inv.id)
    await db.commit()
    assert len(await _run(db, [s], [tuition])) == 1


async def test_drafts_send_nothing(db, test_tenant, test_admin, test_class):
    s = await _learner(db, test_tenant, test_class, "Farai")
    tuition = await _fee(db, test_tenant, "Tuition", "3000")
    [inv] = await _run(db, [s], [tuition], send=False)
    assert inv.status == "DRAFT" and inv.sent_at is None


async def test_grade_amount_and_bursary_lines(db, test_tenant, test_admin, test_class):
    grade = GradeLevel(id=uuid.uuid4(), tenant_id=test_tenant.id, name="Grade 7", code="G7")
    db.add(grade)
    await db.flush()
    test_class.grade_level_id = grade.id
    await db.commit()
    s = await _learner(db, test_tenant, test_class, "Chipo")
    school = await _fee(db, test_tenant, "Tuition", "3000")
    await _fee(db, test_tenant, "Tuition", "3500", applies_to="GRADE",
               grade_level_id=grade.id, overrides_fee_item_id=school.id)
    db.add(BillingFeeAdjustment(id=uuid.uuid4(), tenant_id=test_tenant.id, name="Bursary",
                                kind="BURSARY", method="PERCENT", value=Decimal("40"),
                                scope="STUDENT", student_id=s.id))
    await db.commit()
    # Only the school-wide fee is chosen; the grade version replaces it.
    [inv] = await _run(db, [s], [school])
    lines = sorted((i.line_type, i.total_amount) for i in inv.items)
    assert lines == [("ADJUSTMENT", Decimal("-1400.00")), ("FEE", Decimal("3500.00"))]
    assert inv.total_amount == Decimal("2100.00")


async def test_optional_fee_only_for_opted_in(db, test_tenant, test_admin, test_class):
    a = await _learner(db, test_tenant, test_class, "Aftercare")
    b = await _learner(db, test_tenant, test_class, "Home")
    aftercare = await _fee(db, test_tenant, "Aftercare", "900", is_optional=True)
    tuition = await _fee(db, test_tenant, "Tuition", "3000")
    db.add(BillingFeeAssignment(id=uuid.uuid4(), tenant_id=test_tenant.id, student_id=a.id,
                                fee_item_id=aftercare.id, kind="OPT_IN"))
    await db.commit()
    invoices = {i.student_id: i for i in await _run(db, [a, b], [aftercare, tuition])}
    assert invoices[a.id].total_amount == Decimal("3900.00")
    assert invoices[b.id].total_amount == Decimal("3000.00")


async def test_sibling_discount_uses_the_family(db, test_tenant, test_admin, test_class):
    parent = User(id=uuid.uuid4(), tenant_id=test_tenant.id, email=f"p{uuid.uuid4().hex[:8]}@ex.com",
                  password_hash=hash_password("x-Long-pass-1"), first_name="P", last_name="M",
                  role=Role.PARENT.value, is_active=True)
    db.add(parent)
    older = await _learner(db, test_tenant, test_class, "Older", date(2015, 3, 1))
    younger = await _learner(db, test_tenant, test_class, "Younger", date(2018, 3, 1))
    for kid in (older, younger):
        db.add(ParentStudent(id=uuid.uuid4(), parent_id=parent.id, student_id=kid.id,
                             relationship_type="PARENT"))
    tuition = await _fee(db, test_tenant, "Tuition", "3000")
    db.add(BillingFeeAdjustment(id=uuid.uuid4(), tenant_id=test_tenant.id, name="Second child",
                                kind="SIBLING", method="PERCENT", value=Decimal("10"),
                                scope="ALL", sibling_position=2))
    await db.commit()
    # Only the younger child is billed in this run; the family still counts.
    [inv] = await _run(db, [younger], [tuition])
    assert inv.total_amount == Decimal("2700.00")
    [inv2] = await _run(db, [older], [tuition])
    assert inv2.total_amount == Decimal("3000.00")


async def test_items_carry_school_and_learner(db, test_tenant, test_admin, test_class):
    s = await _learner(db, test_tenant, test_class, "Kuda")
    tuition = await _fee(db, test_tenant, "Tuition", "3000")
    [inv] = await _run(db, [s], [tuition])
    item = (await db.execute(select(BillingInvoiceItem).where(
        BillingInvoiceItem.invoice_id == inv.id))).scalar_one()
    assert (item.tenant_id, item.student_id, item.period_key) == (test_tenant.id, s.id, "M2027-02")


class TestFeeValidation:
    async def test_class_scope_needs_a_class(self, db, test_tenant, test_admin):
        with pytest.raises(ValidationException):
            await svc.create_fee_item(db, FeeItemCreate(name="Outing", amount=Decimal("10"),
                                                        applies_to="CLASS"))

    async def test_dates_in_order(self, db, test_tenant, test_admin):
        with pytest.raises(ValidationException):
            await svc.create_fee_item(db, FeeItemCreate(
                name="Levy", amount=Decimal("10"),
                effective_from=date(2027, 3, 1), effective_to=date(2027, 2, 1)))

    async def test_no_override_loop(self, db, test_tenant, test_admin):
        a = await svc.create_fee_item(db, FeeItemCreate(name="A", amount=Decimal("1")))
        b = await svc.create_fee_item(db, FeeItemCreate(name="B", amount=Decimal("1"),
                                                        overrides_fee_item_id=a.id))
        with pytest.raises(ValidationException):
            await svc.update_fee_item(db, a.id, FeeItemUpdate(overrides_fee_item_id=b.id))

    async def test_weekly_frequency_accepted(self, db, test_tenant, test_admin):
        f = await svc.create_fee_item(db, FeeItemCreate(name="Daycare", amount=Decimal("650"),
                                                        frequency="WEEKLY"))
        assert f.frequency == "WEEKLY"
