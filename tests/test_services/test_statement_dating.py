"""Statement dating and ordering (parent UX §5.5, owner option A).

A fee charge is dated by the invoice's issue date (``sent_at``, else
``created_at``) in the tenant's timezone; payments keep ``payment_date``;
on the same day a charge sorts before a payment. A parent's ledger leaves
out payments on invoices they can't see (draft / cancelled), so the
ledger's last balance equals ``get_student_balance`` and
``get_children_balances``. Same ordering for staff and the API.
"""

from __future__ import annotations

import contextlib
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import NotFoundException
from app.models import BillingInvoice, BillingPayment, ParentStudent, SchoolClass, Student, Tenant
from app.models.user import Role, User
from app.services.billing_service import (
    _statement_rows,
    _statement_tz,
    get_billing_service,
    statement_charge_date,
)
from app.utils.security import hash_password
from app.utils.tenant_context import _current_user_id, _current_user_role, _tenant_id
from app.web._parent_context import balance_money

HARARE = ZoneInfo("Africa/Harare")


def utc(*args) -> datetime:
    return datetime(*args, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Pure ordering function
# ---------------------------------------------------------------------------


def _inv(number, total, sent_at=None, created_at=None, due=date(2026, 12, 31)):
    return SimpleNamespace(
        id=uuid.uuid4(), invoice_number=number, total_amount=Decimal(total),
        sent_at=sent_at, created_at=created_at, due_date=due,
    )


def _pay(amount, on, invoice_id=None):
    return SimpleNamespace(
        id=uuid.uuid4(), amount=Decimal(amount), payment_date=on,
        payment_method="BANK_TRANSFER", reference_number=None, invoice_id=invoice_id,
    )


class TestChargeDate:
    def test_sent_at_in_tenant_timezone(self):
        # 23:30 Harare on 10 Mar is 21:30 UTC — still 10 Mar locally.
        inv = _inv("A", "1", sent_at=utc(2026, 3, 10, 21, 30), created_at=utc(2026, 11, 19, 19, 8))
        assert statement_charge_date(inv, HARARE) == date(2026, 3, 10)
        # 22:30 UTC is already the next day in Harare.
        inv = _inv("B", "1", sent_at=utc(2026, 3, 10, 22, 30))
        assert statement_charge_date(inv, HARARE) == date(2026, 3, 11)

    def test_falls_back_to_created_at_local(self):
        inv = _inv("C", "1", sent_at=None, created_at=utc(2026, 1, 28, 22, 0))
        assert statement_charge_date(inv, HARARE) == date(2026, 1, 29)

    def test_naive_timestamp_is_utc(self):
        inv = _inv("D", "1", sent_at=datetime(2026, 1, 28, 22, 0))
        assert statement_charge_date(inv, HARARE) == date(2026, 1, 29)

    def test_tenant_timezone_resolution(self):
        assert _statement_tz(SimpleNamespace(settings={"timezone": "Africa/Harare"})).key == "Africa/Harare"
        assert _statement_tz(SimpleNamespace(settings={})).key == "Africa/Johannesburg"
        assert _statement_tz(None).key == "Africa/Johannesburg"
        assert _statement_tz(SimpleNamespace(settings={"timezone": "Not/AZone"})).key == "UTC"


class TestOrdering:
    def test_backfilled_invoices_never_go_negative(self):
        """The Tatenda case: invoices created later (back-fill) but sent
        before each payment."""
        late = utc(2026, 11, 19, 19, 8)
        invs = [
            _inv("I1", "1100", sent_at=utc(2026, 1, 28, 22), created_at=late),
            _inv("I2", "1100", sent_at=utc(2026, 4, 27, 22), created_at=late),
            _inv("I3", "1100", sent_at=utc(2026, 7, 28, 22), created_at=late),
        ]
        pays = [_pay("1100", date(2026, m, 23)) for m in (2, 5, 8)]
        rows = _statement_rows(invs, pays, HARARE)
        assert [r.type for r in rows] == ["INVOICE", "PAYMENT"] * 3
        assert [r.date for r in rows][0] == date(2026, 1, 29)
        assert all(r.running_balance >= 0 for r in rows)
        assert rows[-1].running_balance == Decimal("0")

    def test_same_day_charge_before_payment(self):
        inv = _inv("I", "100", sent_at=utc(2026, 3, 1, 8))
        rows = _statement_rows([inv], [_pay("100", date(2026, 3, 1))], HARARE)
        assert [r.type for r in rows] == ["INVOICE", "PAYMENT"]
        assert [r.running_balance for r in rows] == [Decimal("100"), Decimal("0")]

    def test_real_prepayment_is_credit(self):
        inv = _inv("I", "1000", sent_at=utc(2026, 3, 1, 8))
        rows = _statement_rows([inv], [_pay("1500", date(2026, 2, 20))], HARARE)
        assert [r.type for r in rows] == ["PAYMENT", "INVOICE"]
        assert [r.running_balance for r in rows] == [Decimal("-1500"), Decimal("-500")]
        assert balance_money(rows[0].running_balance, "USD") == "$1,500.00 in credit"
        assert balance_money(rows[-1].running_balance, "USD") == "$500.00 in credit"


class TestBalanceWording:
    def test_never_a_minus_sign(self):
        assert balance_money(Decimal("-500"), "USD") == "$500.00 in credit"
        assert balance_money(Decimal("2300"), "USD") == "$2,300.00"
        assert balance_money(Decimal("0"), "USD") == "$0.00"
        assert "-" not in balance_money(Decimal("-0.01"), "USD")


# ---------------------------------------------------------------------------
# Service (DB) — parent and staff ledgers
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def as_user(user: User):
    t_id = _current_user_id.set(user.id)
    t_role = _current_user_role.set(user.role)
    try:
        yield
    finally:
        _current_user_id.reset(t_id)
        _current_user_role.reset(t_role)


def _user(tid, role, name):
    return User(
        id=uuid.uuid4(), tenant_id=tid, email=f"{name}-{uuid.uuid4().hex[:8]}@stmt.test",
        password_hash=hash_password("x"), first_name=name.title(), last_name="Stmt",
        role=role, is_active=True, language="en",
    )


def _db_invoice(tid, student, admin_id, number, total, status, sent_at, created_at, paid="0"):
    total_d, paid_d = Decimal(total), Decimal(paid)
    return BillingInvoice(
        id=uuid.uuid4(), tenant_id=tid, student_id=student.id,
        invoice_number=f"INV-ST-{number}-{uuid.uuid4().hex[:4]}",
        due_date=date(2026, 12, 31), subtotal=total_d, total_amount=total_d,
        amount_paid=paid_d, balance=total_d - paid_d, status=status,
        created_by=admin_id, sent_at=sent_at, created_at=created_at,
    )


def _db_payment(tid, inv, student, admin_id, amount, on):
    return BillingPayment(
        id=uuid.uuid4(), tenant_id=tid, invoice_id=inv.id, student_id=student.id,
        amount=Decimal(amount), payment_method="BANK_TRANSFER", payment_date=on,
        recorded_by=admin_id,
    )


async def build_family(db: AsyncSession, tenant: Tenant) -> dict:
    """Harare school, parent with Tatenda (paid up, back-filled invoices)
    and Rudo (owes 2,300, plus a draft invoice with a payment and a
    cancelled invoice with a payment), and Pia (real prepayment)."""
    tid = tenant.id
    tenant.settings = {
        **(tenant.settings or {}),
        "timezone": "Africa/Harare",
        "billing_currency": "USD",
        "features": {**((tenant.settings or {}).get("features") or {}), "billing": True},
    }
    cls = SchoolClass(id=uuid.uuid4(), tenant_id=tid, name="Stmt class", is_active=True)
    admin = _user(tid, Role.SCHOOL_ADMIN.value, "admin")
    parent = _user(tid, Role.PARENT.value, "parent")
    other_parent = _user(tid, Role.PARENT.value, "other")
    db.add_all([cls, admin, parent, other_parent])
    await db.flush()
    kids = {}
    for name in ("Tatenda", "Rudo", "Pia", "Stranger"):
        kids[name] = Student(id=uuid.uuid4(), tenant_id=tid, first_name=name,
                             last_name="Stmt", class_id=cls.id, is_active=True)
    db.add_all(kids.values())
    await db.flush()
    for name in ("Tatenda", "Rudo", "Pia"):
        db.add(ParentStudent(id=uuid.uuid4(), parent_id=parent.id, student_id=kids[name].id,
                             relationship_type="PARENT", is_primary=True))
    db.add(ParentStudent(id=uuid.uuid4(), parent_id=other_parent.id,
                         student_id=kids["Stranger"].id, relationship_type="PARENT", is_primary=True))

    late = utc(2026, 11, 19, 19, 8)
    sends = [utc(2026, 1, 28, 22), utc(2026, 4, 27, 22), utc(2026, 7, 28, 22)]
    invs, pays = [], []
    for i, sent in enumerate(sends):
        t = _db_invoice(tid, kids["Tatenda"], admin.id, f"T{i}", "1100", "PAID", sent, late, "1100")
        r = _db_invoice(tid, kids["Rudo"], admin.id, f"R{i}", "1100",
                        "PARTIALLY_PAID" if i < 2 else "SENT", sent, late, "500" if i < 2 else "0")
        invs += [t, r]
        pays.append(_db_payment(tid, t, kids["Tatenda"], admin.id, "1100", date(2026, 2 + 3 * i, 23)))
        if i < 2:
            pays.append(_db_payment(tid, r, kids["Rudo"], admin.id, "500", date(2026, 2 + 3 * i, 23)))
    draft = _db_invoice(tid, kids["Rudo"], admin.id, "RD", "400", "DRAFT", None, late, "200")
    cancelled = _db_invoice(tid, kids["Rudo"], admin.id, "RC", "300", "CANCELLED",
                            utc(2026, 3, 1, 8), late, "150")
    # 23:30 Harare issue, created later — must read 10 Mar.
    pia_inv = _db_invoice(tid, kids["Pia"], admin.id, "P1", "1000", "PAID",
                          utc(2026, 3, 10, 21, 30), late, "1000")
    stranger_inv = _db_invoice(tid, kids["Stranger"], admin.id, "S1", "77", "SENT",
                               utc(2026, 3, 1, 8), late)
    invs += [draft, cancelled, pia_inv, stranger_inv]
    pays += [
        _db_payment(tid, draft, kids["Rudo"], admin.id, "200", date(2026, 6, 1)),
        _db_payment(tid, cancelled, kids["Rudo"], admin.id, "150", date(2026, 3, 2)),
        _db_payment(tid, pia_inv, kids["Pia"], admin.id, "1500", date(2026, 2, 20)),
    ]
    db.add_all(invs)
    await db.flush()
    db.add_all(pays)
    await db.commit()
    return {"admin": admin, "parent": parent, "other_parent": other_parent, **kids,
            "draft": draft, "cancelled": cancelled, "pia_inv": pia_inv, "tenant": tenant}


@pytest_asyncio.fixture
async def family(db: AsyncSession, test_tenant: Tenant):
    return await build_family(db, test_tenant)


class TestParentLedger:
    async def test_paid_up_child_never_negative_ends_at_zero(self, db, family):
        with as_user(family["parent"]):
            st = await get_billing_service().get_student_statement(db, family["Tatenda"].id)
        assert [e.date for e in st.entries] == [
            date(2026, 1, 29), date(2026, 2, 23), date(2026, 4, 28),
            date(2026, 5, 23), date(2026, 7, 29), date(2026, 8, 23),
        ]
        assert all(e.running_balance >= 0 for e in st.entries)
        assert st.entries[-1].running_balance == Decimal("0.00") == st.balance

    async def test_owing_child_ends_at_footer_total(self, db, family):
        svc = get_billing_service()
        with as_user(family["parent"]):
            st = await svc.get_student_statement(db, family["Rudo"].id)
            bal = await svc.get_student_balance(db, family["Rudo"].id)
            kids = {b.student_id: b for b in await svc.get_children_balances(db, family["parent"].id)}
        assert [e.running_balance for e in st.entries] == [
            Decimal("1100"), Decimal("600"), Decimal("1700"), Decimal("1200"), Decimal("2300"),
        ]
        assert st.entries[-1].running_balance == st.balance == Decimal("2300.00")
        assert bal["balance"] == Decimal("2300.00") == kids[family["Rudo"].id].balance
        assert bal["total_paid"] == st.total_paid == kids[family["Rudo"].id].total_paid == Decimal("1000.00")

    async def test_draft_and_cancelled_payments_not_unmatched_credit(self, db, family):
        with as_user(family["parent"]):
            st = await get_billing_service().get_student_statement(db, family["Rudo"].id)
        credits = [e.credit for e in st.entries if e.type == "PAYMENT"]
        assert credits == [Decimal("500.00"), Decimal("500.00")]
        refs = {e.reference for e in st.entries}
        assert family["draft"].invoice_number not in refs
        assert family["cancelled"].invoice_number not in refs

    async def test_real_prepayment_reads_in_credit(self, db, family):
        svc = get_billing_service()
        with as_user(family["parent"]):
            st = await svc.get_student_statement(db, family["Pia"].id)
            kids = {b.student_id: b for b in await svc.get_children_balances(db, family["parent"].id)}
        assert [e.type for e in st.entries] == ["PAYMENT", "INVOICE"]
        # Issued 23:30 Harare on 10 Mar — that local day.
        assert st.entries[1].date == date(2026, 3, 10)
        assert st.balance == Decimal("-500.00") == kids[family["Pia"].id].balance
        assert balance_money(st.entries[0].running_balance, "USD") == "$1,500.00 in credit"
        assert balance_money(st.balance, "USD") == "$500.00 in credit"

    async def test_batch_helper_matches_single(self, db, family):
        svc = get_billing_service()
        ids = [family[n].id for n in ("Tatenda", "Rudo", "Pia")]
        with as_user(family["parent"]):
            batch = await svc.get_student_statements(db, ids + [family["Stranger"].id])
            singles = {sid: await svc.get_student_statement(db, sid) for sid in ids}
        assert set(batch) == set(ids)  # not the other family's child
        for sid in ids:
            assert batch[sid].entries == singles[sid].entries

    async def test_parent_cannot_open_other_child(self, db, family):
        with as_user(family["parent"]):
            with pytest.raises(NotFoundException):
                await get_billing_service().get_student_statement(db, family["Stranger"].id)
            with pytest.raises(NotFoundException):
                await get_billing_service().get_student_balance(db, family["Stranger"].id)


class TestStaffLedger:
    async def test_same_dating_and_ordering(self, db, family):
        svc = get_billing_service()
        with as_user(family["admin"]):
            staff = await svc.get_student_statement(db, family["Tatenda"].id)
        with as_user(family["parent"]):
            parent = await svc.get_student_statement(db, family["Tatenda"].id)
        assert staff.entries == parent.entries

    async def test_staff_sees_draft_and_its_payment_amounts_unchanged(self, db, family):
        svc = get_billing_service()
        with as_user(family["admin"]):
            st = await svc.get_student_statement(db, family["Rudo"].id)
            bal = await svc.get_student_balance(db, family["Rudo"].id)
        # Drafts (dated by created_at, tenant-local) included for staff.
        draft_rows = [e for e in st.entries
                      if e.type == "INVOICE" and e.reference == family["draft"].invoice_number]
        assert draft_rows and draft_rows[0].date == date(2026, 11, 19)
        assert st.total_invoiced == Decimal("3700.00")
        # Staff totals unchanged: every live payment still counts.
        assert st.total_paid == bal["total_paid"] == Decimal("1350.00")
        dates = [(e.date, e.type != "INVOICE") for e in st.entries]
        assert dates == sorted(dates)

    async def test_tenant_isolation(self, db, family):
        other = Tenant(id=uuid.uuid4(), name="Other stmt", slug=f"other-stmt-{uuid.uuid4().hex[:8]}",
                       email="o@stmt.test", education_type="PRIMARY_SCHOOL", settings={},
                       is_active=True, onboarding_completed=True)
        db.add(other)
        await db.flush()
        other_admin = _user(other.id, Role.SCHOOL_ADMIN.value, "oadmin")
        db.add(other_admin)
        await db.commit()
        token = _tenant_id.set(other.id)
        try:
            with as_user(other_admin):
                with pytest.raises(NotFoundException):
                    await get_billing_service().get_student_statement(db, family["Rudo"].id)
                assert await get_billing_service().get_student_statements(db, [family["Rudo"].id]) == {}
        finally:
            _tenant_id.reset(token)
            await db.delete(other)
            await db.commit()
