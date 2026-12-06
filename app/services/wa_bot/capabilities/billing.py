"""Billing capabilities: ``fee_balance``, ``family_balance``,
``payment_history``, ``invoice_pdf``.

All of them call ``billing_service`` — the same functions the parent
portal's Fees pages use — under the parent's viewer context, so drafts,
cancelled invoices and other families' records are excluded by the same
rules. Every amount shown comes from the service (its one balance
function); no total shown is computed here. Requires the ``billing`` feature.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from pydantic.json_schema import SkipJsonSchema

from app.services.wa_bot import cards
from app.services.wa_bot.capabilities import _common as c
from app.services.wa_bot.capabilities.registry import (
    CapabilityCall,
    CapabilityKind,
    CapabilitySpec,
    register,
)
from app.services.wa_bot.capabilities.runtime import CapabilityResult, Deliverable, FactSpec
from app.services.wa_bot.errors import CapabilityError, ErrorCode
from app.services.wa_bot.facts import FactKind
from app.services.wa_bot.plan import invoice_pdf_recipe

BILLING = frozenset({"billing"})
CARD_INVOICES = 5          # invoices listed on the balance card (as the MENU always did)
FACT_PAYMENTS = 5


class InvoiceItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    invoice_id: uuid.UUID
    number: str
    due_date: date | None
    balance: Decimal
    total: Decimal
    status: str


def _open_invoices(invoices) -> list[InvoiceItem]:
    """Unpaid (positive balance), not cancelled; oldest due first (the
    order the MENU card has always used)."""
    items = [
        InvoiceItem(invoice_id=inv.id, number=inv.invoice_number, due_date=inv.due_date,
                    balance=Decimal(inv.balance), total=Decimal(inv.total_amount),
                    status=inv.status)
        for inv in invoices
        if inv.status != "CANCELLED" and Decimal(inv.balance or 0) > 0
    ]
    items.sort(key=lambda i: (i.due_date is None, i.due_date or date.max))
    return items


async def _parent_invoices(call: CapabilityCall):
    from app.services.billing_service import get_billing_service

    invoices, _total = await get_billing_service().get_parent_invoices(
        call.session, call.context.user_id, page=1, page_size=100,
        student_id=call.child.student_id,
    )
    return invoices


# ---------------------------------------------------------------------------
# fee_balance
# ---------------------------------------------------------------------------

class FeeBalanceRequest(BaseModel):
    model_config = c.STRICT


class FeeBalanceResult(CapabilityResult):
    card_kind = "balance"

    child_name: str
    currency: str
    balance: Decimal
    total_invoiced: Decimal
    total_paid: Decimal
    unpaid: tuple[InvoiceItem, ...]
    # False: nothing billed or paid yet (F1: "no account activity", not "0.00 owed").
    has_activity: bool = True

    def facts(self, locale: str) -> tuple[FactSpec, ...]:
        if not self.has_activity:
            return (c.no_data_fact("fees_billed"),)
        out = [
            c.balance_fact("balance", self.currency, self.balance, locale),
            c.count_fact("unpaid_invoice_count", len(self.unpaid)),
        ]
        for inv in self.unpaid[:CARD_INVOICES]:
            out.append(FactSpec(FactKind.INVOICE_REF, inv.number, inv.number, "invoice_number"))
            out.append(c.money_fact(f"invoice_{inv.number}_balance", self.currency, inv.balance))
            out.append(c.status_fact(f"invoice_{inv.number}_status", inv.status, locale))
            if inv.due_date:
                out.append(c.date_fact(f"invoice_{inv.number}_due_date", inv.due_date, locale))
        return tuple(out)

    def card(self, locale: str) -> str:
        return cards.balance_card(
            self.child_name, self.currency, self.balance,
            [cards.InvoiceLine(i.number, i.due_date, i.balance, i.status) for i in self.unpaid],
            locale, has_activity=self.has_activity,
        )

    def model_summary(self) -> dict[str, Any]:
        if not self.has_activity:
            return {"no_account_activity": True}
        return {"in_credit": self.balance < 0, "settled": self.balance == 0,
                "unpaid_invoices": len(self.unpaid)}


async def _fee_balance(call: CapabilityCall) -> FeeBalanceResult:
    from app.services.billing_service import get_billing_service

    db, sid = call.session, call.child.student_id
    # The total (one statement) and the invoice lines (a second read) must
    # describe the same moment: for a parent the total equals the sum of
    # the visible invoices' balances, so a payment landing between the two
    # reads shows as a mismatch; read both once more (F13).
    for attempt in (1, 2):
        totals = await get_billing_service().get_student_balance(db, sid)
        invoices = await _parent_invoices(call)
        lines_total = sum((Decimal(i.balance or 0) for i in invoices if i.status != "CANCELLED"),
                          Decimal("0.00"))
        if lines_total == Decimal(totals["balance"]) or attempt == 2:
            break
    unpaid = _open_invoices(invoices)
    _first, full, _cls = await c.student_names(db, call.context.tenant_id, sid)
    return FeeBalanceResult(
        child_name=full,
        currency=await c.currency_code(db, call.context.tenant_id),
        balance=Decimal(totals["balance"]),
        total_invoiced=Decimal(totals["total_invoiced"]),
        total_paid=Decimal(totals["total_paid"]),
        unpaid=tuple(unpaid),
        has_activity=bool(totals["invoice_count"] or totals["payment_count"]),
    )


# ---------------------------------------------------------------------------
# family_balance (design 10.5): every child at this school together
# ---------------------------------------------------------------------------

class FamilyBalanceRequest(BaseModel):
    model_config = c.STRICT


class FamilyChildItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    handle: str
    child_name: str
    balance: Decimal
    has_activity: bool
    overdue_count: int


class FamilyBalanceResult(CapabilityResult):
    card_kind = "family_balance"

    currency: str
    children: tuple[FamilyChildItem, ...]
    # All three summed by billing_service.get_family_balance, never here.
    net_balance: Decimal
    total_to_pay: Decimal
    total_in_credit: Decimal
    owing_children: int
    has_activity: bool

    def facts(self, locale: str) -> tuple[FactSpec, ...]:
        if not self.has_activity:
            return (c.no_data_fact("fees_billed"),)
        out = [c.balance_fact(f"balance_{ch.handle}", self.currency, ch.balance, locale)
               for ch in self.children]
        out += [
            c.money_fact("family_total_to_pay", self.currency, self.total_to_pay),
            c.balance_fact("family_net_balance", self.currency, self.net_balance, locale),
            c.count_fact("owing_children", self.owing_children),
        ]
        return tuple(out)

    def card(self, locale: str) -> str:
        return cards.family_balance_card(
            self.currency,
            [cards.FamilyLine(ch.child_name, ch.balance, ch.has_activity) for ch in self.children],
            self.total_to_pay, self.net_balance, locale,
        )

    def model_summary(self) -> dict[str, Any]:
        if not self.has_activity:
            return {"no_account_activity": True}
        return {"children": len(self.children), "owing_children": self.owing_children,
                "children_in_credit": sum(1 for ch in self.children if ch.balance < 0),
                "settled": self.total_to_pay == 0}


async def _family_balance(call: CapabilityCall) -> FamilyBalanceResult:
    from app.services.billing_service import get_billing_service

    refs = call.context.children
    if not refs:
        raise CapabilityError(ErrorCode.NO_DATA, "no children")
    family = await get_billing_service().get_family_balance(
        call.session, call.context.user_id, student_ids=[r.student_id for r in refs],
    )
    by_id = {b.student_id: b for b in family.children}
    children = tuple(
        FamilyChildItem(handle=r.handle, child_name=by_id[r.student_id].student_name,
                        balance=by_id[r.student_id].balance,
                        has_activity=bool(by_id[r.student_id].invoice_count
                                          or by_id[r.student_id].payment_count),
                        overdue_count=by_id[r.student_id].overdue_count)
        for r in refs if r.student_id in by_id
    )
    if not children:
        raise CapabilityError(ErrorCode.NO_DATA, "no linked children")
    return FamilyBalanceResult(
        currency=await c.currency_code(call.session, call.context.tenant_id),
        children=children,
        net_balance=family.net_balance,
        total_to_pay=family.total_to_pay,
        total_in_credit=family.total_in_credit,
        owing_children=family.owing_children,
        has_activity=family.has_activity,
    )


# ---------------------------------------------------------------------------
# payment_history
# ---------------------------------------------------------------------------

class PaymentHistoryRequest(BaseModel):
    model_config = c.STRICT


class PaymentItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    date: date
    amount: Decimal
    method: str
    reference: str | None


class PaymentHistoryResult(CapabilityResult):
    card_kind = "payment_history"

    child_name: str
    currency: str
    balance: Decimal
    total_paid: Decimal
    payments: tuple[PaymentItem, ...]      # newest first

    def facts(self, locale: str) -> tuple[FactSpec, ...]:
        out = [c.balance_fact("balance", self.currency, self.balance, locale),
               c.money_fact("total_paid", self.currency, self.total_paid),
               c.count_fact("payment_count", len(self.payments))]
        for p in self.payments[:FACT_PAYMENTS]:
            out.append(c.date_fact("payment_date", p.date, locale))
            out.append(c.money_fact("payment_amount", self.currency, p.amount))
        if not self.payments:
            out.append(c.no_data_fact("payments"))
        return tuple(out)

    def card(self, locale: str) -> str:
        return cards.payment_history_card(
            self.child_name, self.currency,
            [cards.PaymentLine(p.date, p.amount, p.method, p.reference) for p in self.payments],
            self.balance, locale,
        )


async def _payment_history(call: CapabilityCall) -> PaymentHistoryResult:
    from app.services.billing_service import get_billing_service

    db = call.session
    statement = await get_billing_service().get_student_statement(db, call.child.student_id)
    payments = [
        PaymentItem(
            date=e.date, amount=Decimal(e.credit),
            method=(e.description.split(" - ", 1)[1] if " - " in e.description else "OTHER"),
            reference=e.reference or None,
        )
        for e in statement.entries if e.type == "PAYMENT"
    ]
    payments.reverse()
    _first, full, _cls = await c.student_names(db, call.context.tenant_id, call.child.student_id)
    return PaymentHistoryResult(
        child_name=full, currency=await c.currency_code(db, call.context.tenant_id),
        balance=Decimal(statement.balance), total_paid=Decimal(statement.total_paid),
        payments=tuple(payments),
    )


# ---------------------------------------------------------------------------
# invoice_pdf (DELIVERABLE)
# ---------------------------------------------------------------------------

class InvoicePdfRequest(BaseModel):
    model_config = c.STRICT

    # Human-typed; a conservative cap keeps a hallucinated string small.
    invoice_number: str | None = Field(default=None, max_length=50)
    # "oldest_open": the invoice the parent most needs to pay (the
    # long-standing default). "latest_issued": the newest invoice issued.
    which: Literal["oldest_open", "latest_issued"] = "oldest_open"


class InvoicePdfResult(CapabilityResult):
    invoice_id: uuid.UUID
    invoice_number: str
    child_name: str
    recipe: Any
    issued_at: datetime | None = None

    def facts(self, locale: str) -> tuple[FactSpec, ...]:
        return (FactSpec(FactKind.INVOICE_REF, self.invoice_number, self.invoice_number,
                         "invoice_number"),)

    def deliverables(self) -> tuple[Deliverable, ...]:
        return (Deliverable(part_kind="document", recipe=self.recipe,
                            caption=f"Invoice {self.invoice_number} for {self.child_name}"),)


async def _invoice_pdf(call: CapabilityCall) -> InvoicePdfResult:
    from app.services.billing_service import get_billing_service

    req: InvoicePdfRequest = call.request
    invoices = [i for i in await _parent_invoices(call) if i.status != "CANCELLED"]
    chosen = None
    if req.invoice_number:
        wanted = req.invoice_number.strip().upper()
        chosen = next((i for i in invoices if i.invoice_number.upper() == wanted), None)
        if chosen is None:
            raise CapabilityError(ErrorCode.NOT_FOUND, "invoice number")
    elif req.which == "oldest_open":
        open_items = _open_invoices(invoices)
        if open_items:
            chosen = next(i for i in invoices if i.id == open_items[0].invoice_id)
    if chosen is None and invoices:
        # Newest issued (get_parent_invoices returns newest first).
        chosen = invoices[0]
    if chosen is None:
        raise CapabilityError(ErrorCode.NO_DATA, "no invoices")
    # Re-read through the service's own visibility rule for this viewer.
    invoice = await get_billing_service().get_invoice(call.session, chosen.id)
    _first, full, _cls = await c.student_names(call.session, call.context.tenant_id,
                                              call.child.student_id)
    return InvoicePdfResult(
        invoice_id=invoice.id, invoice_number=invoice.invoice_number, child_name=full,
        issued_at=invoice.sent_at,
        recipe=invoice_pdf_recipe(student_id=call.child.student_id, invoice_id=invoice.id,
                                  parent_id=call.context.user_id,
                                  tenant_id=call.context.tenant_id),
    )


FEE_BALANCE = register(CapabilitySpec(
    name="fee_balance", kind=CapabilityKind.READ, request_model=FeeBalanceRequest,
    result_model=FeeBalanceResult, handler=_fee_balance, requires_features=BILLING,
    child_scoped=True,
))
FAMILY_BALANCE = register(CapabilitySpec(
    name="family_balance", kind=CapabilityKind.READ, request_model=FamilyBalanceRequest,
    result_model=FamilyBalanceResult, handler=_family_balance, requires_features=BILLING,
))
PAYMENT_HISTORY = register(CapabilitySpec(
    name="payment_history", kind=CapabilityKind.READ, request_model=PaymentHistoryRequest,
    result_model=PaymentHistoryResult, handler=_payment_history, requires_features=BILLING,
    child_scoped=True,
))
INVOICE_PDF = register(CapabilitySpec(
    name="invoice_pdf", kind=CapabilityKind.DELIVERABLE, request_model=InvoicePdfRequest,
    result_model=InvoicePdfResult, handler=_invoice_pdf, requires_features=BILLING,
    child_scoped=True,
))


# ---------------------------------------------------------------------------
# Phase 8: next_payment, payment_arrangement, receipts, receipt_pdf.
# The answers come from ``app.services.parent_fee_answers`` (shared with the
# legacy bots); cards from ``wa_bot.cards``.
# ---------------------------------------------------------------------------

class NextPaymentRequest(BaseModel):
    model_config = c.STRICT


class DueItemModel(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: Literal["INVOICE", "INSTALMENT"]
    label: str
    amount: Decimal
    due_date: date | None
    overdue: bool
    of: int = 0


class NextPaymentResult(CapabilityResult):
    card_kind = "next_payment"

    child_name: str
    currency: str
    has_activity: bool
    balance: Decimal
    account_credit: Decimal
    overdue_amount: Decimal
    overdue_since: date | None
    overdue_items: tuple[DueItemModel, ...]
    due_date: date | None
    due_amount: Decimal
    due_items: tuple[DueItemModel, ...]

    def facts(self, locale: str) -> tuple[FactSpec, ...]:
        if not self.has_activity:
            return (c.no_data_fact("fees_billed"),)
        out: list[FactSpec] = []
        if self.overdue_items:
            out.append(c.money_fact("overdue_amount", self.currency, self.overdue_amount))
            if self.overdue_since:
                out.append(c.date_fact("overdue_since", self.overdue_since, locale))
        if self.due_items:
            out.append(c.money_fact("next_payment_amount", self.currency, self.due_amount))
            out.append(c.date_fact("next_payment_due_date", self.due_date, locale))
        for item in (*self.overdue_items, *self.due_items):
            if item.kind == "INVOICE":
                out.append(FactSpec(FactKind.INVOICE_REF, item.label, item.label,
                                    "invoice_number"))
        if self.account_credit > 0:
            out.append(c.money_fact("account_in_credit", self.currency, self.account_credit))
        if not out:
            out.append(c.no_data_fact("payment_due"))
        return tuple(out)

    def card(self, locale: str) -> str:
        return cards.next_payment_card(self, locale)

    def model_summary(self) -> dict[str, Any]:
        if not self.has_activity:
            return {"no_account_activity": True}
        kind = None
        if self.due_items:
            kind = ("instalment" if any(i.kind == "INSTALMENT" for i in self.due_items)
                    else "invoice")
        return {
            "overdue": bool(self.overdue_items),
            "next_payment_kind": kind,
            "nothing_due": not self.overdue_items and not self.due_items,
            "in_credit": self.account_credit > 0,
        }


def _due_items(items) -> tuple[DueItemModel, ...]:
    return tuple(DueItemModel(kind=i.kind, label=i.label, amount=i.amount, due_date=i.due_date,
                              overdue=i.overdue, of=i.of) for i in items)


async def _next_payment(call: CapabilityCall) -> NextPaymentResult:
    from app.services import parent_fee_answers as answers

    info = await answers.next_payment(call.session, call.child.student_id)
    return NextPaymentResult(
        child_name=info.child_name, currency=info.currency, has_activity=info.has_activity,
        balance=info.balance, account_credit=info.account_credit,
        overdue_amount=info.overdue_amount, overdue_since=info.overdue_since,
        overdue_items=_due_items(info.overdue_items), due_date=info.due_date,
        due_amount=info.due_amount, due_items=_due_items(info.due_items),
    )


class PaymentArrangementRequest(BaseModel):
    model_config = c.STRICT


class InstalmentModel(BaseModel):
    model_config = ConfigDict(frozen=True)

    number: int
    due_date: date
    amount: Decimal
    paid: Decimal
    remaining: Decimal
    state: str


class PaymentArrangementResult(CapabilityResult):
    card_kind = "payment_arrangement"

    child_name: str
    currency: str
    has_arrangement: bool
    status: str | None = None
    total: Decimal = Decimal("0.00")
    paid: Decimal = Decimal("0.00")
    remaining: Decimal = Decimal("0.00")
    count: int = 0
    frequency_words: str = ""
    start_date: date | None = None
    instalments: tuple[InstalmentModel, ...] = ()
    next_instalment: InstalmentModel | None = None
    late_instalments: tuple[InstalmentModel, ...] = ()

    def facts(self, locale: str) -> tuple[FactSpec, ...]:
        if not self.has_arrangement:
            return (c.no_data_fact("payment_arrangement"),)
        out = [
            c.status_fact("arrangement_status", self.status or "", locale),
            c.money_fact("arrangement_total", self.currency, self.total),
            c.money_fact("arrangement_paid_so_far", self.currency, self.paid),
            c.money_fact("arrangement_still_to_pay", self.currency, self.remaining),
            c.count_fact("instalment_count", self.count),
        ]
        if self.next_instalment is not None:
            out.append(c.money_fact("next_instalment_amount", self.currency,
                                    self.next_instalment.remaining))
            out.append(c.date_fact("next_instalment_due_date", self.next_instalment.due_date,
                                   locale))
        return tuple(out)

    def card(self, locale: str) -> str:
        return cards.arrangement_card(self if self.has_arrangement else None,
                                      self.child_name, locale)

    def model_summary(self) -> dict[str, Any]:
        if not self.has_arrangement:
            return {"no_arrangement": True}
        return {"status": self.status, "late_instalments": len(self.late_instalments)}


def _inst(i) -> InstalmentModel:
    return InstalmentModel(number=i.number, due_date=i.due_date, amount=i.amount, paid=i.paid,
                           remaining=i.remaining, state=i.state)


async def _payment_arrangement(call: CapabilityCall) -> PaymentArrangementResult:
    from app.services import parent_fee_answers as answers

    info = await answers.arrangement(call.session, call.child.student_id)
    if info is None:
        _first, full, _cls = await c.student_names(call.session, call.context.tenant_id,
                                                  call.child.student_id)
        return PaymentArrangementResult(
            child_name=full, currency=await c.currency_code(call.session, call.context.tenant_id),
            has_arrangement=False)
    return PaymentArrangementResult(
        child_name=info.child_name, currency=info.currency, has_arrangement=True,
        status=info.status, total=info.total, paid=info.paid, remaining=info.remaining,
        count=info.count, frequency_words=info.frequency_words, start_date=info.start_date,
        instalments=tuple(_inst(i) for i in info.instalments),
        next_instalment=_inst(info.next_instalment) if info.next_instalment else None,
        late_instalments=tuple(_inst(i) for i in info.late_instalments),
    )


class ReceiptsRequest(BaseModel):
    model_config = c.STRICT

    limit: int = Field(default=5, ge=1, le=10)


class ReceiptItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    payment_id: uuid.UUID          # never shown to the model (facts carry no ids)
    date: date
    amount: Decimal
    method: str
    reference: str | None
    reversed: bool


class ReceiptsResult(CapabilityResult):
    card_kind = "receipts"

    child_name: str
    currency: str
    payments: tuple[ReceiptItem, ...]      # newest first; number = position + 1

    def facts(self, locale: str) -> tuple[FactSpec, ...]:
        if not self.payments:
            return (c.no_data_fact("payments"),)
        out = [c.count_fact("payment_count", len(self.payments))]
        for n, p in enumerate(self.payments, start=1):
            out.append(c.date_fact(f"payment_{n}_date", p.date, locale))
            out.append(c.money_fact(f"payment_{n}_amount", self.currency, p.amount))
        return tuple(out)

    def card(self, locale: str) -> str:
        return cards.receipts_card(self.child_name, self.currency, self.payments, locale)

    def model_summary(self) -> dict[str, Any]:
        return {"payments": len(self.payments),
                "reversed_payment_numbers": [n for n, p in enumerate(self.payments, start=1)
                                             if p.reversed]}


async def _receipts(call: CapabilityCall) -> ReceiptsResult:
    from app.services import parent_fee_answers as answers

    req: ReceiptsRequest = call.request
    info = await answers.recent_payments(call.session, call.child.student_id, limit=req.limit)
    return ReceiptsResult(
        child_name=info.child_name, currency=info.currency,
        payments=tuple(ReceiptItem(payment_id=p.payment_id, date=p.date, amount=p.amount,
                                   method=p.method, reference=p.reference, reversed=p.reversed)
                       for p in info.payments),
    )


class ReceiptPdfRequest(BaseModel):
    model_config = c.STRICT

    # The payment's number in the receipts list (1 = the most recent payment).
    payment_number: int = Field(default=1, ge=1, le=10)
    # A MENU row names the payment itself; hidden from the model's schema
    # (it is still checked against this child's own payments).
    payment_id: SkipJsonSchema[uuid.UUID | None] = None


class ReceiptPdfResult(CapabilityResult):
    child_name: str
    reversed: bool = False
    payment_date: date | None = None
    amount: Decimal | None = None
    currency: str = ""
    recipe: Any = None

    def facts(self, locale: str) -> tuple[FactSpec, ...]:
        if self.reversed or self.amount is None or self.payment_date is None:
            return (c.no_data_fact("receipt"),)
        return (c.date_fact("receipt_payment_date", self.payment_date, locale),
                c.money_fact("receipt_amount", self.currency, self.amount))

    def deliverables(self) -> tuple[Deliverable, ...]:
        if self.recipe is None:
            return ()
        return (Deliverable(part_kind="document", recipe=self.recipe,
                            caption=cards.receipt_caption(self.child_name, self.currency,
                                                          self.amount, self.payment_date)),)

    def model_summary(self) -> dict[str, Any]:
        return {"payment_reversed_no_receipt": True} if self.reversed else {}


async def _receipt_pdf(call: CapabilityCall) -> ReceiptPdfResult:
    from app.services import parent_fee_answers as answers
    from app.services.wa_bot.plan import receipt_pdf_recipe

    req: ReceiptPdfRequest = call.request
    sid = call.child.student_id
    _first, full, _cls = await c.student_names(call.session, call.context.tenant_id, sid)
    try:
        pid = await answers.resolve_payment(call.session, sid, payment_id=req.payment_id,
                                            number=req.payment_number)
        payment, _invoice = await answers.load_receipt_payment(call.session, sid, pid)
    except answers.ReceiptUnavailable as exc:
        if exc.reason == "reversed":
            return ReceiptPdfResult(child_name=full, reversed=True)
        raise CapabilityError(ErrorCode.NOT_FOUND, "payment") from None
    return ReceiptPdfResult(
        child_name=full, payment_date=payment.payment_date, amount=Decimal(payment.amount),
        currency=await c.currency_code(call.session, call.context.tenant_id),
        recipe=receipt_pdf_recipe(student_id=sid, payment_id=payment.id,
                                  parent_id=call.context.user_id,
                                  tenant_id=call.context.tenant_id),
    )


NEXT_PAYMENT = register(CapabilitySpec(
    name="next_payment", kind=CapabilityKind.READ, request_model=NextPaymentRequest,
    result_model=NextPaymentResult, handler=_next_payment, requires_features=BILLING,
    child_scoped=True,
))
PAYMENT_ARRANGEMENT = register(CapabilitySpec(
    name="payment_arrangement", kind=CapabilityKind.READ,
    request_model=PaymentArrangementRequest, result_model=PaymentArrangementResult,
    handler=_payment_arrangement, requires_features=BILLING, child_scoped=True,
))
RECEIPTS = register(CapabilitySpec(
    name="receipts", kind=CapabilityKind.READ, request_model=ReceiptsRequest,
    result_model=ReceiptsResult, handler=_receipts, requires_features=BILLING,
    child_scoped=True,
))
RECEIPT_PDF = register(CapabilitySpec(
    name="receipt_pdf", kind=CapabilityKind.DELIVERABLE, request_model=ReceiptPdfRequest,
    result_model=ReceiptPdfResult, handler=_receipt_pdf, requires_features=BILLING,
    child_scoped=True,
))
