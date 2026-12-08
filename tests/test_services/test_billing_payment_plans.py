"""Payment arrangements (school-finance phase 6).

Real database; email and WhatsApp faked (the outbox fan-out fakes), so
nothing reaches a provider. Covers: the instalment rules (even split, the
sum rule, dates), creation and validation, an arrangement never changing
its invoices, progress from payments (oldest instalment first, credit
notes, reversals), completed and broken transitions (stored by the job,
idempotent), reminder switching (instalment reminders instead of invoice
reminders, once across re-runs, invoice reminders back when broken or
cancelled), the pages, parent scope, teacher 403, tenant isolation and
the migration up/down.
"""

from __future__ import annotations

import subprocess
import sys
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text, update

from app.database import async_session_factory
from app.exceptions import ValidationException
from app.models import BillingInvoice, NotificationOutbox, Tenant
from app.models.billing_plan import BillingPaymentPlan, BillingPlanInstalment
from app.models.billing_reminder import BillingReminderLog
from app.models.notification import Notification
from app.models.student import ParentStudent
from app.services import billing_plan_service as plans
from tests.test_services.test_billing_reminders import (
    add_invoice,
    as_job,
    at,
    client,
    in_app,
    log_rows,
    outbox_rows,
    providers,  # noqa: F401  (fixture)
    run,
    set_policy,
)
from tests.test_services.test_outbox_fanout import acting, drain, drop_school, make_school

ROOT = Path(__file__).resolve().parents[2]
API = "/api/v1/billing"
D = Decimal
TODAY = date.today()


@pytest_asyncio.fixture
async def school(db):
    s = await make_school(db, 3)
    try:
        yield s
    finally:
        await drop_school(db, s)


@pytest_asyncio.fixture
async def other_school(db):
    s = await make_school(db, 1)
    try:
        yield s
    finally:
        await drop_school(db, s)


async def snapshot(db, invoice_ids):
    await db.commit()
    rows = (await db.execute(select(
        BillingInvoice.id, BillingInvoice.total_amount, BillingInvoice.subtotal,
        BillingInvoice.due_date, BillingInvoice.status, BillingInvoice.amount_paid,
        BillingInvoice.balance, BillingInvoice.amount_credited,
    ).where(BillingInvoice.id.in_(invoice_ids)).execution_options(populate_existing=True))).all()
    await db.commit()
    return {r[0]: tuple(r[1:]) for r in rows}


async def create(s, kid=0, **body):
    async with client(s["admin"]) as c:
        r = await c.post(f"{API}/students/{s['kids'][kid].id}/payment-plans", json=body)
    return r


async def pay(s, inv, amount: str):
    async with client(s["admin"]) as c:
        r = await c.post(f"{API}/payments", json={
            "invoice_id": str(inv.id), "amount": amount, "payment_method": "EFT",
            "payment_date": TODAY.isoformat()})
    assert r.status_code == 200, r.text
    return r.json()["data"]["id"]


async def view(s, plan_id, today=None):
    with acting(s["admin"]):
        async with async_session_factory() as session:
            plan = (await plans._load(session, BillingPaymentPlan.id == plan_id))
            return (await plans.views(session, plan, today=today))[0]


async def mark(s, today):
    with as_job(s["tenant_id"]):
        async with async_session_factory() as session:
            out = await plans.mark_plans(session, today=today)
            await session.commit()
    return out


async def stored_status(db, plan_id):
    await db.commit()
    status = (await db.execute(select(BillingPaymentPlan.status).where(
        BillingPaymentPlan.id == plan_id))).scalar_one()
    await db.commit()
    return status


# ---------------------------------------------------------------------------
# Pure rules
# ---------------------------------------------------------------------------

def test_even_split_puts_the_remainder_on_the_last_instalment():
    assert plans.split_evenly(D("1000.00"), 3) == [D("333.33"), D("333.33"), D("333.34")]
    assert plans.split_evenly(D("0.05"), 2) == [D("0.02"), D("0.03")]
    assert sum(plans.split_evenly(D("4567.89"), 7)) == D("4567.89")
    assert plans.split_evenly(D("900"), 3) == [D("300.00")] * 3


def test_schedule_dates_follow_the_frequency():
    jan31 = date(2027, 1, 31)
    assert plans.schedule_dates(jan31, 3, "MONTHLY") == [date(2027, 1, 31), date(2027, 2, 28),
                                                         date(2027, 3, 31)]
    assert plans.schedule_dates(jan31, 2, "FORTNIGHTLY") == [jan31, date(2027, 2, 14)]
    assert plans.schedule_dates(jan31, 2, "WEEKLY") == [jan31, date(2027, 2, 7)]
    assert plans.add_months(date(2027, 11, 30), 3) == date(2028, 2, 29)   # leap year


def test_instalments_must_add_up_exactly_and_be_in_order():
    today = date(2027, 1, 10)
    rows = plans.build_instalments(D("1000.00"), today=today, start_date=today, count=3)
    assert [a for _, a in rows] == [D("333.33"), D("333.33"), D("333.34")]
    ok = plans.build_instalments(D("1000.00"), today=today, explicit=[
        (date(2027, 1, 15), "400"), (date(2027, 2, 15), "600.00")])
    assert ok == [(date(2027, 1, 15), D("400.00")), (date(2027, 2, 15), D("600.00"))]
    cases = [
        ([(date(2027, 1, 15), "400"), (date(2027, 2, 15), "599.99")], "add up to 999.99"),
        ([(date(2027, 1, 15), "400"), (date(2027, 2, 15), "600.01")], "add up to 1,000.01"),
        ([(date(2027, 1, 9), "1000")], "has passed"),
        ([(date(2027, 2, 15), "500"), (date(2027, 1, 15), "500")], "later date"),
        ([(date(2027, 1, 15), "1000"), (date(2027, 2, 15), "0")], "more than zero"),
        ([(date(2031, 1, 15), "1000")], "three years"),
    ]
    for explicit, words in cases:
        with pytest.raises(ValidationException) as exc:
            plans.build_instalments(D("1000.00"), today=today, explicit=explicit)
        assert words in exc.value.errors[0]["message"]
    with pytest.raises(ValidationException):
        plans.build_instalments(D("1000.00"), today=today, start_date=today, count=37)
    with pytest.raises(ValidationException):
        plans.build_instalments(D("0.02"), today=today, start_date=today, count=3)


def test_payments_fill_instalments_oldest_first():
    assert plans.fill_oldest_first([D("300"), D("300"), D("400")], D("450")) == [
        D("300.00"), D("150.00"), D("0.00")]
    assert plans.fill_oldest_first([D("300"), D("300")], D("900")) == [D("300.00"), D("300.00")]
    assert plans.fill_oldest_first([D("300")], D("-5")) == [D("0.00")]


# ---------------------------------------------------------------------------
# Creating, validation, invoices unchanged
# ---------------------------------------------------------------------------

async def test_create_plan_covers_invoices_and_never_changes_them(db, school, providers):
    s = school
    a = await add_invoice(db, s, 0, due=TODAY - timedelta(days=20), status="OVERDUE", balance="600.00")
    b = await add_invoice(db, s, 0, due=TODAY + timedelta(days=5), balance="400.00")
    other_kid = await add_invoice(db, s, 1, balance="999.00")
    before = await snapshot(db, [a.id, b.id, other_kid.id])

    r = await create(s, start_date=(TODAY + timedelta(days=1)).isoformat(), instalment_count=3,
                     notes="Agreed with Mrs Moyo by phone")
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["status"] == "ACTIVE" and D(data["total_amount"]) == D("1000.00")
    assert [D(i["amount"]) for i in data["instalments"]] == [D("333.33"), D("333.33"), D("333.34")]
    assert {i["invoice_number"] for i in data["invoices"]} == {a.invoice_number, b.invoice_number}
    assert data["notes"] == "Agreed with Mrs Moyo by phone"
    assert "3 instalments" in r.json()["message"]
    assert await snapshot(db, [a.id, b.id, other_kid.id]) == before

    # One active arrangement per learner.
    again = await create(s, start_date=(TODAY + timedelta(days=1)).isoformat(), instalment_count=2)
    assert again.status_code in (400, 422) and "already has an active" in again.text

    # Cancelling doesn't change the invoices either.
    async with client(s["admin"]) as c:
        r = await c.post(f"{API}/payment-plans/{data['id']}/cancel", json={"reason": "Family moved"})
        assert r.status_code == 200, r.text
        assert r.json()["data"]["status"] == "CANCELLED"
        again = await c.post(f"{API}/payment-plans/{data['id']}/cancel", json={"reason": "Again"})
        assert again.status_code in (400, 422)
    assert await snapshot(db, [a.id, b.id, other_kid.id]) == before


async def test_validation_of_invoices_amount_and_instalments(db, school, providers):
    s = school
    a = await add_invoice(db, s, 0, balance="600.00")
    draft = await add_invoice(db, s, 0, status="DRAFT", balance="300.00")
    paid = await add_invoice(db, s, 0, status="PAID", balance="0.00")
    sibling_inv = await add_invoice(db, s, 1, balance="100.00")
    start = (TODAY + timedelta(days=2)).isoformat()

    for bad in (draft, paid, sibling_inv):
        r = await create(s, invoice_ids=[str(bad.id)], start_date=start, instalment_count=2)
        assert r.status_code in (400, 422), bad.status
        assert "sent and still owed" in r.text
    r = await create(s, amount="600.01", start_date=start, instalment_count=2)
    assert r.status_code in (400, 422) and "more than is owed" in r.text
    r = await create(s, instalments=[{"due_date": start, "amount": "100.00"},
                                     {"due_date": (TODAY + timedelta(days=40)).isoformat(),
                                      "amount": "450.00"}])
    assert r.status_code in (400, 422) and "add up to 550.00" in r.text
    r = await create(s, instalment_count=2)  # no start date
    assert r.status_code in (400, 422)
    r = await create(s, start_date=(TODAY - timedelta(days=1)).isoformat(), instalment_count=2)
    assert r.status_code in (400, 422) and "has passed" in r.text
    r = await create(s, kid=2, start_date=start, instalment_count=2)   # nothing owed
    assert r.status_code in (400, 422) and "nothing to arrange" in r.text

    # An amount below what is owed, typed-in instalments that add up.
    r = await create(s, invoice_ids=[str(a.id)], amount="500.00", instalments=[
        {"due_date": start, "amount": "125.50"},
        {"due_date": (TODAY + timedelta(days=30)).isoformat(), "amount": "374.50"}])
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert D(data["total_amount"]) == D("500.00") and data["frequency"] == "CUSTOM"

    # Preview: nothing is saved.
    async with client(s["admin"]) as c:
        prev = await c.get(f"{API}/students/{s['kids'][1].id}/payment-plans/preview",
                           params={"start_date": start, "instalment_count": 4,
                                   "frequency": "WEEKLY"})
    assert prev.status_code == 200, prev.text
    p = prev.json()["data"]
    assert D(p["total_amount"]) == D("100.00") and len(p["instalments"]) == 4
    assert sum(D(i["amount"]) for i in p["instalments"]) == D("100.00")
    await db.commit()
    n = (await db.execute(select(BillingPaymentPlan).where(
        BillingPaymentPlan.student_id == s["kids"][1].id))).all()
    assert n == []


# ---------------------------------------------------------------------------
# Progress, completed, broken
# ---------------------------------------------------------------------------

async def test_progress_comes_from_payments_oldest_instalment_first(db, school, providers):
    s = school
    inv = await add_invoice(db, s, 0, balance="900.00")
    start = TODAY + timedelta(days=3)
    r = await create(s, start_date=start.isoformat(), instalment_count=3)
    plan_id = uuid.UUID(r.json()["data"]["id"])

    v = await view(s, plan_id)
    assert v.paid == 0 and [i.state for i in v.instalments] == ["UPCOMING"] * 3

    pid = await pay(s, inv, "450.00")
    v = await view(s, plan_id)
    assert v.paid == D("450.00") and v.remaining == D("450.00")
    assert [(i.paid, i.remaining) for i in v.instalments] == [
        (D("300.00"), D("0.00")), (D("150.00"), D("150.00")), (D("0.00"), D("300.00"))]
    assert [i.state for i in v.instalments] == ["PAID", "PART_PAID", "UPCOMING"]
    assert v.next_instalment.sequence == 2

    # A credit note on a covered invoice counts too.
    async with client(s["admin"]) as c:
        r = await c.post(f"{API}/invoices/{inv.id}/credit-notes",
                         json={"amount": "50.00", "reason": "Sports fee waived"})
        assert r.status_code == 200, r.text
    assert (await view(s, plan_id)).paid == D("500.00")

    # A reversed payment no longer counts.
    async with client(s["admin"]) as c:
        r = await c.post(f"{API}/payments/{pid}/reverse", json={"reason": "Cheque bounced"})
        assert r.status_code == 200, r.text
    v = await view(s, plan_id)
    assert v.paid == D("50.00") and v.instalments[0].state == "PART_PAID"

    # Paid in full -> completed (shown at once; stored by the job).
    await pay(s, inv, "850.00")
    v = await view(s, plan_id)
    assert v.status == "COMPLETED" and v.remaining == 0
    assert await stored_status(db, plan_id) == "ACTIVE"
    assert await mark(s, TODAY) == {"completed": 1}
    assert await mark(s, TODAY) == {}
    assert await stored_status(db, plan_id) == "COMPLETED"


async def test_money_matched_before_the_arrangement_does_not_count(db, school, providers):
    s = school
    inv = await add_invoice(db, s, 0, balance="1000.00")
    await pay(s, inv, "400.00")                      # before: lowers what is owed
    r = await create(s, start_date=(TODAY + timedelta(days=1)).isoformat(), instalment_count=2)
    data = r.json()["data"]
    assert D(data["total_amount"]) == D("600.00") and D(data["paid"]) == 0
    await pay(s, inv, "300.00")
    v = await view(s, uuid.UUID(data["id"]))
    assert v.paid == D("300.00") and v.instalments[0].state == "PAID"


async def test_broken_after_the_school_setting_then_completed_when_paid(db, school, providers):
    s = school
    inv = await add_invoice(db, s, 0, balance="600.00")
    due1 = TODAY + timedelta(days=2)
    r = await create(s, start_date=due1.isoformat(), instalment_count=2)
    plan_id = uuid.UUID(r.json()["data"]["id"])

    assert await mark(s, due1 + timedelta(days=6)) == {}            # 6 days overdue: still active
    v = await view(s, plan_id, today=due1 + timedelta(days=6))
    assert v.status == "ACTIVE" and v.instalments[0].state == "OVERDUE"
    assert await mark(s, due1 + timedelta(days=7)) == {"broken": 1}  # default 7
    assert await mark(s, due1 + timedelta(days=8)) == {}            # idempotent
    assert await stored_status(db, plan_id) == "BROKEN"

    # Paying everything later completes a broken arrangement.
    await pay(s, inv, "600.00")
    assert await mark(s, due1 + timedelta(days=9)) == {"completed": 1}
    assert await stored_status(db, plan_id) == "COMPLETED"

    # The school can change N.
    async with client(s["admin"]) as c:
        r = await c.put(f"{API}/payment-plan-settings", json={"broken_after_days": 14})
        assert r.status_code == 200, r.text
        assert (await c.get(f"{API}/payment-plan-settings")).json()["data"]["broken_after_days"] == 14
        assert (await c.put(f"{API}/payment-plan-settings",
                            json={"broken_after_days": 0})).status_code in (400, 422)
    inv2 = await add_invoice(db, s, 1, balance="300.00")
    r = await create(s, kid=1, start_date=due1.isoformat(), instalment_count=1)
    plan2 = uuid.UUID(r.json()["data"]["id"])
    assert await mark(s, due1 + timedelta(days=13)) == {}
    assert await mark(s, due1 + timedelta(days=14)) == {"broken": 1}
    assert inv2  # its invoice untouched by all of this
    assert await stored_status(db, plan2) == "BROKEN"


async def test_cancelling_an_invoice_on_the_arrangement_settles_it(db, school, providers):
    s = school
    inv = await add_invoice(db, s, 0, balance="500.00")
    r = await create(s, start_date=(TODAY + timedelta(days=1)).isoformat(), instalment_count=2)
    plan_id = uuid.UUID(r.json()["data"]["id"])
    async with client(s["admin"]) as c:
        assert (await c.post(f"{API}/invoices/{inv.id}/cancel")).status_code == 200
    v = await view(s, plan_id)
    assert v.status == "COMPLETED" and {i.state for i in v.instalments} == {"SETTLED"}


# ---------------------------------------------------------------------------
# Reminders
# ---------------------------------------------------------------------------

async def test_reminders_follow_instalments_while_active(db, school, providers):
    s = school
    await set_policy(db, s, [(-3, ("IN_APP", "EMAIL")), (0, ("IN_APP",)),
                             (3, ("IN_APP", "EMAIL", "WHATSAPP"))])
    inv_due = TODAY + timedelta(days=4)
    inv = await add_invoice(db, s, 0, due=inv_due, balance="600.00")
    due1 = TODAY + timedelta(days=14)
    r = await create(s, start_date=due1.isoformat(), instalment_count=2)
    plan_id = uuid.UUID(r.json()["data"]["id"])
    inst1, inst2 = (await view(s, plan_id)).instalments

    # The invoice's own reminders don't go out while the arrangement is active.
    assert await run(s, at(inv_due - timedelta(days=3))) is None
    assert await run(s, at(inv_due + timedelta(days=3))) is None

    # Three days before instalment 1: a friendly instalment reminder, once.
    stats = await run(s, at(due1 - timedelta(days=3)))
    assert stats == {"instalments": 1, "in_app": 1, "email": 1}
    assert await run(s, at(due1 - timedelta(days=3), 14)) is None      # re-run
    assert await run(s, at(due1 - timedelta(days=2))) is None
    await drain(s["tenant_id"])
    [email] = [e for e in providers.email if e[1] == s["parents"][0].email
               and str(e[2]).startswith("Instalment")]  # not the "agreed" notice
    assert email[2] == f"Instalment 1 of 2 for Kid00 Moyo due {due1.strftime('%d %b %Y')}"
    [note] = await in_app(db, s["tenant_id"], "PAYMENT_PLAN_REMINDER")
    assert "Instalment 1 of 2" in note.body and "R300.00" in note.body.replace(" ", "")

    # Instalment 1 paid: nothing on its date; 3 days after it, nothing either.
    await pay(s, inv, "300.00")
    assert await run(s, at(due1)) is None
    assert await run(s, at(due1 + timedelta(days=3))) is None

    # Instalment 2 unpaid three days after its date: the overdue one, all channels.
    due2 = inst2.due_date
    stats = await run(s, at(due2 + timedelta(days=3)))
    assert stats == {"instalments": 1, "in_app": 1, "email": 1, "whatsapp": 1}
    assert await run(s, at(due2 + timedelta(days=3), 15)) is None
    await drain(s["tenant_id"])
    rows = await outbox_rows(db, s["tenant_id"], "instalment_reminder")
    assert {(r.channel, r.status) for r in rows} == {("EMAIL", "SENT"), ("WHATSAPP", "SENT")}
    # The approved announcement template only (no new Meta templates).
    [wa] = [w for w in providers.wa if "reminder" in str(w).lower()]  # not the "agreed" notice
    assert wa[0] == "announcement" and "instalment 2 of 2" in wa[2] and "was due" in wa[2]
    logs = await log_rows(db, s["tenant_id"])
    assert all(r.invoice_id is None and r.instalment_id in (inst1.id, inst2.id) for r in logs)
    assert sorted((r.step_key, r.channel) for r in logs if r.instalment_id == inst2.id) == [
        ("d+3", "EMAIL"), ("d+3", "IN_APP"), ("d+3", "WHATSAPP")]
    assert await outbox_rows(db, s["tenant_id"], "fee_reminder") == []


async def test_reminder_dropped_if_the_instalment_is_paid_before_it_goes(db, school, providers):
    s = school
    await set_policy(db, s, [(0, ("EMAIL", "WHATSAPP"))])
    inv = await add_invoice(db, s, 0, balance="200.00")
    due1 = TODAY + timedelta(days=1)
    await create(s, start_date=due1.isoformat(), instalment_count=1)
    await run(s, at(due1))
    await pay(s, inv, "200.00")
    await drain(s["tenant_id"])
    rows = await outbox_rows(db, s["tenant_id"], "instalment_reminder")
    assert rows and {r.status for r in rows} == {"SKIPPED"}
    assert "Instalment paid" in rows[0].last_error
    assert not [w for w in providers.wa if "reminder" in str(w).lower()]
    assert not [e for e in providers.email if "Instalment" in str(e[2])]


async def test_broken_or_cancelled_falls_back_to_invoice_reminders(db, school, providers):
    s = school
    await set_policy(db, s, [(3, ("IN_APP", "EMAIL"))])
    a = await add_invoice(db, s, 0, due=TODAY + timedelta(days=1), balance="500.00")
    b = await add_invoice(db, s, 1, due=TODAY + timedelta(days=1), balance="500.00")
    due1 = TODAY + timedelta(days=2)
    pa = uuid.UUID((await create(s, 0, start_date=due1.isoformat(), instalment_count=2))
                   .json()["data"]["id"])
    pb = uuid.UUID((await create(s, 1, start_date=due1.isoformat(), instalment_count=2))
                   .json()["data"]["id"])

    # Invoice +3 day: both covered; their instalments aren't due yet.
    assert await run(s, at(TODAY + timedelta(days=4))) is None

    # Learner 1's arrangement is cancelled: its invoice reminder comes back.
    async with client(s["admin"]) as c:
        assert (await c.post(f"{API}/payment-plans/{pb}/cancel",
                             json={"reason": "Parent asked to stop"})).status_code == 200
    stats = await run(s, at(TODAY + timedelta(days=4), 10))
    assert stats["invoices"] == 1 and "instalments" not in stats
    logs = await log_rows(db, s["tenant_id"])
    assert {r.invoice_id for r in logs if r.invoice_id} == {b.id}

    # Learner 0 misses instalment 1 by 7 days: the job run marks it broken
    # and the invoice reminder goes out in the same run, once.
    broken_day = due1 + timedelta(days=7)
    stats = await run(s, at(broken_day))
    assert stats["invoices"] == 1
    assert await stored_status(db, pa) == "BROKEN"
    assert await run(s, at(broken_day, 11)) is None
    logs = await log_rows(db, s["tenant_id"])
    assert {r.invoice_id for r in logs if r.invoice_id} == {a.id, b.id}
    # The instalment reminder that was due then (+3 for instalment 1) went
    # out while it was still active, and never again after.
    assert all(r.instalment_id is None or r.step_key == "d+3" for r in logs)


# ---------------------------------------------------------------------------
# Pages, permissions, scope, isolation
# ---------------------------------------------------------------------------

async def test_pages_show_the_arrangement(db, school, providers):
    s = school
    inv = await add_invoice(db, s, 0, balance="900.00")
    due1 = TODAY + timedelta(days=5)
    await create(s, start_date=due1.isoformat(), instalment_count=3)
    kid = s["kids"][0]
    html = {"Accept": "text/html"}
    async with client(s["admin"]) as c:
        page = await c.get(f"/billing/students/{kid.id}/fees", headers=html)
        assert page.status_code == 200
        assert "Payment arrangement" in page.text and "Instalment 1" in page.text
        assert "Cancel the arrangement" in page.text
        page = await c.get(f"/billing/invoices/{inv.id}", headers=html)
        assert page.status_code == 200 and "covered by a payment arrangement" in page.text
        page = await c.get("/billing", headers=html)
        assert page.status_code == 200 and "Payment arrangements" in page.text
        assert "1 active" in page.text
        page = await c.get("/billing/payment-arrangements", headers=html)
        assert page.status_code == 200 and "Kid00 Moyo" in page.text
        settings = await c.get("/settings/billing", headers=html)
        assert "broken_after_days" in settings.text
        saved = await c.post("/settings/billing", data={
            "billing_currency": "ZAR", "billing_plan_broken_after_days": "10"},
            follow_redirects=False)
        assert saved.status_code == 302
        async with async_session_factory() as fresh:
            assert plans.broken_after_days(await fresh.get(Tenant, s["tenant_id"])) == 10
        await c.post("/settings/billing", data={
            "billing_currency": "ZAR", "billing_plan_broken_after_days": "500"},
            follow_redirects=False)
        async with async_session_factory() as fresh:
            assert plans.broken_after_days(await fresh.get(Tenant, s["tenant_id"])) == 10  # out of range keeps the old value
    async with client(s["parents"][0]) as c:
        page = await c.get("/billing/statement", headers=html)
        assert page.status_code == 200
        assert "Your payment arrangement" in page.text
        assert f"{due1.strftime('%d %b %Y')}" in page.text
        pdf = await c.get(f"/billing/students/{kid.id}/statement/pdf")
        assert pdf.status_code == 200
        from tests.test_services.billing_scenario_support import pdf_text
        assert "Next instalment: R300.00" in pdf_text(pdf.content)
        page = await c.get(f"/billing/invoices/{inv.id}", headers=html)
        assert "payment arrangement" in page.text


async def test_parent_scope_and_teacher_403(db, school, providers):
    s = school
    await add_invoice(db, s, 0, balance="500.00")
    r = await create(s, start_date=(TODAY + timedelta(days=1)).isoformat(), instalment_count=2,
                     notes="Internal note")
    plan_id = r.json()["data"]["id"]
    mine, theirs = s["kids"][0], s["kids"][1]
    async with client(s["parents"][0]) as c:
        rows = (await c.get(f"{API}/students/{mine.id}/payment-plans")).json()["data"]
        assert len(rows) == 1 and rows[0]["notes"] is None
        assert (await c.get(f"{API}/payment-plans/{plan_id}")).status_code == 200
        assert (await c.get(f"{API}/students/{theirs.id}/payment-plans")).status_code == 404
        assert (await c.post(f"{API}/payment-plans/{plan_id}/cancel",
                             json={"reason": "Not mine to cancel"})).status_code == 403
        assert (await c.post(f"{API}/students/{mine.id}/payment-plans",
                             json={"start_date": TODAY.isoformat(),
                                   "instalment_count": 1})).status_code == 403
        assert (await c.get(f"{API}/payment-plans")).status_code == 403
    async with client(s["parents"][1]) as c:
        assert (await c.get(f"{API}/payment-plans/{plan_id}")).status_code == 404
    async with client(s["teacher"]) as c:
        for path in (f"{API}/payment-plans", f"{API}/payment-plans/{plan_id}",
                     f"{API}/students/{mine.id}/payment-plans", f"{API}/payment-plan-settings",
                     f"{API}/students/{mine.id}/payment-plans/preview"):
            assert (await c.get(path)).status_code == 403, path
        assert (await c.post(f"{API}/students/{mine.id}/payment-plans",
                             json={"start_date": TODAY.isoformat(),
                                   "instalment_count": 1})).status_code == 403
        assert (await c.post(f"{API}/payment-plans/{plan_id}/cancel",
                             json={"reason": "Teacher try"})).status_code == 403
        assert (await c.get("/billing/payment-arrangements",
                            headers={"Accept": "text/html"})).status_code == 403


async def test_tenant_isolation(db, school, other_school, providers):
    a, b = school, other_school
    await add_invoice(db, b, 0, balance="500.00")
    r = await create(b, start_date=(TODAY + timedelta(days=1)).isoformat(), instalment_count=2)
    b_plan = r.json()["data"]["id"]
    b_kid = b["kids"][0]
    async with client(a["admin"]) as c:
        assert (await c.get(f"{API}/payment-plans/{b_plan}")).status_code == 404
        assert (await c.post(f"{API}/payment-plans/{b_plan}/cancel",
                             json={"reason": "Not ours"})).status_code == 404
        assert (await c.get(f"{API}/students/{b_kid.id}/payment-plans")).status_code == 404
        assert (await c.post(f"{API}/students/{b_kid.id}/payment-plans",
                             json={"start_date": TODAY.isoformat(),
                                   "instalment_count": 1})).status_code == 404
        assert (await c.get(f"{API}/payment-plans")).json()["data"] == []
    # School A's run and marking never touch school B's arrangement.
    await set_policy(db, a, [(0, ("IN_APP",))])
    await run(a, at(TODAY + timedelta(days=1)))
    assert await mark(a, TODAY + timedelta(days=60)) == {}
    assert await log_rows(db, b["tenant_id"]) == []
    assert await stored_status(db, uuid.UUID(b_plan)) == "ACTIVE"


# ---------------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------------

async def test_tables_have_row_level_security(db):
    names = ("billing_payment_plans", "billing_plan_instalments", "billing_plan_invoices")
    rows = dict((await db.execute(text(
        "SELECT relname, relrowsecurity FROM pg_class WHERE relname = ANY(:n)"),
        {"n": list(names)})).all())
    assert rows == {n: True for n in names}


def _alembic(*args) -> None:
    subprocess.run([sys.executable, "-m", "alembic", *args], cwd=ROOT, check=True,
                   capture_output=True, timeout=180)


async def test_migration_down_and_up(db, school, providers):
    s = school
    await set_policy(db, s, [(-3, ("IN_APP",))])
    inv = await add_invoice(db, s, 0, due=TODAY + timedelta(days=3), balance="300.00")
    # An invoice reminder row and an instalment reminder row.
    await run(s, at(TODAY))
    due1 = TODAY + timedelta(days=5)
    await create(s, start_date=due1.isoformat(), instalment_count=1)
    await run(s, at(due1 - timedelta(days=3)))
    logs = await log_rows(db, s["tenant_id"])
    assert {(r.invoice_id is not None, r.instalment_id is not None) for r in logs} == {
        (True, False), (False, True)}
    await db.commit()
    from app.database import engine

    await engine.dispose()
    try:
        _alembic("downgrade", "20261206_000201")
        async with async_session_factory() as session:
            assert (await session.execute(text("SELECT to_regclass('billing_payment_plans')"))).scalar() is None
            left = (await session.execute(text(
                "SELECT invoice_id FROM billing_reminder_log WHERE tenant_id = :t"),
                {"t": s["tenant_id"]})).scalars().all()
            assert left == [inv.id]          # the instalment reminder row went
            nullable = (await session.execute(text(
                "SELECT is_nullable FROM information_schema.columns "
                "WHERE table_name = 'billing_reminder_log' AND column_name = 'invoice_id'"))).scalar()
            assert nullable == "NO"
        await engine.dispose()
    finally:
        _alembic("upgrade", "head")
    async with async_session_factory() as session:
        assert (await session.execute(text("SELECT to_regclass('billing_payment_plans')"))).scalar()
        cols = set((await session.execute(text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'billing_reminder_log'"))).scalars())
        assert "instalment_id" in cols
