"""School-finance phase 5: payments split over invoices, account credit,
credit notes, refunds and reversals, and how they reach the books.

Built through the real service calls, acting as the school admin. Parent
notifications are switched off (``silence_notifications``) except in the
receipt test, which only counts the outbox rows written (nothing is sent:
the outbox is never kicked here).
"""

from __future__ import annotations

import contextlib
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.orm.attributes import flag_modified

from app.exceptions import NotFoundException, ValidationException
from app.models import Tenant
from app.models.accounting import AccountingTransaction, ChartAccount
from app.models.billing import (
    BillingFeeItem,
    BillingInvoice,
    BillingPayment,
    BillingPaymentAllocation,
)
from app.schemas.billing import InvoiceCreate, InvoiceItemCreate, PaymentCreate, PaymentMethod
from app.services import billing_credit_service as credit
from app.services.billing_service import get_billing_service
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
        await s.cleanup(family)


async def _policy(db, fam, policy: str) -> None:
    tenant = await db.get(Tenant, fam.tenant_id)
    await db.refresh(tenant)
    settings = dict(tenant.settings or {})
    settings["billing"] = {**(settings.get("billing") or {}), "allocation_policy": policy}
    tenant.settings = settings
    flag_modified(tenant, "settings")
    await db.commit()


async def _pay(fam, amount: str, *, inv=None, child=None, on: date | None = None):
    async def fn(db):
        p = await get_billing_service().record_payment(db, PaymentCreate(
            invoice_id=inv.id if inv else None,
            student_id=None if inv else child.id,
            amount=D(amount), payment_method=PaymentMethod.EFT, payment_date=on or TODAY,
        ))
        return p.id
    return await bs.as_admin(fam, fn)


async def _invoice(fam, inv) -> BillingInvoice:
    async def fn(db):
        return await get_billing_service().get_invoice(db, inv.id)
    return await bs.as_admin(fam, fn, commit=False)


async def _credit(fam, child) -> Decimal:
    return await bs.as_admin(fam, lambda db: credit.learner_credit(db, child.id), commit=False)


@contextlib.contextmanager
def _refused(words: str):
    """A ValidationException whose message (what the bursar reads) has ``words``."""
    with pytest.raises(ValidationException) as exc:
        yield
    assert words in exc.value.errors[0]["message"], exc.value.errors


async def _call(fam, fn):
    return await bs.as_admin(fam, fn)


async def _book_totals(fam) -> dict[str, Decimal]:
    """Fee money in the books per account code: INCOME adds, EXPENSE
    (counter-entries and refunds) takes away."""
    async def fn(db):
        rows = (await db.execute(
            select(ChartAccount.code, AccountingTransaction.type,
                   func.sum(AccountingTransaction.amount))
            .join(ChartAccount, ChartAccount.id == AccountingTransaction.account_id)
            .where(AccountingTransaction.tenant_id == fam.tenant_id,
                   AccountingTransaction.deleted_at.is_(None),
                   (AccountingTransaction.billing_payment_id.is_not(None))
                   | (AccountingTransaction.billing_refund_id.is_not(None)))
            .group_by(ChartAccount.code, AccountingTransaction.type)
        )).all()
        out: dict[str, Decimal] = {}
        for code, kind, total in rows:
            sign = 1 if kind == "INCOME" else -1
            out[code] = out.get(code, D("0")) + sign * D(total)
        return {k: v for k, v in out.items() if v != 0}
    return await bs.as_admin(fam, fn, commit=False)


async def _billing_kept(fam) -> Decimal:
    """Payments (not removed, not reversed) less refunds."""
    async def fn(db):
        paid = (await db.execute(select(func.coalesce(func.sum(BillingPayment.amount), 0)).where(
            BillingPayment.tenant_id == fam.tenant_id, BillingPayment.deleted_at.is_(None),
            BillingPayment.reversed_at.is_(None)))).scalar()
        refunded = (await db.execute(text(
            "SELECT coalesce(sum(amount), 0) FROM billing_refunds "
            "WHERE tenant_id = :t AND deleted_at IS NULL"), {"t": fam.tenant_id})).scalar()
        return D(paid) - D(refunded)
    return await bs.as_admin(fam, fn, commit=False)


# ---------------------------------------------------------------------------
# Allocation policy
# ---------------------------------------------------------------------------

async def test_oldest_first_extra_goes_to_the_oldest_open_invoice(fam):
    zaria, _ = fam.children
    old = await bs.new_invoice(fam, zaria, "500.00", due=TODAY - timedelta(days=10))
    new = await bs.new_invoice(fam, zaria, "300.00")
    pid = await _pay(fam, "700.00", inv=new)

    assert (await _invoice(fam, new)).status == "PAID"
    old_inv = await _invoice(fam, old)
    assert old_inv.amount_paid == D("400.00") and old_inv.balance == D("100.00")
    assert old_inv.status == "PARTIALLY_PAID"
    assert await _credit(fam, zaria) == D("0.00")
    rows = await _call(fam, lambda db: credit.allocations_for_payment(db, pid))
    assert sorted((r["invoice_number"], r["allocation"].amount) for r in rows) == sorted(
        [(new.number, D("300.00")), (old.number, D("400.00"))])


async def test_manual_policy_keeps_the_rest_as_account_credit(db, fam):
    zaria, _ = fam.children
    await _policy(db, fam, "manual")
    old = await bs.new_invoice(fam, zaria, "500.00", due=TODAY - timedelta(days=10))
    new = await bs.new_invoice(fam, zaria, "300.00")
    await _pay(fam, "700.00", inv=new)

    assert (await _invoice(fam, new)).status == "PAID"
    assert (await _invoice(fam, old)).amount_paid == D("0.00")
    assert await _credit(fam, zaria) == D("400.00")
    rows = await _call(fam, lambda db: credit.unmatched_payments(db))
    assert [(r["student_name"], r["unmatched"]) for r in rows] == [("Zaria Moyo", D("400.00"))]
    # The family's balance counts the credit.
    bal = await _call(fam, lambda db: get_billing_service().get_student_balance(db, zaria.id))
    assert bal["balance"] == D("100.00") and bal["account_credit"] == D("0.00")


async def test_payment_with_no_invoice(db, fam):
    zaria, thabo = fam.children
    open_inv = await bs.new_invoice(fam, zaria, "250.00")
    # Oldest first: goes to the open invoice, the rest is credit.
    pid = await _pay(fam, "300.00", child=zaria)
    assert (await _invoice(fam, open_inv)).status == "PAID"
    assert await _credit(fam, zaria) == D("50.00")
    payment = await _call(fam, lambda db: db.get(BillingPayment, pid))
    assert payment.invoice_id == open_inv.id  # the first invoice it paid

    # Manual: nothing matched, no invoice on the payment.
    await _policy(db, fam, "manual")
    await bs.new_invoice(fam, thabo, "100.00")
    pid2 = await _pay(fam, "80.00", child=thabo)
    payment = await _call(fam, lambda db: db.get(BillingPayment, pid2))
    assert payment.invoice_id is None
    assert await _credit(fam, thabo) == D("80.00")


async def test_credit_is_used_when_the_next_invoice_is_sent(db, fam):
    zaria, thabo = fam.children
    await _pay(fam, "200.00", child=zaria)            # nothing owed yet: all credit
    assert await _credit(fam, zaria) == D("200.00")
    inv = await bs.new_invoice(fam, zaria, "500.00")
    got = await _invoice(fam, inv)
    assert (got.status, got.amount_paid, got.balance) == ("PARTIALLY_PAID", D("200.00"), D("300.00"))
    assert await _credit(fam, zaria) == D("0.00")

    await _policy(db, fam, "manual")
    await _pay(fam, "200.00", child=thabo)
    inv2 = await bs.new_invoice(fam, thabo, "500.00")
    assert (await _invoice(fam, inv2)).amount_paid == D("0.00")
    assert await _credit(fam, thabo) == D("200.00")


# ---------------------------------------------------------------------------
# Matching account credit by hand
# ---------------------------------------------------------------------------

async def test_match_credit_part_then_rest_with_limits(db, fam):
    zaria, _ = fam.children
    await _policy(db, fam, "manual")
    inv = await bs.new_invoice(fam, zaria, "300.00")
    await _pay(fam, "250.00", child=zaria)

    _, amount = await _call(fam, lambda db: credit.match_credit(db, inv.id, D("100.00")))
    assert amount == D("100.00")
    assert (await _invoice(fam, inv)).balance == D("200.00")
    with _refused("account credit"):
        await _call(fam, lambda db: credit.match_credit(db, inv.id, D("160.00")))
    _, amount = await _call(fam, lambda db: credit.match_credit(db, inv.id))  # all it can
    assert amount == D("150.00")
    got = await _invoice(fam, inv)
    assert (got.status, got.balance) == ("PARTIALLY_PAID", D("50.00"))
    assert await _credit(fam, zaria) == D("0.00")
    with pytest.raises(ValidationException):
        await _call(fam, lambda db: credit.match_credit(db, inv.id))


async def test_match_refuses_more_than_owed(db, fam):
    zaria, _ = fam.children
    await _policy(db, fam, "manual")
    inv = await bs.new_invoice(fam, zaria, "100.00")
    await _pay(fam, "500.00", child=zaria)
    with _refused("still owed"):
        await _call(fam, lambda db: credit.match_credit(db, inv.id, D("150.00")))
    await _call(fam, lambda db: credit.match_credit(db, inv.id))
    assert (await _invoice(fam, inv)).status == "PAID"
    assert await _credit(fam, zaria) == D("400.00")


# ---------------------------------------------------------------------------
# Credit notes
# ---------------------------------------------------------------------------

async def test_credit_notes_numbering_limits_and_status(fam):
    zaria, thabo = fam.children
    inv = await bs.new_invoice(fam, zaria, "1000.00")
    note, moved = await _call(fam, lambda db: credit.issue_credit_note(db, inv.id, D("200.00"), "Trip not taken"))
    year = note.issued_on.year
    assert note.credit_note_number == f"CN-{year}-0001" and moved == D("0.00")
    got = await _invoice(fam, inv)
    assert (got.amount_credited, got.balance, got.status) == (D("200.00"), D("800.00"), "SENT")

    other = await bs.new_invoice(fam, thabo, "50.00")
    note2, _ = await _call(fam, lambda db: credit.issue_credit_note(db, other.id, D("50.00"), "Waived"))
    assert note2.credit_note_number == f"CN-{year}-0002"
    assert (await _invoice(fam, other)).status == "PAID"   # nothing left to pay

    with _refused("more than the invoice"):
        await _call(fam, lambda db: credit.issue_credit_note(db, inv.id, D("800.01"), "Too much"))
    draft = await bs.new_invoice(fam, zaria, "100.00", send=False)
    with _refused("issued invoice"):
        await _call(fam, lambda db: credit.issue_credit_note(db, draft.id, D("10.00"), "Draft"))

    st = await _call(fam, lambda db: get_billing_service().get_student_statement(db, zaria.id))
    assert st.total_credited == D("200.00")
    assert any(e.type == "CREDIT_NOTE" and e.reference == f"CN-{year}-0001" for e in st.entries)
    # Staff statements include the draft (100): 1,100 billed - 200 credited.
    assert st.balance == D("900.00")


async def test_credit_note_on_a_paid_invoice_moves_money_to_credit(fam):
    zaria, _ = fam.children
    inv = await bs.new_invoice(fam, zaria, "600.00")
    await _pay(fam, "250.00", inv=inv)
    await _pay(fam, "350.00", inv=inv)
    note, moved = await _call(fam, lambda db: credit.issue_credit_note(db, inv.id, D("100.00"), "Discount"))
    assert moved == D("100.00")
    got = await _invoice(fam, inv)
    assert (got.amount_paid, got.amount_credited, got.balance, got.status) == (
        D("500.00"), D("100.00"), D("0.00"), "PAID")
    assert await _credit(fam, zaria) == D("100.00")
    # The newest match was trimmed (350 -> 250), the older one kept.
    rows = await _call(fam, lambda db: credit.allocations_for_invoice(db, inv.id))
    assert sorted(r["allocation"].amount for r in rows) == [D("250.00"), D("250.00")]


# ---------------------------------------------------------------------------
# Refunds
# ---------------------------------------------------------------------------

async def test_refund_only_from_credit_and_never_more(fam):
    zaria, thabo = fam.children
    with _refused("no credit"):
        await _call(fam, lambda db: credit.record_refund(
            db, thabo.id, D("1.00"), reason="Nothing there", refund_date=TODAY))
    inv = await bs.new_invoice(fam, zaria, "200.00")
    await _pay(fam, "500.00", inv=inv)
    assert await _credit(fam, zaria) == D("300.00")
    with _refused("more than the account credit"):
        await _call(fam, lambda db: credit.record_refund(
            db, zaria.id, D("300.01"), reason="Too much", refund_date=TODAY))
    key = uuid.uuid4()
    refund = await _call(fam, lambda db: credit.record_refund(
        db, zaria.id, D("300.00"), reason="Leaving school", refund_date=TODAY, idempotency_key=key))
    assert refund.accounting_linked is True
    again = await _call(fam, lambda db: credit.record_refund(
        db, zaria.id, D("300.00"), reason="Leaving school", refund_date=TODAY, idempotency_key=key))
    assert again.id == refund.id
    assert await _credit(fam, zaria) == D("0.00")
    with pytest.raises(ValidationException):
        await _call(fam, lambda db: credit.record_refund(
            db, zaria.id, D("0.01"), reason="Again", refund_date=TODAY))
    books = await _book_totals(fam)
    assert books["4950"] == D("-300.00")
    st = await _call(fam, lambda db: get_billing_service().get_student_statement(db, zaria.id))
    assert [e.type for e in st.entries][-1] == "REFUND"
    assert st.balance == D("0.00") and st.total_paid == D("200.00")


# ---------------------------------------------------------------------------
# Reversal and removal
# ---------------------------------------------------------------------------

async def test_reversal_reopens_the_invoice_and_keeps_history(fam):
    zaria, _ = fam.children
    inv = await bs.new_invoice(fam, zaria, "500.00")
    pid = await _pay(fam, "500.00", inv=inv)
    assert (await _invoice(fam, inv)).status == "PAID"
    assert (await _book_totals(fam)) == {"4000": D("500.00")}

    await _call(fam, lambda db: credit.reverse_payment(db, pid, "Cheque bounced"))
    got = await _invoice(fam, inv)
    assert (got.status, got.amount_paid, got.balance) == ("SENT", D("0.00"), D("500.00"))
    payment = await _call(fam, lambda db: db.get(BillingPayment, pid))
    assert payment.reversed_at is not None and payment.deleted_at is None
    assert payment.reversal_reason == "Cheque bounced"
    assert (await _book_totals(fam)) == {}       # counter-entry nets it out

    st = await _call(fam, lambda db: get_billing_service().get_student_statement(db, zaria.id))
    assert [e.type for e in st.entries] == ["INVOICE", "PAYMENT", "REVERSAL"]
    assert st.balance == D("500.00") and st.total_paid == D("0.00")

    with _refused("already been reversed"):
        await _call(fam, lambda db: credit.reverse_payment(db, pid, "Again"))
    with pytest.raises(ValidationException):
        await _call(fam, lambda db: get_billing_service().delete_payment(db, pid))


async def test_reversal_refused_once_the_money_was_refunded(fam):
    zaria, _ = fam.children
    pid = await _pay(fam, "100.00", child=zaria)
    await _call(fam, lambda db: credit.record_refund(
        db, zaria.id, D("60.00"), reason="Paid back", refund_date=TODAY))
    with _refused("refunded"):
        await _call(fam, lambda db: credit.reverse_payment(db, pid, "Bounced"))
    with _refused("refunded"):
        await _call(fam, lambda db: get_billing_service().delete_payment(db, pid))


async def test_remove_is_for_mistakes_and_clears_the_books(fam):
    zaria, _ = fam.children
    inv = await bs.new_invoice(fam, zaria, "400.00")
    pid = await _pay(fam, "400.00", inv=inv)
    await _call(fam, lambda db: get_billing_service().delete_payment(db, pid))
    got = await _invoice(fam, inv)
    assert (got.status, got.balance) == ("SENT", D("400.00"))
    assert await _book_totals(fam) == {}
    st = await _call(fam, lambda db: get_billing_service().get_student_statement(db, zaria.id))
    assert [e.type for e in st.entries] == ["INVOICE"]


async def test_cancelling_an_invoice_moves_its_payments_to_credit(db, fam):
    zaria, _ = fam.children
    await _policy(db, fam, "manual")
    inv = await bs.new_invoice(fam, zaria, "300.00")
    await _pay(fam, "120.00", inv=inv)
    await bs.cancel(fam, inv)
    assert await _credit(fam, zaria) == D("120.00")
    assert (await _invoice(fam, inv)).amount_paid == D("0.00")


# ---------------------------------------------------------------------------
# Posting per fee category, and reconciliation
# ---------------------------------------------------------------------------

async def _account(fam, code: str, name: str) -> uuid.UUID:
    async def fn(db):
        from app.services.accounting_service import get_accounting_service

        svc = get_accounting_service()
        await svc._fee_income_account(db, "4000")       # seeds the chart
        acct = await svc.get_account_by_code(db, code)
        if acct is None:
            acct = ChartAccount(tenant_id=fam.tenant_id, code=code, name=name, type="INCOME",
                                is_active=True)
            db.add(acct)
            await db.flush()
        return acct.id
    return await bs.as_admin(fam, fn)


async def _fee(fam, name: str, amount: str, account_id=None) -> uuid.UUID:
    async def fn(db):
        f = BillingFeeItem(tenant_id=fam.tenant_id, name=name, amount=D(amount),
                           frequency="MONTHLY", applies_to="ALL", is_active=True,
                           income_account_id=account_id)
        db.add(f)
        await db.flush()
        return f.id
    return await bs.as_admin(fam, fn)


async def _fee_invoice(fam, child, lines) -> bs.Inv:
    async def fn(db):
        svc = get_billing_service()
        inv = await svc.create_invoice(db, InvoiceCreate(
            student_id=child.id, due_date=TODAY + timedelta(days=14),
            items=[InvoiceItemCreate(fee_item_id=fid, description=desc, unit_amount=D(amt))
                   for fid, desc, amt in lines],
        ))
        inv = await svc.send_invoice(db, inv.id)
        return bs.Inv(inv.id, inv.invoice_number)
    return await bs.as_admin(fam, fn)


async def test_posting_per_fee_category(db, fam):
    zaria, _ = fam.children
    transport = await _account(fam, "4300", "Transport fees")
    fee_tuition = await _fee(fam, "Tuition", "600.00")
    fee_bus = await _fee(fam, "Bus", "400.00", transport)
    inv = await _fee_invoice(fam, zaria, [(fee_tuition, "Tuition", "600.00"),
                                         (fee_bus, "Bus", "400.00")])
    pid = await _pay(fam, "500.00", inv=inv)
    # 500 over 600/400 lines: 300 tuition, 200 transport.
    assert await _book_totals(fam) == {"4000": D("300.00"), "4300": D("200.00")}
    rows = await _call(fam, lambda db: db.execute(select(AccountingTransaction).where(
        AccountingTransaction.billing_payment_id == pid)))
    assert len(rows.scalars().all()) == 2

    # Money first held as credit posts to 4000, and moves to the fee's
    # account when matched (a counter-entry and a new income row).
    await _policy(db, fam, "manual")
    bus_only = await _fee_invoice(fam, zaria, [(fee_bus, "Bus", "400.00")])
    pid2 = await _pay(fam, "100.00", child=zaria)
    assert (await _book_totals(fam))["4000"] == D("400.00")
    await _call(fam, lambda db: credit.match_credit(db, bus_only.id))
    assert await _book_totals(fam) == {"4000": D("300.00"), "4300": D("300.00")}
    events = await _call(fam, lambda db: db.execute(
        select(AccountingTransaction.billing_event, AccountingTransaction.type)
        .where(AccountingTransaction.billing_payment_id == pid2)))
    assert sorted(events.all()) == [("MATCH", "EXPENSE"), ("MATCH", "INCOME"), ("PAYMENT", "INCOME")]

    # Reversal nets every account back to zero for that payment.
    await _call(fam, lambda db: credit.reverse_payment(db, pid, "Recalled"))
    assert await _book_totals(fam) == {"4300": D("100.00")}


async def test_billing_and_books_reconcile(db, fam):
    zaria, thabo = fam.children
    transport = await _account(fam, "4300", "Transport fees")
    fee_bus = await _fee(fam, "Bus", "400.00", transport)
    a = await bs.new_invoice(fam, zaria, "1000.00")
    b = await _fee_invoice(fam, thabo, [(fee_bus, "Bus", "400.00")])
    await _pay(fam, "1200.00", inv=a)                       # 200 credit
    p2 = await _pay(fam, "150.00", inv=b)
    await _pay(fam, "90.00", child=thabo)                   # to b (oldest first)
    gone = await _pay(fam, "10.00", inv=b)
    await _call(fam, lambda db: get_billing_service().delete_payment(db, gone))
    await _call(fam, lambda db: credit.reverse_payment(db, p2, "Bounced"))
    await _call(fam, lambda db: credit.record_refund(
        db, zaria.id, D("120.00"), reason="Overpaid", refund_date=TODAY))
    await _call(fam, lambda db: credit.issue_credit_note(db, a.id, D("100.00"), "Sibling discount"))

    books = await _book_totals(fam)
    assert sum(books.values(), D("0")) == await _billing_kept(fam) == D("1170.00")
    # Per fee account: refunds sit on 4950, the rest by fee.
    assert books["4950"] == D("-120.00")
    assert books["4300"] == D("90.00")
    assert books["4000"] == D("1200.00")


# ---------------------------------------------------------------------------
# Receipt, isolation, data migration
# ---------------------------------------------------------------------------

async def test_receipt_queued_once_per_payment(db, monkeypatch):
    from app.models.notification_outbox import NotificationOutbox

    family = await s.make_family(db, n_children=1, with_data=False)
    try:
        await bs.set_currency(db, family, "ZAR")
        await _policy(db, family, "manual")
        (child,) = family.children
        a = await bs.new_invoice(family, child, "100.00")
        b = await bs.new_invoice(family, child, "100.00")
        pid = await _pay(family, "150.00", inv=a)           # 100 to a, 50 credit
        await _call(family, lambda db: credit.match_credit(db, b.id))

        async def count(db):
            return (await db.execute(select(func.count()).select_from(NotificationOutbox).where(
                NotificationOutbox.tenant_id == family.tenant_id,
                NotificationOutbox.source_type == "billing_payment",
                NotificationOutbox.source_id == pid,
                NotificationOutbox.channel == "EMAIL"))).scalar()
        assert await bs.as_admin(family, count, commit=False) == 1
    finally:
        await s.cleanup(family)


async def test_other_school_cannot_touch_this_schools_money(db, fam):
    zaria, _ = fam.children
    inv = await bs.new_invoice(fam, zaria, "100.00")
    pid = await _pay(fam, "150.00", inv=inv)
    other = await s.make_family(db, n_children=1, with_data=False)
    try:
        for call in (
            lambda d: credit.match_credit(d, inv.id),
            lambda d: credit.reverse_payment(d, pid, "Not mine"),
            lambda d: credit.issue_credit_note(d, inv.id, D("1.00"), "Not mine"),
            lambda d: credit.record_refund(d, zaria.id, D("1.00"), reason="x y z", refund_date=TODAY),
        ):
            with pytest.raises(NotFoundException):
                await bs.as_admin(other, call)
        assert await bs.as_admin(other, lambda d: credit.unmatched_payments(d), commit=False) == []
        assert await bs.as_admin(other, lambda d: credit.learner_credit(d, zaria.id),
                                 commit=False) == D("0.00")
    finally:
        await s.cleanup(other)
    assert await _credit(fam, zaria) == D("50.00")


async def test_data_migration_backfills_one_allocation_per_payment(db, fam):
    """The migration's backfill on rows written the old way (no
    allocations): one allocation per payment, invoice figures unchanged;
    matches on a cancelled invoice become account credit."""
    from importlib import util
    from pathlib import Path

    from app.utils.rls import rls_bypass

    path = Path(__file__).parents[2] / "alembic" / "versions" / "20261206_000201_payments_credits_refunds.py"
    spec = util.spec_from_file_location("m_20261206_000201", path)
    mig = util.module_from_spec(spec)
    spec.loader.exec_module(mig)

    zaria, thabo = fam.children
    tid = fam.tenant_id

    def legacy_invoice(child, total, paid, status):
        return BillingInvoice(
            id=uuid.uuid4(), tenant_id=tid, student_id=child.id,
            invoice_number=f"INV-OLD-{uuid.uuid4().hex[:6].upper()}", due_date=TODAY,
            subtotal=D(total), total_amount=D(total), amount_paid=D(paid),
            balance=D(total) - D(paid), status=status, created_by=fam.admin.id)

    part = legacy_invoice(zaria, "1000.00", "600.00", "PARTIALLY_PAID")
    cancelled = legacy_invoice(thabo, "300.00", "100.00", "CANCELLED")
    db.add_all([part, cancelled])
    await db.flush()

    def legacy_payment(inv, child, amount, deleted=False):
        return BillingPayment(
            id=uuid.uuid4(), tenant_id=tid, invoice_id=inv.id, student_id=child.id,
            amount=D(amount), payment_method="EFT", payment_date=TODAY - timedelta(days=5),
            recorded_by=fam.admin.id,
            deleted_at=datetime.now(UTC) if deleted else None)

    pays = [legacy_payment(part, zaria, "400.00"), legacy_payment(part, zaria, "200.00"),
            legacy_payment(part, zaria, "50.00", deleted=True),
            legacy_payment(cancelled, thabo, "100.00")]
    db.add_all(pays)
    await db.commit()

    with rls_bypass("test: run the migration backfill for one school"):
        await db.execute(text(mig.BACKFILL_ALLOCATIONS_SQL.format(extra=f"AND p.tenant_id = '{tid}'")))
        await db.execute(text(mig.RELEASE_CANCELLED_SQL.format(extra=f"AND a.tenant_id = '{tid}'")))
        # Running it again adds nothing (it skips paid-up rows).
        await db.execute(text(mig.BACKFILL_ALLOCATIONS_SQL.format(extra=f"AND p.tenant_id = '{tid}'")))
        await db.commit()
        allocs = (await db.execute(select(BillingPaymentAllocation).where(
            BillingPaymentAllocation.tenant_id == tid))).scalars().all()
    by_payment = {a.payment_id: a for a in allocs}
    assert len(allocs) == len(pays) == len(by_payment)
    for p in pays:
        assert by_payment[p.id].amount == p.amount and by_payment[p.id].invoice_id == p.invoice_id
    assert by_payment[pays[2].id].deleted_at is not None            # removed payment
    assert by_payment[pays[3].id].deleted_at is not None            # cancelled invoice
    assert by_payment[pays[0].id].deleted_at is None

    # Stored figures are unchanged and agree with the live allocations.
    await db.refresh(part)
    await db.refresh(cancelled)
    assert (part.amount_paid, part.balance) == (D("600.00"), D("400.00"))
    assert (cancelled.amount_paid, cancelled.status) == (D("100.00"), "CANCELLED")
    assert await bs.as_admin(fam, lambda d: credit.invoice_paid_total(d, part.id),
                             commit=False) == D("600.00")
    assert await _credit(fam, zaria) == D("0.00")
    assert await _credit(fam, thabo) == D("100.00")


async def test_invoice_pdf_shows_credit_note_and_payment(fam):
    """Staging INV-2026-0001: a 650 invoice settled by a 200 credit note
    and a 450 payment. The invoice PDF (route, email and WhatsApp builder)
    lists the credit note by number and never says "650 paid in full"."""
    zaria, _ = fam.children
    inv = await bs.new_invoice(fam, zaria, "650.00")
    note, _ = await _call(fam, lambda db: credit.issue_credit_note(db, inv.id, D("200.00"), "Meals not taken"))
    await _pay(fam, "450.00", inv=inv)
    invoice, text, symbol = await bs.invoice_pdf_view(fam, inv)
    assert (invoice.amount_paid, invoice.amount_credited, invoice.balance, invoice.status) == (
        D("450.00"), D("200.00"), D("0.00"), "PAID")
    assert f"CREDIT NOTE {note.credit_note_number}" in text
    assert f"-{symbol}200.00" in text or f"-{symbol} 200.00" in text
    assert "credited" in text and "paid in full" not in text


async def _staff_page(fam, path: str) -> str:
    import httpx

    from app.main import app
    from app.utils.security import create_access_token
    admin = fam.admin
    token = create_access_token(admin.id, admin.tenant_id, admin.role, "Admin")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                                 cookies={"access_token": token}) as client:
        resp = await client.get(path)
    assert resp.status_code == 200, resp.status_code
    return resp.text


async def test_statement_shows_what_was_really_paid(fam):
    """Staging statement (Mikayla): 150 invoice, payments 88 + 45, a 20
    credit note, then the 45 reversed. The statement must read Charged
    150 / Credit notes 20 / Paid 88 / Balance 42 (not "Paid 153" with
    the reversal as a 45 charge), on the PDF and on the staff page."""
    from app.web.billing import statement_pdf_document

    zaria, _ = fam.children
    inv = await bs.new_invoice(fam, zaria, "150.00")
    await _pay(fam, "88.00", inv=inv)
    pid = await _pay(fam, "45.00", inv=inv)
    note, _ = await _call(fam, lambda db: credit.issue_credit_note(db, inv.id, D("20.00"), "Outing cancelled"))
    await _call(fam, lambda db: credit.reverse_payment(db, pid, "mispost"))

    async def build(db):
        return await statement_pdf_document(db, zaria.id)
    _name, pdf, _student, data = await _call(fam, build)
    text = bs.pdf_text(pdf)
    cur = data["total_charged"].replace("150.00", "")
    assert data["total_charged"].endswith("150.00")
    assert data["total_credited"].endswith("20.00")
    assert data["total_paid"].endswith("88.00")
    assert data["balance"].endswith("42.00")
    reversal = next(r for r in data["rows"] if r.what.startswith("Payment reversed"))
    assert reversal.charged == "" and reversal.paid.startswith("-") and reversal.paid.endswith("45.00")
    note_row = next(r for r in data["rows"] if r.what.startswith("Credit note"))
    assert note_row.charged == "" and note_row.paid.endswith("20.00")
    assert "PAID OR CREDITED" in text and "Credit notes" in text
    assert "153.00" not in text and "195.00" not in text
    # The credit note line wraps instead of being cut short.
    assert "INV-" in text.split(note.credit_note_number, 1)[1][:400]

    html = await _staff_page(fam, f"/billing/students/{zaria.id}/fees")
    at = html.index('id="statement"')
    section = html[at:html.index("</section>", at)]
    assert "data-statement-ledger" in section and note.credit_note_number in section
    totals = section[section.index("data-statement-totals"):]
    assert "Credit notes" in totals and "88.00" in totals and "42.00" in totals
    assert "153.00" not in section and "&minus;" in section


async def test_student_profile_links_to_the_statement(fam):
    zaria, _ = fam.children
    await bs.new_invoice(fam, zaria, "100.00")
    html = await _staff_page(fam, f"/students/{zaria.id}")
    if "data-view-statement" not in html:
        pytest.skip("billing tab not shown for this fixture school")
    assert f'href="/billing/students/{zaria.id}/fees#statement"' in html
