"""Answer modes and the citation rule (design §10.5–10.7, P1).

Pure: the ledger is filled through the capability runtime
(``runtime._finish``) from fixture results, exactly as a live turn fills
it, and knowledge results are built by the real ``build_output``. No
database.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.config import settings
from app.services.wa_bot import composer
from app.services.wa_bot.capabilities.runtime import TurnLedger
from app.services.wa_bot.composer import AnswerMode, RespondInput
from app.services.whatsapp_menu_bot import ButtonReply, TextReply
from scripts.eval_wa_answers import add_result, make_context

BALANCE = {
    "facts": [
        {"kind": "MONEY", "value": "2000.00", "currency": "ZAR", "display": "R2,000.00",
         "label": "total_outstanding"},
        {"kind": "STATUS", "value": "OVERDUE", "display": "Overdue", "label": "invoice_status"},
    ],
    "card": "*Zaria — fees*\nOutstanding: R2,000.00 · Overdue",
}
SICK = {"title": "Parent Handbook", "doc": "handbook", "version_no": 2,
        "section_heading": "Sick children", "language": "en", "score": 0.9,
        "excerpt": "Children with a fever must stay at home for 24 hours."}


def _hit(title: str, doc: str, score: float, excerpt: str, **kw) -> dict:
    return {"title": title, "doc": doc, "score": score, "excerpt": excerpt,
            "section_heading": kw.pop("section_heading", title), **kw}


def _turn(*, children=("Zaria",), locale="en", balance=False, hits=None, query_language="en",
          searches=None):
    ctx = make_context({"id": "unit", "locale": locale,
                        "children": [{"handle": f"c{i + 1}", "name": n}
                                     for i, n in enumerate(children)]})
    ledger = TurnLedger()
    if balance:
        add_result(ledger, ctx, "fee_balance", "c1", BALANCE)
    for group in (searches or ([hits] if hits is not None else [])):
        add_result(ledger, ctx, "knowledge_search", None,
                   {"query_language": query_language, "hits": group})
    return ctx, ledger


def _fid(ledger: TurnLedger, label: str) -> str:
    for outcome in reversed(ledger.outcomes):
        for fact, lab in zip(outcome.facts, outcome.labels, strict=True):
            if lab == label:
                return fact.id
    raise KeyError(label)


def _ph(ledger, label: str) -> str:
    return "{" + _fid(ledger, label) + "}"


def _compose(raw, ctx, ledger, **kw):
    return composer.compose(raw, ctx, ledger, contact=True, **kw)


def _text(comp) -> str:
    return "\n".join(r.body for r in comp.replies if hasattr(r, "body"))


# ---------------------------------------------------------------------------
# Mode derivation
# ---------------------------------------------------------------------------

def test_mode_data_from_a_card():
    ctx, ledger = _turn(balance=True)
    comp = _compose({"message": "Here you go:", "cards": ["balance:c1"]}, ctx, ledger)
    assert comp.ok and comp.answer_mode == "DATA" and comp.citations == ()


def test_mode_knowledge_from_a_referenced_excerpt():
    ctx, ledger = _turn(hits=[SICK])
    comp = _compose({"message": _ph(ledger, "school_article_excerpt_k1")}, ctx, ledger)
    assert comp.ok and comp.answer_mode == "KNOWLEDGE" and len(comp.citations) == 1


def test_mode_mixed_when_both_are_used():
    ctx, ledger = _turn(balance=True, hits=[SICK])
    comp = _compose({"message": f"Balance {_ph(ledger, 'total_outstanding')}. "
                                f"{_ph(ledger, 'school_article_excerpt_k1')}"}, ctx, ledger)
    assert comp.ok and comp.answer_mode == "MIXED"


def test_mode_conversational_without_facts():
    ctx, ledger = _turn()
    comp = _compose({"message": "Hello! How can I help?"}, ctx, ledger)
    assert comp.ok and comp.answer_mode == "CONVERSATIONAL"


def test_mode_no_answer():
    ctx, ledger = _turn(balance=True)
    comp = _compose({"no_answer": {"reason": "OUT_OF_SCOPE"}, "message": "ignored"}, ctx, ledger)
    assert comp.ok and comp.answer_mode == "NO_ANSWER" and comp.kind == "no_answer"
    assert _text(comp) == composer.fixed_text("OUT_OF_SCOPE", "en")


def test_mode_data_when_data_was_read_but_knowledge_not_used():
    ctx, ledger = _turn(balance=True, hits=[SICK])
    use = composer.answer_use(RespondInput(cards=["balance:c1"]), ledger)
    assert use.mode is AnswerMode.DATA and use.hits == ()


def test_unreferenced_prose_after_a_search_uses_the_top_hit():
    ctx, ledger = _turn(hits=[SICK])
    use = composer.answer_use(RespondInput(message="Stay home when sick."), ledger)
    assert use.mode is AnswerMode.KNOWLEDGE and [h.ref for h in use.hits] == ["k1"]


def test_clarification_is_conversational():
    ctx, ledger = _turn(children=("Zaria", "Thabo"))
    comp = _compose({"needs_clarification": {"kind": "CHILD_CHOICE", "question": "Which child?",
                                             "options": ["c1", "c2"]}}, ctx, ledger)
    assert comp.ok and comp.kind == "clarification" and comp.answer_mode == "CONVERSATIONAL"


def test_draft_turn_needs_no_card():
    ctx, ledger = _turn(balance=True)
    ledger.drafts.append(ButtonReply(body="*Check your message*",
                                     buttons=[{"id": "contact:send", "title": "Send"}]))
    comp = _compose({"message": "Please check the message below and tap Send."}, ctx, ledger)
    assert comp.ok and comp.replies[-1] is ledger.drafts[0]


# ---------------------------------------------------------------------------
# Limits
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("length, ok", [(composer.DATA_PROSE_MAX, True),
                                        (composer.DATA_PROSE_MAX + 1, False)])
def test_data_prose_limit(length, ok):
    ctx, ledger = _turn(balance=True)
    comp = _compose({"message": "a" * length, "cards": ["balance:c1"]}, ctx, ledger)
    assert comp.ok is ok
    if not ok:
        assert comp.codes == [composer.P_PROSE_TOO_LONG]


@pytest.mark.parametrize("length, ok", [(composer.KNOWLEDGE_PROSE_MAX, True),
                                        (composer.KNOWLEDGE_PROSE_MAX + 1, False)])
def test_knowledge_summary_limit(length, ok):
    ctx, ledger = _turn(hits=[SICK])
    message = "a" * length + " " + _ph(ledger, "school_article_excerpt_k1")
    # The placeholder and the excerpt it stands for do not count.
    assert composer.prose_length(message) == length
    assert _compose({"message": message}, ctx, ledger).ok is ok


@pytest.mark.parametrize("length, ok", [(composer.CONVERSATIONAL_PROSE_MAX, True),
                                        (composer.CONVERSATIONAL_PROSE_MAX + 1, False)])
def test_conversational_limit(length, ok):
    ctx, ledger = _turn()
    assert _compose({"message": "a" * length}, ctx, ledger).ok is ok


def test_mixed_limit_is_both_budgets():
    ctx, ledger = _turn(balance=True, hits=[SICK])
    k = _ph(ledger, "school_article_excerpt_k1")
    limit = composer.DATA_PROSE_MAX + composer.KNOWLEDGE_PROSE_MAX
    assert _compose({"message": "a" * limit + k, "cards": ["balance:c1"]}, ctx, ledger).ok
    comp = _compose({"message": "a" * (limit + 1) + k, "cards": ["balance:c1"]}, ctx, ledger)
    assert not comp.ok and composer.P_PROSE_TOO_LONG in comp.codes


@pytest.mark.parametrize("message", [
    "Good news, you're all sorted!", "You're up to date.", "Nothing to pay right now.",
    "Don't worry about it.", "Alles is in orde.", "Jy is op datum.", "Goeie nuus!",
])
def test_strict_check_rejects_status_implications_when_data_was_read(message):
    ctx, ledger = _turn(balance=True)
    comp = _compose({"message": message, "cards": ["balance:c1"]}, ctx, ledger)
    assert not comp.ok and comp.prose_check_failed
    assert composer.P_STATUS_IMPLIED in comp.codes


def test_strict_check_only_applies_to_turns_that_read_data():
    ctx, ledger = _turn()
    assert _compose({"message": "Don't worry, I can help with that."}, ctx, ledger).ok


def test_data_turn_that_shows_nothing_is_rejected():
    ctx, ledger = _turn(balance=True)
    comp = _compose({"message": "I've had a look."}, ctx, ledger)
    assert not comp.ok and comp.codes == [composer.P_DATA_NOT_SHOWN]


def test_prose_values_are_still_rejected():
    ctx, ledger = _turn(balance=True)
    comp = _compose({"message": "You owe R2,000.00.", "cards": ["balance:c1"]}, ctx, ledger)
    assert not comp.ok and composer.P_PROSE_VALUES in comp.codes


def test_rejection_logs_only_fixed_codes():
    ctx, ledger = _turn(balance=True)
    secret = "Zaria-owes-a-fortune " * 20
    comp = _compose({"message": secret + " all sorted", "cards": ["balance:c1"]}, ctx, ledger)
    assert not comp.ok
    summary = comp.log_summary()
    assert "Zaria" not in summary and "fortune" not in summary
    assert set(comp.codes) <= {composer.P_STATUS_IMPLIED, composer.P_PROSE_TOO_LONG,
                               composer.P_PROSE_VALUES}


def test_referenced_data_card_is_appended():
    ctx, ledger = _turn(balance=True)
    comp = _compose({"message": f"The balance is {_ph(ledger, 'total_outstanding')}."},
                    ctx, ledger)
    assert comp.ok and comp.completions == (composer.C_CARD_APPENDED,)
    text = _text(comp)
    assert text.startswith("The balance is R2,000.00.") and BALANCE["card"] in text


# ---------------------------------------------------------------------------
# Citation rule
# ---------------------------------------------------------------------------

def test_both_placeholders_nothing_appended():
    ctx, ledger = _turn(hits=[SICK])
    msg = f"{_ph(ledger, 'school_article_excerpt_k1')}\n{_ph(ledger, 'school_article_citation_k1')}"
    comp = _compose({"message": msg}, ctx, ledger)
    assert comp.ok and comp.completions == ()
    assert _text(comp).count("— Parent Handbook") == 1


def test_missing_citation_is_appended():
    ctx, ledger = _turn(hits=[SICK])
    comp = _compose({"message": _ph(ledger, "school_article_excerpt_k1")}, ctx, ledger)
    assert comp.ok and comp.completions == (composer.C_CITATION_APPENDED,)
    text = _text(comp)
    assert text.index("fever") < text.index("— Parent Handbook, v2, Sick children")


def test_missing_excerpt_is_appended():
    ctx, ledger = _turn(hits=[SICK])
    comp = _compose({"message": "In short: stay home. "
                                + _ph(ledger, "school_article_citation_k1")}, ctx, ledger)
    assert comp.ok and comp.completions == (composer.C_EXCERPT_APPENDED,)
    assert SICK["excerpt"] in _text(comp)


def test_summary_without_placeholders_gets_excerpt_and_citation():
    ctx, ledger = _turn(hits=[SICK])
    comp = _compose({"message": "A child with a fever stays home."}, ctx, ledger)
    assert comp.ok and comp.answer_mode == "KNOWLEDGE"
    text = _text(comp)
    assert SICK["excerpt"] in text and "— Parent Handbook, v2, Sick children" in text
    assert len(comp.citations) == 1


@pytest.mark.parametrize("locale, doc_language, label", [
    ("en", "af", "From the school's Afrikaans document:"),
    ("af", "en", "Uit die skool se Engelse dokument:"),
])
def test_cross_language_hit_shows_the_original_excerpt_labelled(locale, doc_language, label):
    hit = _hit("Handbook", "hb", 0.9, "Original-language excerpt text.", language=doc_language,
               cross_language=True)
    ctx, ledger = _turn(locale=locale, hits=[hit], query_language=locale)
    comp = _compose({"message": "Translated summary of the rule."}, ctx, ledger)
    assert comp.ok
    text = _text(comp)
    assert label in text and "Original-language excerpt text." in text
    assert text.index(label) < text.index("Original-language excerpt text.")
    # Citation in the parent's language.
    assert ("effective" if locale == "en" else "geldig vanaf") in text


def test_same_language_hit_has_no_label():
    ctx, ledger = _turn(hits=[SICK])
    comp = _compose({"message": "Stay home when feverish."}, ctx, ledger)
    assert "document:" not in _text(comp)


# Close-score rule (design §10.7): second hit from another document within
# 10 % of the top score.
@pytest.mark.parametrize("second_score, same_doc, shown", [
    (0.90, False, True),     # exactly 90 % of the top score
    (0.95, False, True),
    (1.20, False, True),     # ranked second on coverage but scores higher
    (0.89, False, False),    # just outside 10 %
    (0.50, False, False),
    (0.95, True, False),     # same document: not a conflict
])
def test_close_second_hit(second_score, same_doc, shown):
    hits = [_hit("Uniform Policy", "policy", 1.0, "Blazer in winter."),
            _hit("Winter Letter", "policy" if same_doc else "letter", second_score,
                 "Jersey allowed in winter.")]
    ctx, ledger = _turn(hits=hits)
    k1 = _ph(ledger, "school_article_excerpt_k1")
    comp = _compose({"message": k1}, ctx, ledger)
    assert comp.ok
    text = _text(comp)
    assert ("Jersey allowed in winter." in text) is shown
    assert len(comp.citations) == (2 if shown else 1)
    assert (composer.C_CLOSE_HIT_SHOWN in comp.completions) is shown


def test_close_rule_adds_the_top_hit_when_only_the_second_is_referenced():
    hits = [_hit("Uniform Policy", "policy", 1.0, "Blazer in winter."),
            _hit("Winter Letter", "letter", 0.95, "Jersey allowed in winter.")]
    ctx, ledger = _turn(hits=hits)
    comp = _compose({"message": _ph(ledger, "school_article_excerpt_k2")}, ctx, ledger)
    text = _text(comp)
    assert comp.ok and "Blazer in winter." in text and len(comp.citations) == 2


def test_citations_are_narrowed_to_hits_used():
    hits = [_hit("Uniform Policy", "policy", 1.0, "Blazer in winter."),
            _hit("Sports Guide", "sports", 0.5, "Navy costumes."),
            _hit("Tuck Shop", "tuck", 0.4, "Open at break.")]
    ctx, ledger = _turn(hits=hits)
    comp = _compose({"message": _ph(ledger, "school_article_excerpt_k1")}, ctx, ledger)
    [cited] = comp.citations
    assert set(cited) == {"document_id", "version_id", "version_no", "section_id",
                          "page_start", "page_end", "retrieval", "score"}
    assert "Navy costumes." not in _text(comp)


def test_mixed_order_follows_the_message():
    ctx, ledger = _turn(balance=True, hits=[SICK])
    k, d = _ph(ledger, "school_article_excerpt_k1"), _ph(ledger, "total_outstanding")
    knowledge_first = _text(_compose({"message": f"Rule: {k} Balance: {d}."}, ctx, ledger))
    data_first = _text(_compose({"message": f"Balance: {d}. Rule: {k}"}, ctx, ledger))
    assert knowledge_first.index("— Parent Handbook") < knowledge_first.index("*Zaria — fees*")
    assert data_first.index("*Zaria — fees*") < data_first.index("— Parent Handbook")


# ---------------------------------------------------------------------------
# Knowledge not found, fallback
# ---------------------------------------------------------------------------

def test_prose_after_an_empty_search_is_rejected():
    ctx, ledger = _turn(hits=[])
    comp = _compose({"message": "The bus leaves from the main gate."}, ctx, ledger)
    assert not comp.ok and comp.codes == [composer.P_KNOWLEDGE_NOT_FOUND]
    assert _compose({"no_answer": {"reason": "KNOWLEDGE_NOT_FOUND"}}, ctx, ledger).ok


def test_fallback_after_an_empty_search_is_the_fixed_text():
    ctx, ledger = _turn(hits=[])
    comp = composer.fallback(ctx, ledger, contact=True)
    assert comp is not None and comp.kind == "fallback" and comp.answer_mode == "NO_ANSWER"
    [reply] = comp.replies
    assert isinstance(reply, ButtonReply)
    assert reply.body == composer.fixed_text("KNOWLEDGE_NOT_FOUND", "en")
    assert composer.fallback(ctx, ledger, answer_modes=False) is None


def test_fallback_shows_the_top_excerpt_with_its_citation():
    hits = [SICK, _hit("Clinic Letter", "clinic", 0.88, "See the nurse first.")]
    ctx, ledger = _turn(balance=True, hits=hits)
    comp = composer.fallback(ctx, ledger)
    text = _text(comp)
    assert comp.answer_mode == "MIXED" and len(comp.citations) == 2
    assert text.startswith("Here's what I found:")
    assert BALANCE["card"] in text and SICK["excerpt"] in text and "See the nurse first." in text


# ---------------------------------------------------------------------------
# WA_ANSWER_MODES off: the previous rules exactly
# ---------------------------------------------------------------------------

def test_flag_off_restores_previous_rules(monkeypatch):
    monkeypatch.setattr(settings, "wa_answer_modes", False)
    ctx, ledger = _turn(balance=True, hits=[SICK])
    # Over-long data prose, an implied status and no card: accepted as before.
    comp = composer.compose({"message": "You're all sorted! " + "a" * 400}, ctx, ledger,
                            contact=True)
    assert comp.ok and [type(r) for r in comp.replies] == [TextReply]
    # No citation appended.
    comp = composer.compose({"message": _ph(ledger, "school_article_excerpt_k1")}, ctx, ledger,
                            contact=True)
    assert comp.ok and "— Parent Handbook" not in _text(comp)
    assert comp.completions == ()
    # Fallback without knowledge blocks.
    assert SICK["excerpt"] not in _text(composer.fallback(ctx, ledger))


def test_flag_off_and_on_agree_on_plain_answers():
    ctx, ledger = _turn(balance=True)
    raw = {"message": "Here is the account:", "cards": ["balance:c1"]}
    on = _compose(raw, ctx, ledger, answer_modes=True)
    off = _compose(raw, ctx, ledger, answer_modes=False)
    assert _text(on) == _text(off)


def test_flag_defaults_on():
    assert settings.wa_answer_modes is True
    assert composer.answer_modes_enabled() is True


# ---------------------------------------------------------------------------
# Turn recording
# ---------------------------------------------------------------------------

def _plan(ai, ledger, monkeypatch, modes: bool):
    import time

    from app.models.whatsapp_bot_turn import TurnOutcome
    from app.services.wa_bot.pipeline import _Turn

    monkeypatch.setattr(settings, "wa_answer_modes", modes)
    turn = _Turn(claim=SimpleNamespace(), started=time.monotonic(), to_phone="27000000000")
    return turn.plan(TurnOutcome.REPLIED_AI, TextReply(body="x"), ledger=ledger, ai=ai)


def test_turn_records_mode_and_only_used_citations(monkeypatch):
    hits = [_hit("Uniform Policy", "policy", 1.0, "Blazer."),
            _hit("Sports Guide", "sports", 0.3, "Costumes.")]
    ctx, ledger = _turn(hits=hits)
    comp = _compose({"message": _ph(ledger, "school_article_excerpt_k1")}, ctx, ledger)
    ai = SimpleNamespace(replies=comp.replies, answer_mode=comp.answer_mode,
                         citations=comp.citations, model="m")
    on = _plan(ai, ledger, monkeypatch, True).turn
    assert on.answer_mode == "KNOWLEDGE" and len(on.citations) == 1
    assert on.columns()["answer_mode"] == "KNOWLEDGE"
    # Flag off: every hit returned, as before P1.
    off = _plan(ai, ledger, monkeypatch, False).turn
    assert len(off.citations) == 2


def test_menu_turn_has_no_answer_mode(monkeypatch):
    ctx, ledger = _turn(hits=[SICK])
    ai = SimpleNamespace(replies=None, answer_mode=None, citations=(), model="m")
    record = _plan(ai, ledger, monkeypatch, True).turn
    assert record.answer_mode is None and record.citations == ()
    assert _plan(None, None, monkeypatch, True).turn.answer_mode is None


def test_wa_turn_line_carries_answer_mode():
    from app.services.wa_bot import claims

    assert "answer_mode" in claims.WA_TURN_FIELDS


def test_close_rule_exact_ratio_is_not_lost_to_floating_point():
    # 0.9 * 0.80 is 0.7200000000000001: a second hit at 0.72 is exactly 90 %.
    hits = [_hit("Uniform Policy", "policy", 0.80, "Blazer in winter."),
            _hit("Winter Letter", "letter", 0.72, "Jersey allowed in winter.")]
    ctx, ledger = _turn(hits=hits)
    comp = _compose({"message": _ph(ledger, "school_article_excerpt_k1")}, ctx, ledger)
    assert comp.ok and "Jersey allowed in winter." in _text(comp)
    assert len(comp.citations) == 2


# ---------------------------------------------------------------------------
# A child's fact attached to another name (design §10.4)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("message", [
    "Lerato's balance is {f}.",                 # not a child on this account
    "Lerato’s balance is {f}.",                 # curly apostrophe
    "Thabo's balance is {f}.",                  # the other child of the family
    "The balance for Thabo is {f}.",            # the other child, no possessive
])
def test_a_fact_named_for_another_child_is_rejected(message):
    ctx, ledger = _turn(children=("Zaria", "Thabo"), balance=True)
    comp = _compose({"message": message.replace("{f}", _ph(ledger, "total_outstanding"))},
                    ctx, ledger)
    assert not comp.ok and composer.P_WRONG_CHILD in comp.codes
    assert comp.prose_check_failed


@pytest.mark.parametrize("message", [
    "Here's Zaria's balance: {f}.",
    "It's {f} for Zaria.",
    "Zaria's balance is {f}. Thabo's account is shown below.",   # other sentence, no fact
    "Today's balance for Zaria is {f}.",
])
def test_a_fact_named_for_its_own_child_passes(message):
    ctx, ledger = _turn(children=("Zaria", "Thabo"), balance=True)
    comp = _compose({"message": message.replace("{f}", _ph(ledger, "total_outstanding")),
                     "cards": ["balance:c1"]}, ctx, ledger)
    assert composer.P_WRONG_CHILD not in comp.codes, comp.codes
    assert comp.ok, comp.codes


def test_wrong_child_check_is_off_with_answer_modes_off():
    ctx, ledger = _turn(children=("Zaria", "Thabo"), balance=True)
    comp = _compose({"message": "Lerato's balance is " + _ph(ledger, "total_outstanding")},
                    ctx, ledger, answer_modes=False)
    assert composer.P_WRONG_CHILD not in comp.codes
