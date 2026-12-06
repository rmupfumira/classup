"""School-finance phase 8: financial audit events with before / after.

Every financial write records exactly one audit row (action, resource,
``details.before`` / ``details.after`` with only the changed fields, money
as strings). Built through the real service calls acting as the school
admin; the request-level tests go through the app (audit middleware
included) to check there is one row per request, none for GETs, and the
generic middleware row only when the request failed. Automatic changes
(overdue marking, arrangement status, the automatic invoice run) name the
system. A failed audit write never blocks the money operation.

Parent notifications are switched off; nothing is sent.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest_asyncio
from sqlalchemy import delete, select, text

from app.models import AuditLog
from app.models.billing import BillingPayment
from app.schemas.billing import (
    FeeAdjustmentCreate,
    FeeAdjustmentUpdate,
    FeeArrangementSet,
    FeeCategoryCreate,
    FeeCategoryUpdate,
    FeeItemCreate,
    FeeItemUpdate,
    GenerateInvoicesRequest,
    InvoiceUpdate,
    PaymentCreate,
    PaymentMethod,
)
from app.services import billing_credit_service as credit
from app.services import billing_plan_service as plans
from app.services import billing_reminder_service as reminders
from app.services import fee_setup_service as fee_setup
from app.services import finance_audit
from app.services.accounting_service import get_accounting_service
from app.services.billing_service import get_billing_service
from app.utils.rls import rls_bypass, tenant_scope, without_bypass
from tests.test_services import billing_scenario_support as bs
from tests.test_services import wa_c_support as s

TODAY = date.today()
D = Decimal


@pytest_asyncio.fixture
async def fam(db, monkeypatch):
    bs.silence_notifications(monkeypatch)
    family = await s.make_family(db, n_children=2, with_data=False)
    await bs.set_currency(db, family, "ZAR")
    try:
        yield family
    finally:
        await _drop_rows(family.tenant_id)
        await s.cleanup(family)


async def _drop_rows(tenant_id) -> None:
    from app.database import get_db_context

    with rls_bypass("test: audit rows outlive their school"):
        async with get_db_context() as db:
            await db.execute(delete(AuditLog).where(AuditLog.tenant_id == tenant_id))
            await db.commit()


async def _rows(fam, prefix: str = "") -> list[AuditLog]:
    async def fn(db):
        return list((await db.execute(
            select(AuditLog).where(AuditLog.tenant_id == fam.tenant_id,
                                   AuditLog.action.startswith(prefix))
            .order_by(AuditLog.created_at)
        )).scalars())
    return await bs.as_admin(fam, fn, commit=False)


async def _one(fam, action: str) -> AuditLog:
    rows = [r for r in await _rows(fam) if r.action == action]
    assert len(rows) == 1, [r.action for r in await _rows(fam)]
    return rows[0]


async def _count(fam) -> int:
    return len(await _rows(fam))


async def _do(fam, fn):
    return await bs.as_admin(fam, fn)


def _changes(row) -> tuple[dict, dict]:
    return row.details["before"], row.details["after"]


# ---------------------------------------------------------------------------
# The helper itself
# ---------------------------------------------------------------------------

def test_diff_keeps_changed_fields_only_and_money_as_strings():
    b, a = finance_audit.diff({"amount": D("1500"), "name": "Tuition", "due_date": date(2027, 1, 31)},
                              {"amount": D("1800.00"), "name": "Tuition", "due_date": date(2027, 1, 31)})
    assert b == {"amount": "1500.00"} and a == {"amount": "1800.00"}
    created_b, created_a = finance_audit.diff({}, {"amount": D("12.5"), "notes": None})
    assert created_b == {} and created_a == {"amount": "12.50"}
    removed_b, removed_a = finance_audit.diff({"amount": D("3"), "notes": ""}, None)
    assert removed_b == {"amount": "3.00"} and removed_a == {}
    # Empty text vs not set is no change; a real change next to it still shows.
    assert finance_audit.diff({"notes": None, "name": "A"}, {"notes": "", "name": "B"}) == (
        {"name": "A"}, {"name": "B"})
    assert finance_audit.plain(D("0.155")) == "0.155"
    assert finance_audit.plain(uuid.UUID(int=1)) == str(uuid.UUID(int=1))


def test_every_action_has_school_words():
    words = finance_audit.page_words()
    assert words["actions"]["billing.payments.reverse"] == "Payment reversed"
    assert words["values"]["status"]["SENT"] == "Awaiting payment"
    for jargon in ("allocation", "receivable", "ledger", "debtor"):
        assert not any(jargon in label.lower() for label in words["actions"].values())


# ---------------------------------------------------------------------------
# Fees, categories, arrangements, discounts
# ---------------------------------------------------------------------------

async def test_fee_item_create_update_delete(fam):
    svc = get_billing_service()
    fee = await _do(fam, lambda db: svc.create_fee_item(db, FeeItemCreate(
        name="Tuition", amount=D("1500.00"))))
    row = await _one(fam, "billing.fee_items.create")
    assert row.resource_type == "billing_fee_item" and row.resource_id == str(fee.id)
    assert row.details["before"] == {}
    assert row.details["after"]["amount"] == "1500.00"
    assert row.details["after"]["name"] == "Tuition"
    assert row.user_id == fam.admin.id and row.user_role == "SCHOOL_ADMIN"
    assert row.user_name == "Ada Admin" and row.method is None

    await _do(fam, lambda db: svc.update_fee_item(db, fee.id, FeeItemUpdate(amount=D("1800"))))
    row = await _one(fam, "billing.fee_items.update")
    assert _changes(row) == ({"amount": "1500.00"}, {"amount": "1800.00"})

    await _do(fam, lambda db: svc.delete_fee_item(db, fee.id))
    row = await _one(fam, "billing.fee_items.delete")
    assert row.details["after"] == {}
    assert row.details["before"]["amount"] == "1800.00"
    assert await _count(fam) == 3


async def test_categories_arrangements_and_discounts(fam):
    zaria = fam.children[0]
    cat = await _do(fam, lambda db: fee_setup.create_category(db, FeeCategoryCreate(name="Transport fees")))
    await _do(fam, lambda db: fee_setup.update_category(db, cat.id, FeeCategoryUpdate(name="Bus fees")))
    await _do(fam, lambda db: fee_setup.delete_category(db, cat.id))
    assert _changes(await _one(fam, "billing.fee_categories.update")) == (
        {"name": "Transport fees"}, {"name": "Bus fees"})
    await _one(fam, "billing.fee_categories.create")
    await _one(fam, "billing.fee_categories.delete")

    fee = await _do(fam, lambda db: get_billing_service().create_fee_item(db, FeeItemCreate(
        name="Tuition", amount=D("1000.00"))))
    arr = await _do(fam, lambda db: fee_setup.set_arrangement(db, zaria.id, FeeArrangementSet(
        fee_item_id=fee.id, kind="OVERRIDE", amount=D("800.00"), reason="Agreed with the head")))
    row = await _one(fam, "billing.fee_arrangements.set")
    assert row.details["after"]["amount"] == "800.00"
    assert row.details["student_name"] == "Zaria Moyo"
    await _do(fam, lambda db: fee_setup.remove_arrangement(db, zaria.id, arr.id))
    await _one(fam, "billing.fee_arrangements.remove")

    adj = await _do(fam, lambda db: fee_setup.create_adjustment(db, FeeAdjustmentCreate(
        name="Second child", kind="SIBLING", method="PERCENT", value=D("10"))))
    await _do(fam, lambda db: fee_setup.update_adjustment(db, adj.id, FeeAdjustmentUpdate(value=D("15"))))
    await _do(fam, lambda db: fee_setup.delete_adjustment(db, adj.id))
    assert _changes(await _one(fam, "billing.fee_adjustments.update")) == (
        {"value": "10.00"}, {"value": "15.00"})
    await _one(fam, "billing.fee_adjustments.create")
    await _one(fam, "billing.fee_adjustments.delete")


# ---------------------------------------------------------------------------
# Invoices
# ---------------------------------------------------------------------------

async def test_invoice_create_send_edit_cancel(fam):
    zaria = fam.children[0]
    inv = await bs.new_invoice(fam, zaria, "500.00", send=False)
    row = await _one(fam, "billing.invoices.create")
    assert row.details["after"]["status"] == "DRAFT"
    assert row.details["after"]["total_amount"] == "500.00"
    assert row.details["after"]["lines"] == ["Tuition: 500.00"]
    assert "ZAR 500.00" in row.details["summary"]

    await _do(fam, lambda db: get_billing_service().send_invoice(db, inv.id))
    row = await _one(fam, "billing.invoices.send")
    b, a = _changes(row)
    assert b["status"] == "DRAFT" and a["status"] == "SENT" and "sent_at" in a

    new_due = TODAY + timedelta(days=30)
    await _do(fam, lambda db: get_billing_service().update_invoice(
        db, inv.id, InvoiceUpdate(due_date=new_due)))
    row = await _one(fam, "billing.invoices.update")
    assert row.details["after"] == {"due_date": new_due.isoformat()}

    await _do(fam, lambda db: get_billing_service().cancel_invoice(db, inv.id))
    row = await _one(fam, "billing.invoices.cancel")
    assert _changes(row) == ({"status": "SENT"}, {"status": "CANCELLED"})
    assert await _count(fam) == 4


async def test_draft_delete_and_generate_one_row_per_run(fam):
    zaria, thabo = fam.children
    draft = await bs.new_invoice(fam, zaria, "200.00", send=False)
    await _do(fam, lambda db: get_billing_service().delete_invoice(db, draft.id))
    await _one(fam, "billing.invoices.delete")

    fee = await _do(fam, lambda db: get_billing_service().create_fee_item(db, FeeItemCreate(
        name="Tuition", amount=D("1200.00"))))
    out = await _do(fam, lambda db: get_billing_service().generate_invoices(db, GenerateInvoicesRequest(
        class_id=fam.school_class.id, student_ids=[zaria.id, thabo.id], fee_item_ids=[fee.id],
        billing_period_start=TODAY.replace(day=1), due_date=TODAY + timedelta(days=7))))
    assert len(out) == 2
    row = await _one(fam, "billing.invoices.generate")
    assert row.details["after"]["invoices_created"] == 2
    assert row.details["after"]["total_amount"] == "2400.00"
    assert len(row.details["items"]) == 2
    assert {i["after"]["total_amount"] for i in row.details["items"]} == {"1200.00"}
    assert any("Zaria Moyo" in i["label"] for i in row.details["items"])


async def test_send_that_uses_account_credit_is_one_row(fam):
    """Sending an invoice that account credit pays at once: the matching is
    part of "invoice sent", not a row of its own."""
    zaria = fam.children[0]
    await _do(fam, lambda db: get_billing_service().record_payment(db, PaymentCreate(
        student_id=zaria.id, amount=D("300.00"), payment_method=PaymentMethod.EFT,
        payment_date=TODAY)))
    inv = await bs.new_invoice(fam, zaria, "500.00", send=False)
    await _do(fam, lambda db: get_billing_service().send_invoice(db, inv.id))
    actions = [r.action for r in await _rows(fam)]
    assert actions == ["billing.payments.record", "billing.invoices.create", "billing.invoices.send"]
    row = await _one(fam, "billing.invoices.send")
    assert row.details["after"]["status"] == "PARTIALLY_PAID"
    assert row.details["after"]["balance"] == "200.00"


# ---------------------------------------------------------------------------
# Payments, matching, credit notes, refunds
# ---------------------------------------------------------------------------

async def test_payment_record_reverse_and_remove(fam):
    zaria = fam.children[0]
    inv = await bs.new_invoice(fam, zaria, "500.00")
    pid = await bs.pay(fam, inv, "700.00")
    row = await _one(fam, "billing.payments.record")
    assert row.resource_id == str(pid)
    after = row.details["after"]
    assert after["amount"] == "700.00" and after["payment_method"] == "EFT"
    assert after["matched"] == "500.00" and after["account_credit"] == "200.00"
    assert after["invoice_number"] == inv.number
    assert "held as account credit" in row.details["summary"]

    await _do(fam, lambda db: credit.reverse_payment(db, pid, "Cheque bounced"))
    row = await _one(fam, "billing.payments.reverse")
    assert row.details["before"]["reversal_reason"] is None
    assert row.details["after"]["reversal_reason"] == "Cheque bounced"
    [item] = row.details["items"]
    assert item["label"] == f"Invoice {inv.number}"
    assert item["before"] == {"status": "PAID", "balance": "0.00"}
    assert item["after"] == {"status": "SENT", "balance": "500.00"}

    other = await bs.pay(fam, inv, "100.00")
    await bs.delete_payment(fam, other)
    row = await _one(fam, "billing.payments.delete")
    assert row.details["before"]["amount"] == "100.00"
    assert row.details["after"]["deleted"] is True
    assert row.details["items"][0]["after"]["balance"] == "500.00"


async def test_match_credit_note_and_refund(fam):
    zaria = fam.children[0]
    await bs.as_admin(fam, lambda db: credit.save_allocation_policy(db, "manual"))
    row = await _one(fam, "billing.settings.allocation")
    assert _changes(row) == ({"allocation_policy": "oldest_first"}, {"allocation_policy": "manual"})

    inv = await bs.new_invoice(fam, zaria, "400.00")
    await _do(fam, lambda db: get_billing_service().record_payment(db, PaymentCreate(
        student_id=zaria.id, amount=D("300.00"), payment_method=PaymentMethod.CASH,
        payment_date=TODAY)))
    await _do(fam, lambda db: credit.match_credit(db, inv.id, D("100.00")))
    row = await _one(fam, "billing.payments.match")
    b, a = _changes(row)
    assert b["balance"] == "400.00" and a["balance"] == "300.00"
    assert b["account_credit"] == "300.00" and a["account_credit"] == "200.00"

    await _do(fam, lambda db: credit.issue_credit_note(db, inv.id, D("50.00"), "Sibling discount"))
    row = await _one(fam, "billing.credit_notes.issue")
    assert row.details["after"]["amount"] == "50.00"
    assert row.details["before"]["balance"] == "300.00" and row.details["after"]["balance"] == "250.00"
    assert row.details["after"]["credit_note_number"].startswith("CN-")

    await _do(fam, lambda db: credit.record_refund(db, zaria.id, D("150.00"), reason="Leaving",
                                                   refund_date=TODAY))
    row = await _one(fam, "billing.refunds.record")
    assert _changes(row)[0]["account_credit"] == "200.00"
    assert row.details["after"]["account_credit"] == "50.00"
    assert row.details["after"]["amount"] == "150.00"


# ---------------------------------------------------------------------------
# Payment arrangements (incl. the job's status changes)
# ---------------------------------------------------------------------------

async def test_arrangement_create_cancel_and_job_status_is_the_system(fam):
    zaria, thabo = fam.children
    inv = await bs.new_invoice(fam, zaria, "900.00")
    plan = await _do(fam, lambda db: plans.create_plan(
        db, zaria.id, invoice_ids=[inv.id], start_date=TODAY + timedelta(days=1),
        instalment_count=3, frequency="MONTHLY"))
    row = await _one(fam, "billing.payment_plans.create")
    assert row.details["after"]["total_amount"] == "900.00"
    assert len(row.details["after"]["instalments"]) == 3
    await _do(fam, lambda db: plans.cancel_plan(db, plan.id, "Family asked to stop"))
    row = await _one(fam, "billing.payment_plans.cancel")
    assert _changes(row)[1] == {"status": "CANCELLED", "cancel_reason": "Family asked to stop"}

    # A second learner's arrangement, paid in full: the job marks it completed.
    inv2 = await bs.new_invoice(fam, thabo, "300.00")
    await _do(fam, lambda db: plans.create_plan(
        db, thabo.id, invoice_ids=[inv2.id], start_date=TODAY + timedelta(days=1),
        instalment_count=1))
    await bs.pay(fam, inv2, "300.00")
    await _do(fam, lambda db: plans.mark_plans(db))     # admin context, still the system
    row = await _one(fam, "billing.payment_plans.status")
    assert row.user_id is None and row.user_role == "SYSTEM"
    assert row.user_name == finance_audit.SYSTEM_NAME and row.details["system"] is True
    assert _changes(row)[1]["status"] == "COMPLETED"
    await _do(fam, lambda db: plans.mark_plans(db))     # nothing changes: no new row
    await _one(fam, "billing.payment_plans.status")

    await _do(fam, lambda db: plans.save_settings(db, 10))
    assert _changes(await _one(fam, "billing.settings.payment_plans")) == (
        {"broken_after_days": 7}, {"broken_after_days": 10})


async def test_overdue_marking_is_one_system_row(fam):
    zaria, thabo = fam.children
    a = await bs.new_invoice(fam, zaria, "100.00", due=TODAY - timedelta(days=3))
    b = await bs.new_invoice(fam, thabo, "200.00", due=TODAY - timedelta(days=1))
    assert await bs.mark_overdue(fam) == 2
    row = await _one(fam, "billing.invoices.mark_overdue")
    assert row.user_id is None and row.user_role == "SYSTEM"
    labels = {i["label"]: i for i in row.details["items"]}
    assert set(labels) == {a.number, b.number}
    assert labels[a.number]["before"] == {"status": "SENT"}
    assert labels[a.number]["after"] == {"status": "OVERDUE"}
    assert await bs.mark_overdue(fam) == 0
    await _one(fam, "billing.invoices.mark_overdue")


async def test_reminder_policy_saved(fam):
    policy = reminders.default_policy()
    policy["enabled"] = True
    await _do(fam, lambda db: reminders.save_policy(db, policy))
    row = await _one(fam, "billing.settings.reminders")
    b, a = _changes(row)
    assert b == {"enabled": False} and a == {"enabled": True}


# ---------------------------------------------------------------------------
# Accounting
# ---------------------------------------------------------------------------

async def test_accounting_writes(fam):
    acc = get_accounting_service()

    async def seed(db):
        await acc.seed_defaults_for_tenant(db, fam.tenant_id)
    await _do(fam, seed)
    assert await _count(fam) == 0   # seeding a new school's books is not a user change

    bank = await _do(fam, lambda db: acc.create_bank_account(db, name="Petty cash",
                                                             account_type="PETTY_CASH"))
    await _do(fam, lambda db: acc.update_bank_account(db, bank.id, name="Office petty cash"))
    assert _changes(await _one(fam, "accounting.banks.update")) == (
        {"name": "Petty cash"}, {"name": "Office petty cash"})
    account = await _do(fam, lambda db: acc.create_chart_account(db, "5990", "Garden", "EXPENSE"))
    await _do(fam, lambda db: acc.update_chart_account(db, account.id, name="Garden services"))
    vendor = await _do(fam, lambda db: acc.create_vendor(db, name="Green Thumb"))
    await _do(fam, lambda db: acc.update_vendor(db, vendor.id, phone="021 555 0199"))

    tx = await _do(fam, lambda db: acc.record_expense(
        db, TODAY, D("250.00"), account.id, bank.id, vendor_id=vendor.id, description="Mowing"))
    row = await _one(fam, "accounting.transactions.create")
    assert row.details["after"]["amount"] == "250.00" and row.details["after"]["type"] == "EXPENSE"
    # References read by name, not id.
    assert row.details["after"]["account_id"] == "5990 Garden services"
    assert row.details["after"]["bank_account_id"] == "Office petty cash"
    assert row.details["after"]["vendor_id"] == "Green Thumb"
    await _do(fam, lambda db: acc.update_transaction(db, tx.id, amount=D("275.50")))
    assert _changes(await _one(fam, "accounting.transactions.update")) == (
        {"amount": "250.00"}, {"amount": "275.50"})
    await _do(fam, lambda db: acc.delete_transaction(db, tx.id))
    await _one(fam, "accounting.transactions.delete")

    main = (await bs.as_admin(fam, acc.list_bank_accounts, commit=False))
    main = next(b for b in main if b.is_default)
    await _do(fam, lambda db: acc.record_transfer(db, TODAY, D("50.00"), main.id, bank.id))
    income_acct = await _do(fam, lambda db: acc.create_chart_account(db, "4990", "Fundraising", "INCOME"))
    await _do(fam, lambda db: acc.record_income(db, TODAY, D("80.00"), income_acct.id, main.id))
    assert len([r for r in await _rows(fam) if r.action == "accounting.transactions.create"]) == 3

    await _do(fam, lambda db: acc.delete_vendor(db, vendor.id))
    await _do(fam, lambda db: acc.delete_chart_account(db, account.id))
    for action in ("accounting.vendors.create", "accounting.vendors.update",
                   "accounting.vendors.delete", "accounting.accounts.update",
                   "accounting.accounts.delete", "accounting.banks.create"):
        await _one(fam, action)
    assert len([r for r in await _rows(fam) if r.action == "accounting.accounts.create"]) == 2


async def test_payment_posting_to_the_books_is_not_a_second_row(fam):
    """The income row the payment posts to the books is part of "payment
    recorded"."""
    zaria = fam.children[0]
    inv = await bs.new_invoice(fam, zaria, "500.00")
    before = await _count(fam)
    await bs.pay(fam, inv, "500.00")
    assert [r.action for r in await _rows(fam)][before:] == ["billing.payments.record"]


# ---------------------------------------------------------------------------
# Failure never blocks the money; isolation
# ---------------------------------------------------------------------------

async def test_failed_audit_write_never_blocks_the_payment(fam, monkeypatch):
    from app.services.audit_service import AuditService

    async def broken(self, db, **kw):
        await db.execute(text("SELECT 1/0"))       # a real database error

    monkeypatch.setattr(AuditService, "log_event", broken)
    zaria = fam.children[0]
    inv = await bs.new_invoice(fam, zaria, "500.00")
    pid = await bs.pay(fam, inv, "500.00")
    assert await bs.invoice_status(fam, inv) == "PAID"

    async def stored(db):
        return await db.get(BillingPayment, pid)
    assert (await bs.as_admin(fam, stored, commit=False)).amount == D("500.00")
    monkeypatch.undo()
    assert await _count(fam) == 0


async def test_rows_belong_to_their_school_only(fam, db):
    other = await s.make_family(db, n_children=1, with_data=False)
    try:
        mine = await bs.new_invoice(fam, fam.children[0], "100.00")
        theirs = await bs.new_invoice(other, other.children[0], "100.00")

        # Each row carries the school the write happened in.
        assert {r.tenant_id for r in await _rows(fam)} == {fam.tenant_id}
        assert {r.resource_id for r in await _rows(other)} == {str(theirs.id)}

        # What the school admin's activity log lists (its tenant pinned).
        from app.services.audit_service import get_audit_service

        async def listed(db):
            items, _ = await get_audit_service().list_events(db, tenant_id=fam.tenant_id,
                                                             action="billing.")
            return items
        rows = await bs.as_admin(fam, listed, commit=False)
        assert {r.tenant_id for r in rows} == {fam.tenant_id}
        assert {r.resource_id for r in rows} == {str(mine.id)}
    finally:
        await _drop_rows(other.tenant_id)
        await s.cleanup(other)


async def test_no_school_in_context_writes_nothing(db):
    from app.utils.tenant_context import _tenant_id

    token = _tenant_id.set(None)
    try:
        assert await finance_audit.record(db, "billing.x", resource_type="x", resource_id=None,
                                          summary="x") is False
    finally:
        _tenant_id.reset(token)


async def test_automatic_invoice_run_names_the_system(db, test_tenant, test_admin, test_class):
    """The schedule creates invoices in the admin's name (created_by is
    required), but the audit row says the system did it."""
    from datetime import datetime, timezone

    from sqlalchemy.orm.attributes import flag_modified

    from app.models import Student
    from app.models.billing import BillingFeeItem
    from app.services import billing_schedule

    settings = dict(test_tenant.settings or {})
    settings["billing"] = {"schedule": {**billing_schedule.DEFAULTS, "enabled": True}}
    settings["features"] = {**(settings.get("features") or {}), "billing": True}
    test_tenant.settings = settings
    flag_modified(test_tenant, "settings")
    db.add(BillingFeeItem(id=uuid.uuid4(), tenant_id=test_tenant.id, name="Tuition",
                          amount=D("3100"), frequency="MONTHLY", applies_to="ALL",
                          is_active=True, display_order=0))
    db.add(Student(id=uuid.uuid4(), tenant_id=test_tenant.id, first_name="Nia",
                   last_name="Moyo", class_id=test_class.id, is_active=True))
    await db.commit()
    with tenant_scope(test_tenant.id), without_bypass():
        record = await billing_schedule.run_for_school(
            db, now=datetime(2027, 3, 1, 9, tzinfo=timezone.utc))
        await db.commit()
    assert record and record.get("created") == 1
    rows = list((await db.execute(select(AuditLog).where(
        AuditLog.tenant_id == test_tenant.id,
        AuditLog.action == "billing.invoices.generate"))).scalars())
    assert len(rows) == 1
    assert rows[0].user_id is None and rows[0].user_role == "SYSTEM"
    assert rows[0].details["system"] is True
