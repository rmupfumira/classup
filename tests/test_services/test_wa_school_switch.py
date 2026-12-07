"""School switching on WhatsApp: the deterministic matcher, the replies
and their WhatsApp limits, the menu row, the composer's one-bubble
clarification and the no-dead-end quick buttons (no database)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app.services import whatsapp_school_switch as sw
from app.services.whatsapp_menu_bot import ButtonReply, ListReply, TextReply, main_menu_reply

NAMES = ["Greenfield Primary School", "Baobab College"]


def _verdict(text: str, names=NAMES) -> str:
    intent = sw.classify(text, names)
    if intent is None:
        return "none"
    return f"named:{names[intent.target]}" if intent.named else intent.kind


# ---------------------------------------------------------------------------
# Matcher
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    # The staging screenshot.
    ("Switch", "ask"),
    ("There other school", "picker"),
    # Typos, extra words.
    ("switch", "ask"),
    ("change", "ask"),
    ("swtich", "ask"),
    ("i want to switch", "ask"),
    ("switch schools", "picker"),
    ("Switch schools please", "picker"),
    ("swich school", "picker"),
    ("chnage school", "picker"),
    ("other school", "picker"),
    ("other schol", "picker"),
    ("another school", "picker"),
    ("anothr school", "picker"),
    ("my other school", "picker"),
    ("go to my other school", "picker"),
    ("I want the other school", "picker"),
    ("switch to the other one", "picker"),
    ("how do I switch school", "picker"),
    # Afrikaans.
    ("wissel skool", "picker"),
    ("ander skool", "picker"),
    ("na my ander skool", "picker"),
    ("verander skool", "picker"),
    ("skuif na ander skool", "picker"),
    ("Wissel", "ask"),
    # School names (fuzzy).
    ("change to greenfield", "named:Greenfield Primary School"),
    ("greenfeild", "named:Greenfield Primary School"),
    ("Greenfield", "named:Greenfield Primary School"),
    ("verander na greenfield", "named:Greenfield Primary School"),
    ("go to baobab", "named:Baobab College"),
    ("switch to baobab college", "named:Baobab College"),
    ("change school to baobab", "named:Baobab College"),
    ("wissel na baobab", "named:Baobab College"),
    ("baobob", "named:Baobab College"),
])
def test_switch_requests(text, expected):
    assert _verdict(text) == expected


@pytest.mark.parametrize("text", [
    "can I change my child's class?",
    "switch off notifications",
    "switch on notifications",
    "what's the school fees",
    "school fees",
    "school",
    "my school",
    "which school",
    "which school is open",
    "Is there school tomorrow?",
    "change of address",
    "change my number",
    "change password",
    "I need to change the pickup time",
    "can we change the meeting",
    "my child changed school",
    "switch to english",
    "greenfield fees",
    "baobab and greenfield",
    "the other one",
    "other",
    "go",
    "move",
    "ok",
    "hi",
    "menu",
    "balance",
    "stop",
    "cancel",
    "start",
    "",
])
def test_real_questions_are_not_switches(text):
    assert sw.classify(text, NAMES) is None


def test_two_names_matching_equally_show_the_picker():
    names = ["Greenfield Primary", "Greenfield High"]
    assert _verdict("greenfield", names) == "picker"
    assert _verdict("greenfield high", names) == "named:Greenfield High"


def test_long_messages_never_match():
    assert sw.classify("please please please switch to the other school now ok thanks bye", NAMES) is None


def test_single_school_explicit_requests_only():
    assert sw.is_explicit_request("switch school")
    assert sw.is_explicit_request("other school")
    assert sw.is_explicit_request("wissel skool")
    assert not sw.is_explicit_request("switch")            # bare verb: the AI answers
    assert not sw.is_explicit_request("what's the school fees")
    assert not sw.is_explicit_request("can I change my child's class?")


@pytest.mark.parametrize("text, expected", [
    ("yes", True), ("Ja", True), ("yes please", True), ("ok", True),
    ("no", False), ("Nee", False), ("no thanks", False),
    ("cancel", None), ("stop", None), ("what?", None),
])
def test_yes_no(text, expected):
    assert sw.yes_no(text) is expected


def _options():
    return sw.build_options([(uuid.uuid4(), "Greenfield Primary School"),
                             (uuid.uuid4(), "Baobab College")], None)


def test_find_option():
    opts = _options()
    assert sw.find_option(opts, "Greenfeild").name == "Greenfield Primary School"
    assert sw.find_option(opts, "baobab").name == "Baobab College"
    assert sw.find_option(opts, "Sunnyside") is None
    assert sw.find_option(opts, None) is None


# ---------------------------------------------------------------------------
# Replies and WhatsApp limits
# ---------------------------------------------------------------------------

def _check_buttons(reply: ButtonReply) -> None:
    assert len(reply.buttons) <= 3
    assert all(len(b["title"]) <= 20 for b in reply.buttons)
    assert len(reply.body) <= 1024


def test_picker_respects_list_limits():
    opts = sw.build_options([(uuid.uuid4(), f"A very long school name number {i}")
                             for i in range(12)], None)
    reply = sw.picker_reply(opts)
    rows = reply.sections[0]["rows"]
    assert len(rows) == 10
    assert all(len(r["title"]) <= 24 for r in rows)
    assert all(r["id"].startswith("school:") for r in rows)


def test_ask_and_confirmation_replies():
    ask = sw.ask_reply("Greenfield Primary School")
    assert "Switch to another school?" in ask.body and "Greenfield Primary School" in ask.body
    assert [b["id"] for b in ask.buttons] == ["switch:yes", "switch:no"]
    _check_buttons(ask)
    done = sw.switched_reply("Baobab College")
    assert done.body == "You're talking about *Baobab College*. Tap *Switch school* anytime."
    assert [b["id"] for b in done.buttons] == ["menu:main", "menu:switch_school"]
    _check_buttons(done)
    single = sw.single_school_reply("Greenfield Primary School")
    assert single.body.startswith("Your number is only linked to *Greenfield Primary School*")
    _check_buttons(single)


@pytest.mark.parametrize("can_switch, contact, ids", [
    (False, False, ["menu:main"]),
    (True, False, ["menu:main", "menu:switch_school"]),
    (False, True, ["menu:main", "menu:contact"]),
    (True, True, ["menu:main", "menu:switch_school", "menu:contact"]),
])
def test_quick_buttons(can_switch, contact, ids):
    for locale in ("en", "af"):
        buttons = sw.quick_buttons(can_switch=can_switch, contact=contact, locale=locale)
        assert [b["id"] for b in buttons] == ids
        assert all(len(b["title"]) <= 20 for b in buttons)


def test_quick_buttons_fall_back_to_text_when_too_long():
    assert isinstance(sw.with_quick_buttons("x" * 1100, can_switch=True, contact=True), TextReply)
    assert isinstance(sw.with_quick_buttons("short", can_switch=True, contact=True), ButtonReply)


# ---------------------------------------------------------------------------
# Main menu
# ---------------------------------------------------------------------------

def _rows(menu: ListReply) -> list[dict]:
    return [r for s in menu.sections for r in s["rows"]]


def test_single_school_menu_is_unchanged():
    menu = main_menu_reply("Thandi", True)
    ids = [r["id"] for r in _rows(menu)]
    assert "menu:switch_school" not in ids and "menu:help" in ids
    assert "School:" not in menu.body
    one = sw.SchoolSession(sw.build_options([(uuid.uuid4(), "Greenfield")], None))
    assert main_menu_reply("Thandi", True, school=one) == menu


@pytest.mark.parametrize("contact", [True, False])
def test_multi_school_menu_has_the_switch_row_and_the_school(contact):
    a, b = uuid.uuid4(), uuid.uuid4()
    opts = sw.build_options([(a, "Greenfield Primary School"), (b, "Baobab College")], b)
    menu = main_menu_reply("Thandi", contact, school=sw.SchoolSession(opts))
    rows = _rows(menu)
    assert len(rows) <= 10
    assert all(len(r["title"]) <= 24 for r in rows)
    assert "menu:switch_school" in [r["id"] for r in rows]
    assert "School: *Baobab College*" in menu.body
    switched = main_menu_reply("Thandi", contact, school=sw.SchoolSession(opts, switched=True))
    assert "You're talking about *Baobab College*. Tap *Switch school* anytime." in switched.body


# ---------------------------------------------------------------------------
# Composer: one bubble per turn, quick buttons on dead ends
# ---------------------------------------------------------------------------

def _ctx(*, schools=()):
    from app.services.wa_bot.context import ChildRef, TurnContext, WindowState
    from app.services.whatsapp_bot import BotMode

    tenant = uuid.uuid4()
    now = datetime.now(UTC)
    return TurnContext(
        inbound_id=uuid.uuid4(), claim_id=uuid.uuid4(), claim_version=1, tenant_id=tenant,
        user_id=uuid.uuid4(), role="PARENT", locale="en", mode=BotMode.AI,
        features=frozenset({"billing"}),
        children=(ChildRef("c1", uuid.uuid4(), tenant, "Zaria"),
                  ChildRef("c2", uuid.uuid4(), tenant, "Thabo")),
        active_child=None, pending=None,
        window=WindowState(last_inbound_at=now, closes_at=now + timedelta(hours=24)),
        schools=schools,
    )


def _compose(raw, ctx, contact=True):
    from app.services.wa_bot import composer
    from app.services.wa_bot.capabilities.runtime import TurnLedger

    return composer.compose(raw, ctx, TurnLedger(), contact=contact)


def test_message_plus_free_text_question_is_one_reply():
    """The screenshot: prose that asks, plus the same question again."""
    comp = _compose({"message": "Sure — what would you like to switch to? I can help with "
                                "fees, attendance, reports and announcements.",
                     "needs_clarification": {"kind": "FREE_TEXT",
                                             "question": "What would you like to switch to?"}},
                    _ctx())
    assert comp.ok and comp.kind == "clarification"
    [reply] = comp.replies
    assert isinstance(reply, ButtonReply)
    # The prose already asks the question: it is not repeated.
    assert reply.body == ("Sure — what would you like to switch to? I can help with "
                          "fees, attendance, reports and announcements.")
    assert [b["id"] for b in reply.buttons] == ["menu:main", "menu:contact"]
    assert comp.clarification_text == reply.body


def test_different_question_is_appended_in_the_same_bubble():
    schools = sw.build_options([(uuid.uuid4(), "Greenfield"), (uuid.uuid4(), "Baobab")],
                               None)
    comp = _compose({"message": "Sorry, I'm not sure what you mean 🤔",
                     "needs_clarification": {"kind": "FREE_TEXT",
                                             "question": "Could you tell me a bit more?"}},
                    _ctx(schools=schools))
    [reply] = comp.replies
    assert reply.body == "Sorry, I'm not sure what you mean 🤔\n\nCould you tell me a bit more?"
    assert [b["id"] for b in reply.buttons] == ["menu:main", "menu:switch_school", "menu:contact"]


def test_child_choice_question_carries_the_message():
    comp = _compose({"message": "Happy to check.",
                     "needs_clarification": {"kind": "CHILD_CHOICE", "question": "Which child?",
                                             "options": ["c1", "c2"]}}, _ctx())
    [reply] = comp.replies
    assert reply.body == "Happy to check.\n\nWhich child?"
    assert [b["id"] for b in reply.buttons] == ["clarify:child:c1", "clarify:child:c2"]


@pytest.mark.parametrize("reason, contact_button", [
    ("OUT_OF_SCOPE", False), ("NOT_SUPPORTED", True), ("KNOWLEDGE_NOT_FOUND", True),
])
def test_no_answer_has_quick_buttons(reason, contact_button):
    schools = sw.build_options([(uuid.uuid4(), "Greenfield"), (uuid.uuid4(), "Baobab")],
                               None)
    comp = _compose({"no_answer": {"reason": reason}}, _ctx(schools=schools))
    [reply] = comp.replies
    ids = [b["id"] for b in reply.buttons]
    assert ids[:2] == ["menu:main", "menu:switch_school"]
    assert ("menu:contact" in ids) is contact_button
    single = _compose({"no_answer": {"reason": reason}}, _ctx(), contact=False).replies[0]
    assert [b["id"] for b in single.buttons] == ["menu:main"]


# ---------------------------------------------------------------------------
# AI backstop (v2 engine, fake model)
# ---------------------------------------------------------------------------

async def _run_ai(ctx, steps):
    from types import SimpleNamespace

    from app.services.wa_bot.capabilities.runtime import TurnLedger
    from app.services.wa_bot.engines import ai as ai_engine
    from tests import wa_fakes as wf

    llm = wf.FakeLLM(steps)
    cfg = SimpleNamespace(configured=True, model="fake", api_key="",
                          global_daily_model_call_cap=0, global_daily_token_cap=0,
                          max_conversation_turns=0)
    sender = ai_engine.AISender("Thandi", "Nkosi", "Greenfield", True)

    class _Adapter:
        def tool_definitions(self):
            return []

        async def call(self, name, tool_input):
            return {"ok": False, "error": "NOT_ALLOWED"}

    engine = ai_engine.AIEngine(ctx, sender, None, TurnLedger(), cfg=cfg, llm=llm,
                                adapter_factory=lambda e: _Adapter())
    return await engine.evaluate("whatever"), llm


async def test_ai_gets_schools_and_the_tool_only_with_several_schools():
    from tests import wa_fakes as wf

    a, b = uuid.uuid4(), uuid.uuid4()
    schools = sw.build_options([(a, "Greenfield Primary"), (b, "Baobab College")], a)
    run, llm = await _run_ai(_ctx(schools=schools),
                             [wf.llm_result(wf.tool_use("switch_school", {"school": "baobab"}))])
    system = llm.requests[0]["system_blocks"][0]
    assert "Baobab College" in system and "switch_school" in system
    assert "switch_school" in [t["name"] for t in llm.requests[0]["tools"]]
    assert run.switch_to.user_id == b and run.reason == "SWITCH_SCHOOL"
    [reply] = run.replies
    assert "Baobab College" in reply.body
    assert str(b) not in system and str(a) not in system   # ids never reach the model

    _, llm1 = await _run_ai(_ctx(), [wf.respond(message="Hello!")])
    assert "switch_school" not in [t["name"] for t in llm1.requests[0]["tools"]]
    assert "SCHOOLS:" not in llm1.requests[0]["system_blocks"][0]


async def test_ai_switch_without_a_known_name_shows_the_picker():
    from tests import wa_fakes as wf

    schools = sw.build_options([(uuid.uuid4(), "Greenfield"), (uuid.uuid4(), "Baobab")], None)
    run, _ = await _run_ai(_ctx(schools=schools),
                           [wf.llm_result(wf.tool_use("switch_school", {}))])
    assert run.switch_to is None
    [reply] = run.replies
    assert isinstance(reply, ListReply)
    assert {r["title"] for r in reply.sections[0]["rows"]} == {"Greenfield", "Baobab"}


def test_prompt_version_bumped():
    from app.services.wa_bot.engines.ai import PROMPT_VERSION

    assert PROMPT_VERSION == "wa-v2.4"
