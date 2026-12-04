"""Parity tests (design §24 Phase 3 acceptance):

- WhatsApp and the parent portal return identical balance, statement and
  report data for the same fixtures (the capabilities call the portal's
  services under the parent's viewer context);
- the v2 MENU engine's reply for every menu option is identical to the
  legacy MENU bot's.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
import pytest_asyncio

from app.services.wa_bot.capabilities.runtime import TurnLedger, execute, parent_context
from app.services.wa_bot.engines.menu import MenuEngine, MenuSender
from app.utils.rls import tenant_scope, without_bypass
from tests.test_services import wa_c_support as s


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


async def _capability(fam, name, child_index=0, request=None):
    from app.database import get_db_context

    ctx = s.make_context(fam)
    ledger = TurnLedger()
    with without_bypass(), tenant_scope(fam.tenant_id):
        async with get_db_context() as session:
            out = await execute(name, request or {}, context=ctx,
                                child=ctx.children[child_index], session=session,
                                source="MENU", ledger=ledger)
    assert out.ok, out.error
    return out.result, ctx


async def _portal(fam, fn):
    """Run ``fn(session)`` exactly as the parent portal would (the
    parent's viewer context, tenant scoped)."""
    from app.database import get_db_context

    ctx = s.make_context(fam)
    with without_bypass(), tenant_scope(fam.tenant_id), parent_context(ctx):
        async with get_db_context() as session:
            return await fn(session), ctx


# ---------------------------------------------------------------------------
# Portal parity
# ---------------------------------------------------------------------------

async def test_balance_matches_portal(db, fam):
    from app.services.billing_service import get_billing_service

    result, _ = await _capability(fam, "fee_balance")
    child = fam.children[0]
    portal, _ = await _portal(fam, lambda db_: get_billing_service().get_student_balance(
        db_, child.id))
    assert result.balance == portal["balance"]
    assert result.total_invoiced == portal["total_invoiced"]
    assert result.total_paid == portal["total_paid"]
    children, _ = await _portal(fam, lambda db_: get_billing_service().get_children_balances(
        db_, fam.parent.id))
    assert [c.balance for c in children] == [result.balance]
    assert result.balance == Decimal("2000.00")
    # Unpaid invoices = the portal's visible invoices with a balance.
    invoices, _ = await _portal(fam, lambda db_: get_billing_service().get_parent_invoices(
        db_, fam.parent.id, student_id=child.id))
    portal_open = {i.invoice_number for i in invoices[0]
                   if i.status != "CANCELLED" and i.balance > 0}
    assert {i.number for i in result.unpaid} == portal_open


async def test_statement_matches_portal(db, fam):
    from app.services.billing_service import get_billing_service

    result, _ = await _capability(fam, "payment_history")
    child = fam.children[0]
    statement, _ = await _portal(fam, lambda db_: get_billing_service().get_student_statement(
        db_, child.id))
    payments = [e for e in statement.entries if e.type == "PAYMENT"]
    assert [(p.date, p.amount) for p in result.payments] == [
        (e.date, e.credit) for e in reversed(payments)]
    assert result.balance == statement.balance and result.total_paid == statement.total_paid


async def test_report_matches_portal(db, fam):
    from app.services.report_service import get_report_service

    result, _ = await _capability(fam, "latest_report")
    child = fam.children[0]
    (rows, _total), _ = await _portal(fam, lambda db_: get_report_service().get_student_reports(
        db_, child.id))
    finalised = [r for r in rows if r["status"] == "FINALIZED"]
    assert result.report_id == finalised[0]["id"]
    assert result.report_date == finalised[0]["report_date"]


async def test_family_balance_menu_equals_ai_equals_portal(db, fam2):
    """family_balance: the MENU reply, the AI tool's card and facts, and
    the portal's family figures are the same numbers from the service."""
    from app.database import get_db_context
    from app.models import User
    from app.services.billing_service import get_billing_service
    from app.services.wa_bot import cards
    from app.services.wa_bot.ai_adapter import AIAdapter
    from app.services.wa_bot.engines.menu import FAMILY_BALANCE_ID

    user = await db.get(User, fam2.parent.id)
    ctx = s.make_context(fam2)
    with without_bypass(), tenant_scope(fam2.tenant_id):
        async with get_db_context() as session:
            menu_ledger = TurnLedger()
            engine = MenuEngine(ctx, MenuSender(user.first_name, True), session, menu_ledger)
            menu_reply = await engine.handle(FAMILY_BALANCE_ID)
            ai_ledger = TurnLedger()
            adapter = AIAdapter(ctx, session, ai_ledger)
            assert "get_family_balance" in adapter.tool_names
            view = await adapter.call("get_family_balance", {})
    assert view["ok"] and view["card"] == "family_balance"
    assert menu_reply.body == ai_ledger.cards["family_balance"]

    portal, _ = await _portal(fam2, lambda db_: get_billing_service().get_family_balance(
        db_, fam2.parent.id))
    children, _ = await _portal(fam2, lambda db_: get_billing_service().get_children_balances(
        db_, fam2.parent.id))
    # Seeded per child: 1500 overdue + 800 (300 paid) + 500 paid → 2000 each.
    assert portal.total_to_pay == portal.net_balance == Decimal("4000.00")
    assert portal.net_balance == sum(c.balance for c in children)
    result = ai_ledger.outcomes[0].result
    by_label = {f["label"]: f for f in view["facts"]}
    assert by_label["family_total_to_pay"]["display"] == cards.money(result.currency,
                                                                     Decimal("4000.00"))
    assert {"balance_c1", "balance_c2", "family_net_balance"} <= set(by_label)
    assert result.total_to_pay == portal.total_to_pay
    assert result.net_balance == portal.net_balance
    assert {ch.balance for ch in result.children} == {c.balance for c in children}
    assert f"Total to pay: *{cards.money(result.currency, portal.total_to_pay)}*" in menu_reply.body


async def test_family_row_only_with_two_children_and_billing(db, fam):
    from app.models import User
    from app.services.wa_bot.engines.menu import FAMILY_BALANCE_ID

    # One child: the picker is skipped, and the family id answers for that child.
    legacy, v2 = await _both(db, fam, "menu:balance")
    assert v2 == legacy
    user = await db.get(User, fam.parent.id)
    from app.database import get_db_context
    with without_bypass(), tenant_scope(fam.tenant_id):
        async with get_db_context() as session:
            engine = MenuEngine(s.make_context(fam), MenuSender(user.first_name, True),
                                session, TurnLedger())
            reply = await engine.handle(FAMILY_BALANCE_ID)
    assert reply == legacy


async def test_other_familys_data_never_appears(db, fam):
    result, _ = await _capability(fam, "fee_balance")
    other_numbers = {i.invoice_number for i in fam.invoices if i.student_id == fam.other_child.id}
    assert not other_numbers & {i.number for i in result.unpaid}


# ---------------------------------------------------------------------------
# MENU parity with the legacy bot
# ---------------------------------------------------------------------------

async def _both(db, fam, key):
    from app.database import get_db_context
    from app.models import User
    from app.services.whatsapp_menu_bot import handle_menu_message

    user = await db.get(User, fam.parent.id)
    with without_bypass(), tenant_scope(fam.tenant_id):
        legacy = await handle_menu_message(db=db, user=user, text="", interactive_id=key)
        async with get_db_context() as session:
            engine = MenuEngine(s.make_context(fam), MenuSender(user.first_name, True),
                                session, TurnLedger())
            v2 = await engine.handle(key)
    return legacy, v2


@pytest.mark.parametrize("key", [
    None, "menu:main", "menu:help", "menu:announcements", "menu:balance", "menu:attendance",
    "menu:reports", "menu:teacher", "something:unknown",
])
async def test_menu_option_unchanged_single_child(db, fam, key):
    legacy, v2 = await _both(db, fam, key)
    assert v2 == legacy


@pytest.mark.parametrize("flow", ["balance", "attendance", "reports", "teacher"])
async def test_menu_picker_and_pick_unchanged_two_children(db, fam2, flow):
    import dataclasses

    from app.services.wa_bot.engines.menu import FAMILY_BALANCE_ID

    legacy, v2 = await _both(db, fam2, f"menu:{flow}")
    if flow == "balance":
        # v2 adds one row: all children together (family_balance).
        rows = v2.sections[0]["rows"]
        assert rows[-1] == {"id": FAMILY_BALANCE_ID, "title": "All children",
                            "description": "Family total"}
        v2 = dataclasses.replace(v2, sections=[{**v2.sections[0], "rows": rows[:-1]}])
    assert v2 == legacy
    for child in fam2.children:
        legacy, v2 = await _both(db, fam2, f"pick:{flow}:{child.id}")
        assert v2 == legacy


async def test_menu_pick_of_foreign_child_goes_home(db, fam2):
    legacy, v2 = await _both(db, fam2, f"pick:balance:{fam2.other_child.id}")
    assert v2 == legacy
    assert v2.body.startswith("Hi Amara!")


async def test_menu_no_report_text_unchanged(db, fam):
    from sqlalchemy import text as sql_text

    await db.execute(sql_text("DELETE FROM daily_reports WHERE tenant_id = :t"),
                     {"t": fam.tenant_id})
    await db.commit()
    legacy, v2 = await _both(db, fam, "menu:reports")
    assert v2 == legacy and "There aren't any finalised reports" in v2.body
