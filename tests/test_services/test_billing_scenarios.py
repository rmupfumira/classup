"""Financial scenario matrix F1–F14 (design 10.8).

Each scenario is built through the real billing service calls and read
back on every parent surface: the WhatsApp capabilities (typed result,
facts, card), the parent portal's data (``get_children_balances``,
``get_family_balance``, ``get_student_statements``) and the PDF statement
(the data the route draws and the text pypdf extracts from the file),
plus the invoice PDF where an invoice is the point. They must agree.

Family: Zaria and Thabo Moyo (context handles c2 and c1: the turn sorts
children by first name). Currency ZAR unless the scenario says otherwise.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import event

from app.exceptions import NotFoundException, ValidationException
from app.services.billing_service import get_billing_service
from app.services.wa_bot import cards
from app.services.wa_bot.errors import ErrorCode
from tests.test_services import billing_scenario_support as bs
from tests.test_services import wa_c_support as s

TODAY = date.today()


@pytest_asyncio.fixture
async def fam(db, monkeypatch):
    bs.silence_notifications(monkeypatch)
    family = await s.make_family(db, n_children=2, with_data=False)
    await bs.set_currency(db, family, "ZAR")
    try:
        yield family
    finally:
        await s.cleanup(family)


def _kids(fam):
    zaria, thabo = fam.children
    return zaria, thabo


# ---------------------------------------------------------------------------
# F1–F5
# ---------------------------------------------------------------------------

async def test_f1_no_invoices_is_no_activity_not_zero_owed(fam):
    surf = await bs.read_surfaces(fam)
    for child in fam.children:
        bs.assert_child_agrees(surf, child, balance="0", invoiced="0", paid="0",
                               activity=False, open_invoices={})
        assert surf.statements[child.id].entries == []
    zaria = fam.children[0]
    assert surf.wa[zaria.id].card.startswith("No fees have been billed for *Zaria Moyo* yet.")
    assert "0.00" not in surf.wa[zaria.id].card
    assert surf.family_wa.result.has_activity is False
    assert surf.family_wa.card.startswith("No fees have been billed for your children yet.")
    bs.assert_family_agrees(surf, net="0", to_pay="0")


async def test_f2_one_sent_invoice_unpaid(fam):
    zaria, thabo = _kids(fam)
    inv = await bs.new_invoice(fam, zaria, "1500.00")
    surf = await bs.read_surfaces(fam)
    bs.assert_child_agrees(surf, zaria, balance="1500", invoiced="1500", paid="0",
                           open_invoices={inv.number: "1500"})
    bs.assert_child_agrees(surf, thabo, balance="0", activity=False, open_invoices={})
    wa = surf.wa[zaria.id]
    due = TODAY + timedelta(days=14)
    assert f"due {cards.fmt_date(due, 'en')}" in wa.card
    assert wa.facts[f"invoice_{inv.number}_due_date"].value == due
    assert wa.facts[f"invoice_{inv.number}_status"].value == "SENT"
    bs.assert_family_agrees(surf, net="1500", to_pay="1500")

    invoice, text, sym = await bs.invoice_pdf_view(fam, inv)
    bs.assert_invoice_pdf(invoice, text, sym, total="1500", paid="0", balance="1500",
                          card_line=wa.result.unpaid[0].balance)


async def test_f3_mixed_sent_overdue_paid(fam):
    zaria, _ = _kids(fam)
    sent = await bs.new_invoice(fam, zaria, "1000.00")
    late = await bs.new_invoice(fam, zaria, "800.00", due=TODAY - timedelta(days=5))
    paid = await bs.new_invoice(fam, zaria, "500.00")
    await bs.pay(fam, paid, "500.00")
    assert await bs.mark_overdue(fam) == 1
    assert [await bs.invoice_status(fam, i) for i in (sent, late, paid)] == [
        "SENT", "OVERDUE", "PAID"]

    surf = await bs.read_surfaces(fam)
    bs.assert_child_agrees(surf, zaria, balance="1800", invoiced="2300", paid="500",
                           open_invoices={sent.number: "1000", late.number: "800"})
    wa = surf.wa[zaria.id]
    late_line = next(ln for ln in wa.card.splitlines() if late.number in ln)
    sent_line = next(ln for ln in wa.card.splitlines() if sent.number in ln)
    assert "overdue" in late_line and "overdue" not in sent_line
    assert paid.number not in wa.card
    # Oldest due first on the card (the overdue one).
    assert wa.card.index(late.number) < wa.card.index(sent.number)
    assert surf.portal[zaria.id].overdue_count == 1
    bs.assert_family_agrees(surf, net="1800", to_pay="1800")


async def test_f4_partially_paid(fam):
    zaria, _ = _kids(fam)
    inv = await bs.new_invoice(fam, zaria, "1000.00")
    await bs.pay(fam, inv, "400.00")
    assert await bs.invoice_status(fam, inv) == "PARTIALLY_PAID"
    surf = await bs.read_surfaces(fam)
    bs.assert_child_agrees(surf, zaria, balance="600", invoiced="1000", paid="400",
                           open_invoices={inv.number: "600"})
    wa = surf.wa[zaria.id]
    assert wa.facts[f"invoice_{inv.number}_status"].display == "Partially paid"
    assert [p.amount for p in wa.history.payments] == [Decimal("400.00")]
    invoice, text, sym = await bs.invoice_pdf_view(fam, inv)
    bs.assert_invoice_pdf(invoice, text, sym, total="1000", paid="400", balance="600",
                          card_line=wa.result.unpaid[0].balance)


async def test_f5_fully_paid(fam):
    zaria, _ = _kids(fam)
    inv = await bs.new_invoice(fam, zaria, "1000.00")
    await bs.pay(fam, inv, "1000.00")
    assert await bs.invoice_status(fam, inv) == "PAID"
    surf = await bs.read_surfaces(fam)
    bs.assert_child_agrees(surf, zaria, balance="0", invoiced="1000", paid="1000",
                           open_invoices={})
    assert surf.wa[zaria.id].card.startswith("✅ *Zaria Moyo* is fully paid up")
    assert inv.number not in surf.wa[zaria.id].card
    invoice, text, sym = await bs.invoice_pdf_view(fam, inv)
    bs.assert_invoice_pdf(invoice, text, sym, total="1000", paid="1000", balance="0",
                          card_line=None)
    bs.assert_family_agrees(surf, net="0", to_pay="0")
    assert "Nothing outstanding for any of your children" in surf.family_wa.card


# ---------------------------------------------------------------------------
# F6–F9
# ---------------------------------------------------------------------------

async def test_f6_payment_on_draft_invisible_to_parent(fam):
    zaria, thabo = _kids(fam)
    sent = await bs.new_invoice(fam, zaria, "1000.00")
    draft = await bs.new_invoice(fam, zaria, "700.00", send=False)
    await bs.pay(fam, draft, "200.00")
    only_draft = await bs.new_invoice(fam, thabo, "300.00", send=False)
    await bs.pay(fam, only_draft, "100.00")
    # A payment must not publish a draft (it used to flip it to PARTIALLY_PAID).
    assert await bs.invoice_status(fam, draft) == "DRAFT"
    assert await bs.invoice_status(fam, only_draft) == "DRAFT"

    surf = await bs.read_surfaces(fam)
    bs.assert_child_agrees(surf, zaria, balance="1000", invoiced="1000", paid="0",
                           open_invoices={sent.number: "1000"})
    bs.assert_child_agrees(surf, thabo, balance="0", invoiced="0", paid="0", activity=False,
                           open_invoices={})
    for view in [*surf.wa.values(), surf.family_wa]:
        assert draft.number not in view.card and only_draft.number not in view.card
    for pdf in surf.pdf.values():
        assert draft.number not in pdf.text and only_draft.number not in pdf.text
    bs.assert_family_agrees(surf, net="1000", to_pay="1000")
    # Staff still see the draft and its payment.
    assert (await bs.staff_balance(fam, zaria))["balance"] == Decimal("1500.00")
    # The parent cannot open the draft's PDF either.
    with pytest.raises(NotFoundException):
        await bs.invoice_pdf_view(fam, draft)

    # Sending the draft settles its status from the payment it already has.
    await bs.as_admin(fam, lambda db: get_billing_service().send_invoice(db, draft.id))
    assert await bs.invoice_status(fam, draft) == "PARTIALLY_PAID"
    surf = await bs.read_surfaces(fam, family=False)
    bs.assert_child_agrees(surf, zaria, balance="1500", invoiced="1700", paid="200",
                           open_invoices={sent.number: "1000", draft.number: "500"})


async def test_f7_overpayment_refused_balances_unchanged(fam):
    zaria, _ = _kids(fam)
    inv = await bs.new_invoice(fam, zaria, "1000.00")
    with pytest.raises(ValidationException):
        await bs.pay(fam, inv, "1000.01")
    await bs.pay(fam, inv, "400.00")
    with pytest.raises(ValidationException):
        await bs.pay(fam, inv, "600.01")
    assert await bs.invoice_status(fam, inv) == "PARTIALLY_PAID"
    surf = await bs.read_surfaces(fam)
    bs.assert_child_agrees(surf, zaria, balance="600", invoiced="1000", paid="400",
                           open_invoices={inv.number: "600"})
    bs.assert_family_agrees(surf, net="600", to_pay="600")


async def test_f8_deleted_payment_restores_balance_everywhere(fam):
    zaria, _ = _kids(fam)
    inv = await bs.new_invoice(fam, zaria, "1000.00")
    payment = await bs.pay(fam, inv, "400.00")
    surf = await bs.read_surfaces(fam, family=False)
    bs.assert_child_agrees(surf, zaria, balance="600", paid="400",
                           open_invoices={inv.number: "600"})

    await bs.delete_payment(fam, payment)
    assert await bs.invoice_status(fam, inv) == "SENT"
    surf = await bs.read_surfaces(fam)
    bs.assert_child_agrees(surf, zaria, balance="1000", invoiced="1000", paid="0",
                           open_invoices={inv.number: "1000"})
    assert surf.wa[zaria.id].history.payments == ()
    assert "No payments are recorded" in surf.wa[zaria.id].history_card
    invoice, text, sym = await bs.invoice_pdf_view(fam, inv)
    bs.assert_invoice_pdf(invoice, text, sym, total="1000", paid="0", balance="1000",
                          card_line=surf.wa[zaria.id].result.unpaid[0].balance)
    bs.assert_family_agrees(surf, net="1000", to_pay="1000")


async def test_f9_cancelled_partly_paid_invoice(fam):
    """A partly paid invoice is cancelled and re-issued.

    Staff: the cancelled total leaves "invoiced", its payment still
    counts, so the child is 400 better off (here: 500 owed; with nothing
    else, 400 in credit). Parents: by the owner's rule (commit c3c1a18,
    parent UX 5.5) payments on a cancelled invoice are left out of the
    parent's ledger and balances, so every parent surface shows the
    re-issued invoice in full (900). The three parent surfaces agree with
    each other; they differ from the staff figure by the cancelled
    invoice's payments. Recorded as an open decision in design 10.8.
    """
    zaria, thabo = _kids(fam)
    first = await bs.new_invoice(fam, zaria, "1000.00")
    await bs.pay(fam, first, "400.00")
    await bs.cancel(fam, first)
    reissued = await bs.new_invoice(fam, zaria, "900.00")

    # Thabo: only a cancelled invoice, with two payments; deleting one
    # must not revive the cancelled invoice.
    lone = await bs.new_invoice(fam, thabo, "600.00")
    await bs.pay(fam, lone, "100.00")
    second = await bs.pay(fam, lone, "150.00")
    await bs.cancel(fam, lone)
    await bs.delete_payment(fam, second)
    assert await bs.invoice_status(fam, lone) == "CANCELLED"

    surf = await bs.read_surfaces(fam)
    bs.assert_child_agrees(surf, zaria, balance="900", invoiced="900", paid="0",
                           open_invoices={reissued.number: "900"})
    bs.assert_child_agrees(surf, thabo, balance="0", invoiced="0", paid="0", activity=False,
                           open_invoices={})
    assert first.number not in surf.wa[zaria.id].card
    bs.assert_family_agrees(surf, net="900", to_pay="900")

    # Staff figures: the cancelled invoices' payments still count.
    assert (await bs.staff_balance(fam, zaria))["balance"] == Decimal("500.00")
    assert (await bs.staff_balance(fam, thabo))["balance"] == Decimal("-100.00")


# ---------------------------------------------------------------------------
# F10–F13
# ---------------------------------------------------------------------------

async def _legacy_prepayment(db, fam, child, total: str, paid: str):
    """A parent-visible credit cannot be made through the service today
    (overpayment is refused; payments on cancelled invoices are hidden
    from parents). It exists in imported / legacy data: an invoice with a
    larger payment against it, stored as the service would (PAID, 0)."""
    from app.models import BillingInvoice, BillingPayment

    inv = BillingInvoice(
        id=uuid.uuid4(), tenant_id=fam.tenant_id, student_id=child.id,
        invoice_number=f"INV-LEG-{uuid.uuid4().hex[:6].upper()}", due_date=TODAY,
        subtotal=Decimal(total), total_amount=Decimal(total), amount_paid=Decimal(total),
        balance=Decimal("0"), status="PAID", created_by=fam.admin.id,
    )
    db.add(inv)
    await db.flush()
    db.add(BillingPayment(
        id=uuid.uuid4(), tenant_id=fam.tenant_id, invoice_id=inv.id, student_id=child.id,
        amount=Decimal(paid), payment_method="EFT", payment_date=TODAY - timedelta(days=30),
        recorded_by=fam.admin.id,
    ))
    await db.commit()
    return inv


async def test_f10_two_children_one_in_credit_one_owing(db, fam):
    zaria, thabo = _kids(fam)
    await _legacy_prepayment(db, fam, thabo, "1000.00", "1500.00")
    owing = await bs.new_invoice(fam, zaria, "1200.00")
    await bs.pay(fam, owing, "200.00")

    surf = await bs.read_surfaces(fam)
    bs.assert_child_agrees(surf, thabo, balance="-500", invoiced="1000", paid="1500",
                           open_invoices={})
    bs.assert_child_agrees(surf, zaria, balance="1000", invoiced="1200", paid="200",
                           open_invoices={owing.number: "1000"})
    assert surf.wa[thabo.id].card.startswith(
        "✅ *Thabo Moyo* is ZAR 500.00 in credit — nothing to pay.")
    assert surf.wa[thabo.id].history_card.endswith("Balance now: *ZAR 500.00 in credit*")
    bs.assert_family_agrees(surf, net="500", to_pay="1000", in_credit="500")
    card = surf.family_wa.card
    assert "• Thabo Moyo — ZAR 500.00 in credit" in card
    assert "• Zaria Moyo — ZAR 1,000.00" in card
    assert "Total to pay: *ZAR 1,000.00*" in card
    assert "After credits: *ZAR 500.00*" in card
    assert surf.family_wa.result.owing_children == 1 == surf.family_portal.owing_children

    # Afrikaans card for the same data.
    ctx_af = s.make_context(fam, locale="af")
    af = await bs.run_capability(fam, "family_balance", ctx=ctx_af)
    assert "• Thabo Moyo — ZAR 500.00 in krediet" in af.card
    assert "Totaal om te betaal: *ZAR 1,000.00*" in af.card
    assert af.facts["family_net_balance"].display == "ZAR 500.00"


async def test_f10_family_net_in_credit_reads_in_credit(db, fam):
    zaria, thabo = _kids(fam)
    await _legacy_prepayment(db, fam, thabo, "1000.00", "1800.00")
    await bs.new_invoice(fam, zaria, "300.00")
    surf = await bs.read_surfaces(fam)
    bs.assert_family_agrees(surf, net="-500", to_pay="300", in_credit="800")
    assert "After credits: *ZAR 500.00 in credit*" in surf.family_wa.card
    assert surf.family_wa.facts["family_net_balance"].display == "ZAR 500.00 in credit"


async def test_f10_large_credit_never_truncated_in_pdf(db, fam):
    """The statement PDF's balance column holds "R12,345.00 in credit"
    whole (it used to print "R12,345.00 i...", which reads as owed)."""
    _, thabo = _kids(fam)
    await _legacy_prepayment(db, fam, thabo, "10000.00", "22345.00")
    surf = await bs.read_surfaces(fam, family=False)
    bs.assert_child_agrees(surf, thabo, balance="-12345", open_invoices={})
    assert "R22,345.00 in credit" in surf.pdf[thabo.id].text
    assert "R12,345.00 in credit" in surf.pdf[thabo.id].text
    assert "..." not in surf.pdf[thabo.id].text


async def test_f10_staff_family_figures_use_staff_rule(fam):
    """The same service, called by staff, nets the cancelled invoice's
    payment (staff rule) — the family figures are still summed in the
    service from the per-child balances."""
    zaria, thabo = _kids(fam)
    first = await bs.new_invoice(fam, thabo, "1000.00")
    await bs.pay(fam, first, "400.00")
    await bs.cancel(fam, first)
    await bs.new_invoice(fam, zaria, "1000.00")
    family = await bs.as_admin(
        fam, lambda db: get_billing_service().get_family_balance(db, fam.parent.id),
        commit=False)
    assert family.net_balance == Decimal("600.00")
    assert family.total_to_pay == Decimal("1000.00")
    assert family.total_in_credit == Decimal("400.00")


async def test_f11_other_schools_invoices_excluded(db, fam, monkeypatch):
    zaria, _ = _kids(fam)
    other = await s.make_family(db, n_children=1, with_data=False)
    try:
        foreign = await bs.new_invoice(other, other.children[0], "5000.00")
        mine = await bs.new_invoice(fam, zaria, "1000.00")
        surf = await bs.read_surfaces(fam)
        bs.assert_child_agrees(surf, zaria, balance="1000", open_invoices={mine.number: "1000"})
        bs.assert_family_agrees(surf, net="1000", to_pay="1000")
        texts = [v.card for v in surf.wa.values()] + [surf.family_wa.card] + [
            p.text for p in surf.pdf.values()]
        # Invoice numbers are per school (both may be INV-YYYY-0001): the
        # foreign amount is what must never appear.
        assert not any("5,000" in t for t in texts)
        assert [i.number for i in surf.wa[zaria.id].result.unpaid] == [mine.number]
        assert foreign.id not in {e.entity_id for e in surf.statements[zaria.id].entries}

        stranger = other.children[0].id
        svc = get_billing_service()

        async def probe(db_):
            with pytest.raises(NotFoundException):
                await svc.get_student_balance(db_, stranger)
            assert (await svc._balances_for(db_, [stranger], hide_drafts=True))[
                stranger].has_activity is False
            fam_bal = await svc.get_family_balance(db_, fam.parent.id,
                                                   student_ids=[zaria.id, stranger])
            assert [c.student_id for c in fam_bal.children] == [zaria.id]
            return fam_bal
        assert (await bs.as_parent(fam, probe)).net_balance == Decimal("1000.00")

        # WhatsApp: a child of the other school is never resolved.
        from app.database import get_db_context
        from app.services.wa_bot.capabilities.runtime import TurnLedger, execute
        from app.utils.rls import tenant_scope, without_bypass

        ctx = s.make_context(fam)
        foreign_ctx = s.make_context(other)
        with without_bypass(), tenant_scope(fam.tenant_id):
            async with get_db_context() as session:
                out = await execute("fee_balance", {}, context=ctx,
                                    child=foreign_ctx.children[0], session=session,
                                    source="MENU", ledger=TurnLedger())
        assert out.error in (ErrorCode.NOT_ALLOWED, ErrorCode.INVALID_INPUT)
    finally:
        await s.cleanup(other)


async def test_f11_child_query_never_crosses_tenants_internally(db, fam):
    """Even handed another school's student id directly, the balance
    function filters by the current school."""
    other = await s.make_family(db, n_children=1, with_data=False)
    try:
        await bs.new_invoice(other, other.children[0], "750.00")
        sid = other.children[0].id

        async def staff_probe(db_):
            return await get_billing_service()._balances_for(db_, [sid], hide_drafts=False)
        assert (await bs.as_admin(fam, staff_probe, commit=False))[sid].has_activity is False
        assert (await bs.as_admin(other, staff_probe, commit=False))[sid].balance == Decimal(
            "750.00")
    finally:
        await s.cleanup(other)


async def test_f12_school_currency_on_every_surface(db, fam):
    zaria, _ = _kids(fam)
    await bs.set_currency(db, fam, "USD")
    inv = await bs.new_invoice(fam, zaria, "1500.00")
    surf = await bs.read_surfaces(fam)
    assert surf.currency == "USD"
    bs.assert_child_agrees(surf, zaria, balance="1500", open_invoices={inv.number: "1500"})
    wa = surf.wa[zaria.id]
    assert "Total outstanding: *USD 1,500.00*" in wa.card
    assert wa.facts["balance"].value.currency == "USD"
    assert surf.family_wa.result.currency == "USD"
    assert surf.pdf[zaria.id].data["balance"] == "$1,500.00"
    assert "$1,500.00" in surf.pdf[zaria.id].text
    assert "R1,500.00" not in surf.pdf[zaria.id].text
    invoice, text, sym = await bs.invoice_pdf_view(fam, inv)
    assert sym == "$"
    bs.assert_invoice_pdf(invoice, text, sym, total="1500", paid="0", balance="1500",
                          card_line=wa.result.unpaid[0].balance)


async def test_f12_default_currency_zar(fam):
    zaria, _ = _kids(fam)
    await bs.new_invoice(fam, zaria, "1500.00")
    surf = await bs.read_surfaces(fam, family=False)
    assert surf.currency == "ZAR"
    assert "Total outstanding: *ZAR 1,500.00*" in surf.wa[zaria.id].card
    assert "R1,500.00" in surf.pdf[zaria.id].text


async def test_f13_balance_is_one_statement(fam):
    """The balance comes from ONE SQL statement over billing rows, so it
    is one snapshot: a concurrent payment is in it entirely or not."""
    from app.database import engine

    zaria, _ = _kids(fam)
    await bs.new_invoice(fam, zaria, "1000.00")
    seen: list[str] = []

    def _count(conn, cursor, statement, parameters, context, executemany):
        # The ownership checks read parent links (with the lapsed-link
        # rule over billing_invoices); only the balance reads payments.
        if "billing_payments" in statement:
            seen.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", _count)
    try:
        bal = await bs.as_parent(
            fam, lambda db: get_billing_service().get_student_balance(db, zaria.id))
        n_single = len(seen)
        seen.clear()
        await bs.as_parent(
            fam, lambda db: get_billing_service().get_children_balances(db, fam.parent.id))
        n_children = len(seen)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _count)
    assert bal["balance"] == Decimal("1000.00")
    assert n_single == 1 and n_children == 1


async def test_f13_uncommitted_payment_then_committed(fam):
    """A payment being recorded while the parent asks: every surface
    shows the state before it until it commits, then the state after."""
    from app.database import get_db_context
    from app.models.user import Role
    from app.schemas.billing import PaymentCreate, PaymentMethod
    from app.utils.rls import tenant_scope, without_bypass

    zaria, _ = _kids(fam)
    inv = await bs.new_invoice(fam, zaria, "1000.00")
    with without_bypass(), tenant_scope(fam.tenant_id), \
            bs.acting(fam.tenant_id, fam.admin.id, Role.SCHOOL_ADMIN.value):
        async with get_db_context() as admin_db:
            await get_billing_service().record_payment(admin_db, PaymentCreate(
                invoice_id=inv.id, amount=Decimal("400.00"),
                payment_method=PaymentMethod.EFT, payment_date=TODAY))
            # In flight: row written and invoice locked, not committed.
            before = await bs.read_surfaces(fam)
            await admin_db.commit()
    bs.assert_child_agrees(before, zaria, balance="1000", paid="0",
                           open_invoices={inv.number: "1000"})
    bs.assert_family_agrees(before, net="1000", to_pay="1000")
    after = await bs.read_surfaces(fam)
    bs.assert_child_agrees(after, zaria, balance="600", paid="400",
                           open_invoices={inv.number: "600"})
    bs.assert_family_agrees(after, net="600", to_pay="600")


async def test_f13_payment_between_total_and_invoice_lines(fam, monkeypatch):
    """A payment that commits between fee_balance's two reads (total,
    then invoice lines) is detected and both are read again, so the card
    shows one moment: total and lines agree."""
    from app.services.billing_service import BillingService

    zaria, _ = _kids(fam)
    inv = await bs.new_invoice(fam, zaria, "1000.00")
    original = BillingService.get_parent_invoices
    calls = {"n": 0}

    async def racing(self, db, parent_id, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            await bs.pay(fam, inv, "400.00")       # another request commits
        return await original(self, db, parent_id, *args, **kwargs)

    monkeypatch.setattr(BillingService, "get_parent_invoices", racing)
    view = await bs.run_capability(fam, "fee_balance", 1)    # c2 = Zaria
    assert calls["n"] == 2
    assert view.result.balance == Decimal("600.00")
    assert [i.balance for i in view.result.unpaid] == [Decimal("600.00")]
    assert "Total outstanding: *ZAR 600.00*" in view.card


# ---------------------------------------------------------------------------
# F14
# ---------------------------------------------------------------------------

@pytest.mark.skip(reason=(
    "F14 N/A: billing has no credit notes and no unallocated payments today "
    "(every payment has an invoice_id). When they are added they go into "
    "billing_service._ledger_source first, and this scenario becomes "
    "mandatory before release (design 10.8)."))
async def test_f14_credit_notes_and_unallocated_payments():
    raise AssertionError("not modelled")
