"""Parent fee answers for WhatsApp (school-finance phase 8).

Read-only answers to three parent questions, shared by the legacy MENU /
AI bots (``whatsapp_bot_tools``) and the v2 capabilities
(``wa_bot.capabilities.billing``):

* **When is my next payment due?** (``next_payment``)
* **How is my payment arrangement going?** (``arrangement``)
* **What have I paid, and can I have a receipt?** (``recent_payments``,
  ``receipt_pdf``)

Every function takes one learner whose link to the parent the caller has
already checked (``_verify_parent_owns_child`` / the v2 capability
authorisation) and runs under the parent's viewer context (tenant, user,
role PARENT), so the billing services apply their parent rules: drafts
never shown, other families never shown, ``tenant_id`` on every query.

The next-payment rule is the parent Fees page's
(``app.web.billing.next_payment_due``) for one learner: the earliest
due date from today among open invoices that are not on an active
payment arrangement and the arrangement's next instalment, amounts
summed when several fall due that day. One difference: while an
instalment is late the Fees page shows no upcoming instalment (it takes
the first unpaid one, which is in the past); here the late one is listed
as overdue and the next instalment from today on is still given. Before it, anything already
late (overdue invoices, late instalments) is reported as overdue, so a
parent asking "what do I owe next" hears about the late money first.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.utils.tenant_context import get_current_user_id, get_tenant_id

ZERO = Decimal("0.00")
RECEIPTS_MAX = 10


class ReceiptUnavailable(Exception):
    """No receipt for this payment: ``reason`` is ``reversed`` (the
    payment was reversed) or ``not_found`` (not this learner's visible,
    live payment)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class DueItem:
    kind: str                  # INVOICE | INSTALMENT
    label: str                 # invoice number, or the instalment's number ("2")
    amount: Decimal            # still to pay on it
    due_date: date | None
    overdue: bool
    of: int = 0                # instalments: how many there are in all


@dataclass(frozen=True)
class NextPayment:
    child_name: str
    currency: str
    has_activity: bool
    balance: Decimal                       # the learner's balance (< 0: in credit)
    account_credit: Decimal
    overdue_amount: Decimal
    overdue_since: date | None
    overdue_items: tuple[DueItem, ...]
    due_date: date | None                  # the next payment (from today on)
    due_amount: Decimal
    due_items: tuple[DueItem, ...]


@dataclass(frozen=True)
class InstalmentLine:
    number: int
    due_date: date
    amount: Decimal
    paid: Decimal
    remaining: Decimal
    state: str                 # PAID | PART_PAID | OVERDUE | DUE_TODAY | UPCOMING | SETTLED


@dataclass(frozen=True)
class ArrangementInfo:
    child_name: str
    currency: str
    status: str                # ACTIVE | BROKEN | COMPLETED | CANCELLED (today's)
    total: Decimal
    paid: Decimal
    remaining: Decimal
    count: int
    frequency_words: str
    start_date: date
    instalments: tuple[InstalmentLine, ...]
    next_instalment: InstalmentLine | None
    late_instalments: tuple[InstalmentLine, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class PaymentEntry:
    payment_id: uuid.UUID
    date: date
    amount: Decimal
    method: str                # school words ("EFT", "Bank transfer")
    reference: str | None
    reversed: bool


@dataclass(frozen=True)
class PaymentList:
    child_name: str
    currency: str
    payments: tuple[PaymentEntry, ...]      # newest first


@dataclass(frozen=True)
class ReceiptDocument:
    payment_id: uuid.UUID
    file_bytes: bytes
    filename: str
    caption: str


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _names(db: AsyncSession, student_id: uuid.UUID) -> str:
    from app.models import Student

    row = (await db.execute(
        select(Student.first_name, Student.last_name).where(
            Student.id == student_id, Student.tenant_id == get_tenant_id(),
            Student.deleted_at.is_(None),
        )
    )).one_or_none()
    return f"{row.first_name} {row.last_name}".strip() if row else "your child"


async def _currency(db: AsyncSession) -> str:
    from app.models import Tenant
    from app.services.jurisdiction_service import billing_currency_code

    return await billing_currency_code(db, await db.get(Tenant, get_tenant_id()))


def _invoice_overdue(inv, today: date) -> bool:
    """The parent Fees page's rule (``_plain_invoice_status``)."""
    return (inv.status or "").upper() == "OVERDUE" or bool(inv.due_date and inv.due_date < today)


def _line(i) -> InstalmentLine:
    return InstalmentLine(number=i.sequence, due_date=i.due_date, amount=i.amount, paid=i.paid,
                          remaining=i.remaining, state=i.state)


# ---------------------------------------------------------------------------
# Next payment due
# ---------------------------------------------------------------------------

async def next_payment(db: AsyncSession, student_id: uuid.UUID) -> NextPayment:
    from app.services import billing_plan_service as plans
    from app.services.billing_service import get_billing_service

    svc = get_billing_service()
    totals = await svc.get_student_balance(db, student_id)
    invoices, _n = await svc.get_parent_invoices(
        db, get_current_user_id(), page=1, page_size=200, student_id=student_id)
    today = await plans.school_today(db)
    plan = next((v for v in (await plans.plans_for_students(
        db, [student_id], statuses=["ACTIVE", "BROKEN"])).get(student_id, []) if v.is_open), None)
    active = plan is not None and plan.status == "ACTIVE"
    on_plan = {c.invoice_id for c in plan.covered} if active else set()

    overdue: list[DueItem] = []
    upcoming: list[DueItem] = []
    for inv in invoices:
        balance = Decimal(inv.balance or 0)
        if (inv.status or "").upper() in ("CANCELLED", "PAID", "DRAFT") or balance <= 0:
            continue
        if inv.id in on_plan:
            continue                      # paid by the instalments instead
        late = _invoice_overdue(inv, today)
        item = DueItem("INVOICE", inv.invoice_number, balance, inv.due_date, late)
        if late:
            overdue.append(item)
        elif inv.due_date and inv.due_date >= today:
            upcoming.append(item)
    if active:
        for i in plan.overdue:
            overdue.append(DueItem("INSTALMENT", str(i.sequence), i.remaining, i.due_date, True,
                                   of=plan.count))
        # The next instalment still to pay from today on. (The Fees page
        # takes only the first unpaid one, so it shows nothing upcoming
        # while one is late; here the late one is already listed above.)
        nxt = next((i for i in plan.instalments if i.remaining > 0 and i.due_date >= today), None)
        if nxt is not None:
            upcoming.append(DueItem("INSTALMENT", str(nxt.sequence), nxt.remaining,
                                    nxt.due_date, False, of=plan.count))

    overdue.sort(key=lambda d: (d.due_date or today, d.label))
    first = min((d.due_date for d in upcoming), default=None)
    due_items = tuple(sorted((d for d in upcoming if d.due_date == first), key=lambda d: d.label))
    return NextPayment(
        child_name=await _names(db, student_id),
        currency=await _currency(db),
        has_activity=bool(totals["invoice_count"] or totals["payment_count"]),
        balance=Decimal(totals["balance"]),
        account_credit=Decimal(totals["account_credit"]),
        overdue_amount=sum((d.amount for d in overdue), ZERO),
        overdue_since=min((d.due_date for d in overdue if d.due_date), default=None),
        overdue_items=tuple(overdue),
        due_date=first,
        due_amount=sum((d.amount for d in due_items), ZERO),
        due_items=due_items,
    )


# ---------------------------------------------------------------------------
# Payment arrangement
# ---------------------------------------------------------------------------

async def arrangement(db: AsyncSession, student_id: uuid.UUID) -> ArrangementInfo | None:
    """The learner's open arrangement (active or broken), else the most
    recent one; None when there has never been one. Staff notes and
    cancel reasons are never included."""
    from app.services import billing_plan_service as plans

    views = (await plans.plans_for_students(db, [student_id])).get(student_id, [])
    if not views:
        return None
    v = next((p for p in views if p.is_open), views[0])
    nxt = v.next_instalment if v.status in ("ACTIVE", "BROKEN") else None
    return ArrangementInfo(
        child_name=await _names(db, student_id),
        currency=await _currency(db),
        status=v.status, total=v.total, paid=v.paid, remaining=v.remaining, count=v.count,
        frequency_words=v.frequency_words, start_date=v.plan.start_date,
        instalments=tuple(_line(i) for i in v.instalments),
        next_instalment=_line(nxt) if nxt is not None else None,
        late_instalments=tuple(_line(i) for i in v.overdue) if v.is_open else (),
    )


# ---------------------------------------------------------------------------
# Payments and receipts
# ---------------------------------------------------------------------------

async def _visible_payments(db: AsyncSession, student_id: uuid.UUID):
    """(statement payment entries newest first, reversed payment ids) —
    the parent statement's own payments (so a payment hidden from parents
    is never listed or sent)."""
    from app.services.billing_service import get_billing_service

    statement = await get_billing_service().get_student_statement(db, student_id)
    payments = [e for e in statement.entries if e.type == "PAYMENT"]
    payments.sort(key=lambda e: e.date, reverse=True)
    reversed_ids = {e.entity_id for e in statement.entries if e.type == "REVERSAL"}
    return payments, reversed_ids


async def recent_payments(db: AsyncSession, student_id: uuid.UUID,
                          limit: int = 5) -> PaymentList:
    from app.models.billing import BillingPayment
    from app.services.document_pdf import payment_method_label

    limit = max(1, min(int(limit), RECEIPTS_MAX))
    entries, reversed_ids = await _visible_payments(db, student_id)
    entries = entries[:limit]
    methods = {}
    if entries:
        rows = (await db.execute(
            select(BillingPayment.id, BillingPayment.payment_method,
                   BillingPayment.reference_number).where(
                BillingPayment.tenant_id == get_tenant_id(),
                BillingPayment.student_id == student_id,
                BillingPayment.id.in_([e.entity_id for e in entries]),
            )
        )).all()
        methods = {r.id: (r.payment_method, r.reference_number) for r in rows}
    out = []
    for e in entries:
        method, ref = methods.get(e.entity_id, (None, None))
        out.append(PaymentEntry(
            payment_id=e.entity_id, date=e.date, amount=Decimal(e.credit),
            method=payment_method_label(method), reference=ref or None,
            reversed=e.entity_id in reversed_ids,
        ))
    return PaymentList(child_name=await _names(db, student_id), currency=await _currency(db),
                       payments=tuple(out))


async def resolve_payment(db: AsyncSession, student_id: uuid.UUID, *,
                          payment_id: uuid.UUID | None = None,
                          number: int | None = None) -> uuid.UUID:
    """The payment a parent picked: by id (a menu row) or by its number
    in ``recent_payments`` (1 = newest). Raises ``ReceiptUnavailable``."""
    entries, reversed_ids = await _visible_payments(db, student_id)
    if payment_id is not None:
        entry = next((e for e in entries if e.entity_id == payment_id), None)
    else:
        n = number or 1
        entry = entries[n - 1] if 1 <= n <= min(len(entries), RECEIPTS_MAX) else None
    if entry is None:
        raise ReceiptUnavailable("not_found")
    if entry.entity_id in reversed_ids:
        raise ReceiptUnavailable("reversed")
    return entry.entity_id


async def load_receipt_payment(db: AsyncSession, student_id: uuid.UUID, payment_id: uuid.UUID):
    """(payment, invoice | None) for a receipt, with every rule checked
    again: this school, this learner, not removed, not reversed, visible
    to the parent; the invoice through the viewer-scoped ``get_invoice``
    (the receipt route's rule). Raises ``ReceiptUnavailable``."""
    from app.exceptions import NotFoundException
    from app.models.billing import BillingPayment
    from app.services.billing_service import get_billing_service

    await resolve_payment(db, student_id, payment_id=payment_id)
    payment = (await db.execute(
        select(BillingPayment).where(
            BillingPayment.id == payment_id,
            BillingPayment.tenant_id == get_tenant_id(),
            BillingPayment.student_id == student_id,
            BillingPayment.deleted_at.is_(None),
        )
    )).scalar_one_or_none()
    if payment is None:
        raise ReceiptUnavailable("not_found")
    if payment.reversed_at is not None:
        raise ReceiptUnavailable("reversed")
    invoice = None
    if payment.invoice_id is not None:
        try:
            invoice = await get_billing_service().get_invoice(db, payment.invoice_id)
        except NotFoundException:
            raise ReceiptUnavailable("not_found") from None
        if invoice.student_id != payment.student_id:
            raise ReceiptUnavailable("not_found")
    return payment, invoice


async def receipt_pdf(db: AsyncSession, student_id: uuid.UUID,
                      payment_id: uuid.UUID) -> ReceiptDocument:
    """The receipt PDF for one payment: the same document as the parent
    portal's receipt download (``document_pdf.receipt_document``)."""
    from app.models import Tenant
    from app.services.document_pdf import receipt_document
    from app.services.wa_bot import cards

    payment, invoice = await load_receipt_payment(db, student_id, payment_id)
    tenant = await db.get(Tenant, get_tenant_id())
    filename, pdf = await receipt_document(db, payment, invoice, tenant)
    caption = cards.receipt_caption(await _names(db, student_id), await _currency(db),
                                    Decimal(payment.amount), payment.payment_date)
    return ReceiptDocument(payment_id=payment.id, file_bytes=pdf, filename=filename,
                           caption=caption)
