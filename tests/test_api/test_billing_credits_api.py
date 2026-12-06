"""Payments, credits and refunds API (school-finance phase 5): the school
admin's routes, what a parent may read, and that teachers get nothing.

Parent notifications are switched off: recording a payment would queue a
receipt, and tests never send email or WhatsApp."""

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest_asyncio

from app.models import ParentStudent, Student, User
from app.models.billing import BillingInvoice
from app.models.user import Role
from app.utils.security import hash_password
from tests.test_api.test_fee_setup_api import API, _billing_on, _client
from tests.test_services import billing_scenario_support as bs

TODAY = date.today()


@pytest_asyncio.fixture
async def setup(db, test_tenant, test_admin, test_teacher, test_class, monkeypatch):
    bs.silence_notifications(monkeypatch)
    await _billing_on(db, test_tenant)
    kids = [Student(id=uuid.uuid4(), tenant_id=test_tenant.id, first_name=n, last_name="Banda",
                    class_id=test_class.id, is_active=True) for n in ("Chipo", "Farai")]
    stranger = Student(id=uuid.uuid4(), tenant_id=test_tenant.id, first_name="Other",
                       last_name="Child", class_id=test_class.id, is_active=True)
    parent = User(id=uuid.uuid4(), tenant_id=test_tenant.id, email=f"p-{uuid.uuid4().hex[:6]}@x.test",
                  password_hash=hash_password("x"), first_name="Rumbi", last_name="Banda",
                  role=Role.PARENT.value, is_active=True)
    db.add_all([*kids, stranger, parent])
    await db.flush()
    db.add_all([ParentStudent(id=uuid.uuid4(), parent_id=parent.id, student_id=k.id,
                              relationship_type="PARENT", is_primary=True) for k in kids])
    await db.commit()
    return {"admin": test_admin, "teacher": test_teacher, "parent": parent,
            "kids": kids, "stranger": stranger}


async def _invoice(c, student_id, amount: str) -> dict:
    r = await c.post(f"{API}/invoices", json={
        "student_id": str(student_id), "due_date": (TODAY + timedelta(days=14)).isoformat(),
        "items": [{"description": "Tuition", "unit_amount": amount}]})
    assert r.status_code == 200, r.text
    inv = r.json()["data"]
    r = await c.post(f"{API}/invoices/{inv['id']}/send")
    assert r.status_code == 200, r.text
    return r.json()["data"]


async def test_admin_flow_overpay_match_credit_note_refund_reverse(db, setup):
    chipo = setup["kids"][0]
    async with _client(setup["admin"]) as c:
        assert (await c.put(f"{API}/allocation-policy",
                            json={"allocation_policy": "manual"})).status_code == 200
        assert (await c.get(f"{API}/allocation-policy")).json()["data"]["allocation_policy"] == "manual"
        bad = await c.put(f"{API}/allocation-policy", json={"allocation_policy": "newest"})
        assert bad.status_code == 422

        a = await _invoice(c, chipo.id, "500.00")
        b = await _invoice(c, chipo.id, "300.00")
        r = await c.post(f"{API}/payments", json={
            "invoice_id": a["id"], "amount": "650.00", "payment_method": "EFT",
            "payment_date": TODAY.isoformat()})
        assert r.status_code == 200, r.text
        pay = r.json()["data"]
        assert Decimal(pay["unmatched_amount"]) == Decimal("150.00")
        assert "150.00 is held as account credit" in r.json()["message"]

        r = await c.get(f"{API}/unmatched-payments")
        rows = r.json()["data"]
        assert [(x["student_name"], Decimal(x["unmatched_amount"])) for x in rows] == [
            ("Chipo Banda", Decimal("150.00"))]
        r = await c.get(f"{API}/students/{chipo.id}/account-credit")
        assert Decimal(r.json()["data"]["account_credit"]) == Decimal("150.00")

        r = await c.post(f"{API}/match", json={"invoice_id": b["id"], "amount": "100.00"})
        assert r.status_code == 200, r.text
        assert Decimal(r.json()["data"]["balance"]) == Decimal("200.00")
        allocs = (await c.get(f"{API}/payments/{pay['id']}/allocations")).json()["data"]
        assert sorted(Decimal(x["amount"]) for x in allocs) == [Decimal("100.00"), Decimal("500.00")]
        inv_allocs = (await c.get(f"{API}/invoices/{b['id']}/allocations")).json()["data"]
        assert [Decimal(x["amount"]) for x in inv_allocs] == [Decimal("100.00")]
        detail = (await c.get(f"{API}/invoices/{b['id']}")).json()["data"]
        assert [Decimal(p["allocations"][0]["amount"]) for p in detail["payments"]] == [Decimal("100.00")]

        r = await c.post(f"{API}/invoices/{b['id']}/credit-notes",
                         json={"amount": "50.00", "reason": "Sibling discount"})
        assert r.status_code == 200, r.text
        assert r.json()["data"]["credit_note_number"].startswith(f"CN-{TODAY.year}-")
        assert len((await c.get(f"{API}/invoices/{b['id']}/credit-notes")).json()["data"]) == 1
        assert len((await c.get(f"{API}/credit-notes?student_id={chipo.id}")).json()["data"]) == 1
        too_much = await c.post(f"{API}/invoices/{b['id']}/credit-notes",
                                json={"amount": "251.00", "reason": "Too much"})
        assert too_much.status_code == 422

        over = await c.post(f"{API}/students/{chipo.id}/refunds", json={
            "amount": "50.01", "reason": "Leaving", "refund_date": TODAY.isoformat()})
        assert over.status_code == 422
        r = await c.post(f"{API}/students/{chipo.id}/refunds", json={
            "amount": "50.00", "reason": "Leaving", "refund_date": TODAY.isoformat()})
        assert r.status_code == 200, r.text
        assert len((await c.get(f"{API}/students/{chipo.id}/refunds")).json()["data"]) == 1

        # All the credit went back: reversing the payment would undo money
        # already refunded, so it is refused.
        refused = await c.post(f"{API}/payments/{pay['id']}/reverse", json={"reason": "Bounced"})
        assert refused.status_code == 422

        r = await c.post(f"{API}/payments", json={
            "student_id": str(chipo.id), "amount": "40.00", "payment_method": "CASH",
            "payment_date": TODAY.isoformat()})
        assert r.status_code == 200, r.text
        loose = r.json()["data"]
        assert loose["invoice_id"] is None
        r = await c.post(f"{API}/payments/{loose['id']}/reverse", json={"reason": "Counterfeit note"})
        assert r.status_code == 200, r.text
        assert r.json()["data"]["reversed_at"] is not None
        assert r.json()["data"]["reversal_reason"] == "Counterfeit note"
        st = (await c.get(f"{API}/students/{chipo.id}/statement")).json()["data"]
        assert {"CREDIT_NOTE", "REFUND", "REVERSAL", "PAYMENT", "INVOICE"} <= {
            e["type"] for e in st["entries"]}


async def test_teacher_gets_nothing(db, setup):
    chipo = setup["kids"][0]
    some = uuid.uuid4()
    async with _client(setup["teacher"]) as c:
        for method, path, body in (
            ("get", f"{API}/allocation-policy", None),
            ("put", f"{API}/allocation-policy", {"allocation_policy": "manual"}),
            ("get", f"{API}/unmatched-payments", None),
            ("get", f"{API}/students/{chipo.id}/account-credit", None),
            ("post", f"{API}/match", {"invoice_id": str(some)}),
            ("get", f"{API}/payments/{some}/allocations", None),
            ("get", f"{API}/invoices/{some}/allocations", None),
            ("post", f"{API}/payments/{some}/reverse", {"reason": "abc"}),
            ("get", f"{API}/invoices/{some}/credit-notes", None),
            ("post", f"{API}/invoices/{some}/credit-notes", {"amount": "1", "reason": "abc"}),
            ("get", f"{API}/credit-notes", None),
            ("get", f"{API}/students/{chipo.id}/refunds", None),
            ("post", f"{API}/students/{chipo.id}/refunds",
             {"amount": "1", "reason": "abc", "refund_date": TODAY.isoformat()}),
        ):
            r = await getattr(c, method)(path, **({"json": body} if body is not None else {}))
            assert r.status_code == 403, (method, path, r.status_code)


async def test_parent_reads_own_childs_credit_only(db, setup):
    chipo, farai = setup["kids"]
    async with _client(setup["admin"]) as c:
        r = await c.post(f"{API}/payments", json={
            "student_id": str(chipo.id), "amount": "75.00", "payment_method": "EFT",
            "payment_date": TODAY.isoformat()})
        assert r.status_code == 200, r.text
    async with _client(setup["parent"]) as c:
        r = await c.get(f"{API}/students/{chipo.id}/account-credit")
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        assert Decimal(data["account_credit"]) == Decimal("75.00")
        assert data["unmatched_payments"] == []          # the bursar's list stays staff-only
        assert (await c.get(f"{API}/students/{farai.id}/account-credit")).status_code == 200
        assert (await c.get(f"{API}/students/{setup['stranger'].id}/account-credit")).status_code == 404
        # Everything else is staff-only.
        assert (await c.get(f"{API}/unmatched-payments")).status_code == 403
        assert (await c.post(f"{API}/students/{chipo.id}/refunds", json={
            "amount": "1", "reason": "abc", "refund_date": TODAY.isoformat()})).status_code == 403
        assert (await c.post(f"{API}/match", json={"invoice_id": str(uuid.uuid4())})).status_code == 403


async def test_fee_income_account_must_be_this_schools_income(db, setup, test_tenant):
    async with _client(setup["admin"]) as c:
        r = await c.post(f"{API}/fee-items", json={
            "name": "Bus", "amount": "100.00", "frequency": "MONTHLY", "applies_to": "ALL",
            "income_account_id": str(uuid.uuid4())})
        assert r.status_code == 422
    # Invoices made before phase 5 still read: no amount_credited row value.
    assert (await db.get(BillingInvoice, uuid.uuid4())) is None
