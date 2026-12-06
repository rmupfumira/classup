"""Payments, account credit, credit notes, refunds and reversals
(school-finance phase 5).

Billing stays the record of what is owed and paid; this module decides how
a payment is *matched* to invoices and what is left as account credit.

* A payment is split over invoices by ``billing_payment_allocations``. The
  part not matched to an invoice is the learner's **account credit**
  ("payments not yet matched" on the bursar's screens).
* Account credit of a learner =
  live, not-reversed payments - their live allocations - live refunds.
* Allocation policy (``tenant.settings.billing.allocation_policy``):
  ``oldest_first`` (default) pays the oldest open invoices first and applies
  account credit to invoices as they are issued; ``manual`` leaves money
  that wasn't recorded against an invoice as credit until the bursar
  matches it.
* Credit notes reduce what is owed on one invoice (no money moves, nothing
  posts to the books). If the invoice is then over-paid, the newest
  matches are released back to account credit.
* Refunds pay account credit back to the family (never more than the
  credit) and post money out to 4950 Fee refunds.
* A reversal (bounced cheque) keeps the payment on record, releases its
  matches and posts counter-entries in the books dated the reversal.

Every change to a learner's matches takes the learner lock
(``lock_learner``) first, then invoice row locks, always in that order.
"""

from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import ROUND_DOWN, Decimal

from sqlalchemy import and_, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import lazyload, selectinload

from app.exceptions import NotFoundException, ValidationException
from app.models.billing import (
    AllocationSource,
    BillingCreditNote,
    BillingFeeCategory,
    BillingFeeItem,
    BillingInvoice,
    BillingInvoiceItem,
    BillingPayment,
    BillingPaymentAllocation,
    BillingRefund,
    InvoiceStatus,
)
from app.models.student import Student
from app.models.tenant import Tenant
from app.services import finance_audit
from app.utils.tenant_context import get_current_user_id_or_none, get_tenant_id

logger = logging.getLogger(__name__)

ZERO = Decimal("0.00")
CENT = Decimal("0.01")

OLDEST_FIRST = "oldest_first"
MANUAL = "manual"
POLICIES = (OLDEST_FIRST, MANUAL)

# Invoices money can be matched to automatically (issued, still owed).
OPEN_STATUSES = (
    InvoiceStatus.SENT.value,
    InvoiceStatus.PARTIALLY_PAID.value,
    InvoiceStatus.OVERDUE.value,
)


def money(value) -> Decimal:
    return Decimal(str(value or 0)).quantize(CENT)


# ---------------------------------------------------------------------------
# Policy
# ---------------------------------------------------------------------------

def allocation_policy(tenant: Tenant | None) -> str:
    """``oldest_first`` (default) or ``manual``."""
    billing = ((tenant.settings if tenant else None) or {}).get("billing") or {}
    value = billing.get("allocation_policy")
    return value if value in POLICIES else OLDEST_FIRST


async def save_allocation_policy(db: AsyncSession, policy: str) -> str:
    if policy not in POLICIES:
        raise ValidationException("Choose how payments are matched to invoices")
    tenant = await db.get(Tenant, get_tenant_id())
    if tenant is None:
        raise NotFoundException("School not found")
    before = allocation_policy(tenant)
    settings = dict(tenant.settings or {})
    billing = dict(settings.get("billing") or {})
    billing["allocation_policy"] = policy
    settings["billing"] = billing
    tenant.settings = settings
    await db.flush()
    await finance_audit.record(
        db, "billing.settings.allocation", resource_type="tenant_settings",
        resource_id=tenant.id, summary="Changed how payments are matched to invoices",
        before={"allocation_policy": before}, after={"allocation_policy": policy},
    )
    return policy


def _invoice_state(invoices) -> dict:
    """{invoice id: (number, {status, balance})} for before / after rows."""
    return {inv.id: (inv.invoice_number, finance_audit.snapshot(inv, ("status", "balance")))
            for inv in invoices}


def _invoice_items(before: dict, invoices) -> list[dict]:
    after = _invoice_state(invoices)
    return [{"label": f"Invoice {number}", "before": state,
             "after": after.get(iid, (number, {}))[1]}
            for iid, (number, state) in before.items()]


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

def split_amount(amount: Decimal, weights: dict, fallback) -> dict:
    """Split ``amount`` over ``weights`` (key -> Decimal) in proportion,
    to the cent, adding up exactly. Keys with weight <= 0 get nothing;
    with no positive weight everything goes to ``fallback``. Leftover
    cents go to the largest weights first (ties: key order)."""
    amount = money(amount)
    positive = {k: Decimal(w) for k, w in weights.items() if Decimal(w) > 0}
    if amount <= 0:
        return {}
    if not positive:
        return {fallback: amount}
    total = sum(positive.values(), Decimal("0"))
    out = {k: (amount * w / total).quantize(CENT, rounding=ROUND_DOWN) for k, w in positive.items()}
    left = amount - sum(out.values(), ZERO)
    order = sorted(positive, key=lambda k: (-positive[k], str(k)))
    i = 0
    while left > 0:
        out[order[i % len(order)]] += CENT
        left -= CENT
        i += 1
    return {k: v for k, v in out.items() if v > 0}


def open_balance(invoice: BillingInvoice) -> Decimal:
    """What is still owed on the invoice from its stored totals."""
    return max(
        money(invoice.total_amount) - money(invoice.amount_credited) - money(invoice.amount_paid),
        ZERO,
    )


# ---------------------------------------------------------------------------
# Locks and figures
# ---------------------------------------------------------------------------

async def lock_learner(db: AsyncSession, student_id: uuid.UUID) -> None:
    """Serialise every change to one learner's matches, credit and refunds
    (held until commit). Taken before any invoice row lock."""
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
        {"k": f"billing-learner:{get_tenant_id()}:{student_id}"},
    )


def _live_payment_filter(tenant_id):
    return and_(
        BillingPayment.tenant_id == tenant_id,
        BillingPayment.deleted_at.is_(None),
        BillingPayment.reversed_at.is_(None),
    )


async def credits_for(db: AsyncSession, student_ids) -> dict[uuid.UUID, Decimal]:
    """Account credit per learner: payments − their live matches − refunds.
    One query (three grouped parts, UNION ALL) whatever the number of
    learners."""
    tenant_id = get_tenant_id()
    ids = list(student_ids)
    out = {sid: ZERO for sid in ids}
    if not ids:
        return out
    paid = (
        select(BillingPayment.student_id.label("sid"),
               func.coalesce(func.sum(BillingPayment.amount), 0).label("amt"))
        .where(_live_payment_filter(tenant_id), BillingPayment.student_id.in_(ids))
        .group_by(BillingPayment.student_id)
    )
    matched = (
        select(BillingPaymentAllocation.student_id.label("sid"),
               (-func.coalesce(func.sum(BillingPaymentAllocation.amount), 0)).label("amt"))
        .join(BillingPayment, BillingPayment.id == BillingPaymentAllocation.payment_id)
        .where(
            BillingPaymentAllocation.tenant_id == tenant_id,
            BillingPaymentAllocation.deleted_at.is_(None),
            BillingPaymentAllocation.student_id.in_(ids),
            _live_payment_filter(tenant_id),
        )
        .group_by(BillingPaymentAllocation.student_id)
    )
    refunded = (
        select(BillingRefund.student_id.label("sid"),
               (-func.coalesce(func.sum(BillingRefund.amount), 0)).label("amt"))
        .where(BillingRefund.tenant_id == tenant_id, BillingRefund.deleted_at.is_(None),
               BillingRefund.student_id.in_(ids))
        .group_by(BillingRefund.student_id)
    )
    for sid, amt in (await db.execute(paid.union_all(matched, refunded))).all():
        out[sid] = out.get(sid, ZERO) + money(amt)
    return out


async def learner_credit(db: AsyncSession, student_id: uuid.UUID) -> Decimal:
    """The learner's account credit (can only go below zero through data
    corrected outside the app; callers treat <= 0 as no credit)."""
    return (await credits_for(db, [student_id]))[student_id]


async def school_credit_total(db: AsyncSession) -> Decimal:
    """All account credit at the school (the "payments not yet matched"
    total on the fees overview)."""
    tenant_id = get_tenant_id()
    paid = (select(func.coalesce(func.sum(BillingPayment.amount), 0))
            .where(_live_payment_filter(tenant_id)).scalar_subquery())
    matched = (select(func.coalesce(func.sum(BillingPaymentAllocation.amount), 0))
               .join(BillingPayment, BillingPayment.id == BillingPaymentAllocation.payment_id)
               .where(BillingPaymentAllocation.tenant_id == tenant_id,
                      BillingPaymentAllocation.deleted_at.is_(None), _live_payment_filter(tenant_id))
               .scalar_subquery())
    refunded = (select(func.coalesce(func.sum(BillingRefund.amount), 0))
                .where(BillingRefund.tenant_id == tenant_id, BillingRefund.deleted_at.is_(None))
                .scalar_subquery())
    row = (await db.execute(select(paid, matched, refunded))).one()  # one round trip
    return money(row[0]) - money(row[1]) - money(row[2])


async def matched_by_payment(db: AsyncSession, payment_ids) -> dict[uuid.UUID, Decimal]:
    """Live allocation total per payment."""
    ids = list(payment_ids)
    if not ids:
        return {}
    rows = (await db.execute(
        select(BillingPaymentAllocation.payment_id,
               func.coalesce(func.sum(BillingPaymentAllocation.amount), 0))
        .where(BillingPaymentAllocation.tenant_id == get_tenant_id(),
               BillingPaymentAllocation.deleted_at.is_(None),
               BillingPaymentAllocation.payment_id.in_(ids))
        .group_by(BillingPaymentAllocation.payment_id)
    )).all()
    out = {pid: ZERO for pid in ids}
    out.update({pid: money(total) for pid, total in rows})
    return out


async def payments_with_credit(db: AsyncSession, student_id: uuid.UUID) -> list[tuple[BillingPayment, Decimal]]:
    """(payment, part not yet matched), oldest payment first: where
    account credit is drawn from when it is matched to an invoice."""
    tenant_id = get_tenant_id()
    payments = list((await db.execute(
        select(BillingPayment).where(
            _live_payment_filter(tenant_id), BillingPayment.student_id == student_id,
        ).order_by(BillingPayment.payment_date, BillingPayment.created_at, BillingPayment.id)
        .options(lazyload("*"))
    )).scalars())
    matched = await matched_by_payment(db, [p.id for p in payments])
    out = []
    for p in payments:
        left = money(p.amount) - matched.get(p.id, ZERO)
        if left > 0:
            out.append((p, left))
    return out


async def unmatched_payments(db: AsyncSession, student_id: uuid.UUID | None = None,
                             limit: int = 200, *, with_relations: bool = True) -> list[dict]:
    """Payments with money not yet matched to an invoice (school-wide or
    one learner), newest first, for the bursar's "Payments not yet
    matched" list. Each learner's figure is capped by their account
    credit (a refund draws credit down without naming a payment)."""
    tenant_id = get_tenant_id()
    q = (select(BillingPayment)
         .where(_live_payment_filter(tenant_id))
         .order_by(BillingPayment.payment_date.desc(), BillingPayment.created_at.desc())
         .options(lazyload("*")))
    if with_relations:  # the API's payment response reads these; the pages don't
        q = q.options(selectinload(BillingPayment.student).lazyload("*"),
                      selectinload(BillingPayment.invoice).lazyload("*"),
                      selectinload(BillingPayment.recorded_by_user).lazyload("*"))
    if student_id is not None:
        q = q.where(BillingPayment.student_id == student_id)
    matched_sum = (select(func.coalesce(func.sum(BillingPaymentAllocation.amount), 0))
                   .where(BillingPaymentAllocation.payment_id == BillingPayment.id,
                          BillingPaymentAllocation.tenant_id == tenant_id,
                          BillingPaymentAllocation.deleted_at.is_(None))
                   .scalar_subquery())
    q = q.where(BillingPayment.amount > matched_sum).limit(limit)
    payments = list((await db.execute(q)).scalars())
    if not payments:
        return []
    matched = await matched_by_payment(db, [p.id for p in payments])
    credit = await credits_for(db, {p.student_id for p in payments})
    students = {s.id: s for s in (await db.execute(
        select(Student).where(Student.id.in_({p.student_id for p in payments}),
                              Student.tenant_id == tenant_id).options(lazyload("*"))
    )).scalars()}
    # Oldest money is matched first, so the newest payments carry the credit.
    remaining = dict(credit)
    rows = []
    for p in payments:  # newest first
        left = min(money(p.amount) - matched.get(p.id, ZERO), max(remaining.get(p.student_id, ZERO), ZERO))
        remaining[p.student_id] = remaining.get(p.student_id, ZERO) - left
        if left <= 0:
            continue
        s = students.get(p.student_id)
        rows.append({
            "payment": p,
            "student": s,
            "student_name": f"{s.first_name} {s.last_name}" if s else "Learner",
            "unmatched": left,
        })
    return rows


# ---------------------------------------------------------------------------
# Invoice totals
# ---------------------------------------------------------------------------

async def invoice_paid_total(db: AsyncSession, invoice_id: uuid.UUID) -> Decimal:
    tenant_id = get_tenant_id()
    total = (await db.execute(
        select(func.coalesce(func.sum(BillingPaymentAllocation.amount), 0))
        .join(BillingPayment, BillingPayment.id == BillingPaymentAllocation.payment_id)
        .where(
            BillingPaymentAllocation.tenant_id == tenant_id,
            BillingPaymentAllocation.invoice_id == invoice_id,
            BillingPaymentAllocation.deleted_at.is_(None),
            _live_payment_filter(tenant_id),
        )
    )).scalar()
    return money(total)


async def invoice_credited_total(db: AsyncSession, invoice_id: uuid.UUID) -> Decimal:
    total = (await db.execute(
        select(func.coalesce(func.sum(BillingCreditNote.amount), 0)).where(
            BillingCreditNote.tenant_id == get_tenant_id(),
            BillingCreditNote.invoice_id == invoice_id,
            BillingCreditNote.deleted_at.is_(None),
        )
    )).scalar()
    return money(total)


async def recompute_invoice(db: AsyncSession, invoice: BillingInvoice) -> None:
    """amount_paid / amount_credited / balance / status from the live
    allocation and credit-note rows.

    A DRAFT stays a draft (``send_invoice`` settles it) and a CANCELLED
    invoice stays cancelled. An overdue invoice stays overdue after a
    part-payment (the nightly check would otherwise flip it back and
    re-send the notice)."""
    paid = await invoice_paid_total(db, invoice.id)
    credited = await invoice_credited_total(db, invoice.id)
    invoice.amount_paid = paid
    invoice.amount_credited = credited
    balance = money(invoice.total_amount) - credited - paid
    if invoice.status in (InvoiceStatus.DRAFT.value, InvoiceStatus.CANCELLED.value):
        invoice.balance = max(balance, ZERO)
        return
    if balance <= ZERO:
        invoice.balance = ZERO
        invoice.status = InvoiceStatus.PAID.value
    elif paid > ZERO:
        invoice.balance = balance
        if invoice.status != InvoiceStatus.OVERDUE.value:
            invoice.status = InvoiceStatus.PARTIALLY_PAID.value
    else:
        invoice.balance = balance
        if invoice.status in (InvoiceStatus.PAID.value, InvoiceStatus.PARTIALLY_PAID.value):
            invoice.status = InvoiceStatus.SENT.value


async def _lock_invoices(db: AsyncSession, invoice_ids) -> dict[uuid.UUID, BillingInvoice]:
    ids = sorted(set(invoice_ids), key=str)
    if not ids:
        return {}
    rows = (await db.execute(
        select(BillingInvoice).where(
            BillingInvoice.id.in_(ids), BillingInvoice.tenant_id == get_tenant_id(),
        ).order_by(BillingInvoice.id).with_for_update(of=BillingInvoice)
        .execution_options(populate_existing=True)
    )).scalars().all()
    return {inv.id: inv for inv in rows}


async def open_invoices(db: AsyncSession, student_id: uuid.UUID, exclude=()) -> list[BillingInvoice]:
    """The learner's issued, still-owed invoices, oldest due first,
    locked for update (call after ``lock_learner``)."""
    q = select(BillingInvoice).where(
        BillingInvoice.tenant_id == get_tenant_id(),
        BillingInvoice.student_id == student_id,
        BillingInvoice.deleted_at.is_(None),
        BillingInvoice.status.in_(OPEN_STATUSES),
    )
    if exclude:
        q = q.where(BillingInvoice.id.notin_(list(exclude)))
    rows = list((await db.execute(
        q.order_by(BillingInvoice.due_date, BillingInvoice.created_at, BillingInvoice.id)
        .with_for_update(of=BillingInvoice).execution_options(populate_existing=True)
    )).scalars().all())
    return [inv for inv in rows if open_balance(inv) > 0]


async def owed_invoices(db: AsyncSession, student_id: uuid.UUID) -> list[BillingInvoice]:
    """The learner's issued, still-owed invoices, oldest due first (read
    only, for pages: no locks)."""
    rows = list((await db.execute(
        select(BillingInvoice).where(
            BillingInvoice.tenant_id == get_tenant_id(),
            BillingInvoice.student_id == student_id,
            BillingInvoice.deleted_at.is_(None),
            BillingInvoice.status.in_(OPEN_STATUSES),
        ).order_by(BillingInvoice.due_date, BillingInvoice.created_at, BillingInvoice.id)
        .options(lazyload("*"))
    )).scalars().all())
    return [inv for inv in rows if open_balance(inv) > 0]


def _allocation(payment: BillingPayment, invoice: BillingInvoice, amount: Decimal,
                source: AllocationSource) -> BillingPaymentAllocation:
    if payment.invoice_id is None:
        payment.invoice_id = invoice.id  # compatibility: the first invoice it paid
    return BillingPaymentAllocation(
        tenant_id=payment.tenant_id, payment_id=payment.id, invoice_id=invoice.id,
        student_id=payment.student_id, amount=money(amount), source=source.value,
        allocated_by=get_current_user_id_or_none(),
    )


async def allocate_new_payment(db: AsyncSession, payment: BillingPayment,
                               invoice: BillingInvoice | None, policy: str) -> list[BillingInvoice]:
    """Split a just-recorded payment: the invoice it was recorded against
    first (up to what is owed on it), then (``oldest_first``) the learner's
    other open invoices oldest first. The rest stays as account credit.
    Returns the invoices touched (recomputed)."""
    left = money(payment.amount)
    touched: list[BillingInvoice] = []
    if invoice is not None:
        take = min(left, open_balance(invoice))
        if take > 0:
            db.add(_allocation(payment, invoice, take, AllocationSource.PAYMENT))
            left -= take
        touched.append(invoice)
    if left > 0 and policy == OLDEST_FIRST:
        for inv in await open_invoices(db, payment.student_id,
                                       exclude=[invoice.id] if invoice else ()):
            take = min(left, open_balance(inv))
            if take <= 0:
                continue
            db.add(_allocation(payment, inv, take, AllocationSource.PAYMENT))
            left -= take
            touched.append(inv)
            if left <= 0:
                break
    await db.flush()
    for inv in touched:
        await recompute_invoice(db, inv)
    await db.flush()
    return touched


async def _draw_credit(db: AsyncSession, student_id: uuid.UUID, invoice: BillingInvoice,
                       amount: Decimal, source: AllocationSource,
                       payment_id: uuid.UUID | None = None) -> set[uuid.UUID]:
    """Match up to ``amount`` of the learner's account credit to
    ``invoice``, oldest payment first (or only ``payment_id``). Returns
    the payments drawn from."""
    available = await learner_credit(db, student_id)
    left = min(money(amount), available)
    drawn: set[uuid.UUID] = set()
    if left <= 0:
        return drawn
    for payment, free in await payments_with_credit(db, student_id):
        if payment_id is not None and payment.id != payment_id:
            continue
        take = min(left, free)
        if take <= 0:
            continue
        db.add(_allocation(payment, invoice, take, source))
        drawn.add(payment.id)
        left -= take
        if left <= 0:
            break
    await db.flush()
    return drawn


async def _sync_postings(db: AsyncSession, payment_ids, on_date: date | None = None) -> None:
    """Bring the books in line for the payments whose matches changed
    (best-effort, in a savepoint: the billing change stands either way)."""
    from app.services.accounting_service import get_accounting_service

    if not payment_ids:
        return
    svc = get_accounting_service()
    payments = list((await db.execute(
        select(BillingPayment).where(
            BillingPayment.id.in_(list(payment_ids)),
            BillingPayment.tenant_id == get_tenant_id(),
        ).options(lazyload("*"))
    )).scalars())
    for payment in payments:
        try:
            async with db.begin_nested():
                await svc.sync_billing_payment(db, payment, on_date=on_date)
        except Exception:
            logger.exception("Could not update the books for payment %s", payment.id)


async def apply_credit(db: AsyncSession, student_id: uuid.UUID,
                       invoices: list[BillingInvoice] | None = None) -> Decimal:
    """Apply the learner's account credit to their open invoices, oldest
    first (``invoices`` narrows it). Used when invoices are issued under
    the ``oldest_first`` policy. Returns the amount matched."""
    await lock_learner(db, student_id)
    if await learner_credit(db, student_id) <= 0:
        return ZERO
    targets = await open_invoices(db, student_id)
    if invoices is not None:
        wanted = {inv.id for inv in invoices}
        targets = [inv for inv in targets if inv.id in wanted]
    applied = ZERO
    drawn: set[uuid.UUID] = set()
    for inv in targets:
        need = open_balance(inv)
        got = await _draw_credit(db, student_id, inv, need, AllocationSource.AUTO)
        if not got:
            break
        drawn |= got
        await recompute_invoice(db, inv)
        applied += need - open_balance(inv)
    await db.flush()
    await _sync_postings(db, drawn)
    return applied


async def apply_credit_to_new_invoices(db: AsyncSession, invoices: list[BillingInvoice]) -> None:
    """After invoices are issued: under ``oldest_first``, each learner's
    account credit pays their open invoices (oldest first)."""
    if not invoices:
        return
    tenant = await db.get(Tenant, get_tenant_id())
    if allocation_policy(tenant) != OLDEST_FIRST:
        return
    student_ids = sorted({inv.student_id for inv in invoices}, key=str)
    credit = await credits_for(db, student_ids)
    for sid in student_ids:
        if credit.get(sid, ZERO) > 0:
            await apply_credit(db, sid)


async def match_credit(db: AsyncSession, invoice_id: uuid.UUID, amount: Decimal | None = None,
                       payment_id: uuid.UUID | None = None) -> tuple[BillingInvoice, Decimal]:
    """The bursar matches account credit to an invoice (all that is owed
    by default, or ``amount``), optionally from one payment."""
    tenant_id = get_tenant_id()
    head = (await db.execute(
        select(BillingInvoice.student_id, BillingInvoice.status).where(
            BillingInvoice.id == invoice_id, BillingInvoice.tenant_id == tenant_id,
            BillingInvoice.deleted_at.is_(None),
        )
    )).one_or_none()
    if head is None:
        raise NotFoundException("Invoice not found")
    student_id = head.student_id
    await lock_learner(db, student_id)
    invoice = (await _lock_invoices(db, [invoice_id]))[invoice_id]
    if invoice.status not in (*OPEN_STATUSES, InvoiceStatus.DRAFT.value):
        raise ValidationException("This invoice has nothing left to pay")
    need = open_balance(invoice)
    if need <= 0:
        raise ValidationException("This invoice has nothing left to pay")
    if payment_id is not None:
        free = dict((p.id, left) for p, left in await payments_with_credit(db, student_id))
        if payment_id not in free:
            raise ValidationException("That payment has nothing left to match")
        cap = free[payment_id]
    else:
        cap = await learner_credit(db, student_id)
    if cap <= 0:
        raise ValidationException("There is no account credit to match")
    # No amount: as much as is owed, up to the credit there is.
    want = min(need, cap) if amount is None else money(amount)
    if want <= 0:
        raise ValidationException("Enter an amount greater than zero")
    if want > need:
        raise ValidationException(f"Only {need} is still owed on this invoice")
    if want > cap:
        raise ValidationException(f"Only {cap} of account credit is available")
    before = finance_audit.snapshot(invoice, ("status", "amount_paid", "balance"))
    drawn = await _draw_credit(db, student_id, invoice, want, AllocationSource.MATCH,
                               payment_id=payment_id)
    await recompute_invoice(db, invoice)
    await db.flush()
    await _sync_postings(db, drawn)
    currency = await finance_audit.currency(db)
    await finance_audit.record(
        db, "billing.payments.match", resource_type="billing_invoice", resource_id=invoice.id,
        student_id=student_id,
        summary=(f"{finance_audit.money_words(want, currency)} of account credit matched to "
                 f"invoice {invoice.invoice_number}"),
        before={**before, "account_credit": cap},
        after={**finance_audit.snapshot(invoice, ("status", "amount_paid", "balance")),
               "account_credit": cap - want},
        extra={"invoice_number": invoice.invoice_number, "amount": want,
               "payment_ids": sorted(str(p) for p in drawn)},
    )
    return invoice, want


# ---------------------------------------------------------------------------
# Releasing matches
# ---------------------------------------------------------------------------

async def _release(db: AsyncSession, allocations, reason: str) -> set[uuid.UUID]:
    now = datetime.now(timezone.utc)
    for a in allocations:
        a.deleted_at = now
        a.release_reason = reason[:200]
    await db.flush()
    return {a.payment_id for a in allocations}


async def release_invoice(db: AsyncSession, invoice: BillingInvoice, reason: str) -> set[uuid.UUID]:
    """Release every match on an invoice (it was cancelled): the money is
    the learner's account credit again. Caller holds the learner lock."""
    rows = list((await db.execute(
        select(BillingPaymentAllocation).where(
            BillingPaymentAllocation.tenant_id == get_tenant_id(),
            BillingPaymentAllocation.invoice_id == invoice.id,
            BillingPaymentAllocation.deleted_at.is_(None),
        )
    )).scalars())
    payment_ids = await _release(db, rows, reason)
    await recompute_invoice(db, invoice)
    await db.flush()
    await _sync_postings(db, payment_ids)
    return payment_ids


async def trim_overpaid(db: AsyncSession, invoice: BillingInvoice, reason: str) -> Decimal:
    """When an invoice now has more matched to it than is owed (after a
    credit note), release the newest matches (a partial one is replaced by
    a smaller row) until it fits. Returns the amount moved to credit."""
    owed = max(money(invoice.total_amount) - await invoice_credited_total(db, invoice.id), ZERO)
    paid = await invoice_paid_total(db, invoice.id)
    excess = paid - owed
    if excess <= 0:
        return ZERO
    rows = list((await db.execute(
        select(BillingPaymentAllocation)
        .join(BillingPayment, BillingPayment.id == BillingPaymentAllocation.payment_id)
        .where(
            BillingPaymentAllocation.tenant_id == get_tenant_id(),
            BillingPaymentAllocation.invoice_id == invoice.id,
            BillingPaymentAllocation.deleted_at.is_(None),
            _live_payment_filter(get_tenant_id()),
        ).order_by(BillingPaymentAllocation.created_at.desc(), BillingPaymentAllocation.id.desc())
    )).scalars())
    moved = ZERO
    touched: set[uuid.UUID] = set()
    for a in rows:
        if excess <= 0:
            break
        take = min(excess, money(a.amount))
        await _release(db, [a], reason)
        touched.add(a.payment_id)
        if take < money(a.amount):
            db.add(BillingPaymentAllocation(
                tenant_id=a.tenant_id, payment_id=a.payment_id, invoice_id=a.invoice_id,
                student_id=a.student_id, amount=money(a.amount) - take, source=a.source,
                allocated_by=a.allocated_by,
            ))
        excess -= take
        moved += take
    await db.flush()
    await recompute_invoice(db, invoice)
    await db.flush()
    await _sync_postings(db, touched)
    return moved


# ---------------------------------------------------------------------------
# Credit notes
# ---------------------------------------------------------------------------

async def _next_number(db: AsyncSession, prefix: str, year: int) -> str:
    """PREFIX-YYYY-NNNN for this school: one atomic upsert whose row lock
    serialises concurrent issuers."""
    last = (await db.execute(text(
        """
        INSERT INTO billing_number_counters (tenant_id, prefix, year, last_number, updated_at)
        VALUES (:tenant_id, :prefix, :year, 1, now())
        ON CONFLICT (tenant_id, prefix, year) DO UPDATE
        SET last_number = billing_number_counters.last_number + 1, updated_at = now()
        RETURNING last_number
        """
    ), {"tenant_id": get_tenant_id(), "prefix": prefix, "year": year})).scalar_one()
    return f"{prefix}-{year}-{last:04d}"


async def issue_credit_note(db: AsyncSession, invoice_id: uuid.UUID, amount: Decimal,
                            reason: str, issued_on: date | None = None) -> tuple[BillingCreditNote, Decimal]:
    """Reduce what is owed on an issued invoice. If the family had already
    paid more than the invoice now asks, the difference becomes account
    credit. Returns (credit note, amount moved to account credit)."""
    from app.services.billing_service import get_billing_service

    reason = (reason or "").strip()
    if not reason:
        raise ValidationException("Say why the credit note is issued")
    amount = money(amount)
    if amount <= 0:
        raise ValidationException("Enter an amount greater than zero")
    tenant_id = get_tenant_id()
    head = (await db.execute(select(BillingInvoice.student_id).where(
        BillingInvoice.id == invoice_id, BillingInvoice.tenant_id == tenant_id,
        BillingInvoice.deleted_at.is_(None),
    ))).one_or_none()
    if head is None:
        raise NotFoundException("Invoice not found")
    await lock_learner(db, head.student_id)
    invoice = (await _lock_invoices(db, [invoice_id]))[invoice_id]
    if invoice.status in (InvoiceStatus.DRAFT.value, InvoiceStatus.CANCELLED.value):
        raise ValidationException(
            "A credit note needs an issued invoice (edit a draft instead; a cancelled "
            "invoice is no longer owed)")
    already = await invoice_credited_total(db, invoice.id)
    room = money(invoice.total_amount) - already
    if amount > room:
        raise ValidationException(
            f"The credit can't be more than the invoice ({room} can still be credited)")
    user_id = get_current_user_id_or_none()
    if user_id is None:
        raise ValidationException("Sign in again to issue a credit note")
    today = issued_on or await get_billing_service()._school_today(db)
    note = BillingCreditNote(
        tenant_id=tenant_id, invoice_id=invoice.id, student_id=invoice.student_id,
        credit_note_number=await _next_number(db, "CN", today.year), amount=amount,
        reason=reason, issued_on=today, issued_by=user_id,
    )
    before = finance_audit.snapshot(invoice, ("status", "amount_credited", "balance"))
    db.add(note)
    await db.flush()
    await recompute_invoice(db, invoice)
    moved = await trim_overpaid(
        db, invoice, f"Credit note {note.credit_note_number}: more paid than owed")
    await db.flush()
    currency = await finance_audit.currency(db)
    await finance_audit.record(
        db, "billing.credit_notes.issue", resource_type="billing_credit_note",
        resource_id=note.id, student_id=invoice.student_id,
        summary=(f"Credit note {note.credit_note_number} of "
                 f"{finance_audit.money_words(amount, currency)} issued on invoice "
                 f"{invoice.invoice_number}"
                 + (f"; {finance_audit.money_words(moved, currency)} already paid is now "
                    "account credit" if moved > 0 else "")),
        before=before,
        after={**finance_audit.snapshot(invoice, ("status", "amount_credited", "balance")),
               "credit_note_number": note.credit_note_number, "amount": amount,
               "reason": reason, "account_credit": moved if moved > 0 else None},
        extra={"invoice_number": invoice.invoice_number},
    )
    return note, moved


async def credit_notes_for_invoice(db: AsyncSession, invoice_id: uuid.UUID) -> list[BillingCreditNote]:
    return list((await db.execute(
        select(BillingCreditNote).where(
            BillingCreditNote.tenant_id == get_tenant_id(),
            BillingCreditNote.invoice_id == invoice_id,
            BillingCreditNote.deleted_at.is_(None),
        ).order_by(BillingCreditNote.issued_on, BillingCreditNote.created_at)
    )).scalars())


async def list_credit_notes(db: AsyncSession, student_id: uuid.UUID | None = None,
                            limit: int = 200) -> list[BillingCreditNote]:
    q = select(BillingCreditNote).where(
        BillingCreditNote.tenant_id == get_tenant_id(),
        BillingCreditNote.deleted_at.is_(None),
    )
    if student_id is not None:
        q = q.where(BillingCreditNote.student_id == student_id)
    return list((await db.execute(
        q.order_by(BillingCreditNote.created_at.desc()).limit(limit))).scalars())


# ---------------------------------------------------------------------------
# Refunds
# ---------------------------------------------------------------------------

async def record_refund(db: AsyncSession, student_id: uuid.UUID, amount: Decimal, *,
                        reason: str, refund_date: date, payment_method: str = "EFT",
                        reference_number: str | None = None,
                        idempotency_key: uuid.UUID | None = None) -> BillingRefund:
    """Pay account credit back to the family. Never more than the credit.
    Posts money out to 4950 Fee refunds (best-effort, like payments)."""
    from app.services.accounting_service import get_accounting_service

    tenant_id = get_tenant_id()
    reason = (reason or "").strip()
    if not reason:
        raise ValidationException("Say why the money is paid back")
    amount = money(amount)
    if amount <= 0:
        raise ValidationException("Enter an amount greater than zero")
    student = (await db.execute(select(Student.id).where(
        Student.id == student_id, Student.tenant_id == tenant_id, Student.deleted_at.is_(None),
    ))).first()
    if student is None:
        raise NotFoundException("Student not found")
    await lock_learner(db, student_id)
    if idempotency_key is not None:
        original = (await db.execute(select(BillingRefund).where(
            BillingRefund.tenant_id == tenant_id, BillingRefund.idempotency_key == idempotency_key,
        ))).scalar_one_or_none()
        if original is not None:
            if original.amount != amount or original.student_id != student_id:
                from app.exceptions import ConflictException
                raise ConflictException("This idempotency key was already used for a different refund.")
            original.replayed = True  # type: ignore[attr-defined]
            return original
    credit = await learner_credit(db, student_id)
    if credit <= 0:
        raise ValidationException("This account has no credit to refund")
    if amount > credit:
        raise ValidationException(f"A refund can't be more than the account credit ({credit})")
    user_id = get_current_user_id_or_none()
    if user_id is None:
        raise ValidationException("Sign in again to record a refund")
    refund = BillingRefund(
        tenant_id=tenant_id, student_id=student_id, amount=amount,
        payment_method=payment_method, reference_number=(reference_number or "").strip() or None,
        refund_date=refund_date, reason=reason, refunded_by=user_id,
        idempotency_key=idempotency_key,
    )
    db.add(refund)
    await db.flush()
    posted = False
    try:
        async with db.begin_nested():
            posted = await get_accounting_service().post_billing_refund(db, refund) is not None
    except Exception:
        logger.exception("Could not post refund %s to the books", refund.id)
    currency = await finance_audit.currency(db)
    await finance_audit.record(
        db, "billing.refunds.record", resource_type="billing_refund", resource_id=refund.id,
        student_id=student_id,
        summary=(f"Refund of {finance_audit.money_words(amount, currency)} paid back to the "
                 "family from account credit"),
        before={"account_credit": credit},
        after={"account_credit": credit - amount, "amount": amount,
               "refund_date": refund_date, "payment_method": payment_method,
               "reference_number": refund.reference_number, "reason": reason},
    )
    refund.accounting_linked = posted  # type: ignore[attr-defined]
    return refund


async def list_refunds(db: AsyncSession, student_id: uuid.UUID | None = None,
                       limit: int = 200) -> list[BillingRefund]:
    q = select(BillingRefund).where(
        BillingRefund.tenant_id == get_tenant_id(), BillingRefund.deleted_at.is_(None),
    )
    if student_id is not None:
        q = q.where(BillingRefund.student_id == student_id)
    return list((await db.execute(q.order_by(BillingRefund.refund_date.desc(),
                                             BillingRefund.created_at.desc()).limit(limit))).scalars())


# ---------------------------------------------------------------------------
# Reversal and removal of a payment
# ---------------------------------------------------------------------------

async def _payment_for_change(db: AsyncSession, payment_id: uuid.UUID) -> BillingPayment:
    tenant_id = get_tenant_id()
    head = (await db.execute(select(BillingPayment.student_id).where(
        BillingPayment.id == payment_id, BillingPayment.tenant_id == tenant_id,
        BillingPayment.deleted_at.is_(None),
    ))).one_or_none()
    if head is None:
        raise NotFoundException("Payment not found")
    await lock_learner(db, head.student_id)
    payment = (await db.execute(
        select(BillingPayment).where(
            BillingPayment.id == payment_id, BillingPayment.tenant_id == tenant_id,
        ).with_for_update(of=BillingPayment).execution_options(populate_existing=True)
    )).scalar_one()
    if payment.deleted_at is not None:  # removed by a concurrent request
        raise NotFoundException("Payment not found")
    return payment


async def _check_credit_after(db: AsyncSession, payment: BillingPayment, what: str) -> None:
    """Taking this payment away must not leave the family with a refund
    paid out of money the school never kept."""
    matched = (await matched_by_payment(db, [payment.id]))[payment.id]
    free = money(payment.amount) - matched
    credit = await learner_credit(db, payment.student_id)
    if credit - free < 0:
        raise ValidationException(
            f"Part of this payment has already been refunded to the family, so it can't be "
            f"{what}. Contact support to correct it.")


async def _live_allocations(db: AsyncSession, payment_id: uuid.UUID) -> list[BillingPaymentAllocation]:
    return list((await db.execute(
        select(BillingPaymentAllocation).where(
            BillingPaymentAllocation.tenant_id == get_tenant_id(),
            BillingPaymentAllocation.payment_id == payment_id,
            BillingPaymentAllocation.deleted_at.is_(None),
        )
    )).scalars())


async def reverse_payment(db: AsyncSession, payment_id: uuid.UUID, reason: str) -> BillingPayment:
    """A payment that didn't stick (bounced cheque, recalled transfer):
    kept on record as reversed, its matches released (the invoices are
    owed again) and the books get counter-entries dated today."""
    from app.services.billing_service import get_billing_service

    reason = (reason or "").strip()
    if not reason:
        raise ValidationException("Say why the payment is reversed")
    payment = await _payment_for_change(db, payment_id)
    if payment.reversed_at is not None:
        raise ValidationException("This payment has already been reversed")
    await _check_credit_after(db, payment, "reversed")
    allocations = await _live_allocations(db, payment.id)
    invoices = await _lock_invoices(db, {a.invoice_id for a in allocations})
    before_invoices = _invoice_state(invoices.values())
    user_id = get_current_user_id_or_none()
    payment.reversed_at = datetime.now(timezone.utc)
    payment.reversal_reason = reason
    payment.reversed_by = user_id
    await _release(db, allocations, f"Payment reversed: {reason}")
    for inv in invoices.values():
        await recompute_invoice(db, inv)
    await db.flush()
    await _sync_postings(db, {payment.id}, on_date=await get_billing_service()._school_today(db))
    currency = await finance_audit.currency(db)
    await finance_audit.record(
        db, "billing.payments.reverse", resource_type="billing_payment", resource_id=payment.id,
        student_id=payment.student_id,
        summary=(f"Payment of {finance_audit.money_words(payment.amount, currency)} "
                 f"({payment.payment_date:%d %b %Y}) reversed: {reason}"),
        before={"reversed_at": None, "reversal_reason": None},
        after={"reversed_at": payment.reversed_at, "reversal_reason": reason},
        items=_invoice_items(before_invoices, invoices.values()),
        extra={"amount": payment.amount, "payment_date": payment.payment_date},
    )
    return payment


async def remove_payment(db: AsyncSession, payment_id: uuid.UUID) -> None:
    """DELETE /payments/{id}: a payment captured by mistake (wrong learner,
    typed twice). It is soft-deleted as if it never happened: matches
    released, the linked accounting rows removed with it. A real-world
    event (bounced cheque) is a reversal instead, which keeps the history;
    a reversed payment can't be removed."""
    from app.models.accounting import AccountingTransaction

    payment = await _payment_for_change(db, payment_id)
    if payment.reversed_at is not None:
        raise ValidationException("A reversed payment stays on record and can't be removed")
    await _check_credit_after(db, payment, "removed")
    allocations = await _live_allocations(db, payment.id)
    invoices = await _lock_invoices(db, {a.invoice_id for a in allocations})
    if payment.invoice_id is not None and payment.invoice_id not in invoices:
        invoices.update(await _lock_invoices(db, [payment.invoice_id]))
    before_invoices = _invoice_state(invoices.values())
    now = datetime.now(timezone.utc)
    payment.deleted_at = now
    await _release(db, allocations, "Payment removed")
    # The auto-linked income goes with its source payment (it can't be
    # deleted from Accounting directly).
    await db.execute(
        update(AccountingTransaction)
        .where(
            AccountingTransaction.tenant_id == payment.tenant_id,
            AccountingTransaction.billing_payment_id == payment.id,
            AccountingTransaction.deleted_at.is_(None),
        )
        .values(deleted_at=now)
    )
    await db.flush()
    for inv in invoices.values():
        await recompute_invoice(db, inv)
    await db.flush()
    currency = await finance_audit.currency(db)
    await finance_audit.record(
        db, "billing.payments.delete", resource_type="billing_payment", resource_id=payment.id,
        student_id=payment.student_id,
        summary=(f"Payment of {finance_audit.money_words(payment.amount, currency)} "
                 f"({payment.payment_date:%d %b %Y}) removed as entered by mistake"),
        before={**finance_audit.snapshot(payment, ("amount", "payment_date", "payment_method",
                                                   "reference_number")), "deleted": False},
        after={"deleted": True},
        items=[i for i in _invoice_items(before_invoices, invoices.values())
               if i["before"] != i["after"]],
    )


# ---------------------------------------------------------------------------
# What a payment means for the books
# ---------------------------------------------------------------------------

async def income_accounts_for_fees(db: AsyncSession, fee_item_ids, default_account_id) -> dict:
    """fee_item_id -> income account: the fee's own account, else its
    category's, else ``default_account_id`` (4000). Only live, active
    INCOME accounts of this school count."""
    from app.models.accounting import ChartAccount

    tenant_id = get_tenant_id()
    ids = [i for i in set(fee_item_ids) if i is not None]
    if not ids:
        return {}
    rows = (await db.execute(
        select(BillingFeeItem.id, BillingFeeItem.income_account_id,
               BillingFeeCategory.income_account_id)
        .outerjoin(BillingFeeCategory, and_(
            BillingFeeCategory.id == BillingFeeItem.category_id,
            BillingFeeCategory.tenant_id == tenant_id,
        ))
        .where(BillingFeeItem.id.in_(ids), BillingFeeItem.tenant_id == tenant_id)
    )).all()
    wanted = {a for r in rows for a in (r[1], r[2]) if a is not None}
    usable = set()
    if wanted:
        usable = set((await db.execute(select(ChartAccount.id).where(
            ChartAccount.id.in_(wanted), ChartAccount.tenant_id == tenant_id,
            ChartAccount.deleted_at.is_(None), ChartAccount.is_active.is_(True),
            ChartAccount.type == "INCOME",
        ))).scalars())
    out = {}
    for fee_id, own, cat in rows:
        out[fee_id] = own if own in usable else cat if cat in usable else default_account_id
    return out


@dataclass
class PostingTarget:
    """What a payment means for the books now: income per account."""

    by_account: dict
    default_account_id: uuid.UUID


async def payment_posting_target(db: AsyncSession, payment: BillingPayment,
                                 default_account_id: uuid.UUID) -> dict:
    """{account_id: amount} this payment should have posted as fee income.

    Each allocation is spread over its invoice's lines in proportion to
    the line amounts (a discount line counts against its fee's account),
    each line posting to its fee's income account. What is not matched to
    an invoice (account credit) posts to 4000. A reversed or removed
    payment means nothing: {}."""
    if payment.reversed_at is not None or payment.deleted_at is not None:
        return {}
    tenant_id = get_tenant_id()
    allocations = await _live_allocations(db, payment.id)
    out: dict = defaultdict(lambda: ZERO)
    matched = sum((money(a.amount) for a in allocations), ZERO)
    left = money(payment.amount) - matched
    if left > 0:
        out[default_account_id] += left
    if allocations:
        inv_ids = {a.invoice_id for a in allocations}
        lines = (await db.execute(
            select(BillingInvoiceItem.invoice_id, BillingInvoiceItem.fee_item_id,
                   BillingInvoiceItem.total_amount)
            .where(BillingInvoiceItem.invoice_id.in_(inv_ids),
                   BillingInvoiceItem.tenant_id == tenant_id)
        )).all()
        accounts = await income_accounts_for_fees(db, [r.fee_item_id for r in lines],
                                                  default_account_id)
        weights: dict = defaultdict(lambda: defaultdict(lambda: Decimal("0")))
        for inv_id, fee_id, amount in lines:
            acct = accounts.get(fee_id, default_account_id) if fee_id else default_account_id
            weights[inv_id][acct] += Decimal(amount or 0)
        for a in allocations:
            for acct, part in split_amount(a.amount, weights.get(a.invoice_id, {}),
                                           default_account_id).items():
                out[acct] += part
    return {k: v for k, v in out.items() if v != 0}


async def allocations_for_invoice(db: AsyncSession, invoice_id: uuid.UUID,
                                  include_released: bool = False, *,
                                  with_relations: bool = True) -> list[dict]:
    """The money matched to an invoice, for the invoice page: each live
    match with its payment (date, method, reference, reversed?)."""
    tenant_id = get_tenant_id()
    q = (select(BillingPaymentAllocation, BillingPayment)
         .join(BillingPayment, BillingPayment.id == BillingPaymentAllocation.payment_id)
         .where(BillingPaymentAllocation.tenant_id == tenant_id,
                BillingPaymentAllocation.invoice_id == invoice_id,
                BillingPayment.deleted_at.is_(None))
         .order_by(BillingPayment.payment_date, BillingPaymentAllocation.created_at)
         .options(lazyload("*"),
                  selectinload(BillingPayment.recorded_by_user).lazyload("*")))
    if with_relations:  # the API's payment response; the invoice page has both already
        q = q.options(selectinload(BillingPayment.student).lazyload("*"),
                      selectinload(BillingPayment.invoice).lazyload("*"))
    if not include_released:
        q = q.where(BillingPaymentAllocation.deleted_at.is_(None))
    rows = (await db.execute(q)).all()
    return [{"allocation": a, "payment": p} for a, p in rows]


async def allocations_for_payment(db: AsyncSession, payment_id: uuid.UUID) -> list[dict]:
    """Where one payment went: each live match with its invoice number."""
    rows = (await db.execute(
        select(BillingPaymentAllocation, BillingInvoice.invoice_number)
        .join(BillingInvoice, BillingInvoice.id == BillingPaymentAllocation.invoice_id)
        .where(BillingPaymentAllocation.tenant_id == get_tenant_id(),
               BillingPaymentAllocation.payment_id == payment_id,
               BillingPaymentAllocation.deleted_at.is_(None))
        .order_by(BillingPaymentAllocation.created_at)
    )).all()
    return [{"allocation": a, "invoice_number": n} for a, n in rows]
