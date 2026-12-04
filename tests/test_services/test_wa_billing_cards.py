"""Unit tests: billing card wording (design 10.8) — "in credit" instead of
a minus sign, "no fees billed yet" instead of 0.00 owed, and the
family_balance card, in English and Afrikaans. Cards only format values
the billing service computed."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from app.services.wa_bot import cards
from app.services.wa_bot.capabilities import _common as c
from app.services.wa_bot.facts import FactKind, Money

D = Decimal


def test_balance_money_never_negative():
    assert cards.balance_money("ZAR", D("1234.5")) == "ZAR 1,234.50"
    assert cards.balance_money("ZAR", D("0")) == "ZAR 0.00"
    assert cards.balance_money("ZAR", D("-500")) == "ZAR 500.00 in credit"
    assert cards.balance_money("USD", D("-0.01"), "af") == "USD 0.01 in krediet"
    assert "-" not in cards.balance_money("ZAR", D("-12345.67"))


def test_balance_fact_keeps_sign_in_value_not_display():
    fact = c.balance_fact("balance", "ZAR", D("-250.00"), "en")
    assert fact.kind is FactKind.MONEY
    assert fact.value == Money(D("-250.00"), "ZAR")
    assert fact.display == "ZAR 250.00 in credit"


def test_balance_card_branches():
    owed = cards.balance_card("Zaria Moyo", "ZAR", D("600"), [
        cards.InvoiceLine("INV-1", date(2026, 3, 5), D("600"), "PARTIALLY_PAID")])
    assert owed.startswith("*Zaria Moyo — balance*\nTotal outstanding: *ZAR 600.00*")
    # Unchanged from the MENU bot (pinned elsewhere): zero is "fully paid up".
    assert cards.balance_card("Zaria Moyo", "ZAR", D("0"), []) == (
        "✅ *Zaria Moyo* is fully paid up — nothing outstanding.\n\nReply *menu* to go back.")
    assert cards.balance_card("Zaria Moyo", "ZAR", D("-400"), []) == (
        "✅ *Zaria Moyo* is ZAR 400.00 in credit — nothing to pay.\n\n"
        "Reply *menu* to go back.")
    assert cards.balance_card("Zaria Moyo", "ZAR", D("-400"), [], "af").startswith(
        "✅ *Zaria Moyo* is ZAR 400.00 in krediet")
    assert cards.balance_card("Zaria Moyo", "ZAR", D("0"), [], has_activity=False) == (
        "No fees have been billed for *Zaria Moyo* yet.\n\nReply *menu* to go back.")
    assert cards.balance_card("Zaria Moyo", "ZAR", D("0"), [], "af",
                              has_activity=False).startswith("Geen fooie is nog vir")


def test_payment_history_card_credit_wording():
    card = cards.payment_history_card(
        "Thabo Moyo", "ZAR", [cards.PaymentLine(date(2026, 3, 1), D("1500"), "EFT", None)],
        D("-500"))
    assert card.endswith("Balance now: *ZAR 500.00 in credit*")


def _lines(*items):
    return [cards.FamilyLine(name, D(bal), act) for name, bal, act in items]


def test_family_card_mixed_en():
    card = cards.family_balance_card(
        "ZAR",
        _lines(("Thabo Moyo", "-500", True), ("Zaria Moyo", "1000", True),
               ("Lindi Moyo", "0", True), ("Neo Moyo", "0", False)),
        D("1000"), D("500"))
    assert card == (
        "*Fees — all your children*\n\n"
        "• Thabo Moyo — ZAR 500.00 in credit\n"
        "• Zaria Moyo — ZAR 1,000.00\n"
        "• Lindi Moyo — paid up\n"
        "• Neo Moyo — no fees billed yet\n\n"
        "Total to pay: *ZAR 1,000.00*\n"
        "After credits: *ZAR 500.00*\n\n"
        "Reply *menu* to go back.")


def test_family_card_af_and_net_credit():
    card = cards.family_balance_card(
        "ZAR", _lines(("Thabo", "-800", True), ("Zaria", "300", True)), D("300"), D("-500"),
        "af")
    assert "*Fooie — al jou kinders*" in card
    assert "• Thabo — ZAR 800.00 in krediet" in card
    assert "Totaal om te betaal: *ZAR 300.00*" in card
    assert "Na krediete: *ZAR 500.00 in krediet*" in card
    assert "-" not in card.replace("—", "")


def test_family_card_all_paid_and_none():
    paid = cards.family_balance_card("ZAR", _lines(("A", "0", True), ("B", "0", True)),
                                     D("0"), D("0"))
    assert "✅ Nothing outstanding for any of your children." in paid
    assert "After credits" not in paid
    none = cards.family_balance_card("ZAR", _lines(("A", "0", False), ("B", "0", False)),
                                     D("0"), D("0"))
    assert none == ("No fees have been billed for your children yet.\n\n"
                    "Reply *menu* to go back.")
