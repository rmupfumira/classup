"""Support for the financial scenario matrix (design 10.8, F1–F14).

Scenarios are built through the real billing service calls (create and
send invoices, record and delete payments, cancel invoices) acting as the
school admin, then read back on the three parent surfaces:

- WhatsApp: the ``fee_balance`` / ``payment_history`` / ``family_balance``
  capabilities (typed result, facts and card), run through the capability
  runtime exactly as the MENU and AI engines run them;
- the parent portal: ``get_children_balances`` / ``get_family_balance`` /
  ``get_student_statements``, the calls ``app/web/billing.py`` makes for
  the Fees page;
- the PDF statement: ``app.web.billing.statement_pdf_document`` (the
  route's builder), compared on the data it draws AND on the text pypdf
  extracts from the generated PDF.

Parent notifications (email, in-app, WhatsApp) are switched off: they are
side effects that don't change balances and must not reach Meta.
"""

from __future__ import annotations

import contextlib
import io
import re
import uuid
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from app.models.user import Role
from app.schemas.billing import InvoiceCreate, InvoiceItemCreate, PaymentCreate, PaymentMethod
from app.services.billing_service import BillingService, get_billing_service
from app.services.wa_bot import cards
from app.services.wa_bot.capabilities.runtime import TurnLedger, execute, parent_context
from app.services.wa_bot.facts import FactKind
from app.utils.rls import tenant_scope, without_bypass
from app.utils.tenant_context import _current_user_id, _current_user_role, _tenant_id
from tests.test_services import wa_c_support as s

TODAY = date.today()


async def _noop(*_args, **_kwargs):
    return None


def silence_notifications(monkeypatch) -> None:
    for name in ("_email_parents_invoice", "_notify_parents_invoice",
                 "_notify_parents_payment", "_notify_parents_overdue"):
        monkeypatch.setattr(BillingService, name, _noop)


@contextlib.contextmanager
def acting(tenant_id: uuid.UUID, user_id: uuid.UUID, role: str):
    t1 = _tenant_id.set(tenant_id)
    t2 = _current_user_id.set(user_id)
    t3 = _current_user_role.set(role)
    try:
        yield
    finally:
        _current_user_role.reset(t3)
        _current_user_id.reset(t2)
        _tenant_id.reset(t1)


async def as_admin(fam: s.Family, fn, *, commit: bool = True):
    """Run ``fn(session)`` as the school admin in its own transaction."""
    from app.database import get_db_context

    with without_bypass(), tenant_scope(fam.tenant_id), \
            acting(fam.tenant_id, fam.admin.id, Role.SCHOOL_ADMIN.value):
        async with get_db_context() as session:
            out = await fn(session)
            if commit:
                await session.commit()
            return out


async def as_parent(fam: s.Family, fn):
    """Run ``fn(session)`` as the parent portal would (parent viewer)."""
    from app.database import get_db_context

    ctx = s.make_context(fam)
    with without_bypass(), tenant_scope(fam.tenant_id), parent_context(ctx):
        async with get_db_context() as session:
            return await fn(session)


# ---------------------------------------------------------------------------
# Builders (real service calls)
# ---------------------------------------------------------------------------

@dataclass
class Inv:
    id: uuid.UUID
    number: str


async def new_invoice(fam, child, amount: str, *, send: bool = True,
                      due: date | None = None) -> Inv:
    svc = get_billing_service()

    async def fn(db):
        inv = await svc.create_invoice(db, InvoiceCreate(
            student_id=child.id, due_date=due or TODAY + timedelta(days=14),
            items=[InvoiceItemCreate(description="Tuition", unit_amount=Decimal(amount))],
        ))
        if send:
            inv = await svc.send_invoice(db, inv.id)
        return Inv(inv.id, inv.invoice_number)
    return await as_admin(fam, fn)


async def pay(fam, inv: Inv, amount: str, *, on: date | None = None) -> uuid.UUID:
    svc = get_billing_service()

    async def fn(db):
        p = await svc.record_payment(db, PaymentCreate(
            invoice_id=inv.id, amount=Decimal(amount), payment_method=PaymentMethod.EFT,
            payment_date=on or TODAY,
        ))
        return p.id
    return await as_admin(fam, fn)


async def delete_payment(fam, payment_id: uuid.UUID) -> None:
    await as_admin(fam, lambda db: get_billing_service().delete_payment(db, payment_id))


async def cancel(fam, inv: Inv) -> None:
    await as_admin(fam, lambda db: get_billing_service().cancel_invoice(db, inv.id))


async def mark_overdue(fam) -> int:
    return await as_admin(fam, lambda db: get_billing_service().check_overdue_invoices(db))


async def invoice_status(fam, inv: Inv) -> str:
    async def fn(db):
        return (await get_billing_service().get_invoice(db, inv.id)).status
    return await as_admin(fam, fn, commit=False)


async def set_currency(db, fam, code: str) -> None:
    from app.models import Tenant

    tenant = await db.get(Tenant, fam.tenant_id)
    tenant.settings = {**(tenant.settings or {}), "billing_currency": code}
    await db.commit()


# ---------------------------------------------------------------------------
# Reading the three surfaces
# ---------------------------------------------------------------------------

@dataclass
class WhatsAppView:
    result: Any
    card: str
    facts: dict[str, Any]          # label → Fact
    history: Any = None
    history_card: str = ""


@dataclass
class PdfView:
    data: dict
    text: str


@dataclass
class Surfaces:
    currency: str
    wa: dict[uuid.UUID, WhatsAppView] = field(default_factory=dict)
    portal: dict[uuid.UUID, Any] = field(default_factory=dict)       # ChildBalance
    statements: dict[uuid.UUID, Any] = field(default_factory=dict)   # StudentStatement
    pdf: dict[uuid.UUID, PdfView] = field(default_factory=dict)
    family_wa: WhatsAppView | None = None
    family_portal: Any = None


async def run_capability(fam, name: str, child_index: int | None = None, *, ctx=None):
    from app.database import get_db_context

    ctx = ctx or s.make_context(fam)
    ledger = TurnLedger()
    child = ctx.children[child_index] if child_index is not None else None
    with without_bypass(), tenant_scope(fam.tenant_id):
        async with get_db_context() as session:
            out = await execute(name, {}, context=ctx, child=child, session=session,
                                source="MENU", ledger=ledger)
    assert out.ok, (name, out.error)
    facts = dict(zip(out.labels, out.facts, strict=True))
    return WhatsAppView(result=out.result, card=ledger.cards.get(out.card_ref or "", ""),
                        facts=facts)


def pdf_text(pdf: bytes) -> str:
    from pypdf import PdfReader

    text = " ".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(pdf)).pages)
    return re.sub(r"\s+", " ", text)


async def read_surfaces(fam, *, family: bool = True) -> Surfaces:
    """Every parent surface for every child of ``fam`` (context order)."""
    from app.models import Tenant
    from app.services.jurisdiction_service import billing_currency_code
    from app.web.billing import statement_pdf_document

    ctx = s.make_context(fam)
    svc = get_billing_service()
    ids = [c.student_id for c in ctx.children]

    async def portal(db):
        currency = await billing_currency_code(db, await db.get(Tenant, fam.tenant_id))
        balances = {b.student_id: b for b in await svc.get_children_balances(db, fam.parent.id)}
        statements = await svc.get_student_statements(db, ids)
        fam_bal = await svc.get_family_balance(db, fam.parent.id, student_ids=ids)
        pdfs = {}
        for sid in ids:
            _name, pdf, _student, data = await statement_pdf_document(db, sid)
            pdfs[sid] = PdfView(data=data, text=pdf_text(pdf))
        return currency, balances, statements, fam_bal, pdfs

    currency, balances, statements, fam_bal, pdfs = await as_parent(fam, portal)
    out = Surfaces(currency=currency, portal=balances, statements=statements, pdf=pdfs,
                   family_portal=fam_bal)
    for i, ref in enumerate(ctx.children):
        view = await run_capability(fam, "fee_balance", i, ctx=ctx)
        hist = await run_capability(fam, "payment_history", i, ctx=ctx)
        view.history, view.history_card = hist.result, hist.card
        out.wa[ref.student_id] = view
    if family:
        out.family_wa = await run_capability(fam, "family_balance", ctx=ctx)
    return out


async def invoice_pdf_view(fam, inv: Inv) -> tuple[Any, str, str]:
    """(stored invoice, extracted PDF text, currency symbol) for one
    invoice, built by ``invoice_document`` (the route's, the email's and
    the WhatsApp bot's builder) as the parent."""
    from app.models import Tenant
    from app.services.document_pdf import invoice_document
    from app.services.jurisdiction_service import billing_currency_symbol

    async def fn(db):
        invoice = await get_billing_service().get_invoice(db, inv.id)
        tenant = await db.get(Tenant, fam.tenant_id)
        _name, pdf = await invoice_document(db, invoice, tenant)
        return invoice, pdf_text(pdf), await billing_currency_symbol(db, tenant)
    return await as_parent(fam, fn)


def assert_invoice_pdf(invoice, text: str, symbol: str, *, total: str, paid: str,
                       balance: str, card_line: Decimal | None) -> None:
    """The invoice PDF's total / paid / balance due are the stored invoice
    values, and the WhatsApp card's line for it shows the same balance."""
    from app.services.invoice_pdf import money

    assert invoice.total_amount == Decimal(total)
    assert invoice.amount_paid == Decimal(paid)
    assert invoice.balance == Decimal(balance)
    assert money(symbol, Decimal(total)) in text
    assert money(symbol, Decimal(paid)) in text
    if Decimal(balance) > 0:
        assert money(symbol, Decimal(balance)) in text
        assert card_line == Decimal(balance)
    else:
        assert "PAID" in text
        assert card_line is None


async def staff_balance(fam, child) -> dict:
    async def fn(db):
        svc = get_billing_service()
        bal = await svc.get_student_balance(db, child.id)
        st = await svc.get_student_statement(db, child.id)
        assert st.balance == bal["balance"]            # one rule set for staff too
        if st.entries:
            assert st.entries[-1].running_balance == bal["balance"]
        return bal
    return await as_admin(fam, fn, commit=False)


# ---------------------------------------------------------------------------
# The agreement check
# ---------------------------------------------------------------------------

def portal_money(amount: Decimal, currency: str) -> str:
    from app.web._parent_context import money

    return money(amount, currency)


def assert_child_agrees(surf: Surfaces, child, *, balance: str, invoiced: str | None = None,
                        paid: str | None = None, activity: bool = True,
                        open_invoices: dict[str, str] | None = None) -> None:
    """WhatsApp (result, facts, card) = portal (balance, statement) = PDF
    statement (data and extracted text) for one child."""
    sid = child.id
    expected = Decimal(balance)
    cur = surf.currency
    wa, portal, st, pdf = surf.wa[sid], surf.portal[sid], surf.statements[sid], surf.pdf[sid]

    # The one balance function, everywhere.
    assert wa.result.balance == portal.balance == st.balance == expected
    assert wa.history.balance == expected
    if st.entries:
        assert st.entries[-1].running_balance == expected
    assert wa.result.total_invoiced == portal.total_invoiced == st.total_invoiced
    assert wa.result.total_paid == portal.total_paid == st.total_paid
    if invoiced is not None:
        assert st.total_invoiced == Decimal(invoiced)
    if paid is not None:
        assert st.total_paid == Decimal(paid)
    assert wa.result.currency == cur
    assert wa.result.has_activity is activity
    assert bool(portal.invoice_count or portal.payment_count) is activity

    # Payments: WhatsApp history = the statement's payment rows.
    st_payments = [(e.date, e.credit) for e in st.entries if e.type == "PAYMENT"]
    assert [(p.date, p.amount) for p in reversed(wa.history.payments)] == st_payments

    # Open invoices on the card = the portal's "to pay" (stored balances).
    if open_invoices is not None:
        assert {i.number: i.balance for i in wa.result.unpaid} == {
            k: Decimal(v) for k, v in open_invoices.items()}
        for number, amount in open_invoices.items():
            assert f"*{number}* — {cards.money(cur, Decimal(amount))}" in wa.card

    # Facts and card wording.
    if not activity:
        assert [f.kind for f in wa.facts.values()] == [FactKind.NO_DATA]
        assert "No fees have been billed" in wa.card
    else:
        fact = wa.facts["balance"]
        assert fact.kind is FactKind.MONEY
        assert fact.value.amount == expected and fact.value.currency == cur
        assert fact.display == cards.balance_money(cur, expected)
        if expected > 0:
            assert f"Total outstanding: *{cards.money(cur, expected)}*" in wa.card
        elif expected < 0:
            assert f"{cards.money(cur, -expected)} in credit" in wa.card
            assert "-" not in fact.display
        else:
            assert "fully paid up" in wa.card
    assert f"{cur} -" not in wa.card and f"{cur} -" not in wa.history_card

    # PDF statement: the data drawn and the text in the file.
    assert pdf.data["total_charged"] == portal_money(st.total_invoiced, cur)
    assert pdf.data["total_paid"] == portal_money(st.total_paid, cur)
    assert pdf.data["balance_is_owed"] is (expected > 0)
    assert pdf.data["total_charged"] in pdf.text
    assert pdf.data["total_paid"] in pdf.text
    if expected > 0:
        assert pdf.data["balance"] == portal_money(expected, cur)
        assert "BALANCE TO PAY" in pdf.text, pdf.text
        assert pdf.data["balance"] in pdf.text, pdf.text
    elif expected < 0:
        assert pdf.data["credit"] == portal_money(-expected, cur)
        assert "IN CREDIT BY" in pdf.text, pdf.text
        assert f"In credit by {pdf.data['credit']}" in pdf.text, pdf.text
    else:
        assert "Paid up" in pdf.text, pdf.text
        assert "BALANCE TO PAY" not in pdf.text and "IN CREDIT BY" not in pdf.text
    if not st.entries:
        assert "No invoices or payments yet." in pdf.text
    for row in pdf.data["rows"]:
        assert row.balance in pdf.text, (row.balance, pdf.text)


def assert_family_agrees(surf: Surfaces, *, net: str, to_pay: str, in_credit: str = "0") -> None:
    """family_balance on WhatsApp = the portal's family figures, all
    computed by the service (and equal to the per-child balances)."""
    fam_wa, fam_portal, cur = surf.family_wa, surf.family_portal, surf.currency
    r = fam_wa.result
    assert r.net_balance == fam_portal.net_balance == Decimal(net)
    assert r.total_to_pay == fam_portal.total_to_pay == Decimal(to_pay)
    assert r.total_in_credit == fam_portal.total_in_credit == Decimal(in_credit)
    per_child = {ch.handle: ch.balance for ch in r.children}
    assert sorted(per_child.values()) == sorted(c.balance for c in fam_portal.children)
    assert sorted(per_child.values()) == sorted(v.result.balance for v in surf.wa.values())
    if r.has_activity:
        for ch in r.children:
            fact = fam_wa.facts[f"balance_{ch.handle}"]
            assert fact.value.amount == ch.balance
            assert fact.display == cards.balance_money(cur, ch.balance)
        assert fam_wa.facts["family_net_balance"].display == cards.balance_money(cur, r.net_balance)
        assert fam_wa.facts["family_total_to_pay"].value.amount == r.total_to_pay
        if r.total_to_pay > 0:
            assert f"Total to pay: *{cards.money(cur, r.total_to_pay)}*" in fam_wa.card
    assert f"{cur} -" not in fam_wa.card
