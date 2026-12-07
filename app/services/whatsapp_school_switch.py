"""Switching school on WhatsApp (one number, a parent at several schools).

A parent's number can be verified for parent accounts at more than one
school (``whatsapp_identity.resolve_sender``). This module holds the
pieces both bot pipelines share:

- ``classify`` — a deterministic, forgiving matcher (no LLM) for "I want
  the other school": typos, extra words, Afrikaans, and one of the
  parent's school names (fuzzy). It only ever looks at the whole message
  and refuses anything with a word outside its small vocabulary, so real
  questions ("can I change my child's class?", "switch off
  notifications", "what's the school fees") never trigger it.
- ``SchoolOption`` — one of the parent's verified accounts, as the menus,
  the AI engine and the picker see it. Built only from the accounts
  verified for the sending number (``is_verified_for``), never from any
  other parent.
- the replies (picker, "Switch to another school?" question, confirmation,
  "only linked to one school") and the quick buttons used to avoid dead
  ends.

Nothing here reads the database or sends anything.
"""

from __future__ import annotations

import difflib
import re
import unicodedata
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

# ---------------------------------------------------------------------------
# Interactive ids
# ---------------------------------------------------------------------------

PICK_PREFIX: Final = "school:"              # picker row: school:<user id>
SWITCH_MENU_ID: Final = "menu:switch_school"  # main-menu row / quick button
SWITCH_YES_ID: Final = "switch:yes"
SWITCH_NO_ID: Final = "switch:no"
MAIN_MENU_ID: Final = "menu:main"
CONTACT_ID: Final = "menu:contact"

# WhatsApp limits (interactive messages).
LIST_ROW_TITLE_MAX: Final = 24
LIST_ROWS_MAX: Final = 10
BUTTONS_MAX: Final = 3
BUTTON_TITLE_MAX: Final = 20
INTERACTIVE_BODY_MAX: Final = 1024
SCHOOL_NAME_MAX: Final = 60

# How long the "Switch to another school?" question waits for Yes / No.
ASK_TTL_SECONDS: Final = 10 * 60

# ---------------------------------------------------------------------------
# Copy (English UI; the quick-button titles also exist in Afrikaans because
# the v2 composer already localises its fixed texts)
# ---------------------------------------------------------------------------

PICKER_BODY: Final = (
    "This number is linked to more than one school. "
    "Which school is this about?"
)
PICKER_BUTTON: Final = "Choose school"
ASK_TEXT: Final = "You're talking about *{school}*.\n\nSwitch to another school?"
SWITCHED_LINE: Final = "You're talking about *{school}*. Tap *Switch school* anytime."
CURRENT_LINE: Final = "School: *{school}*"
SINGLE_SCHOOL_TEXT: Final = (
    "Your number is only linked to *{school}*, so there's no other school to switch to."
)
MENU_SWITCH_ROW: Final = {"id": SWITCH_MENU_ID, "title": "🔁 Switch school",
                          "description": "Use another school on this number"}

QUICK_TITLES: Final[dict[str, dict[str, str]]] = {
    "menu": {"en": "Main menu", "af": "Hoofkieslys"},
    "switch": {"en": "Switch school", "af": "Wissel skool"},
    "contact": {"en": "Contact the school", "af": "Kontak die skool"},
    "yes": {"en": "Yes", "af": "Ja"},
    "no": {"en": "No", "af": "Nee"},
}


def _title(key: str, locale: str | None) -> str:
    texts = QUICK_TITLES[key]
    return texts.get((locale or "en")[:2].lower(), texts["en"])


def short_name(name: str | None) -> str:
    """A school name safe for message bodies (one line, at most 60 chars)."""
    clean = " ".join(str(name or "").split()) or "your school"
    return clean[:SCHOOL_NAME_MAX]


# ---------------------------------------------------------------------------
# The parent's schools
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class SchoolOption:
    """One verified parent account on this number. ``ref`` (``s1``,
    ``s2``…) is what the AI sees; ``user_id`` never leaves the app."""

    ref: str
    user_id: uuid.UUID
    name: str
    current: bool = False


def build_options(accounts: Sequence[tuple[uuid.UUID, str]],
                  current_user_id: uuid.UUID | None) -> tuple[SchoolOption, ...]:
    """``accounts``: (user id, school name) of the verified parent
    accounts on the number, in picker order."""
    return tuple(
        SchoolOption(ref=f"s{i + 1}", user_id=uid, name=short_name(name),
                     current=uid == current_user_id)
        for i, (uid, name) in enumerate(accounts)
    )


def current_option(options: Sequence[SchoolOption]) -> SchoolOption | None:
    return next((o for o in options if o.current), None)


@dataclass(frozen=True, slots=True)
class SchoolSession:
    """What the bot knows about the parent's schools this turn.

    ``options``: every verified account on the number (empty or one for a
    single-school parent). ``switched``: this turn just picked / switched
    school (the menu then shows the confirmation line)."""

    options: tuple[SchoolOption, ...] = ()
    switched: bool = False
    from_phone: str | None = None

    @property
    def multi(self) -> bool:
        return len(self.options) > 1

    @property
    def current(self) -> SchoolOption | None:
        return current_option(self.options)


# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------

def normalise(text: str | None) -> list[str]:
    """Lower-case ASCII tokens: accents dropped ("hoërskool" →
    "hoerskool"), apostrophes removed ("child's" → "childs"), any other
    punctuation is a separator."""
    folded = unicodedata.normalize("NFKD", str(text or ""))
    folded = "".join(ch for ch in folded if not unicodedata.combining(ch)).lower()
    folded = re.sub(r"['’`]", "", folded)
    folded = re.sub(r"[^a-z0-9]+", " ", folded)
    return folded.split()


def _ratio(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, a, b).ratio()


def _fuzzy(token: str, word: str, *, threshold: float = 0.8) -> bool:
    """Same word, or a likely typo of it: at least 4 letters, same first
    letter and a similarity ratio of at least ``threshold``."""
    if token == word:
        return True
    if len(token) < 4 or len(word) < 4 or token[0] != word[0]:
        return False
    return _ratio(token, word) >= threshold


# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------

# Verbs that mean "switch" on their own (a bare one asks Yes / No).
_SWITCH_VERBS: Final = ("switch", "change", "wissel", "verander", "swap", "ruil")
# Verbs that only count together with a school word, another-school word
# or a school name ("go to Greenfield", "move to my other school").
_MOVE_VERBS: Final = ("go", "move", "skuif", "gaan", "use")
_SCHOOL_WORDS: Final = ("school", "schools", "skool", "skole")
_OTHER_WORDS: Final = ("other", "another", "different", "ander", "andere", "tother", "nother")
# Words that may surround a switch request without changing its meaning.
_FILLER: Final = frozenset({
    "a", "an", "the", "to", "my", "me", "i", "im", "id", "we", "us", "please", "pls", "plz",
    "want", "wanna", "would", "like", "can", "could", "lets", "let", "now", "for", "of", "too",
    "there", "their", "theres", "thе", "da", "tha", "teh", "one", "kids", "kid", "childs",
    "ok", "okay", "hi", "hey", "hello", "need", "just", "again", "back", "over", "instead",
    "please", "thanks", "thank", "you", "try", "into", "on", "in", "at", "with", "this",
    "chat", "and", "so", "then", "yes", "how", "do", "i", "get",
    # Afrikaans
    "na", "die", "my", "ek", "wil", "asb", "asseblief", "n", "graag", "nou", "tog", "toe",
    "jy", "kan", "ons", "dankie", "weer", "terug", "eerder", "met", "vir", "en", "in", "op",
})
# Words that look like a switch word to the fuzzy match but are not one.
_NOT_SWITCH: Final = frozenset({
    "which", "witch", "stitch", "twitch", "swith", "chance", "charge", "changed", "charged",
    "cool", "skoal", "schedule", "scholar", "scholarship", "others", "mother", "brother",
    "goes", "moved", "movie", "used", "user",
})
# Words that never belong to a school name for matching ("Greenfield
# Primary School" is matched on "greenfield").
_GENERIC_NAME_WORDS: Final = frozenset({
    "school", "schools", "skool", "primary", "prep", "preparatory", "high", "secondary",
    "college", "academy", "the", "of", "st", "saint", "junior", "senior", "kindergarten",
    "preschool", "pre", "creche", "daycare", "day", "care", "nursery", "laerskool",
    "hoerskool", "and", "en", "die", "international", "private", "public", "centre",
    "center", "learning", "early", "childhood", "development", "ecd", "group",
})


def _is_one_of(token: str, words: Sequence[str]) -> bool:
    if token in _NOT_SWITCH:
        return False
    return any(_fuzzy(token, w) for w in words)


def _is_switch_verb(token: str) -> bool:
    return _is_one_of(token, _SWITCH_VERBS)


def _is_move_verb(token: str) -> bool:
    return token in _MOVE_VERBS


def _is_school_word(token: str) -> bool:
    # "skool"/"skole" are short: exact, or a typo of the English word.
    return token in _SCHOOL_WORDS or _is_one_of(token, ("school", "schools"))


def _is_other_word(token: str) -> bool:
    return _is_one_of(token, _OTHER_WORDS)


# ---------------------------------------------------------------------------
# School names
# ---------------------------------------------------------------------------

def name_tokens(name: str) -> list[str]:
    """The distinctive words of a school name (generic words dropped; the
    whole name when nothing distinctive is left)."""
    tokens = normalise(name)
    distinct = [t for t in tokens if t not in _GENERIC_NAME_WORDS]
    return distinct or tokens


def _token_matches_name_word(token: str, word: str) -> bool:
    if token == word:
        return True
    # Fuzzy only for longer words: "greenfeild" ~ "greenfield", never "oak" ~ "oaks".
    if len(word) < 5 or len(token) < 5:
        return False
    return token[0] == word[0] and _ratio(token, word) >= 0.8


def match_school(tokens: Sequence[str], name: str) -> tuple[float, set[int]]:
    """How well ``tokens`` name ``name``: (score, indexes of the tokens that
    are the name). Score 0 means not named. The first distinctive word is
    enough ("greenfield" names "Greenfield Christian Academy"); a name
    written as one word also counts ("greenfield" for "Green Field")."""
    words = name_tokens(name)
    if not words:
        return 0.0, set()
    used: set[int] = set()
    hits = 0
    for word in words:
        for i, tok in enumerate(tokens):
            if i not in used and _token_matches_name_word(tok, word):
                used.add(i)
                hits += 1
                break
    joined = "".join(words)
    if len(words) > 1 and hits < len(words):
        for i, tok in enumerate(tokens):
            if _token_matches_name_word(tok, joined):
                return 1.0, {i}
            if i + 1 < len(tokens) and _token_matches_name_word(tok + tokens[i + 1], joined):
                return 1.0, {i, i + 1}
    first_hit = any(_token_matches_name_word(tokens[i], words[0]) for i in used)
    if hits == len(words):
        # Also absorb the generic words of the name ("greenfield primary").
        generic = set(normalise(name)) - set(words)
        used |= {i for i, tok in enumerate(tokens) if tok in generic}
        return 1.0, used
    if first_hit:
        generic = set(normalise(name)) - set(words)
        used |= {i for i, tok in enumerate(tokens) if tok in generic}
        return hits / len(words), used
    return 0.0, set()


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------

NAMED: Final = "named"     # switch straight to ``target``
PICKER: Final = "picker"   # show the school picker
ASK: Final = "ask"         # bare "switch" / "change": ask Yes / No first

MAX_TOKENS: Final = 10

# The exact phrases the first version accepted; they always show the picker.
LEGACY_PHRASES: Final = frozenset({"switch school", "change school", "other school"})


@dataclass(frozen=True, slots=True)
class SwitchIntent:
    kind: str
    target: int | None = None    # index into the names passed to ``classify``

    @property
    def named(self) -> bool:
        return self.kind == NAMED


def is_legacy_phrase(text: str | None) -> bool:
    return " ".join(normalise(text)) in LEGACY_PHRASES


def classify(text: str | None, school_names: Sequence[str] = ()) -> SwitchIntent | None:
    """Is the whole message a request to switch school? (module docstring)

    - names one of ``school_names`` and every other word is switch
      vocabulary or filler → ``NAMED`` (``target`` = index; two names
      matching equally well → ``PICKER``);
    - a school word / "other school" word with a switch verb, or "other"
      with a school word → ``PICKER``;
    - only a switch verb ("switch", "change", "wissel") → ``ASK``;
    - anything else → None (the bot answers as usual)."""
    tokens = normalise(text)
    if not tokens or len(tokens) > MAX_TOKENS:
        return None

    # Ranked by match score, then by how many words of the message the
    # name covers ("greenfield high" prefers Greenfield High over
    # Greenfield Primary).
    best: tuple[tuple[float, int], int, set[int]] | None = None
    tie = False
    for idx, name in enumerate(school_names):
        score, used = match_school(tokens, name)
        if score <= 0:
            continue
        rank = (score, len(used))
        if best is None or rank > best[0]:
            best, tie = (rank, idx, used), False
        elif rank == best[0]:
            tie = True
    rest_idx = set(range(len(tokens))) - (best[2] if best else set())
    rest = [tokens[i] for i in sorted(rest_idx)]

    verb = school = other = move = False
    for tok in rest:
        if tok in _FILLER:
            continue
        if _is_school_word(tok):
            school = True
        elif _is_other_word(tok):
            other = True
        elif _is_switch_verb(tok):
            verb = True
        elif _is_move_verb(tok):
            move = True
        else:
            return None   # a word outside the vocabulary: a real question

    if best is not None:
        if tie:
            return SwitchIntent(PICKER)
        return SwitchIntent(NAMED, target=best[1])
    if (other and (school or verb or move)) or (school and (verb or move)):
        return SwitchIntent(PICKER)
    if verb and not move:
        return SwitchIntent(ASK)
    return None


def is_explicit_request(text: str | None) -> bool:
    """A clear "switch school" request with no school named (what a
    single-school parent gets the "only linked to" reply for)."""
    intent = classify(text)
    return intent is not None and intent.kind == PICKER


_YES: Final = frozenset({"yes", "y", "yep", "yeah", "ya", "yes please", "ja", "ja asseblief",
                         "ok", "okay", "sure", "switch"})
# Never "cancel" / "stop": those are STOP keywords and must stay that.
_NO: Final = frozenset({"no", "n", "nope", "nah", "no thanks", "nee", "nee dankie", "stay"})


def yes_no(text: str | None) -> bool | None:
    """The answer to "Switch to another school?" typed instead of tapped."""
    said = " ".join(normalise(text))
    if said in _YES:
        return True
    if said in _NO:
        return False
    return None


def find_option(options: Sequence[SchoolOption], school: str | None) -> SchoolOption | None:
    """The one option ``school`` names (fuzzy), else None (none or several)."""
    if not school or not options:
        return None
    tokens = normalise(school)
    scored = [(match_school(tokens, o.name)[0], o) for o in options]
    scored = [(s, o) for s, o in scored if s > 0]
    if not scored:
        return None
    top = max(s for s, _ in scored)
    winners = [o for s, o in scored if s == top]
    return winners[0] if len(winners) == 1 else None


# ---------------------------------------------------------------------------
# Replies (built lazily: whatsapp_menu_bot imports the bot tools)
# ---------------------------------------------------------------------------

def picker_reply(options: Sequence[SchoolOption]):
    from app.services.whatsapp_menu_bot import ListReply

    rows = [
        {"id": f"{PICK_PREFIX}{o.user_id}", "title": (o.name or "School")[:LIST_ROW_TITLE_MAX]}
        for o in options[:LIST_ROWS_MAX]
    ]
    return ListReply(body=PICKER_BODY, button_text=PICKER_BUTTON,
                     sections=[{"title": "Schools", "rows": rows}])


def ask_reply(current_name: str):
    from app.services.whatsapp_menu_bot import ButtonReply

    return ButtonReply(body=ASK_TEXT.format(school=short_name(current_name)), buttons=[
        {"id": SWITCH_YES_ID, "title": _title("yes", "en")},
        {"id": SWITCH_NO_ID, "title": _title("no", "en")},
    ])


def single_school_reply(school_name: str | None, locale: str | None = "en"):
    from app.services.whatsapp_menu_bot import ButtonReply

    return ButtonReply(body=SINGLE_SCHOOL_TEXT.format(school=short_name(school_name)),
                       buttons=[{"id": MAIN_MENU_ID, "title": _title("menu", locale)}])


def switched_reply(school_name: str, locale: str | None = "en"):
    """Confirmation after the AI switched school (the next tap opens that
    school's menu)."""
    from app.services.whatsapp_menu_bot import ButtonReply

    return ButtonReply(body=SWITCHED_LINE.format(school=short_name(school_name)), buttons=[
        {"id": MAIN_MENU_ID, "title": _title("menu", locale)},
        {"id": SWITCH_MENU_ID, "title": _title("switch", locale)},
    ])


def quick_buttons(*, can_switch: bool, contact: bool, locale: str | None = "en",
                  ) -> list[dict[str, str]]:
    """Main menu, Switch school (several schools only), Contact the school
    (when the school has it on): at most 3 buttons, titles ≤ 20 chars."""
    buttons = [{"id": MAIN_MENU_ID, "title": _title("menu", locale)}]
    if can_switch:
        buttons.append({"id": SWITCH_MENU_ID, "title": _title("switch", locale)})
    if contact:
        buttons.append({"id": CONTACT_ID, "title": _title("contact", locale)})
    return [{"id": b["id"], "title": b["title"][:BUTTON_TITLE_MAX]} for b in buttons[:BUTTONS_MAX]]


def with_quick_buttons(body: str, *, can_switch: bool, contact: bool, locale: str | None = "en"):
    """``body`` with the quick buttons; plain text when it is too long for
    an interactive message (never split into two bubbles)."""
    from app.services.whatsapp_menu_bot import ButtonReply, TextReply

    if not body or len(body) > INTERACTIVE_BODY_MAX:
        return TextReply(body=body)
    return ButtonReply(body=body, buttons=quick_buttons(can_switch=can_switch, contact=contact,
                                                        locale=locale))


# ---------------------------------------------------------------------------
# AI backstop (v2 engine and the legacy AI bot)
# ---------------------------------------------------------------------------

AI_TOOL_NAME: Final = "switch_school"


def ai_tool_definition() -> dict:
    """The model-facing ``switch_school`` tool (offered only to a parent
    with several schools on the number)."""
    return {
        "name": AI_TOOL_NAME,
        "description": (
            "Switch this WhatsApp chat to another of the parent's schools (listed in the "
            "system prompt). Call it, and nothing else, when the parent wants another "
            "school or asks about a child or anything at another school. Pass `school` "
            "as the parent wrote it; leave it out when they did not name one (they then "
            "get a list to choose from)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "school": {"type": "string", "maxLength": 120,
                           "description": "The school's name as the parent wrote it."},
            },
            "required": [],
            "additionalProperties": False,
        },
    }


def ai_prompt_section(options: Sequence[SchoolOption], escape) -> str:
    """The SCHOOLS block of the system prompt (stable per parent: the
    same schools, the same current one). ``escape`` makes a DB string
    safe for the prompt."""
    lines = [
        f"• {escape(o.name, max_len=SCHOOL_NAME_MAX)}" + (" (this chat, current)" if o.current else "")
        for o in options
    ]
    return (
        "SCHOOLS: this WhatsApp number is linked to the parent's accounts at several "
        "schools:\n" + "\n".join(lines) + "\n"
        "• You only see the current school's children and data.\n"
        "• When the parent wants another school, or asks about a child or anything at "
        "another school, call switch_school (with the school's name if they gave one). "
        "Never read 'switch', 'change' or 'other' as switching topic: when they say only "
        "that, call switch_school without a name.\n\n"
    )


def ai_switch(options: Sequence[SchoolOption], school: str | None,
              ) -> tuple[SchoolOption | None, object]:
    """What the ``switch_school`` tool does: (the school switched to, the
    reply). Named and unambiguous → that school and the confirmation;
    missing, unknown or ambiguous → None and the picker."""
    target = find_option(options, school)
    if target is None:
        return None, picker_reply(options)
    return target, switched_reply(target.name)


def menu_school_line(school: SchoolSession | None) -> str | None:
    """The line the main menu shows a several-school parent."""
    if school is None or not school.multi or school.current is None:
        return None
    template = SWITCHED_LINE if school.switched else CURRENT_LINE
    return template.format(school=school.current.name)
