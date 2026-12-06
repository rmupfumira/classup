"""School-finance phase 8: parent WhatsApp answers for next payment due,
payment arrangements and receipts — legacy MENU / AI bots and the v2
capabilities (MENU engine, AI adapter, outbound recipe).

Fixture family (``wa_c_support.make_family``): each child has an overdue
invoice (1,500 unpaid, due 10 days ago), a part-paid one (500 still due in
20 days) and a paid one; payments of 300 and 500 recorded 5 and 6 days ago.
"""

from __future__ import annotations

import contextlib
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy import text as sql_text

from app.models import BillingPayment, User
from app.services import whatsapp_bot_tools as tools
from app.services.wa_bot.capabilities.runtime import TurnLedger, execute, parent_context
from app.services.wa_bot.engines.menu import MenuEngine, MenuSender
from app.services.wa_bot.errors import CapabilityError, ErrorCode
from app.services.whatsapp_menu_bot import (
    DocumentReply,
    ListReply,
    TextReply,
    handle_menu_message,
)
from app.utils.rls import tenant_scope, without_bypass
from tests.test_services import wa_c_support as s

TODAY = date.today()


@pytest_asyncio.fixture
async def fam(db):
    family = await s.make_family(db, n_children=1)
    try:
        yield family
    finally:
        await s.cleanup(family)


@pytest_asyncio.fixture
async def fam2(db):
    family = await s.make_family(db, n_children=2)
    try:
        yield family
    finally:
        await s.cleanup(family)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def legacy(db, fam, key):
    user = await db.get(User, fam.parent.id)
    with without_bypass(), tenant_scope(fam.tenant_id):
        return await handle_menu_message(db=db, user=user, text="", interactive_id=key)


async def v2(fam, key, *, ledger=None, ctx=None):
    from app.database import get_db_context

    ledger = ledger if ledger is not None else TurnLedger()
    with without_bypass(), tenant_scope(fam.tenant_id):
        async with get_db_context() as session:
            engine = MenuEngine(ctx or s.make_context(fam), MenuSender("Amara", True), session,
                                ledger)
            return await engine.handle(key)


async def capability(fam, name, request=None, *, child_index=0, ctx=None, ledger=None):
    from app.database import get_db_context

    ctx = ctx or s.make_context(fam)
    ledger = ledger if ledger is not None else TurnLedger()
    with without_bypass(), tenant_scope(fam.tenant_id):
        async with get_db_context() as session:
            out = await execute(name, request or {}, context=ctx,
                                child=ctx.children[child_index], session=session,
                                source="MENU", ledger=ledger)
    return out, ledger


@contextlib.contextmanager
def admin_context(fam):
    from app.utils.tenant_context import _current_user_id, _current_user_role, _tenant_id

    t1, t2, t3 = (_tenant_id.set(fam.tenant_id), _current_user_id.set(fam.admin.id),
                  _current_user_role.set("SCHOOL_ADMIN"))
    try:
        yield
    finally:
        _current_user_role.reset(t3)
        _current_user_id.reset(t2)
        _tenant_id.reset(t1)


async def make_plan(fam, child, **terms):
    """A payment arrangement agreed by the school admin through the service."""
    from app.database import get_db_context
    from app.services import billing_plan_service as plans

    with without_bypass(), tenant_scope(fam.tenant_id), admin_context(fam):
        async with get_db_context() as session:
            plan = await plans.create_plan(session, child.id, **terms)
            await session.commit()
            return plan.id


async def run_sql(fam, sql, **params):
    from app.database import get_db_context
    from app.utils.rls import rls_bypass

    with rls_bypass("test: direct data change"):
        async with get_db_context() as session:
            await session.execute(sql_text(sql), params)
            await session.commit()


async def payments_of(fam, child):
    from app.database import get_db_context
    from app.utils.rls import rls_bypass

    with rls_bypass("test: read payments"):
        async with get_db_context() as session:
            return list((await session.execute(
                select(BillingPayment).where(BillingPayment.student_id == child.id)
                .order_by(BillingPayment.payment_date.desc())
            )).scalars().all())


def child_invoices(fam, child):
    return [i for i in fam.invoices if i.student_id == child.id]


# ---------------------------------------------------------------------------
# Main menu
# ---------------------------------------------------------------------------

async def test_main_menu_has_school_fees_section_within_whatsapp_limits(db, fam):
    reply = await legacy(db, fam, None)
    assert isinstance(reply, ListReply)
    rows = [r for sec in reply.sections for r in sec["rows"]]
    assert len(rows) <= 10
    assert all(len(r["title"]) <= 24 and len(r["description"]) <= 72 for r in rows)
    fees = next(sec for sec in reply.sections if sec["title"] == "School fees")
    assert [r["id"] for r in fees["rows"]] == [
        "menu:balance", "menu:next_due", "menu:arrangement", "menu:receipts"]
    help_text = (await legacy(db, fam, "menu:help")).body
    assert "*next payment*" in help_text and "*receipts*" in help_text


# ---------------------------------------------------------------------------
# Next payment due
# ---------------------------------------------------------------------------

async def test_next_payment_overdue_then_next_invoice(db, fam):
    child = fam.children[0]
    overdue, partial, _paid = child_invoices(fam, child)
    reply = await legacy(db, fam, "menu:next_due")
    assert isinstance(reply, TextReply)
    body = reply.body
    assert "*Zaria Moyo — next payment*" in body
    assert "⚠️ Overdue: *USD 1,500.00*" in body
    assert f"Invoice {overdue.invoice_number} — USD 1,500.00" in body
    assert "Next payment due: *USD 500.00*" in body
    assert f"Invoice {partial.invoice_number} — USD 500.00" in body
    assert "classup" not in body.lower() and "http" not in body
    # Another family's invoice never appears.
    other = child_invoices(fam, fam.other_child)
    assert all(i.invoice_number not in body for i in other)


async def test_next_payment_agrees_with_parent_fees_page_rule(db, fam):
    """The upcoming part is the Fees page's ``next_payment_due`` rule."""
    from app.services import parent_fee_answers as answers
    from app.web.billing import _plain_invoice_status, next_payment_due

    child = fam.children[0]
    ctx = s.make_context(fam)
    with without_bypass(), tenant_scope(fam.tenant_id), parent_context(ctx):
        info = await answers.next_payment(db, child.id)
        rows = []
        for inv in child_invoices(fam, child):
            mod, _text = _plain_invoice_status(inv, TODAY)
            rows.append({"invoice": inv, "status_mod": mod})
        web = next_payment_due([{"to_pay": rows, "plan": None}], TODAY)
    assert web == {"date": info.due_date, "amount": info.due_amount}


async def test_next_payment_follows_instalment_when_on_arrangement(db, fam):
    child = fam.children[0]
    start = TODAY + timedelta(days=3)
    await make_plan(fam, child, start_date=start, instalment_count=4, frequency="MONTHLY")
    body = (await legacy(db, fam, "menu:next_due")).body
    # The covered invoices are paid by instalments: no "overdue" invoice any more.
    assert "Overdue" not in body
    assert "Next payment due: *USD 500.00*" in body       # 2,000 / 4
    assert "Instalment 1 of 4 (payment arrangement) — USD 500.00" in body


async def test_next_payment_late_instalment_is_overdue(db, fam):
    child = fam.children[0]
    plan_id = await make_plan(fam, child, start_date=TODAY + timedelta(days=1),
                              instalment_count=2, frequency="MONTHLY")
    await run_sql(fam, "UPDATE billing_plan_instalments SET due_date = :d "
                       "WHERE plan_id = :p AND sequence = 1",
                  d=TODAY - timedelta(days=2), p=plan_id)
    body = (await legacy(db, fam, "menu:next_due")).body
    assert "⚠️ Overdue: *USD 1,000.00*" in body
    assert "Instalment 1 of 2 (payment arrangement) — USD 1,000.00" in body
    # The next instalment from today on is still given.
    assert "Next payment due: *USD 1,000.00*" in body
    assert "Instalment 2 of 2 (payment arrangement) — USD 1,000.00" in body


async def test_next_payment_nothing_due_and_account_credit(db):
    fam = await s.make_family(db, n_children=1, with_data=False)
    try:
        child = fam.children[0]
        db.add(BillingPayment(id=uuid.uuid4(), tenant_id=fam.tenant_id, invoice_id=None,
                              student_id=child.id, amount=Decimal("200.00"),
                              payment_method="CASH", payment_date=TODAY,
                              recorded_by=fam.admin.id))
        await db.commit()
        body = (await legacy(db, fam, "menu:next_due")).body
        assert body.startswith("✅ Nothing is due for *Zaria Moyo* right now.")
        assert "Account in credit: USD 200.00. It goes towards the next invoice." in body
    finally:
        await s.cleanup(fam)


async def test_next_payment_no_fees_yet(db):
    fam = await s.make_family(db, n_children=1, with_data=False)
    try:
        body = (await legacy(db, fam, "menu:next_due")).body
        assert body.startswith("No fees have been billed for *Zaria Moyo* yet.")
    finally:
        await s.cleanup(fam)


# ---------------------------------------------------------------------------
# Payment arrangement
# ---------------------------------------------------------------------------

async def test_no_arrangement_says_how_to_ask(db, fam):
    body = (await legacy(db, fam, "menu:arrangement")).body
    assert body.startswith("There is no payment arrangement for *Zaria Moyo*.")
    assert "contact the school office" in body


async def test_arrangement_in_plain_words_without_staff_notes(db, fam):
    child = fam.children[0]
    await make_plan(fam, child, start_date=TODAY + timedelta(days=5), instalment_count=4,
                    frequency="MONTHLY", notes="STAFF ONLY: father lost his job")
    body = (await legacy(db, fam, "menu:arrangement")).body
    assert "*Zaria Moyo — payment arrangement*" in body
    assert "Status: On track" in body
    assert "Agreed: USD 2,000.00 in 4 instalments (monthly)" in body
    assert "Paid so far: USD 0.00 · Still to pay: USD 2,000.00" in body
    assert "Next instalment: *USD 500.00* due" in body
    assert "STAFF" not in body and "job" not in body


async def test_cancelled_arrangement_hides_reason(db, fam):
    from app.database import get_db_context
    from app.services import billing_plan_service as plans

    child = fam.children[0]
    plan_id = await make_plan(fam, child, start_date=TODAY + timedelta(days=5),
                              instalment_count=2, frequency="MONTHLY")
    with without_bypass(), tenant_scope(fam.tenant_id), admin_context(fam):
        async with get_db_context() as session:
            await plans.cancel_plan(session, plan_id, "Family moved away (private)")
            await session.commit()
    body = (await legacy(db, fam, "menu:arrangement")).body
    assert "Status: Ended. The invoices are payable as normal." in body
    assert "private" not in body and "moved" not in body


async def test_broken_arrangement_status(db, fam):
    child = fam.children[0]
    plan_id = await make_plan(fam, child, start_date=TODAY + timedelta(days=1),
                              instalment_count=2, frequency="MONTHLY")
    await run_sql(fam, "UPDATE billing_plan_instalments SET due_date = :d "
                       "WHERE plan_id = :p AND sequence = 1",
                  d=TODAY - timedelta(days=30), p=plan_id)
    body = (await legacy(db, fam, "menu:arrangement")).body
    assert "Status: An instalment was missed. Please contact the school office." in body
    assert "⚠️ Instalment 1 (USD 1,000.00) was due" in body


# ---------------------------------------------------------------------------
# Receipts
# ---------------------------------------------------------------------------

async def test_receipts_list_and_pdf_sent_as_document(db, fam):
    child = fam.children[0]
    reply = await legacy(db, fam, "menu:receipts")
    assert isinstance(reply, ListReply)
    assert "*Zaria Moyo — payments and receipts*" in reply.body
    assert "1. " in reply.body and "USD 300.00 · EFT (REF01)" in reply.body
    rows = reply.sections[0]["rows"]
    assert len(rows) == 2
    newest = (await payments_of(fam, child))[0]
    assert rows[0]["id"] == f"receipt:{child.id}:{newest.id}"
    doc = await legacy(db, fam, rows[0]["id"])
    assert isinstance(doc, DocumentReply)
    assert doc.file_bytes.startswith(b"%PDF") and doc.mime_type == "application/pdf"
    assert doc.filename.endswith(".pdf")
    assert doc.caption.startswith("Receipt for Zaria Moyo: USD 300.00 paid on")


async def test_reversed_payment_shown_but_never_sent(db, fam):
    child = fam.children[0]
    newest = (await payments_of(fam, child))[0]
    await run_sql(fam, "UPDATE billing_payments SET reversed_at = now(), "
                       "reversal_reason = 'Bounced cheque' WHERE id = :p", p=newest.id)
    reply = await legacy(db, fam, "menu:receipts")
    assert "USD 300.00 · EFT (REF01) — _reversed, no receipt_" in reply.body
    ids = [r["id"] for r in reply.sections[0]["rows"]]
    assert ids and all(str(newest.id) not in i for i in ids)
    # A stale row for it: explained, no PDF.
    again = await legacy(db, fam, f"receipt:{child.id}:{newest.id}")
    assert isinstance(again, TextReply) and "was reversed" in again.body
    v2_reply = await v2(fam, f"receipt:{child.id}:{newest.id}")
    assert v2_reply == again


async def test_receipt_of_another_family_refused(db, fam):
    child = fam.children[0]
    foreign = (await payments_of(fam, fam.other_child))[0]
    # Own child + foreign payment: not found, no PDF.
    reply = await legacy(db, fam, f"receipt:{child.id}:{foreign.id}")
    assert isinstance(reply, TextReply) and "couldn't find that payment" in reply.body
    assert await v2(fam, f"receipt:{child.id}:{foreign.id}") == reply
    # Foreign child: home, without saying why.
    home = await legacy(db, fam, f"receipt:{fam.other_child.id}:{foreign.id}")
    assert isinstance(home, ListReply) and home.body.startswith("Hi Amara!")
    assert await v2(fam, f"receipt:{fam.other_child.id}:{foreign.id}") == home


async def test_tools_refuse_foreign_child(db, fam):
    from app.exceptions import ForbiddenException

    ctx = s.make_context(fam)
    with without_bypass(), tenant_scope(fam.tenant_id), parent_context(ctx):
        for fn in (tools.get_child_next_payment, tools.get_child_payment_arrangement,
                   tools.get_child_receipts):
            with pytest.raises(ForbiddenException):
                await fn(db, fam.parent.id, fam.other_child.id)
        with pytest.raises(ForbiddenException):
            await tools.get_child_receipt_pdf(db, fam.parent.id, fam.other_child.id)


# ---------------------------------------------------------------------------
# v2: MENU parity, AI adapter, recipe
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("key", ["menu:next_due", "menu:arrangement", "menu:receipts"])
async def test_v2_menu_matches_legacy_single_child(db, fam, key):
    assert await v2(fam, key) == await legacy(db, fam, key)


@pytest.mark.parametrize("flow", ["next_due", "arrangement", "receipts"])
async def test_v2_menu_matches_legacy_two_children(db, fam2, flow):
    assert await v2(fam2, f"menu:{flow}") == await legacy(db, fam2, f"menu:{flow}")
    for child in fam2.children:
        assert await v2(fam2, f"pick:{flow}:{child.id}") == \
            await legacy(db, fam2, f"pick:{flow}:{child.id}")
    # Another family's child: home in both.
    key = f"pick:{flow}:{fam2.other_child.id}"
    assert await v2(fam2, key) == await legacy(db, fam2, key)


async def test_v2_receipt_tap_sends_recipe_and_renders_pdf(db, fam):
    from app.database import get_db_context
    from app.services.wa_bot.outbound import recipes

    child = fam.children[0]
    newest = (await payments_of(fam, child))[0]
    key = f"receipt:{child.id}:{newest.id}"
    legacy_doc = await legacy(db, fam, key)
    doc = await v2(fam, key)
    assert isinstance(doc, DocumentReply) and doc.file_bytes == b""
    assert doc.recipe["recipe"] == "receipt_pdf"
    assert doc.recipe["payment_id"] == str(newest.id)
    assert doc.caption == legacy_doc.caption
    async with get_db_context() as session:
        media = await recipes.render(dict(doc.recipe), session)
    assert media.file_bytes.startswith(b"%PDF") and media.filename == legacy_doc.filename
    # Reversed after planning: the part is not sent.
    await run_sql(fam, "UPDATE billing_payments SET reversed_at = now() WHERE id = :p",
                  p=newest.id)
    async with get_db_context() as session:
        with pytest.raises(CapabilityError) as err:
            await recipes.render(dict(doc.recipe), session)
    assert err.value.code is ErrorCode.NOT_FOUND


async def test_v2_ai_tools_scoped_to_handles(db, fam):
    from app.database import get_db_context
    from app.services.wa_bot.ai_adapter import AIAdapter

    ctx = s.make_context(fam)
    with without_bypass(), tenant_scope(fam.tenant_id):
        async with get_db_context() as session:
            adapter = AIAdapter(ctx, session, TurnLedger())
            defs = {d["name"]: d for d in adapter.tool_definitions()}
            for name in ("get_next_payment", "get_payment_arrangement", "get_receipts",
                         "prepare_receipt_pdf"):
                assert defs[name]["input_schema"]["properties"]["child"]["enum"] == ["c1"]
            assert "payment_id" not in str(defs["prepare_receipt_pdf"])
            ok = await adapter.call("prepare_receipt_pdf", {"child": "c1", "payment_number": 1})
            assert ok["ok"] and ok["deliverables"] == ["d1"]
            for bad in ("c2", str(fam.other_child.id), "Themba"):
                out = await adapter.call("get_receipts", {"child": bad})
                assert out == {"ok": False, "error": "NOT_ALLOWED",
                               "message": out["message"]}
            # A made-up payment id is checked against the child's own payments.
            foreign = (await payments_of(fam, fam.other_child))[0]
            out = await execute("receipt_pdf", {"payment_id": foreign.id}, context=ctx,
                                child=ctx.children[0], session=session, source="AI",
                                ledger=TurnLedger())
            assert out.error is ErrorCode.NOT_FOUND


async def test_v2_reversed_receipt_tells_the_model(db, fam):
    child = fam.children[0]
    newest = (await payments_of(fam, child))[0]
    await run_sql(fam, "UPDATE billing_payments SET reversed_at = now() WHERE id = :p",
                  p=newest.id)
    out, ledger = await capability(fam, "receipt_pdf", {"payment_number": 1})
    assert out.ok and out.deliverable_ids == () and ledger.deliverables == {}
    assert out.model_view()["summary"] == {"payment_reversed_no_receipt": True}
    out, _ = await capability(fam, "receipts")
    assert out.model_view()["summary"]["reversed_payment_numbers"] == [1]


async def test_v2_feature_off_refused(db):
    fam = await s.make_family(db, n_children=1, billing=False)
    try:
        ctx = s.make_context(fam, features=frozenset({"whatsapp_enabled"}))
        for name in ("next_payment", "payment_arrangement", "receipts", "receipt_pdf"):
            out, _ = await capability(fam, name, ctx=ctx)
            assert out.error is ErrorCode.FEATURE_DISABLED
    finally:
        await s.cleanup(fam)


# ---------------------------------------------------------------------------
# Legacy AI tools
# ---------------------------------------------------------------------------

async def test_legacy_ai_receipt_and_next_payment(db, fam):
    from app.services.whatsapp_ai_bot import _run_tool, _tool_schemas

    names = {t["name"] for t in _tool_schemas()}
    assert {"get_child_next_payment", "get_child_payment_arrangement", "get_child_receipts",
            "send_child_receipt_pdf"} <= names
    child = fam.children[0]
    ctx = s.make_context(fam)
    pending = []
    with without_bypass(), tenant_scope(fam.tenant_id), parent_context(ctx):
        nxt = await _run_tool(db, fam.parent.id, "get_child_next_payment",
                              {"child_id": str(child.id)})
        assert nxt["overdue_amount"] == "1500.00" and nxt["next_due_amount"] == "500.00"
        arr = await _run_tool(db, fam.parent.id, "get_child_payment_arrangement",
                              {"child_id": str(child.id)})
        assert arr == {"arrangement": None}
        rec = await _run_tool(db, fam.parent.id, "get_child_receipts",
                              {"child_id": str(child.id)})
        assert [p["payment_number"] for p in rec["payments"]] == [1, 2]
        out = await _run_tool(db, fam.parent.id, "send_child_receipt_pdf",
                              {"child_id": str(child.id), "payment_number": 2}, pending)
        assert out["attached"] is True
        assert len(pending) == 1 and pending[0].file_bytes.startswith(b"%PDF")
        missing = await _run_tool(db, fam.parent.id, "send_child_receipt_pdf",
                                  {"child_id": str(child.id), "payment_number": 9}, pending)
        assert missing["attached"] is False and len(pending) == 1
        foreign = await _run_tool(db, fam.parent.id, "get_child_next_payment",
                                  {"child_id": str(fam.other_child.id)})
        assert foreign["error"] == "not_allowed"


# ---------------------------------------------------------------------------
# Several schools: only the resolved school's data
# ---------------------------------------------------------------------------

async def test_parent_at_two_schools_sees_only_resolved_school(db, fam):
    other = await s.make_family(db, n_children=1)
    try:
        # The same person at the other school (one person, a user row per school).
        await run_sql(fam, "UPDATE users SET person_id = :p WHERE id IN (:a, :b)",
                      p=uuid.uuid4(), a=fam.parent.id, b=other.parent.id)
        other_numbers = [i.invoice_number for i in other.invoices]
        body = (await legacy(db, fam, "menu:next_due")).body
        assert all(n not in body for n in other_numbers)
        # A child of the other school, asked from this school's context: refused.
        ctx = s.make_context(fam)
        from app.exceptions import ForbiddenException
        with without_bypass(), tenant_scope(fam.tenant_id), parent_context(ctx):
            with pytest.raises(ForbiddenException):
                await tools.get_child_receipts(db, fam.parent.id, other.children[0].id)
        mixed = s.make_context(fam, children=[*fam.children, other.children[0]])
        idx = next(i for i, c in enumerate(mixed.children)
                   if c.student_id == other.children[0].id)
        out, _ = await capability(fam, "receipts", ctx=mixed, child_index=idx)
        assert out.error is ErrorCode.NOT_ALLOWED
        # And the other school's own context answers with its own data.
        other_body = (await legacy(db, other, "menu:next_due")).body
        assert any(n in other_body for n in other_numbers)
    finally:
        await s.cleanup(other)
