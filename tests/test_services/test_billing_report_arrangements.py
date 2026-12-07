"""Payment arrangements report (fee reports): one row per arrangement
with today's status (active, broken, completed, cancelled), paid so far,
next instalment and missed instalments; filters by agreed date, class,
grade and status; tenant-scoped; never shows cancel reasons or notes.

Arrangements are written straight to the database so the agreed date and
the instalment dates are exact."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest_asyncio

from app.database import async_session_factory
from app.models import SchoolClass
from app.models.billing import BillingPayment, BillingPaymentAllocation
from app.models.billing_plan import BillingPaymentPlan, BillingPlanInstalment, BillingPlanInvoice
from app.services import billing_report_service as reports
from app.services.billing_report_service import ReportFilters
from tests.test_services.test_billing_reminders import add_invoice
from tests.test_services.test_outbox_fanout import acting, drop_school, make_school

D = Decimal
TODAY = date.today()
SECRET_NOTE = "Dad lost his job; keep this private"
SECRET_REASON = "Family moved to Bulawayo, private"


@pytest_asyncio.fixture
async def school(db):
    s = await make_school(db, 4)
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


async def add_plan(db, s, kid: int, instalments: list[tuple[date, str]], *, days_ago: int = 3,
                   status: str = "ACTIVE", paid: str | None = None, notes: str | None = None,
                   cancel_reason: str | None = None) -> BillingPaymentPlan:
    """An arrangement over one new invoice for the learner, agreed
    ``days_ago``; ``paid`` is matched to that invoice after it was agreed."""
    total = sum((D(a) for _, a in instalments), D("0"))
    inv = await add_invoice(db, s, kid, due=TODAY - timedelta(days=40), status="OVERDUE",
                            balance=str(total))
    tid, kid_id = s["tenant_id"], s["kids"][kid].id
    agreed = datetime.now(timezone.utc) - timedelta(days=days_ago)
    plan = BillingPaymentPlan(
        id=uuid.uuid4(), tenant_id=tid, student_id=kid_id, status=status, total_amount=total,
        start_date=instalments[0][0], frequency="MONTHLY", notes=notes,
        created_by=s["admin"].id, created_at=agreed,
        cancel_reason=cancel_reason,
        cancelled_at=(datetime.now(timezone.utc) - timedelta(days=1)
                      if status == "CANCELLED" else None),
    )
    db.add(plan)
    await db.flush()
    db.add(BillingPlanInvoice(tenant_id=tid, plan_id=plan.id, invoice_id=inv.id, owed_at_start=total))
    db.add_all([BillingPlanInstalment(tenant_id=tid, plan_id=plan.id, sequence=n, due_date=d,
                                      amount=D(a)) for n, (d, a) in enumerate(instalments, start=1)])
    if paid:
        pay = BillingPayment(id=uuid.uuid4(), tenant_id=tid, invoice_id=inv.id, student_id=kid_id,
                             amount=D(paid), payment_method="EFT", payment_date=TODAY,
                             recorded_by=s["admin"].id)
        db.add(pay)
        await db.flush()
        db.add(BillingPaymentAllocation(tenant_id=tid, payment_id=pay.id, invoice_id=inv.id,
                                        student_id=kid_id, amount=D(paid)))
    await db.commit()
    return plan


async def report(s, **filters) -> dict:
    with acting(s["admin"]):
        async with async_session_factory() as session:
            return await reports.arrangements(session, ReportFilters(**filters))


@pytest_asyncio.fixture
async def plans(db, school):
    s = school
    # Kid00: active, first instalment 2 days late (inside the 7-day grace), part-paid.
    active = await add_plan(db, s, 0, [(TODAY - timedelta(days=2), "300.00"),
                                       (TODAY + timedelta(days=28), "300.00"),
                                       (TODAY + timedelta(days=58), "300.01")], paid="100.00",
                            notes=SECRET_NOTE)
    # Kid01: stored active, an instalment 20 days late -> broken today.
    broken = await add_plan(db, s, 1, [(TODAY - timedelta(days=20), "200.00"),
                                       (TODAY + timedelta(days=10), "250.00")], days_ago=30)
    # Kid02: paid in full -> completed today (the nightly job has not run).
    done = await add_plan(db, s, 2, [(TODAY + timedelta(days=5), "250.00"),
                                     (TODAY + timedelta(days=35), "250.00")], paid="500.00")
    # Kid03: cancelled long ago, with a reason and notes the report must not show.
    cancelled = await add_plan(db, s, 3, [(TODAY - timedelta(days=90), "100.00"),
                                          (TODAY - timedelta(days=60), "100.00")],
                               days_ago=100, status="CANCELLED", notes=SECRET_NOTE,
                               cancel_reason=SECRET_REASON)
    return {"active": active, "broken": broken, "done": done, "cancelled": cancelled}


async def test_each_status_and_the_figures(school, plans):
    s = school
    rep = await report(s)
    by_kid = {r["student_name"]: r for r in rep["rows"]}
    assert [r["status"] for r in rep["rows"]] == ["BROKEN", "ACTIVE", "COMPLETED", "CANCELLED"]

    a = by_kid["Kid00 Moyo"]
    assert a["status"] == "ACTIVE" and a["class_name"] == "Lions"
    assert a["total"] == D("900.01") and a["paid"] == D("100.00") and a["remaining"] == D("800.01")
    assert a["instalment_count"] == 3 and a["instalment_amount"] == D("300.00")
    assert a["missed"] == 1                                    # late, but inside the grace days
    assert a["next_due"] == TODAY - timedelta(days=2)          # the part-paid one is next
    assert a["agreed_on"] == TODAY - timedelta(days=3) or a["agreed_on"] == TODAY - timedelta(days=2)

    b = by_kid["Kid01 Moyo"]
    assert b["status"] == "BROKEN" and b["missed"] == 1 and b["paid"] == 0
    assert b["instalment_amount"] is None                      # 200 then 250: varying amounts
    assert b["status_words"].startswith("Broken")

    c = by_kid["Kid02 Moyo"]
    assert c["status"] == "COMPLETED" and c["paid"] == D("500.00") and c["remaining"] == 0
    assert c["next_due"] is None and c["missed"] == 0

    d = by_kid["Kid03 Moyo"]
    assert d["status"] == "CANCELLED" and d["next_due"] is None and d["remaining"] == 0
    assert d["missed"] == 2                                    # both passed before it was cancelled

    t = rep["totals"]
    assert t["count"] == 4 and t["total"] == D("900.01") + D("450.00") + D("500.00") + D("200.00")
    assert t["paid"] == D("600.00") and t["missed"] == 4
    assert {k: v["count"] for k, v in rep["by_status"].items()} == {
        "ACTIVE": 1, "BROKEN": 1, "COMPLETED": 1, "CANCELLED": 1}


async def test_status_filter_uses_todays_status(school, plans):
    s = school
    for status, kid in (("ACTIVE", "Kid00"), ("BROKEN", "Kid01"), ("COMPLETED", "Kid02"),
                        ("CANCELLED", "Kid03")):
        rows = (await report(s, plan_status=status))["rows"]
        assert [r["student_name"] for r in rows] == [f"{kid} Moyo"], status
    # Unknown status words are ignored (all rows).
    assert len((await report(s, plan_status="NONSENSE"))["rows"]) == 4


async def test_date_class_and_grade_filters(db, school, plans):
    s = school
    rows = (await report(s, date_from=TODAY - timedelta(days=40), date_to=TODAY))["rows"]
    assert {r["student_name"] for r in rows} == {"Kid00 Moyo", "Kid01 Moyo", "Kid02 Moyo"}
    rows = (await report(s, date_to=TODAY - timedelta(days=50)))["rows"]
    assert [r["student_name"] for r in rows] == ["Kid03 Moyo"]

    tigers = SchoolClass(id=uuid.uuid4(), tenant_id=s["tenant_id"], name="Tigers", is_active=True)
    db.add(tigers)
    await db.flush()
    kid = await db.get(type(s["kids"][1]), s["kids"][1].id)
    kid.class_id = tigers.id
    await db.commit()
    rows = (await report(s, class_id=tigers.id))["rows"]
    assert [(r["student_name"], r["class_name"]) for r in rows] == [("Kid01 Moyo", "Tigers")]
    assert len((await report(s, class_id=s["cls"].id))["rows"]) == 3
    assert (await report(s, grade_level_id=uuid.uuid4()))["rows"] == []


async def test_tenant_isolation(db, school, other_school, plans):
    mine = await report(school)
    theirs_plan = await add_plan(db, other_school, 0, [(TODAY + timedelta(days=3), "700.00")])
    assert theirs_plan.id not in {r["id"] for r in (await report(school))["rows"]}
    assert len((await report(school))["rows"]) == len(mine["rows"]) == 4
    other = await report(other_school)
    assert [r["id"] for r in other["rows"]] == [theirs_plan.id]
    assert other["totals"]["total"] == D("700.00")


async def test_report_never_carries_cancel_reasons_or_notes(school, plans):
    rep = await report(school)
    for r in rep["rows"]:
        assert "notes" not in r and "cancel_reason" not in r
    text = repr(rep)
    assert SECRET_NOTE not in text and SECRET_REASON not in text


def test_regular_instalment_amount():
    assert reports._regular_amount([D("333.33"), D("333.33"), D("333.34")]) == D("333.33")
    assert reports._regular_amount([D("500.00")]) == D("500.00")
    assert reports._regular_amount([D("200.00"), D("250.00")]) is None
    assert reports._regular_amount([]) is None
