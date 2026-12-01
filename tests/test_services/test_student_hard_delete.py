"""Hard student deletion — 2026-10-09.

School admin's "Delete Student" is a full purge:
- The student row is physically deleted (not soft-flagged).
- Every ON DELETE CASCADE child goes with it — attendance, reports,
  parent_students, invitations, photo/doc share recipients.
- F-20 (2026-12-02): invoices and payments are never purged. A student
  with any is refused (409) and must be set Inactive instead.
- Orphan parents (parents whose only child at this tenant was this
  one) are ALSO hard-deleted so their email + phone drop out of the
  UNIQUE index and can be reused immediately on the same tenant.
- Parents with a sibling still enrolled are left alone.
- The preview method returns truthful counts so the confirmation UI
  can show the admin exactly what will happen.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    AttendanceRecord,
    BillingInvoice,
    DailyReport,
    ParentInvitation,
    ReportTemplate,
    SchoolClass,
    Student,
    Tenant,
    User,
)
from app.models.invitation import InvitationStatus
from app.models.student import ParentStudent
from app.models.user import Role
from app.services.student_service import get_student_service
from app.utils.security import hash_password


@pytest_asyncio.fixture
async def rich_family(
    db: AsyncSession, test_tenant: Tenant, test_class: SchoolClass, test_admin: User,
):
    """A student + a solo parent (one child only) + attendance + reports
    + invoice + a pending invitation. Returns everything so tests can
    reach each piece after the deletion."""
    student = Student(
        id=uuid.uuid4(), tenant_id=test_tenant.id,
        first_name="Hard", last_name="Delete",
        class_id=test_class.id, is_active=True,
    )
    parent = User(
        id=uuid.uuid4(), tenant_id=test_tenant.id,
        email=f"solo-{uuid.uuid4().hex[:6]}@example.com",
        password_hash=hash_password("x"),
        first_name="Solo", last_name="Parent",
        phone="+263770001111",
        role=Role.PARENT.value, is_active=True,
    )
    db.add_all([student, parent])
    await db.flush()

    db.add(ParentStudent(
        id=uuid.uuid4(), parent_id=parent.id, student_id=student.id,
        relationship_type="PARENT", is_primary=True,
    ))

    # Attendance
    today = date.today()
    for i in range(3):
        db.add(AttendanceRecord(
            id=uuid.uuid4(), tenant_id=test_tenant.id,
            student_id=student.id, class_id=test_class.id,
            date=today - timedelta(days=i),
            status="PRESENT", recorded_by=test_admin.id,
        ))

    # Report (needs a template)
    tmpl = ReportTemplate(
        id=uuid.uuid4(), tenant_id=test_tenant.id,
        name="Report", report_type="DAILY_ACTIVITY",
        frequency="DAILY", applies_to_grade_level="",
        sections=[], display_order=0, is_active=True,
    )
    db.add(tmpl)
    await db.flush()
    db.add(DailyReport(
        id=uuid.uuid4(), tenant_id=test_tenant.id,
        student_id=student.id, class_id=test_class.id,
        template_id=tmpl.id, report_date=today,
        report_data={}, status="DRAFT",
        created_by=test_admin.id,
    ))

    # No invoice: a student with financial records can't be purged (F-20,
    # see TestFinancialRecordsKept).

    # Pending invitation for the same student
    db.add(ParentInvitation(
        id=uuid.uuid4(), tenant_id=test_tenant.id, student_id=student.id,
        email="newparent@example.com",
        first_name="N", last_name="P",
        invitation_code="HDTEST01",
        status=InvitationStatus.PENDING.value,
        created_by=test_admin.id,
        expires_at=__import__("datetime").datetime.now(__import__("datetime").timezone.utc),
    ))

    await db.commit()
    return {
        "student": student,
        "parent": parent,
        "parent_email": parent.email,
        "parent_phone": parent.phone,
    }


@pytest_asyncio.fixture
async def two_sibling_family(
    db: AsyncSession, test_tenant: Tenant, test_class: SchoolClass,
):
    """A parent with TWO children on the tenant. Deleting one child
    should NOT touch the parent — the sibling is still enrolled."""
    parent = User(
        id=uuid.uuid4(), tenant_id=test_tenant.id,
        email=f"twin-{uuid.uuid4().hex[:6]}@example.com",
        password_hash=hash_password("x"),
        first_name="Twin", last_name="Parent",
        role=Role.PARENT.value, is_active=True,
    )
    child_a = Student(
        id=uuid.uuid4(), tenant_id=test_tenant.id,
        first_name="Elder", last_name="Twin",
        class_id=test_class.id, is_active=True,
    )
    child_b = Student(
        id=uuid.uuid4(), tenant_id=test_tenant.id,
        first_name="Younger", last_name="Twin",
        class_id=test_class.id, is_active=True,
    )
    db.add_all([parent, child_a, child_b])
    await db.flush()
    db.add_all([
        ParentStudent(id=uuid.uuid4(), parent_id=parent.id, student_id=child_a.id,
                      relationship_type="PARENT", is_primary=True),
        ParentStudent(id=uuid.uuid4(), parent_id=parent.id, student_id=child_b.id,
                      relationship_type="PARENT", is_primary=False),
    ])
    await db.commit()
    return {"parent": parent, "child_a": child_a, "child_b": child_b}


# ---------------------------------------------------------------------------
# Preview — reads nothing is destroyed
# ---------------------------------------------------------------------------

class TestPreview:
    @pytest.mark.asyncio
    async def test_counts_are_truthful(
        self, db: AsyncSession, rich_family,
    ):
        preview = await get_student_service().preview_student_deletion(
            db, rich_family["student"].id,
        )
        counts = preview["counts"]
        assert counts["attendance_records"] == 3
        assert counts["reports"] == 1
        assert counts["invoices"] == 0
        assert preview["blocked_reason"] is None
        assert counts["pending_invitations"] == 1
        # Solo parent will be removed; nobody is kept
        assert counts["parents_removed"] == 1
        assert counts["parents_kept"] == 0
        assert len(preview["parents_to_remove"]) == 1
        assert preview["parents_to_remove"][0]["email"] == rich_family["parent_email"]

    @pytest.mark.asyncio
    async def test_sibling_parent_is_kept(
        self, db: AsyncSession, two_sibling_family,
    ):
        preview = await get_student_service().preview_student_deletion(
            db, two_sibling_family["child_a"].id,
        )
        counts = preview["counts"]
        assert counts["parents_removed"] == 0
        assert counts["parents_kept"] == 1
        kept = preview["parents_kept"][0]
        assert kept["other_children"] == 1  # Younger twin still enrolled

    @pytest.mark.asyncio
    async def test_preview_does_not_mutate(
        self, db: AsyncSession, rich_family,
    ):
        """Preview is read-only — nothing should be deleted or flagged."""
        sid = rich_family["student"].id
        await get_student_service().preview_student_deletion(db, sid)
        still_there = (await db.execute(
            select(func.count(Student.id)).where(Student.id == sid)
        )).scalar()
        assert still_there == 1


# ---------------------------------------------------------------------------
# Hard delete — everything goes
# ---------------------------------------------------------------------------

class TestHardDelete:
    @pytest.mark.asyncio
    async def test_student_row_physically_gone(
        self, db: AsyncSession, rich_family,
    ):
        sid = rich_family["student"].id
        await get_student_service().hard_delete_student(db, sid)
        await db.commit()
        cnt = (await db.execute(
            select(func.count(Student.id)).where(Student.id == sid)
        )).scalar()
        assert cnt == 0

    @pytest.mark.asyncio
    async def test_cascades_remove_related_rows(
        self, db: AsyncSession, rich_family,
    ):
        sid = rich_family["student"].id
        await get_student_service().hard_delete_student(db, sid)
        await db.commit()

        attendance = (await db.execute(
            select(func.count(AttendanceRecord.id))
            .where(AttendanceRecord.student_id == sid)
        )).scalar()
        reports = (await db.execute(
            select(func.count(DailyReport.id))
            .where(DailyReport.student_id == sid)
        )).scalar()
        invoices = (await db.execute(
            select(func.count(BillingInvoice.id))
            .where(BillingInvoice.student_id == sid)
        )).scalar()
        invites = (await db.execute(
            select(func.count(ParentInvitation.id))
            .where(ParentInvitation.student_id == sid)
        )).scalar()
        joins = (await db.execute(
            select(func.count(ParentStudent.id))
            .where(ParentStudent.student_id == sid)
        )).scalar()

        assert attendance == 0
        assert reports == 0
        assert invoices == 0
        assert invites == 0
        assert joins == 0

    @pytest.mark.asyncio
    async def test_orphan_parent_hard_deleted_so_email_reusable(
        self, db: AsyncSession, test_tenant: Tenant, rich_family,
    ):
        """The whole point: the parent's email and phone must become
        reusable immediately on the same tenant."""
        parent_email = rich_family["parent_email"]
        parent_phone = rich_family["parent_phone"]

        await get_student_service().hard_delete_student(
            db, rich_family["student"].id,
        )
        await db.commit()

        # Parent User row is gone.
        remaining = (await db.execute(
            select(func.count(User.id)).where(
                User.tenant_id == test_tenant.id,
                User.email == parent_email,
            )
        )).scalar()
        assert remaining == 0

        # Email can be used NOW to create a brand new user — no stale
        # UNIQUE conflict, no soft-deleted tombstone to work around.
        fresh_parent = User(
            id=uuid.uuid4(), tenant_id=test_tenant.id,
            email=parent_email,          # same email
            phone=parent_phone,          # same phone
            password_hash=hash_password("fresh"),
            first_name="Fresh", last_name="Signup",
            role=Role.PARENT.value, is_active=True,
        )
        db.add(fresh_parent)
        await db.commit()  # must not raise IntegrityError

    @pytest.mark.asyncio
    async def test_sibling_parent_is_not_deleted(
        self, db: AsyncSession, two_sibling_family,
    ):
        """Only the deleted child's parent_students row is removed; the
        parent User + the sibling child both stay."""
        parent_id = two_sibling_family["parent"].id
        sibling_id = two_sibling_family["child_b"].id

        await get_student_service().hard_delete_student(
            db, two_sibling_family["child_a"].id,
        )
        await db.commit()

        # Parent still alive
        p = await db.get(User, parent_id)
        assert p is not None
        # Sibling still enrolled
        s = await db.get(Student, sibling_id)
        assert s is not None
        # And still linked
        link_count = (await db.execute(
            select(func.count(ParentStudent.id)).where(
                ParentStudent.parent_id == parent_id,
                ParentStudent.student_id == sibling_id,
            )
        )).scalar()
        assert link_count == 1

    @pytest.mark.asyncio
    async def test_summary_reports_parents_removed(
        self, db: AsyncSession, rich_family,
    ):
        summary = await get_student_service().hard_delete_student(
            db, rich_family["student"].id,
        )
        await db.commit()
        assert summary["parents_removed"] == 1
        assert "Hard Delete" in summary["student_name"]


# ---------------------------------------------------------------------------
# F-20: financial records never vanish with a student
# ---------------------------------------------------------------------------

@pytest_asyncio.fixture
async def billed_student(
    db: AsyncSession, test_tenant: Tenant, test_class: SchoolClass, test_admin: User,
):
    """A student with one invoice and one payment against it."""
    from app.models import BillingPayment

    today = date.today()
    student = Student(
        id=uuid.uuid4(), tenant_id=test_tenant.id,
        first_name="Billed", last_name="Learner",
        class_id=test_class.id, is_active=True,
    )
    db.add(student)
    await db.flush()
    invoice = BillingInvoice(
        id=uuid.uuid4(), tenant_id=test_tenant.id, student_id=student.id,
        invoice_number=f"INV-HD-{uuid.uuid4().hex[:6]}",
        billing_period_start=today, billing_period_end=today,
        due_date=today, subtotal=Decimal("50"), total_amount=Decimal("50"),
        amount_paid=Decimal("20"), balance=Decimal("30"),
        status="PARTIALLY_PAID", created_by=test_admin.id,
    )
    db.add(invoice)
    await db.flush()
    payment = BillingPayment(
        id=uuid.uuid4(), tenant_id=test_tenant.id, invoice_id=invoice.id,
        student_id=student.id, amount=Decimal("20"), payment_method="CASH",
        payment_date=today, recorded_by=test_admin.id,
    )
    db.add(payment)
    await db.commit()
    return {"student": student, "invoice": invoice, "payment": payment}


class TestFinancialRecordsKept:
    @pytest.mark.asyncio
    async def test_preview_says_blocked(self, db: AsyncSession, billed_student):
        preview = await get_student_service().preview_student_deletion(
            db, billed_student["student"].id,
        )
        assert preview["counts"]["invoices"] == 1
        assert preview["counts"]["payments"] == 1
        assert "1 invoice and 1 payment" in preview["blocked_reason"]
        assert "Inactive" in preview["blocked_reason"]

    @pytest.mark.asyncio
    async def test_hard_delete_refused_and_nothing_removed(
        self, db: AsyncSession, billed_student,
    ):
        from app.exceptions import ConflictException
        from app.models import BillingPayment

        sid = billed_student["student"].id
        iid, pid = billed_student["invoice"].id, billed_student["payment"].id
        with pytest.raises(ConflictException):
            await get_student_service().hard_delete_student(db, sid)
        await db.rollback()
        db.expunge_all()

        assert await db.get(Student, sid) is not None
        assert await db.get(BillingInvoice, iid) is not None
        assert await db.get(BillingPayment, pid) is not None

    @pytest.mark.asyncio
    async def test_soft_deleted_invoice_still_blocks(self, db: AsyncSession, billed_student):
        """The FK still points at the student, so a soft-deleted invoice
        counts too."""
        from datetime import datetime, timezone

        from app.exceptions import ConflictException

        inv = await db.get(BillingInvoice, billed_student["invoice"].id)
        inv.deleted_at = datetime.now(timezone.utc)
        await db.commit()
        with pytest.raises(ConflictException):
            await get_student_service().hard_delete_student(db, billed_student["student"].id)
        await db.rollback()

    @pytest.mark.asyncio
    async def test_database_refuses_direct_student_delete(
        self, db: AsyncSession, billed_student,
    ):
        """Even code that skips the service can't take the invoices with it."""
        from sqlalchemy import delete
        from sqlalchemy.exc import IntegrityError

        with pytest.raises(IntegrityError):
            await db.execute(delete(Student).where(Student.id == billed_student["student"].id))
        await db.rollback()

    @pytest.mark.asyncio
    async def test_database_refuses_direct_invoice_delete(
        self, db: AsyncSession, billed_student,
    ):
        """Payments don't cascade from their invoice any more."""
        from sqlalchemy import delete
        from sqlalchemy.exc import IntegrityError

        with pytest.raises(IntegrityError):
            await db.execute(
                delete(BillingInvoice).where(BillingInvoice.id == billed_student["invoice"].id)
            )
        await db.rollback()

    @pytest.mark.asyncio
    async def test_fk_rules_in_database(self, db: AsyncSession):
        from sqlalchemy import text

        rows = dict((await db.execute(text(
            "SELECT conname, confdeltype::text FROM pg_constraint WHERE conname = ANY(:names)"
        ), {"names": [
            "billing_invoices_student_id_fkey", "billing_invoices_created_by_fkey",
            "billing_payments_invoice_id_fkey", "billing_payments_student_id_fkey",
            "billing_payments_recorded_by_fkey", "platform_invoices_subscription_id_fkey",
        ]})).all())
        assert len(rows) == 6
        # 'a' = NO ACTION
        assert set(rows.values()) == {"a"}, rows

    @pytest.mark.asyncio
    async def test_whole_school_purge_still_works(self, db: AsyncSession):
        """NO ACTION (not RESTRICT): one DELETE FROM tenants still removes a
        school's students, invoices and payments together."""
        from sqlalchemy import delete

        from app.models import BillingPayment

        tid = uuid.uuid4()
        db.add(Tenant(id=tid, name="Purge Me", slug=f"purge-{tid.hex[:8]}",
                      email=f"p@{tid.hex[:8]}.test", education_type="PRIMARY_SCHOOL",
                      settings={}, is_active=True, onboarding_completed=True))
        await db.flush()
        admin = User(id=uuid.uuid4(), tenant_id=tid, email=f"a-{tid.hex[:6]}@x.test",
                     password_hash="x", first_name="A", last_name="B",
                     role=Role.SCHOOL_ADMIN.value, is_active=True)
        student = Student(id=uuid.uuid4(), tenant_id=tid, first_name="S", last_name="T",
                          is_active=True)
        db.add_all([admin, student])
        await db.flush()
        today = date.today()
        inv = BillingInvoice(
            id=uuid.uuid4(), tenant_id=tid, student_id=student.id,
            invoice_number="INV-P-1", billing_period_start=today,
            billing_period_end=today, due_date=today, subtotal=Decimal("1"),
            total_amount=Decimal("1"), amount_paid=Decimal("1"), balance=Decimal("0"),
            status="PAID", created_by=admin.id,
        )
        db.add(inv)
        await db.flush()
        payment_id = uuid.uuid4()
        db.add(BillingPayment(
            id=payment_id, tenant_id=tid, invoice_id=inv.id, student_id=student.id,
            amount=Decimal("1"), payment_method="CASH", payment_date=today,
            recorded_by=admin.id,
        ))
        await db.commit()

        await db.execute(delete(Tenant).where(Tenant.id == tid))
        await db.commit()
        db.expunge_all()
        assert await db.get(BillingInvoice, inv.id) is None
        assert await db.get(BillingPayment, payment_id) is None
