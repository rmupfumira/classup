"""School-finance phase 7: fee reports for the principal and the bursar.

Acceptance: every report's totals equal sums computed straight from the
ledger tables (invoices, payments, allocations, credit notes, refunds,
invoice lines), and the fee overview agrees with the /billing summary.

The school is built through the real service calls (fees, categories,
sibling discount, bursary, invoice generation, payments, overpayment,
reversal, credit notes, refund, cancelled invoice, draft) acting as the
school admin. A few dates are moved back in SQL so the monthly summary
and the age buckets have more than one month / bucket to show.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest_asyncio
from sqlalchemy import select, text, update

from app.models import SchoolClass
from app.models.billing import (
    BillingCreditNote,
    BillingInvoice,
    BillingInvoiceItem,
    BillingPayment,
    BillingPaymentAllocation,
    BillingRefund,
)
from app.models.grade_level import GradeLevel
from app.models.student import Student
from app.schemas.billing import (
    FeeAdjustmentCreate,
    FeeCategoryCreate,
    FeeItemCreate,
    GenerateInvoicesRequest,
    PaymentCreate,
    PaymentMethod,
)
from app.services import billing_credit_service as credit
from app.services import billing_report_service as reports
from app.services import fee_setup_service
from app.services.billing_report_service import ReportFilters
from app.services.billing_service import get_billing_service
from tests.test_services import billing_scenario_support as bs
from tests.test_services import wa_c_support as s

D = Decimal
TODAY = date.today()
ISSUED_OUT = ("DRAFT", "CANCELLED")
OPEN = ("SENT", "PARTIALLY_PAID", "OVERDUE")


def _month_start(d: date) -> date:
    return d.replace(day=1)


def _month_end(d: date) -> date:
    nxt = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
    return nxt - timedelta(days=1)


async def _build(fam) -> dict:
    """The mixed school. Zaria and Thabo (siblings, class A, grade 1);
    Themba (class B, grade 2, bursary, transport)."""
    zaria, thabo = fam.children
    themba = fam.other_child
    svc = get_billing_service()
    out: dict = {"zaria": zaria, "thabo": thabo, "themba": themba}

    async def setup(db):
        g1 = GradeLevel(id=uuid.uuid4(), tenant_id=fam.tenant_id, name="Grade 1 R7", code="G1R7")
        g2 = GradeLevel(id=uuid.uuid4(), tenant_id=fam.tenant_id, name="Grade 2 R7", code="G2R7")
        db.add_all([g1, g2])
        await db.flush()
        cls_a = await db.get(SchoolClass, fam.school_class.id)
        cls_a.grade_level_id = g1.id
        cls_b = SchoolClass(id=uuid.uuid4(), tenant_id=fam.tenant_id, name="Grade 2B R7",
                            is_active=True, grade_level_id=g2.id)
        db.add(cls_b)
        await db.flush()
        await db.execute(update(Student).where(Student.id == themba.id).values(class_id=cls_b.id))
        # Zaria is the elder: Thabo gets the second-child discount.
        await db.execute(update(Student).where(Student.id == zaria.id)
                         .values(date_of_birth=date(2015, 3, 1)))
        await db.execute(update(Student).where(Student.id == thabo.id)
                         .values(date_of_birth=date(2017, 5, 1)))
        tuition_cat = await fee_setup_service.create_category(db, FeeCategoryCreate(name="Tuition R7"))
        transport_cat = await fee_setup_service.create_category(db, FeeCategoryCreate(name="Transport R7"))
        tuition = await svc.create_fee_item(db, FeeItemCreate(
            name="Tuition", amount=D("1000.00"), frequency="MONTHLY", category_id=tuition_cat.id))
        transport = await svc.create_fee_item(db, FeeItemCreate(
            name="Bus", amount=D("300.00"), frequency="MONTHLY", applies_to="CLASS",
            class_id=cls_b.id, category_id=transport_cat.id))
        await fee_setup_service.create_adjustment(db, FeeAdjustmentCreate(
            name="Second child", kind="SIBLING", method="PERCENT", value=D("10"),
            sibling_position=2))
        await fee_setup_service.create_adjustment(db, FeeAdjustmentCreate(
            name="Themba bursary", kind="BURSARY", method="FIXED", value=D("200"),
            scope="STUDENT", student_id=themba.id, fee_item_id=tuition.id))
        return {"g1": g1.id, "g2": g2.id, "cls_a": cls_a.id, "cls_b": cls_b.id,
                "tuition_cat": tuition_cat.id, "transport_cat": transport_cat.id,
                "tuition": tuition.id, "transport": transport.id}
    out.update(await bs.as_admin(fam, setup))

    async def generate(db):
        invs = await svc.generate_invoices(db, GenerateInvoicesRequest(
            class_id=out["cls_a"], student_ids=[zaria.id, thabo.id, themba.id],
            fee_item_ids=[out["tuition"], out["transport"]],
            billing_period_start=_month_start(TODAY), billing_period_end=_month_end(TODAY),
            due_date=TODAY - timedelta(days=40), send=True,
        ))
        return {inv.student_id: bs.Inv(inv.id, inv.invoice_number) for inv in invs}
    gen = await bs.as_admin(fam, generate)
    out["gen"] = gen

    # Due dates for the age buckets: Zaria 31-60, Thabo over 90, Themba 1-30.
    async def dues(db):
        await db.execute(update(BillingInvoice).where(BillingInvoice.id == gen[thabo.id].id)
                         .values(due_date=TODAY - timedelta(days=100)))
        await db.execute(update(BillingInvoice).where(BillingInvoice.id == gen[themba.id].id)
                         .values(due_date=TODAY - timedelta(days=10)))
    await bs.as_admin(fam, dues)

    out["zaria_extra"] = await bs.new_invoice(fam, zaria, "500.00", due=TODAY + timedelta(days=14))
    out["thabo_extra"] = await bs.new_invoice(fam, thabo, "400.00", due=TODAY + timedelta(days=5))
    out["themba_draft"] = await bs.new_invoice(fam, themba, "250.00", send=False)

    async def pay(db, *, inv=None, child=None, amount, method=PaymentMethod.EFT, on=TODAY):
        p = await svc.record_payment(db, PaymentCreate(
            invoice_id=inv.id if inv else None, student_id=None if inv else child.id,
            amount=D(amount), payment_method=method, payment_date=on))
        return p.id

    # Partial payment, and one with no invoice (oldest first matches it).
    out["p_zaria"] = await bs.as_admin(fam, lambda db: pay(db, inv=gen[zaria.id], amount="300.00"))
    out["p_zaria_free"] = await bs.as_admin(
        fam, lambda db: pay(db, child=zaria, amount="150.00", method=PaymentMethod.CASH))
    # Overpayment: the rest goes to Thabo's 400 invoice, which is then
    # cancelled, so that money is account credit.
    out["p_thabo"] = await bs.as_admin(fam, lambda db: pay(
        db, inv=gen[thabo.id], amount="1200.00", on=TODAY - timedelta(days=35)))
    # A cheque that bounced, and cash that stood.
    out["p_themba_cheque"] = await bs.as_admin(fam, lambda db: pay(
        db, inv=gen[themba.id], amount="500.00", method=PaymentMethod.CHEQUE))
    out["p_themba_cash"] = await bs.as_admin(fam, lambda db: pay(
        db, inv=gen[themba.id], amount="200.00", method=PaymentMethod.CASH))
    await bs.as_admin(fam, lambda db: credit.reverse_payment(db, out["p_themba_cheque"], "Cheque bounced"))

    # Credit notes: one that counts, one on the invoice cancelled next.
    await bs.as_admin(fam, lambda db: credit.issue_credit_note(
        db, gen[zaria.id].id, D("100.00"), "Absent two weeks"))
    await bs.as_admin(fam, lambda db: credit.issue_credit_note(
        db, out["thabo_extra"].id, D("50.00"), "Wrong amount"))
    await bs.cancel(fam, out["thabo_extra"])
    # Pay part of Thabo's credit back.
    await bs.as_admin(fam, lambda db: credit.record_refund(
        db, thabo.id, D("100.00"), reason="Family asked", refund_date=TODAY))
    await bs.mark_overdue(fam)

    # Spread the issue dates over months for the monthly summary.
    two_months_ago = datetime.now(UTC) - timedelta(days=62)

    async def back(db):
        await db.execute(update(BillingInvoice).where(BillingInvoice.id == gen[thabo.id].id)
                         .values(sent_at=two_months_ago))
    await bs.as_admin(fam, back)
    return out


@pytest_asyncio.fixture
async def school(db, monkeypatch):
    bs.silence_notifications(monkeypatch)
    fam = await s.make_family(db, n_children=2, with_data=False)
    await bs.set_currency(db, fam, "ZAR")
    # A second school with its own invoice and payment: never counted here.
    other = await s.make_family(db, n_children=1, with_data=False)
    await bs.set_currency(db, other, "ZAR")
    try:
        data = await _build(fam)
        other_inv = await bs.new_invoice(other, other.children[0], "777.00")
        await bs.pay(other, other_inv, "77.00")
        data.update(fam=fam, other=other)
        yield data
    finally:
        await s.cleanup(fam)
        await s.cleanup(other)


async def _run(fam, fn):
    return await bs.as_admin(fam, fn, commit=False)


# ---------------------------------------------------------------------------
# Figures straight from the tables
# ---------------------------------------------------------------------------

async def _ledger(fam) -> dict:
    """Totals computed directly from the rows, without the report code."""
    async def fn(db):
        tid = fam.tenant_id
        invs = list((await db.execute(select(BillingInvoice).where(
            BillingInvoice.tenant_id == tid, BillingInvoice.deleted_at.is_(None)))).scalars())
        issued = [i for i in invs if i.status not in ISSUED_OUT]
        issued_ids = {i.id for i in issued}
        pays = list((await db.execute(select(BillingPayment).where(
            BillingPayment.tenant_id == tid, BillingPayment.deleted_at.is_(None)))).scalars())
        standing = {p.id: p for p in pays if p.reversed_at is None}
        allocs = list((await db.execute(select(BillingPaymentAllocation).where(
            BillingPaymentAllocation.tenant_id == tid,
            BillingPaymentAllocation.deleted_at.is_(None)))).scalars())
        notes = list((await db.execute(select(BillingCreditNote).where(
            BillingCreditNote.tenant_id == tid, BillingCreditNote.deleted_at.is_(None)))).scalars())
        refunds = list((await db.execute(select(BillingRefund).where(
            BillingRefund.tenant_id == tid, BillingRefund.deleted_at.is_(None)))).scalars())
        lines = list((await db.execute(select(BillingInvoiceItem).where(
            BillingInvoiceItem.invoice_id.in_(issued_ids)))).scalars()) if issued_ids else []
        z = D("0.00")
        matched_standing = sum((a.amount for a in allocs if a.payment_id in standing), z)
        return {
            "billed": sum((i.total_amount for i in issued), z),
            "billed_count": len(issued),
            "collected": sum((a.amount for a in allocs
                              if a.payment_id in standing and a.invoice_id in issued_ids), z),
            "credited": sum((n.amount for n in notes if n.invoice_id in issued_ids), z),
            "credited_cancelled": sum((n.amount for n in notes if n.invoice_id not in issued_ids), z),
            "outstanding": sum((i.balance for i in issued if i.status in OPEN), z),
            "overdue": sum((i.balance for i in issued if i.status == "OVERDUE"), z),
            "received": sum((p.amount for p in pays), z),
            "standing": sum((p.amount for p in standing.values()), z),
            "reversed": sum((p.amount for p in pays if p.reversed_at is not None), z),
            "matched_standing": matched_standing,
            "refunds": sum((r.amount for r in refunds), z),
            "credit_held": sum((p.amount for p in standing.values()), z) - matched_standing
                           - sum((r.amount for r in refunds), z),
            "discounts": -sum((ln.total_amount for ln in lines if ln.line_type == "ADJUSTMENT"), z),
            "lines": sum((ln.total_amount for ln in lines), z),
            "invoices": invs,
        }
    return await _run(fam, fn)


# ---------------------------------------------------------------------------
# Overview
# ---------------------------------------------------------------------------

async def test_overview_equals_billing_summary_and_ledger(school):
    fam = school["fam"]
    ov = await _run(fam, lambda db: reports.overview(db))
    summary = await _run(fam, lambda db: get_billing_service().get_billing_summary(db))
    held = await _run(fam, lambda db: credit.school_credit_total(db))
    led = await _ledger(fam)

    assert ov.billed == summary.total_invoiced == led["billed"]
    assert ov.collected == summary.total_collected == led["collected"]
    assert ov.outstanding == summary.total_outstanding == led["outstanding"]
    assert ov.overdue == summary.total_overdue == led["overdue"]
    assert ov.credited == summary.total_credited == led["credited"]
    assert ov.invoice_count == summary.invoice_count == led["billed_count"]
    assert ov.overdue_count == summary.overdue_count
    assert ov.payment_count == summary.payment_count
    assert ov.account_credit == summary.total_unmatched == held == led["credit_held"]
    assert ov.refunds == led["refunds"] == D("100.00")
    assert ov.credit_note_count == 1
    # Billed per fee category adds up to billed (lines = invoice totals).
    assert sum((c["billed"] for c in ov.by_category), D("0")) == ov.billed == led["lines"]
    from app.web.billing import fee_collection_rate
    assert ov.collection_rate == fee_collection_rate(summary)

    # The scenario as built: tuition 1000 x3 less 10 % sibling and 200
    # bursary, bus 300, plus Zaria's 500 (Thabo's 400 cancelled, draft out).
    assert ov.billed == D("1000") + D("900") + D("1100") + D("500")
    assert ov.collected == D("300") + D("150") + D("900") + D("200")
    assert ov.account_credit == D("200.00")  # 300 over-paid, 100 refunded


async def test_overview_filters(school):
    fam = school["fam"]
    by_class = await _run(fam, lambda db: reports.overview(db, ReportFilters(class_id=school["cls_b"])))
    by_grade = await _run(fam, lambda db: reports.overview(db, ReportFilters(grade_level_id=school["g2"])))
    for ov in (by_class, by_grade):
        assert ov.billed == D("1100.00") and ov.invoice_count == 1
        assert ov.collected == D("200.00")  # the bounced cheque doesn't count
        assert ov.outstanding == D("900.00") and ov.refunds == 0 and ov.account_credit == 0
    # Category: invoices that include a bus fee (Themba's).
    by_cat = await _run(fam, lambda db: reports.overview(db, ReportFilters(category_id=school["transport_cat"])))
    assert by_cat.billed == D("1100.00")
    # Date range: Thabo's invoice was issued two months ago.
    since = TODAY - timedelta(days=30)
    recent = await _run(fam, lambda db: reports.overview(db, ReportFilters(date_from=since)))
    assert recent.billed == D("1000") + D("1100") + D("500")
    old = await _run(fam, lambda db: reports.overview(db, ReportFilters(date_to=since)))
    assert old.billed == D("900.00") and old.collected == D("900.00")


# ---------------------------------------------------------------------------
# Outstanding by age
# ---------------------------------------------------------------------------

async def test_outstanding_by_age_totals_and_buckets(school):
    fam = school["fam"]
    rep = await _run(fam, lambda db: reports.outstanding_by_age(db))
    led = await _ledger(fam)
    t = rep["totals"]
    assert t["outstanding"] == led["outstanding"]
    assert sum((t[k] for k, _ in reports.AGE_BUCKETS), D("0")) == t["outstanding"]
    for row in rep["rows"]:
        assert sum((row[k] for k, _ in reports.AGE_BUCKETS), D("0")) == row["outstanding"]
    rows = {r["student_name"]: r for r in rep["rows"]}
    # Zaria: 1000 - 100 credit note - 450 paid = 450 (31-60), 500 not yet due.
    assert rows["Zaria Moyo"]["d60"] == D("450.00") and rows["Zaria Moyo"]["current"] == D("500.00")
    assert rows["Zaria Moyo"]["class_name"] == "Grade 3A" and rows["Zaria Moyo"]["grade_name"] == "Grade 1 R7"
    assert rows["Zaria Moyo"]["parents"][0]["name"] == "Amara Moyo"
    # Thabo paid in full (overpaid): not listed.
    assert "Thabo Moyo" not in rows
    assert rows["Themba Dube"]["d30"] == D("900.00")
    assert rows["Themba Dube"]["parents"][0]["name"] == "Sipho Dube"
    # Owing most first.
    assert [r["student_name"] for r in rep["rows"]] == ["Zaria Moyo", "Themba Dube"]
    only_b = await _run(fam, lambda db: reports.outstanding_by_age(db, ReportFilters(class_id=school["cls_b"])))
    assert [r["student_name"] for r in only_b["rows"]] == ["Themba Dube"]


# ---------------------------------------------------------------------------
# Registers
# ---------------------------------------------------------------------------

async def test_invoice_register_totals(school):
    fam = school["fam"]
    rep = await _run(fam, lambda db: reports.invoice_register(db))
    led = await _ledger(fam)
    assert rep["totals"]["billed"] == led["billed"]
    assert rep["totals"]["billed_count"] == led["billed_count"]
    assert rep["totals"]["outstanding"] == led["outstanding"]
    assert rep["totals"]["count"] == len(led["invoices"]) == len(rep["rows"])
    assert rep["by_status"]["DRAFT"]["total"] == D("250.00")
    assert rep["by_status"]["CANCELLED"]["count"] == 1
    assert sum((r["total"] for r in rep["rows"] if r["status"] not in ISSUED_OUT), D("0")) == led["billed"]
    only_draft = await _run(fam, lambda db: reports.invoice_register(db, ReportFilters(status="DRAFT")))
    assert [r["invoice_number"] for r in only_draft["rows"]] == [school["themba_draft"].number]
    assert only_draft["totals"]["billed"] == 0
    # Screen limit: totals still cover everything.
    capped = await _run(fam, lambda db: reports.invoice_register(db, limit=2))
    assert len(capped["rows"]) == 2 and capped["more"] and capped["totals"]["billed"] == led["billed"]


async def test_payment_register_totals(school):
    fam = school["fam"]
    rep = await _run(fam, lambda db: reports.payment_register(db))
    led = await _ledger(fam)
    t = rep["totals"]
    assert t["received"] == led["received"]
    assert t["reversed"] == led["reversed"] == D("500.00") and t["reversed_count"] == 1
    assert t["standing"] == led["standing"]
    assert t["matched"] == led["matched_standing"]
    assert t["standing"] - t["matched"] - led["refunds"] == led["credit_held"]
    assert [r["reversal_reason"] for r in rep["reversed"]] == ["Cheque bounced"]
    assert sum((r["amount"] for r in rep["rows"]), D("0")) == t["standing"]
    assert sum((r["unmatched"] for r in rep["rows"]), D("0")) == t["unmatched"]
    assert sum((m["amount"] for m in rep["by_method"]), D("0")) == t["standing"]
    cash = await _run(fam, lambda db: reports.payment_register(db, ReportFilters(method="CASH")))
    assert cash["totals"]["standing"] == D("350.00")
    thabo = next(r for r in rep["rows"] if r["student_name"] == "Thabo Moyo")
    assert thabo["unmatched"] == D("300.00") and school["gen"][school["thabo"].id].number in thabo["invoices"]


async def test_credit_register_totals(school):
    fam = school["fam"]
    rep = await _run(fam, lambda db: reports.credit_register(db))
    led = await _ledger(fam)
    summary = await _run(fam, lambda db: get_billing_service().get_billing_summary(db))
    t = rep["totals"]
    assert t["credit_notes"] == led["credited"] == summary.total_credited == D("100.00")
    assert t["not_counted"] == led["credited_cancelled"] == D("50.00")
    assert t["refunds"] == led["refunds"] and t["refund_count"] == 1
    assert {(r["reason"], r["counted"]) for r in rep["credit_notes"]} == {
        ("Absent two weeks", True), ("Wrong amount", False)}
    assert rep["refunds"][0]["reason"] == "Family asked"


async def test_discounts_by_type_and_learner(school):
    fam = school["fam"]
    rep = await _run(fam, lambda db: reports.discounts(db))
    led = await _ledger(fam)
    assert rep["totals"]["amount"] == led["discounts"] == D("300.00")
    types = {t["kind"]: t["amount"] for t in rep["by_type"]}
    assert types == {"BURSARY": D("200.00"), "SIBLING": D("100.00")}
    assert sum((r["amount"] for r in rep["by_learner"]), D("0")) == rep["totals"]["amount"]
    themba = next(r for r in rep["by_learner"] if r["student_name"] == "Themba Dube")
    assert themba["types"] == "Bursary" and themba["amount"] == D("200.00")
    bus = await _run(fam, lambda db: reports.discounts(db, ReportFilters(category_id=school["transport_cat"])))
    assert bus["totals"]["amount"] == 0


# ---------------------------------------------------------------------------
# Monthly summary
# ---------------------------------------------------------------------------

async def test_monthly_summary_rolls_forward_to_the_ledger(school):
    fam = school["fam"]
    rep = await _run(fam, lambda db: reports.monthly_summary(db))
    led = await _ledger(fam)
    summary = await _run(fam, lambda db: get_billing_service().get_billing_summary(db))
    held = await _run(fam, lambda db: credit.school_credit_total(db))
    assert len(rep["months"]) == 12 and rep["months"][-1]["month"] == TODAY.strftime("%Y-%m")
    t = rep["totals"]
    assert rep["opening"] == 0
    assert t["billed"] == led["billed"]
    assert t["collected"] == led["standing"]
    assert t["credits"] == led["credited"]
    assert t["refunds"] == led["refunds"]
    # Closing balance owed = outstanding fees less account credit.
    assert rep["closing"] == summary.total_outstanding - held
    running = rep["opening"]
    for m in rep["months"]:
        running += m["billed"] - m["collected"] - m["credits"] + m["refunds"]
        assert m["closing"] == running
    # Thabo's invoice sits two months back; his payment 35 days back.
    by_month = {m["month"]: m for m in rep["months"]}
    two_back = (datetime.now(UTC) - timedelta(days=62)).strftime("%Y-%m")
    assert by_month[two_back]["billed"] >= D("900.00")

    # A later start: what came before is the opening balance.
    start = _month_start(TODAY)
    late = await _run(fam, lambda db: reports.monthly_summary(db, ReportFilters(date_from=start)))
    assert len(late["months"]) == 1
    assert late["closing"] == rep["closing"]
    assert late["opening"] == rep["months"][-2]["closing"]


# ---------------------------------------------------------------------------
# Expected income
# ---------------------------------------------------------------------------

async def test_expected_income_matches_the_fee_engine(school):
    fam = school["fam"]
    svc = get_billing_service()
    nxt = date(*reports.next_month_of(TODAY), 1)
    exp = await _run(fam, lambda db: reports.expected_income(db))
    assert (exp.year, exp.month) == (nxt.year, nxt.month)

    async def preview(db):
        total = D("0")
        for child in (school["zaria"], school["thabo"], school["themba"]):
            for charge in await svc.preview_charges(db, child.id, nxt):
                total += charge.amount + sum((a.amount for a in charge.adjustments), D("0"))
        return total
    assert exp.total == await _run(fam, preview) == D("3000.00")
    assert exp.fees == D("3300.00") and exp.discounts == D("300.00") and exp.learners == 3
    assert sum((c["amount"] for c in exp.by_category), D("0")) == exp.total

    # This month is already billed: nothing more expected for it.
    now = await _run(fam, lambda db: reports.expected_income(db, TODAY.year, TODAY.month))
    assert now.total == 0
    bus = await _run(fam, lambda db: reports.expected_income(
        db, f=ReportFilters(category_id=school["transport_cat"])))
    assert bus.total == D("300.00")
    only_a = await _run(fam, lambda db: reports.expected_income(db, f=ReportFilters(class_id=school["cls_a"])))
    assert only_a.total == D("1900.00")


# ---------------------------------------------------------------------------
# Isolation and SQL aggregation
# ---------------------------------------------------------------------------

async def test_other_school_sees_only_its_own(school):
    other = school["other"]
    ov = await _run(other, lambda db: reports.overview(db))
    assert ov.billed == D("777.00") and ov.collected == D("77.00")
    for fn in (reports.invoice_register, reports.payment_register, reports.credit_register):
        rep = await _run(other, lambda db, fn=fn: fn(db))
        text_ = repr(rep)
        for key in ("zaria", "thabo", "themba"):
            assert str(school[key].id) not in text_
    age = await _run(other, lambda db: reports.outstanding_by_age(db))
    assert [r["student_id"] for r in age["rows"]] == [other.children[0].id]


async def test_reports_query_count_does_not_grow(school):
    """Aggregated in SQL: more invoices and payments, same statements."""
    from sqlalchemy import event

    fam = school["fam"]

    async def count(fn):
        async def run(db):
            n = 0

            def bump(*_a, **_k):
                nonlocal n
                n += 1
            engine = db.bind.sync_engine if hasattr(db.bind, "sync_engine") else db.get_bind()
            event.listen(engine, "before_cursor_execute", bump)
            try:
                await fn(db)
            finally:
                event.remove(engine, "before_cursor_execute", bump)
            return n
        return await _run(fam, run)

    fns = [reports.overview, reports.outstanding_by_age, reports.invoice_register,
           reports.payment_register, reports.credit_register, reports.discounts,
           reports.monthly_summary]
    before = [await count(fn) for fn in fns]
    for _ in range(3):
        inv = await bs.new_invoice(fam, school["zaria"], "60.00", due=TODAY - timedelta(days=70))
        await bs.pay(fam, inv, "10.00")
    after = [await count(fn) for fn in fns]
    assert after == before
    assert max(before) <= 5


async def test_reports_never_write(school):
    """Reports are reads: no audit rows, nothing changed."""
    fam = school["fam"]

    async def snapshot(db):
        return (await db.execute(text(
            "SELECT (SELECT count(*) FROM audit_logs WHERE tenant_id = :t), "
            "(SELECT max(updated_at) FROM billing_invoices WHERE tenant_id = :t)"),
            {"t": fam.tenant_id})).one()
    before = await _run(fam, snapshot)
    for fn in (reports.overview, reports.outstanding_by_age, reports.monthly_summary,
               reports.expected_income):
        await _run(fam, lambda db, fn=fn: fn(db))
    assert await _run(fam, snapshot) == before
