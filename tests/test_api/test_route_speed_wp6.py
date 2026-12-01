"""WP6 (route hot spots) — query budgets and unchanged content.

Every page used to load its models' whole eager graph: one Student pulled
in its tenant, and the tenant pulled in *every* user, student, class,
subject and grade level of the school (plus their own eager relationships).
/students ran ~190 queries, the parent dashboard ~430.

For each route that was fixed this file pins:

* a query budget (statements counted by Server-Timing, warm request), a
  little above today's number, and that it does not grow with the number
  of students (no N+1);
* the content each role sees — same students, invoices, reports and
  classes as before, with teacher own-class and parent own-children
  scoping intact.
"""

from __future__ import annotations

import re
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.main import app
from app.middleware import subscription as sub_mw
from app.models import (
    AttendanceRecord,
    BillingInvoice,
    BillingInvoiceItem,
    BillingPayment,
    DailyReport,
    ParentStudent,
    SchoolClass,
    Student,
    TeacherClass,
    Tenant,
    User,
)
from app.models.report import ReportTemplate
from app.models.subscription import SubscriptionPlan, TenantSubscription
from app.models.user import Role
from app.services import audit_service
from app.utils.security import create_access_token, hash_password

_QUERIES = re.compile(r'desc="(\d+) queries')

# Budgets: today's warm count on the fixture school + 2.
# Before WP6 these routes ran 60-430 statements on the demo school.
BUDGET = {
    ("admin", "/attendance"): 12,
    ("teacher", "/attendance"): 12,
    ("admin", "/billing"): 22,
    ("admin", "/classes"): 12,
    ("teacher", "/classes"): 15,
    ("admin", "/dashboard"): 20,
    ("parent", "/dashboard"): 19,  # +2: term calendar + attendance concern (N-03)
    ("teacher", "/dashboard"): 19,
    ("admin", "/events"): 10,
    ("parent", "/events"): 7,
    ("teacher", "/events"): 10,
    ("admin", "/messages"): 6,
    ("parent", "/messages"): 7,
    ("teacher", "/messages"): 9,
    ("admin", "/reports"): 12,
    ("parent", "/reports"): 12,
    ("teacher", "/reports"): 12,
    ("admin", "/students"): 10,
    ("parent", "/students"): 7,
    ("teacher", "/students"): 13,
    ("admin", "/teachers"): 13,
}


def _user(tenant_id, first, last, role):
    return User(
        id=uuid.uuid4(), tenant_id=tenant_id,
        email=f"{first.lower()}-{uuid.uuid4().hex[:8]}@wp6.test",
        password_hash=hash_password("x"), first_name=first, last_name=last,
        role=role, is_active=True, language="en",
    )


def _student(tenant_id, first, last, class_id):
    return Student(
        id=uuid.uuid4(), tenant_id=tenant_id, first_name=first, last_name=last,
        class_id=class_id, is_active=True,
    )


@pytest_asyncio.fixture
async def school(db: AsyncSession, test_tenant: Tenant):
    """Two classes (Lions: teacher Tess, Tigers: teacher Tom), a parent with
    one child in each class, another family, reports, invoices, a payment
    and today's attendance."""
    tid = test_tenant.id
    test_tenant.settings = {
        **(test_tenant.settings or {}),
        "features": {
            **((test_tenant.settings or {}).get("features") or {}),
            "billing": True, "daily_reports": True, "messaging": True,
        },
        "billing_currency": "USD",
    }
    plan = SubscriptionPlan(
        id=uuid.uuid4(), name=f"WP6 plan {uuid.uuid4().hex[:6]}",
        price_monthly=Decimal("10.00"), trial_days=30, is_active=False,
        features={"billing": True, "messaging": True, "attendance_tracking": True,
                  "daily_reports": True},
    )
    db.add(plan)
    await db.flush()
    sub = TenantSubscription(
        id=uuid.uuid4(), tenant_id=tid, plan_id=plan.id, status="ACTIVE",
        current_period_start=date.today(),
        current_period_end=date.today() + timedelta(days=30),
    )
    lions = SchoolClass(id=uuid.uuid4(), tenant_id=tid, name="Lions WP6", is_active=True,
                        grade_level="Grade 1")
    tigers = SchoolClass(id=uuid.uuid4(), tenant_id=tid, name="Tigers WP6", is_active=True,
                         grade_level="Grade 2")
    admin = _user(tid, "Ada", "Admin", Role.SCHOOL_ADMIN.value)
    tess = _user(tid, "Tess", "Lions", Role.TEACHER.value)
    tom = _user(tid, "Tom", "Tigers", Role.TEACHER.value)
    parent = _user(tid, "Pam", "Parent", Role.PARENT.value)
    other_parent = _user(tid, "Otto", "Other", Role.PARENT.value)
    db.add_all([sub, lions, tigers, admin, tess, tom, parent, other_parent])
    await db.flush()
    db.add_all([
        TeacherClass(id=uuid.uuid4(), teacher_id=tess.id, class_id=lions.id, is_primary=True),
        TeacherClass(id=uuid.uuid4(), teacher_id=tom.id, class_id=tigers.id, is_primary=True),
    ])
    leo = _student(tid, "Leo", "Parentkid", lions.id)       # parent's child, Lions
    tia = _student(tid, "Tia", "Parentkid", tigers.id)      # parent's child, Tigers
    lara = _student(tid, "Lara", "Lionsonly", lions.id)     # other family, Lions
    toby = _student(tid, "Toby", "Tigersonly", tigers.id)   # other family, Tigers
    db.add_all([leo, tia, lara, toby])
    await db.flush()
    db.add_all([
        ParentStudent(id=uuid.uuid4(), parent_id=parent.id, student_id=leo.id,
                      relationship_type="PARENT", is_primary=True),
        ParentStudent(id=uuid.uuid4(), parent_id=parent.id, student_id=tia.id,
                      relationship_type="PARENT", is_primary=True),
        ParentStudent(id=uuid.uuid4(), parent_id=other_parent.id, student_id=lara.id,
                      relationship_type="PARENT", is_primary=True),
        ParentStudent(id=uuid.uuid4(), parent_id=other_parent.id, student_id=toby.id,
                      relationship_type="PARENT", is_primary=True),
    ])
    template = ReportTemplate(
        id=uuid.uuid4(), tenant_id=tid, name="WP6 Term Report",
        report_type="REPORT_CARD", frequency="TERMLY", sections=[], is_active=True,
    )
    db.add(template)
    await db.flush()
    now = datetime.now(timezone.utc)
    for s, cls, status in ((leo, lions, "FINALIZED"), (lara, lions, "DRAFT"),
                           (toby, tigers, "FINALIZED")):
        db.add(DailyReport(
            id=uuid.uuid4(), tenant_id=tid, student_id=s.id, class_id=cls.id,
            template_id=template.id, report_date=date.today() - timedelta(days=2),
            report_data={"sections": {}}, status=status,
            finalized_at=now if status == "FINALIZED" else None, created_by=admin.id,
        ))

    def _invoice(student, status, desc):
        inv = BillingInvoice(
            id=uuid.uuid4(), tenant_id=tid, student_id=student.id,
            invoice_number=f"INV-WP6-{uuid.uuid4().hex[:5]}",
            billing_period_start=date.today() - timedelta(days=30),
            billing_period_end=date.today(), due_date=date.today() - timedelta(days=5),
            subtotal=Decimal("100.00"), total_amount=Decimal("100.00"),
            amount_paid=Decimal("0.00"), balance=Decimal("100.00"),
            status=status, created_by=admin.id,
        )
        item = BillingInvoiceItem(
            id=uuid.uuid4(), invoice_id=inv.id, description=desc, quantity=1,
            unit_amount=Decimal("100.00"), total_amount=Decimal("100.00"),
        )
        return inv, item

    inv_leo, item_leo = _invoice(leo, "OVERDUE", "Leo tuition WP6")
    inv_toby, item_toby = _invoice(toby, "SENT", "Toby tuition WP6")
    db.add_all([inv_leo, inv_toby])
    await db.flush()
    db.add_all([item_leo, item_toby])
    pay = BillingPayment(
        id=uuid.uuid4(), tenant_id=tid, invoice_id=inv_toby.id, student_id=toby.id,
        amount=Decimal("10.00"), payment_method="CASH", payment_date=date.today(),
        recorded_by=admin.id,
    )
    db.add(pay)
    db.add_all([
        AttendanceRecord(id=uuid.uuid4(), tenant_id=tid, student_id=leo.id, class_id=lions.id,
                         date=date.today(), status="PRESENT", recorded_by=tess.id),
        AttendanceRecord(id=uuid.uuid4(), tenant_id=tid, student_id=lara.id, class_id=lions.id,
                         date=date.today(), status="ABSENT", recorded_by=tess.id),
    ])
    await db.commit()
    sub_mw.invalidate_subscription_cache()
    data = {
        "tenant": test_tenant, "lions": lions, "tigers": tigers,
        "admin": admin, "teacher": tess, "other_teacher": tom,
        "parent": parent, "other_parent": other_parent,
        "leo": leo, "tia": tia, "lara": lara, "toby": toby,
        "inv_leo": inv_leo, "inv_toby": inv_toby, "payment": pay,
    }
    try:
        yield data
    finally:
        sub_mw.invalidate_subscription_cache()
        audit_service.invalidate_config_cache()
        await db.rollback()
        # Tenant teardown (conftest) cascades the rest.
        # F-20: platform invoices no longer cascade from the subscription.
        from sqlalchemy import delete as _sa_delete
        from app.models.subscription import PlatformInvoice as _PlatformInvoice
        await db.execute(_sa_delete(_PlatformInvoice).where(_PlatformInvoice.subscription_id == sub.id))
        await db.execute(delete(TenantSubscription).where(TenantSubscription.id == sub.id))
        await db.execute(delete(SubscriptionPlan).where(SubscriptionPlan.id == plan.id))
        await db.commit()


def _role_user(school, role: str) -> User:
    return {"admin": school["admin"], "teacher": school["teacher"], "parent": school["parent"]}[role]


async def _get(school, role: str, path: str, *, warm: bool = True) -> tuple[httpx.Response, int]:
    """GET ``path`` as ``role``; returns (response, statements run before the
    response started, from Server-Timing). A first request warms the
    per-process caches (subscription verdict, audit config)."""
    user = _role_user(school, role)
    token = create_access_token(user.id, user.tenant_id, user.role, f"{user.first_name} {user.last_name}")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        cookies={"access_token": token},
    ) as client:
        if warm:
            await client.get(path)
        resp = await client.get(path)
    m = _QUERIES.search(resp.headers.get("server-timing", ""))
    assert m, resp.headers.get("server-timing")
    return resp, int(m.group(1))


# ---------------------------------------------------------------------------
# Query budgets
# ---------------------------------------------------------------------------


class TestQueryBudgets:
    @pytest.mark.parametrize("role,path", sorted(BUDGET))
    async def test_route_within_budget(self, school, role: str, path: str):
        resp, queries = await _get(school, role, path)
        assert resp.status_code == 200, (role, path, resp.status_code)
        assert queries <= BUDGET[(role, path)], (
            f"{role} {path}: {queries} queries > budget {BUDGET[(role, path)]}"
        )

    @pytest.mark.parametrize("role,path", [
        ("admin", "/students"), ("teacher", "/students"), ("admin", "/attendance"),
        ("teacher", "/attendance"), ("admin", "/reports"), ("admin", "/dashboard"),
        ("teacher", "/dashboard"), ("admin", "/billing"), ("parent", "/dashboard"),
    ])
    async def test_queries_do_not_grow_with_students(
        self, db: AsyncSession, school, role: str, path: str,
    ):
        _, before = await _get(school, role, path)
        tid, lions = school["tenant"].id, school["lions"]
        extra = [_student(tid, f"Extra{i}", "Pupil", lions.id) for i in range(6)]
        db.add_all(extra)
        await db.flush()
        for s in extra:
            db.add(AttendanceRecord(id=uuid.uuid4(), tenant_id=tid, student_id=s.id,
                                    class_id=lions.id, date=date.today(), status="PRESENT",
                                    recorded_by=school["teacher"].id))
            db.add(ParentStudent(id=uuid.uuid4(), parent_id=school["other_parent"].id,
                                 student_id=s.id, relationship_type="PARENT", is_primary=False))
        await db.commit()
        _, after = await _get(school, role, path)
        assert after <= before, f"{role} {path}: {before} -> {after} queries with 6 more students"


# ---------------------------------------------------------------------------
# Same content, same scoping
# ---------------------------------------------------------------------------


def _names(*students) -> list[str]:
    return [f"{s.first_name}" for s in students]


class TestStudentsPage:
    async def test_admin_sees_every_student_and_class(self, school):
        resp, _ = await _get(school, "admin", "/students", warm=False)
        html = resp.text
        for s in (school["leo"], school["tia"], school["lara"], school["toby"]):
            assert s.first_name in html and s.last_name in html
        # class column + filter dropdown
        assert "Lions WP6" in html and "Tigers WP6" in html
        assert str(school["lions"].id) in html and str(school["tigers"].id) in html

    async def test_teacher_sees_only_own_class(self, school):
        html = (await _get(school, "teacher", "/students", warm=False))[0].text
        assert "Leo" in html and "Lara" in html
        assert "Tia" not in html and "Toby" not in html

    async def test_parent_sees_only_own_children(self, school):
        html = (await _get(school, "parent", "/students", warm=False))[0].text
        assert "Leo" in html and "Tia" in html
        assert "Lara" not in html and "Toby" not in html
        assert "Lions WP6" in html and "Tigers WP6" in html  # each child's class


class TestDashboards:
    async def test_admin_dashboard_class_rows(self, school):
        html = (await _get(school, "admin", "/dashboard", warm=False))[0].text
        assert "Lions WP6" in html and "Tigers WP6" in html

    async def test_teacher_dashboard_shows_own_class(self, school):
        html = (await _get(school, "teacher", "/dashboard", warm=False))[0].text
        assert "Lions WP6" in html
        assert "Tigers WP6" not in html

    async def test_parent_dashboard_own_children_and_invoice(self, school):
        html = (await _get(school, "parent", "/dashboard", warm=False))[0].text
        assert "Leo" in html and "Tia" in html
        assert "Lara" not in html and "Toby" not in html
        # Overdue invoice card leads with the fee description.
        assert "Leo tuition WP6" in html
        assert "Toby tuition WP6" not in html
        assert school["inv_toby"].invoice_number not in html


class TestBillingPage:
    async def test_recent_invoices_and_payments(self, school):
        html = (await _get(school, "admin", "/billing", warm=False))[0].text
        assert school["inv_leo"].invoice_number in html
        assert school["inv_toby"].invoice_number in html
        assert "Leo Parentkid" in html and "Toby Tigersonly" in html
        # The payment row shows the payer's name and its invoice number.
        assert html.count(school["inv_toby"].invoice_number) >= 2


class TestAttendancePage:
    async def test_admin_picks_from_all_classes(self, school):
        html = (await _get(school, "admin", "/attendance", warm=False))[0].text
        assert "Lions WP6" in html and "Tigers WP6" in html

    async def test_teacher_gets_own_class_roster(self, school):
        resp, _ = await _get(school, "teacher", "/attendance", warm=False)
        html = resp.text
        assert "Lions WP6" in html and "Tigers WP6" not in html
        assert "Leo Parentkid" in html and "Lara Lionsonly" in html
        assert "Toby" not in html and "Tia" not in html


class TestReportsPage:
    async def test_admin_sees_all_reports(self, school):
        html = (await _get(school, "admin", "/reports", warm=False))[0].text
        for n in ("Leo Parentkid", "Lara Lionsonly", "Toby Tigersonly"):
            assert n in html
        assert "WP6 Term Report" in html
        assert "Lions WP6" in html and "Tigers WP6" in html

    async def test_teacher_sees_own_class_reports(self, school):
        html = (await _get(school, "teacher", "/reports", warm=False))[0].text
        assert "Leo Parentkid" in html and "Lara Lionsonly" in html
        assert "Toby Tigersonly" not in html

    async def test_parent_sees_own_childs_published_report(self, school):
        html = (await _get(school, "parent", f"/reports?child_id={school['leo'].id}", warm=False))[0].text
        assert "WP6 Term Report" in html
        assert "Lara" not in html and "Toby" not in html


class TestEventsPage:
    async def test_class_picker_lists_classes(self, school):
        html = (await _get(school, "admin", "/events", warm=False))[0].text
        assert "Lions WP6" in html and "Tigers WP6" in html


class TestTeacherNavbar:
    async def test_class_switcher_lists_only_own_classes(self, db: AsyncSession, school):
        # Give Tess a second class so the switcher renders.
        db.add(TeacherClass(id=uuid.uuid4(), teacher_id=school["teacher"].id,
                            class_id=school["tigers"].id, is_primary=False))
        await db.commit()
        html = (await _get(school, "teacher", "/messages", warm=False))[0].text
        assert "Lions WP6" in html and "Tigers WP6" in html
        assert "Grade 1" in html and "Grade 2" in html
