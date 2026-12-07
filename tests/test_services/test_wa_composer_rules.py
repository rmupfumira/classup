"""Composer tests (design §10.3–10.5): placeholders resolve to this turn's
facts only, cards / deliverables must exist and belong to the context's
children, the lexical prose check (en / af), clarification buttons,
no-answer texts and the deterministic fallback. Pure: no database."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from app.services.wa_bot import composer
from app.services.wa_bot.capabilities.runtime import Deliverable, TurnLedger
from app.services.wa_bot.context import ChildRef, TurnContext, WindowState
from app.services.wa_bot.facts import FactKind, Money
from app.services.wa_bot.plan import invoice_pdf_recipe
from app.services.whatsapp_menu_bot import (
    ButtonReply,
    DocumentReply,
    ListReply,
    MenuResponse,
    TextReply,
)

TENANT = uuid.uuid4()


def _ctx(n: int = 2, locale: str = "en") -> TurnContext:
    from app.services.whatsapp_bot import BotMode

    now = datetime.now(UTC)
    names = ["Zaria", "Thabo", "Lindi", "Neo"]
    return TurnContext(
        inbound_id=uuid.uuid4(), claim_id=uuid.uuid4(), claim_version=1, tenant_id=TENANT,
        user_id=uuid.uuid4(), role="PARENT", locale=locale, mode=BotMode.AI,
        features=frozenset({"billing"}),
        children=tuple(ChildRef(handle=f"c{i + 1}", student_id=uuid.uuid4(), tenant_id=TENANT,
                                first_name=names[i]) for i in range(n)),
        active_child=None, pending=None,
        window=WindowState(last_inbound_at=now, closes_at=now + timedelta(hours=24)),
    )


def _ledger(ctx: TurnContext) -> TurnLedger:
    """Facts and a card as fee_balance would produce for c1 and c2."""
    ledger = TurnLedger()
    for handle, amount in (("c1", "2000.00"), ("c2", "150.00")):
        ledger.facts, _ = ledger.facts.add(FactKind.MONEY, handle, Money(Decimal(amount), "ZAR"),
                                           f"ZAR {Decimal(amount):,.2f}", "fee_balance")
        ledger.facts, _ = ledger.facts.add(FactKind.INVOICE_REF, handle, f"INV-2026-00{handle[1]}",
                                           f"INV-2026-00{handle[1]}", "fee_balance")
        ledger.facts, _ = ledger.facts.add(FactKind.DATE, handle, date(2026, 12, 1), "01 Dec 2026",
                                           "fee_balance")
        ledger.cards[f"balance:{handle}"] = f"*{handle} — balance* card"
        ledger.card_children[f"balance:{handle}"] = handle
    ledger.facts, _ = ledger.facts.add(FactKind.NO_DATA, "c1", None, "", "latest_report")
    item = Deliverable("document", invoice_pdf_recipe(student_id=ctx.children[0].student_id,
                                                      invoice_id=uuid.uuid4(),
                                                      parent_id=ctx.user_id, tenant_id=TENANT),
                       "Invoice INV-2026-001 for Zaria Moyo")
    ledger.add_deliverable(item, "c1")
    return ledger


def _bodies(replies: list[MenuResponse]) -> list[str]:
    return [getattr(r, "body", "") for r in replies]


# ---------------------------------------------------------------------------
# Accepted answers
# ---------------------------------------------------------------------------

def test_placeholders_are_substituted_and_cards_appended():
    ctx = _ctx()
    ledger = _ledger(ctx)
    comp = composer.compose({"message": "Here's Zaria's account. The balance is {f1}.",
                             "cards": ["balance:c1"], "deliverables": ["d1"]},
                            ctx, ledger, contact=True)
    assert comp.ok, comp.problems
    text = comp.replies[0]
    assert isinstance(text, TextReply)
    assert text.body.startswith("Here's Zaria's account. The balance is ZAR 2,000.00.")
    assert "*c1 — balance* card" in text.body
    doc = comp.replies[-1]
    assert isinstance(doc, DocumentReply) and doc.recipe["recipe"] == "invoice_pdf"
    assert doc.file_bytes == b""


def test_cards_only_answer():
    ctx = _ctx()
    comp = composer.compose({"cards": ["balance:c2"]}, ctx, _ledger(ctx), contact=False)
    assert comp.ok and _bodies(comp.replies) == ["*c2 — balance* card"]


def test_contact_draft_is_always_shown():
    ctx = _ctx()
    ledger = _ledger(ctx)
    draft = ButtonReply(body="*Please check your message*", buttons=[{"id": "contact:send",
                                                                      "title": "Send"}])
    ledger.drafts.append(draft)
    comp = composer.compose({"message": "Please check the message below and tap Send."},
                            ctx, ledger, contact=True)
    assert comp.ok and comp.replies[-1] is draft


# ---------------------------------------------------------------------------
# Rejections
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("message, kind", [
    ("The balance is R2000.", "currency"),
    ("You owe 1 500,00 this month.", "amount"),
    ("Your balance is 2,000.00", "amount"),
    ("It is due on 15 March.", "date"),
    ("It is due on 2026-12-15.", "date"),
    ("Invoice INV-2026-0001 is ready.", "invoice_ref"),
    ("There are 12 days recorded.", "number"),
    ("Good news: Zaria's fees are paid.", "status_word"),
    ("The invoice is overdue.", "status_word"),
    ("Zaria was absent on Monday.", "status_word"),
    ("Zaria se fooie is agterstallig.", "status_word"),
    ("Zaria was afwesig.", "status_word"),
    ("Die rekening is betaal.", "status_word"),
])
def test_prose_with_values_is_rejected(message, kind):
    ctx = _ctx()
    comp = composer.compose({"message": message}, ctx, _ledger(ctx), contact=False)
    assert not comp.ok and comp.prose_check_failed
    assert kind in comp.problems[0]
    # The correction never echoes the value back to the model.
    assert "2000" not in comp.correction_message() and "INV-2026" not in comp.correction_message()


def test_small_counts_and_placeholders_pass_the_prose_check():
    assert composer.prose_violations("You have 2 children. {f1} is {f12}.") == []
    assert composer.prose_violations("Here is the latest report for Zaria.") == []


def test_unknown_fact_id_rejected():
    ctx = _ctx()
    comp = composer.compose({"message": "The balance is {f99}."}, ctx, _ledger(ctx), contact=False)
    assert not comp.ok and "unknown fact id f99" in comp.problems


def test_fact_for_foreign_child_rejected():
    ctx = _ctx(n=1)                      # only c1 in context
    comp = composer.compose({"message": "Thabo owes {f4}."}, ctx, _ledger(_ctx()), contact=False)
    assert not comp.ok and any("not for a child" in p for p in comp.problems)


def test_no_data_fact_cannot_be_stated():
    ctx = _ctx()
    comp = composer.compose({"message": "Report: {f7}"}, ctx, _ledger(ctx), contact=False)
    assert not comp.ok and any("missing data" in p for p in comp.problems)


def test_foreign_or_unknown_card_rejected():
    ctx1 = _ctx(n=1)
    ledger = _ledger(_ctx())              # has balance:c2, but c2 isn't in ctx1
    comp = composer.compose({"cards": ["balance:c2"]}, ctx1, ledger, contact=False)
    assert not comp.ok and "unknown card balance:c2" in comp.problems
    comp = composer.compose({"cards": ["attendance:c1"]}, _ctx(), ledger, contact=False)
    assert not comp.ok and "unknown card attendance:c1" in comp.problems


def test_unknown_deliverable_rejected():
    ctx = _ctx()
    comp = composer.compose({"deliverables": ["d2"]}, ctx, _ledger(ctx), contact=False)
    assert not comp.ok and "unknown deliverable d2" in comp.problems


def test_non_fact_braces_rejected():
    ctx = _ctx()
    comp = composer.compose({"message": "Balance {amount}"}, ctx, _ledger(ctx), contact=False)
    assert not comp.ok


def test_bad_shape_and_empty_rejected():
    ctx = _ctx()
    assert not composer.compose({"message": "hi", "extra": 1}, ctx, TurnLedger(), contact=False).ok
    assert not composer.compose({"message": "   "}, ctx, TurnLedger(), contact=False).ok


# ---------------------------------------------------------------------------
# Clarification and no-answer
# ---------------------------------------------------------------------------

def test_child_choice_renders_buttons():
    ctx = _ctx()
    comp = composer.compose({"needs_clarification": {
        "kind": "CHILD_CHOICE", "question": "Which child do you mean?",
        "options": ["c1", "c2"]}}, ctx, TurnLedger(), contact=False)
    assert comp.ok and comp.kind == "clarification"
    btn = comp.replies[-1]
    assert isinstance(btn, ButtonReply)
    assert btn.buttons == [{"id": "clarify:child:c1", "title": "Zaria"},
                           {"id": "clarify:child:c2", "title": "Thabo"}]


def test_child_choice_with_many_children_renders_a_list():
    ctx = _ctx(n=4)
    comp = composer.compose({"needs_clarification": {
        "kind": "CHILD_CHOICE", "question": "Which child?",
        "options": ["c1", "c2", "c3", "c4"]}}, ctx, TurnLedger(), contact=False)
    assert comp.ok and isinstance(comp.replies[-1], ListReply)


def test_clarification_with_foreign_handle_rejected():
    ctx = _ctx()
    comp = composer.compose({"needs_clarification": {
        "kind": "CHILD_CHOICE", "question": "Which child?", "options": ["c1", "c9"]}},
        ctx, TurnLedger(), contact=False)
    assert not comp.ok


def test_invoice_choice_uses_invoice_facts():
    ctx = _ctx()
    ledger = _ledger(ctx)
    comp = composer.compose({"needs_clarification": {
        "kind": "INVOICE_CHOICE", "question": "Which invoice?", "options": ["f2", "f5"]}},
        ctx, ledger, contact=False)
    assert comp.ok
    assert [b["id"] for b in comp.replies[-1].buttons] == [
        "clarify:inv:INV-2026-001", "clarify:inv:INV-2026-002"]
    bad = composer.compose({"needs_clarification": {
        "kind": "INVOICE_CHOICE", "question": "Which invoice?", "options": ["f1", "f2"]}},
        ctx, ledger, contact=False)
    assert not bad.ok                     # f1 is MONEY, not an invoice reference


@pytest.mark.parametrize("reason", ["NOT_SUPPORTED", "NO_DATA", "KNOWLEDGE_NOT_FOUND"])
def test_no_answer_has_contact_button(reason):
    ctx = _ctx()
    comp = composer.compose({"message": "ignored R500", "no_answer": {"reason": reason}},
                            ctx, TurnLedger(), contact=True)
    assert comp.ok and comp.kind == "no_answer"
    reply = comp.replies[0]
    assert isinstance(reply, ButtonReply)
    assert reply.body == composer.fixed_text(reason, "en")
    assert reply.buttons == [{"id": "menu:main", "title": "Main menu"},
                             {"id": "menu:contact", "title": "Contact the school"}]


def test_no_answer_without_contact_or_out_of_scope_has_only_main_menu():
    ctx = _ctx(locale="af")
    comp = composer.compose({"no_answer": {"reason": "OUT_OF_SCOPE"}}, ctx, TurnLedger(),
                            contact=True)
    assert isinstance(comp.replies[0], ButtonReply)
    assert comp.replies[0].body == composer.fixed_text("OUT_OF_SCOPE", "af")
    assert comp.replies[0].buttons == [{"id": "menu:main", "title": "Hoofkieslys"}]
    comp = composer.compose({"no_answer": {"reason": "NO_DATA"}}, _ctx(), TurnLedger(),
                            contact=False)
    assert [b["id"] for b in comp.replies[0].buttons] == ["menu:main"]


# ---------------------------------------------------------------------------
# Fallback
# ---------------------------------------------------------------------------

def test_fallback_is_intro_plus_cards_and_deliverables():
    ctx = _ctx()
    comp = composer.fallback(ctx, _ledger(ctx))
    assert comp is not None and comp.kind == "fallback"
    assert comp.replies[0].body.startswith("Here's what I found:")
    assert "*c1 — balance* card" in comp.replies[0].body
    assert isinstance(comp.replies[-1], DocumentReply)


def test_fallback_without_results_is_none():
    assert composer.fallback(_ctx(), TurnLedger()) is None


def test_long_answers_are_split():
    ctx = _ctx()
    ledger = TurnLedger()
    for i in range(3):
        ledger.cards[f"announcements:{i}"] = "x" * 3000
        ledger.card_children[f"announcements:{i}"] = None
    comp = composer.compose({"cards": [f"announcements:{i}" for i in range(3)]}, ctx, ledger,
                            contact=False)
    assert comp.ok and all(len(b) <= composer.WA_TEXT_MAX for b in _bodies(comp.replies))
    assert len(comp.replies) == 3


def test_respond_tool_definition_schema():
    tool = composer.respond_tool_definition()
    assert tool["name"] == "respond"
    props = tool["input_schema"]["properties"]
    assert {"message", "cards", "deliverables", "needs_clarification", "no_answer"} <= set(props)
