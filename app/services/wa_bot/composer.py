"""The composer (design §10.3–10.5): turns the model's ``respond`` call
into reply parts, or rejects it.

Guarantee (§10.4): every value, date, invoice reference and status the
parent sees comes from a typed fact or a card built from this turn's
capability results.

1. ``{fN}`` placeholders must name a fact from this turn for a child in
   the context; the app substitutes the fact's ``display``.
2. Card and deliverable references must exist and belong to the
   context's children.
3. The model never supplies a value; cards render deterministically.
4. Rejected → one regeneration (the AI engine) → ``fallback``: a neutral
   intro plus the cards of every READ result this turn (else the caller
   answers from MENU).
5. ``needs_clarification`` → buttons; ``no_answer`` → fixed translated
   text with a Contact-the-school button where relevant.

Defence in depth (§10.5, not relied on): a lexical check of the prose
outside placeholders for amounts, currency, dates, invoice numbers,
multi-digit numbers and a status lexicon in English and Afrikaans.

Answer modes and the citation rule (design §10.5, P1; ``WA_ANSWER_MODES``,
default on — off restores the rules above exactly). The mode is derived
from what the turn used (``answer_use``):

- ``DATA``: a READ / DELIVERABLE capability returned data (and no
  knowledge hit was used), or the reply references data. Framing prose
  ≤ ``DATA_PROSE_MAX`` characters outside placeholders, the strict prose
  check (status *implications* such as "all sorted", "up to date" on top
  of the lexicon), and the card of every data result the message
  references (appended by the app when the model left it out). A data
  turn that shows no data at all is rejected.
- ``KNOWLEDGE``: a knowledge hit was used (a referenced excerpt or
  citation fact; or, when the reply references nothing else, the last
  search's top hit). Summary ≤ ``KNOWLEDGE_PROSE_MAX``; every hit used is
  shown with its app-rendered excerpt (original language, labelled for a
  cross-language hit) and citation: whatever the model left out, the app
  appends. If the top two hits of a search come from different documents
  and the second scores at least ``CLOSE_SCORE_RATIO`` of the first
  (design §10.7), both are shown.
- ``MIXED``: both; prose ≤ ``DATA_PROSE_MAX + KNOWLEDGE_PROSE_MAX`` with
  the strict check; cards and excerpts follow the message in the order
  the message mentions them (data first unless a knowledge placeholder
  comes first).
- ``CONVERSATIONAL``: no facts used; ≤ ``CONVERSATIONAL_PROSE_MAX`` with
  the prose check.
- ``NO_ANSWER``: the fixed text only.

Violations go through the same path as every other rejection: one
regeneration with fixed problem codes, then the deterministic fallback
(which shows the cards and, with modes on, the top knowledge excerpt and
citation).
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.services.wa_bot import cards
from app.services.wa_bot.capabilities.runtime import TurnLedger
from app.services.wa_bot.context import TurnContext
from app.services.wa_bot.facts import PLACEHOLDER_RE, Fact, FactKind
from app.services.whatsapp_menu_bot import (
    ButtonReply,
    DocumentReply,
    ImageReply,
    ListReply,
    MenuResponse,
    TextReply,
)

WA_TEXT_MAX: Final = 4000
BUTTON_TITLE_MAX: Final = 20
LIST_TITLE_MAX: Final = 24
MAX_BUTTONS: Final = 3
CLARIFY_PREFIX: Final = "clarify:"
CONTACT_BUTTON_ID: Final = "menu:contact"


# ---------------------------------------------------------------------------
# respond input
# ---------------------------------------------------------------------------

class Clarification(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["CHILD_CHOICE", "INVOICE_CHOICE", "FREE_TEXT"]
    question: str = Field(min_length=1, max_length=400)
    options: list[str] = Field(default_factory=list, max_length=10)


class NoAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Literal["NOT_SUPPORTED", "NO_DATA", "OUT_OF_SCOPE", "KNOWLEDGE_NOT_FOUND"]


class RespondInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str = Field(default="", max_length=1500)
    cards: list[str] = Field(default_factory=list, max_length=8)
    deliverables: list[str] = Field(default_factory=list, max_length=12)
    needs_clarification: Clarification | None = None
    no_answer: NoAnswer | None = None


RESPOND_TOOL_NAME: Final = "respond"


def respond_tool_definition() -> dict[str, Any]:
    """The model-facing ``respond`` tool (always the last call of a turn)."""
    return {
        "name": RESPOND_TOOL_NAME,
        "description": (
            "Give your final answer to the parent. Call this exactly once, last. "
            "`message`: short WhatsApp prose in the parent's language. Write every "
            "amount, date, invoice number, status, count and name from a tool ONLY as "
            "its fact placeholder, e.g. {f3} — never type the value. `cards`: card "
            "ids returned by tools this turn (they show the full details). "
            "`deliverables`: ids of PDFs/photos prepared this turn. "
            "`needs_clarification`: ask the parent to choose (CHILD_CHOICE options "
            "are child handles like c1; INVOICE_CHOICE options are fact ids of "
            "invoice numbers). `no_answer`: when you cannot answer."
        ),
        "input_schema": RespondInput.model_json_schema(),
    }


# ---------------------------------------------------------------------------
# Lexical prose check (defence in depth)
# ---------------------------------------------------------------------------

_MONTHS = (r"jan(uary|uarie)?|feb(ruary|ruarie)?|mar(ch)?|mrt|maart|apr(il)?|may|mei|"
           r"june?|junie|july?|julie|aug(ustus|ust)?|sep(t|tember)?|oct(ober)?|okt(ober)?|"
           r"nov(ember)?|dec(ember)?|des(ember)?")
_ORDINALS = (
    r"first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|eleventh|twelfth|"
    r"thirteenth|fourteenth|fifteenth|sixteenth|seventeenth|eighteenth|nineteenth|"
    r"twentieth|thirtieth|(?:twenty|thirty)[- ]?(?:first|second|third|fourth|fifth|sixth|"
    r"seventh|eighth|ninth)|"
    r"eerste|tweede|derde|vierde|vyfde|sesde|sewende|agtste|negende|tiende|elfde|"
    r"twaalfde|dertiende|veertiende|vyftiende|sestiende|sewentiende|agtiende|"
    r"negentiende|twintigste|dertigste|"
    r"(?:een|twee|drie|vier|vyf|ses|sewe|agt|nege)[- ]?en[- ]?(?:twintigste|dertigste)"
)
_PROSE_PATTERNS: Final = (
    ("currency", re.compile(r"[$€£¥₹]|\b(ZAR|USD|ZWL|ZWG|ZiG|BWP|EUR|GBP)\b|\bR\s?\d", re.I)),
    # Amounts written out in words: "fifteen hundred rand", "nil".
    ("currency_word", re.compile(
        r"\b(rands?|dollars?|cents?|pula|euros?|pounds?|zero|nil|nul|"
        r"hundred|thousand|million|honderd|duisend|miljoen)\b", re.I)),
    # Dates written out in words: "the fifth of March", "Maart die vyfde".
    ("date_word", re.compile(
        rf"\b(?:{_ORDINALS})\s+(?:of\s+|van\s+)?(?:{_MONTHS})\b"
        rf"|\b(?:{_MONTHS})\s+(?:the\s+|die\s+)?(?:{_ORDINALS})\b", re.I)),
    ("amount", re.compile(r"\d+[.,]\d{2}\b|\d{1,3}(?:[ ,]\d{3})+")),
    ("date", re.compile(
        r"\b\d{1,2}[/.-]\d{1,2}(?:[/.-]\d{2,4})?\b|\b\d{4}-\d{2}-\d{2}\b"
        rf"|\b\d{{1,2}}(?:st|nd|rd|th|ste|de)?\s+(?:{_MONTHS})\b"
        rf"|\b(?:{_MONTHS})\s+\d{{1,2}}\b", re.I)),
    ("invoice_ref", re.compile(r"\bINV[-\s]?\d|\b[A-Z]{2,5}-\d{2,4}-\d+", re.I)),
    ("number", re.compile(r"\d{2,}")),
)
STATUS_LEXICON: Final[dict[str, tuple[str, ...]]] = {
    "en": ("paid", "unpaid", "overdue", "owing", "owe", "owes", "owed", "outstanding", "arrears",
           "absent", "present", "late", "excused", "in credit", "settled", "paid up",
           "fully paid"),
    "af": ("betaal", "betaalde", "onbetaal", "onbetaalde", "agterstallig", "uitstaande",
           "afwesig", "teenwoordig", "laat", "verskoon", "skuld", "vereffen", "in krediet"),
}
_STATUS_RE: Final = re.compile(
    r"\b(" + "|".join(sorted({re.escape(w) for ws in STATUS_LEXICON.values() for w in ws},
                             key=len, reverse=True)) + r")\b",
    re.I,
)


def prose_violations(text: str) -> list[str]:
    """Kinds of value-like content in ``text`` outside ``{fN}`` placeholders
    (both languages are checked: parents mix them)."""
    prose = PLACEHOLDER_RE.sub(" ", text or "")
    found = [kind for kind, rx in _PROSE_PATTERNS if rx.search(prose)]
    if _STATUS_RE.search(prose):
        found.append("status_word")
    return found


# Strict check (answer mode DATA / MIXED): phrases that imply a status
# without a lexicon word ("you're all sorted" next to an overdue card,
# design §10.4 "not guaranteed"). Only applied when the turn read data.
STATUS_IMPLICATIONS: Final[dict[str, tuple[str, ...]]] = {
    "en": (
        r"all (?:sorted|settled|clear|good|done|fine|ok(?:ay)?)", r"sorted", r"up[- ]to[- ]date",
        r"nothing (?:to pay|owing|due|outstanding|left)", r"no (?:balance|fees?|money|amount|"
        r"payments?) (?:is |are )?(?:due|owing|outstanding|left)",
        r"(?:good|great|bad) news", r"in good standing", r"behind", r"on track",
        r"perfect attendance", r"never (?:missed|absent|late)", r"missed", r"cleared",
        r"well done", r"congratulations", r"(?:don't|do not|no need to) worry", r"no worries",
        r"every (?:single )?day", r"in arrears", r"(?:fully|completely) covered",
    ),
    "af": (
        r"alles (?:is )?(?:in orde|reg|betaal|klaar)", r"op datum", r"niks (?:verskuldig|uitstaande|"
        r"te betaal|oor)", r"(?:goeie|slegte) nuus", r"agter", r"op koers",
        r"moenie bekommer", r"geen (?:skuld|saldo)", r"goed gedoen", r"geluk",
        r"elke dag", r"gemis",
    ),
}
_IMPLICATION_RE: Final = re.compile(
    r"\b(?:" + "|".join(p for ps in STATUS_IMPLICATIONS.values() for p in ps) + r")\b", re.I,
)


def status_implications(text: str) -> bool:
    """True when the prose outside placeholders implies a status (strict
    check; both languages)."""
    return bool(_IMPLICATION_RE.search(PLACEHOLDER_RE.sub(" ", text or "")))


def prose_length(text: str) -> int:
    """Characters of prose outside ``{fN}`` placeholders, whitespace
    collapsed: the framing / summary the model wrote itself."""
    return len(" ".join(PLACEHOLDER_RE.sub(" ", text or "").split()))


# ---------------------------------------------------------------------------
# Fixed texts
# ---------------------------------------------------------------------------

_FIXED: Final[dict[str, dict[str, str]]] = {
    "NOT_SUPPORTED": {
        "en": ("I can't help with that here yet. You can ask about fees, attendance, "
               "reports, your child's teacher, announcements or school events."),
        "af": ("Ek kan nog nie hier daarmee help nie. Jy kan vra oor skoolgeld, bywoning, "
               "verslae, jou kind se onderwyser, aankondigings of skoolgeleenthede."),
    },
    "NO_DATA": {
        "en": "The school hasn't recorded anything for that yet.",
        "af": "Die skool het nog niks daarvoor aangeteken nie.",
    },
    "OUT_OF_SCOPE": {
        "en": ("I can help with school questions about your children — try asking about "
               "attendance, balances, reports, or announcements."),
        "af": ("Ek kan help met skoolvrae oor jou kinders — vra gerus oor bywoning, "
               "saldo's, verslae of aankondigings."),
    },
    "KNOWLEDGE_NOT_FOUND": {
        "en": "I couldn't find that in the school's information. The school office can help.",
        "af": "Ek kon dit nie in die skool se inligting kry nie. Die skoolkantoor kan help.",
    },
    "fallback_intro": {
        "en": "Here's what I found:",
        "af": "Hier is wat ek gekry het:",
    },
    "contact_button": {"en": "Contact the school", "af": "Kontak die skool"},
    # Label over the original-language excerpt of a cross-language hit.
    "original_excerpt_en": {"en": "From the school's English document:",
                            "af": "Uit die skool se Engelse dokument:"},
    "original_excerpt_af": {"en": "From the school's Afrikaans document:",
                            "af": "Uit die skool se Afrikaanse dokument:"},
}
_CONTACT_RELEVANT: Final = frozenset({"NOT_SUPPORTED", "NO_DATA", "KNOWLEDGE_NOT_FOUND"})


def fixed_text(key: str, locale: str) -> str:
    return _FIXED[key][cards.norm_locale(locale)]


# ---------------------------------------------------------------------------
# Composition
# ---------------------------------------------------------------------------

# Problem codes: fixed strings, safe to log. ``problems`` (the details
# the model is told) can hold model-supplied text and must never be logged.
P_BAD_SCHEMA: Final = "BAD_SCHEMA"
P_UNKNOWN_FACT: Final = "UNKNOWN_FACT"
P_FOREIGN_FACT: Final = "FOREIGN_FACT"
P_NO_DATA_FACT: Final = "NO_DATA_FACT"
P_BAD_BRACES: Final = "BAD_BRACES"
P_UNKNOWN_CARD: Final = "UNKNOWN_CARD"
P_UNKNOWN_DELIVERABLE: Final = "UNKNOWN_DELIVERABLE"
P_FREE_TEXT_OPTIONS: Final = "FREE_TEXT_OPTIONS"
P_BAD_CHILD_OPTION: Final = "BAD_CHILD_OPTION"
P_TOO_FEW_CHILDREN: Final = "TOO_FEW_CHILDREN"
P_BAD_INVOICE_OPTION: Final = "BAD_INVOICE_OPTION"
P_TOO_FEW_INVOICES: Final = "TOO_FEW_INVOICES"
P_PROSE_VALUES: Final = "PROSE_VALUES"
P_EMPTY: Final = "EMPTY"
# Answer modes (WA_ANSWER_MODES).
P_PROSE_TOO_LONG: Final = "PROSE_TOO_LONG"
P_STATUS_IMPLIED: Final = "STATUS_IMPLIED"
P_DATA_NOT_SHOWN: Final = "DATA_NOT_SHOWN"
P_KNOWLEDGE_NOT_FOUND: Final = "KNOWLEDGE_NOT_FOUND"
P_WRONG_CHILD: Final = "WRONG_CHILD"


class AnswerMode(StrEnum):
    DATA = "DATA"
    KNOWLEDGE = "KNOWLEDGE"
    MIXED = "MIXED"
    CONVERSATIONAL = "CONVERSATIONAL"
    NO_ANSWER = "NO_ANSWER"


DATA_PROSE_MAX: Final = 240
KNOWLEDGE_PROSE_MAX: Final = 600
CONVERSATIONAL_PROSE_MAX: Final = 600
PROSE_LIMITS: Final[dict[AnswerMode, int]] = {
    AnswerMode.DATA: DATA_PROSE_MAX,
    AnswerMode.KNOWLEDGE: KNOWLEDGE_PROSE_MAX,
    AnswerMode.MIXED: DATA_PROSE_MAX + KNOWLEDGE_PROSE_MAX,
    AnswerMode.CONVERSATIONAL: CONVERSATIONAL_PROSE_MAX,
}
# Design §10.7: the top two hits of one search are "close" when they come
# from different documents and the second's score is at least this share
# of the first's (within 10 %); both are then shown with their citations.
CLOSE_SCORE_RATIO: Final = 0.90

# Deterministic completions (loggable codes, not problems).
C_CARD_APPENDED: Final = "CARD_APPENDED"
C_EXCERPT_APPENDED: Final = "EXCERPT_APPENDED"
C_CITATION_APPENDED: Final = "CITATION_APPENDED"
C_CLOSE_HIT_SHOWN: Final = "CLOSE_HIT_SHOWN"


def answer_modes_enabled(override: bool | None = None) -> bool:
    if override is not None:
        return override
    from app.config import settings

    return bool(getattr(settings, "wa_answer_modes", True))


@dataclass
class _Problems:
    """Detail for the model plus a loggable code for each problem."""

    details: list[str] = field(default_factory=list)
    codes: list[str] = field(default_factory=list)

    def add(self, code: str, detail: str) -> None:
        self.codes.append(code)
        self.details.append(detail)

    def extend(self, other: _Problems) -> None:
        self.codes += other.codes
        self.details += other.details

    def __bool__(self) -> bool:
        return bool(self.details)


@dataclass
class Composition:
    ok: bool
    replies: list[MenuResponse] = field(default_factory=list)
    # Model-facing details; may echo model-supplied text — never log them.
    problems: list[str] = field(default_factory=list)
    # One fixed code per problem (``P_*``): the only part that is logged.
    codes: list[str] = field(default_factory=list)
    prose_check_failed: bool = False
    kind: str = "answer"          # answer | clarification | no_answer | fallback
    # The validated question asked (kind "clarification"): its kind and
    # options become the conversation's pending state.
    clarification: Clarification | None = None
    # The question as the parent sees it (placeholders substituted), for
    # the AI text history of a clarification turn.
    clarification_text: str | None = None
    # Answer mode (design §10.5) of an accepted composition, for
    # ``whatsapp_bot_turns.answer_mode``; None on a rejection.
    answer_mode: str | None = None
    # ``citation_record``s of the knowledge hits this reply shows (a
    # referenced excerpt / citation, or appended by the app).
    citations: tuple[dict[str, Any], ...] = ()
    # Deterministic completions the app made (``C_*`` codes, loggable).
    completions: tuple[str, ...] = ()

    def log_summary(self) -> str:
        """Loggable summary: problem codes with counts, no model text."""
        counts: dict[str, int] = {}
        for code in self.codes:
            counts[code] = counts.get(code, 0) + 1
        return ", ".join(f"{c} x{n}" if n > 1 else c for c, n in counts.items())

    def correction_message(self) -> str:
        """What the model is told on rejection (no values echoed back)."""
        return (
            "Your respond call was rejected: " + "; ".join(self.problems)
            + ". Call respond again. Use only fact placeholders like {f1} from this "
            "turn's tool results for every amount, date, invoice number, status, count "
            "or name; reference only card and deliverable ids returned this turn."
        )


def _reject(problems: _Problems, *, prose: bool = False) -> Composition:
    return Composition(ok=False, problems=list(problems.details), codes=list(problems.codes),
                       prose_check_failed=prose)


def _one(code: str, detail: str) -> _Problems:
    out = _Problems()
    out.add(code, detail)
    return out


def _child_ok(ctx: TurnContext, handle: str | None) -> bool:
    return handle is None or ctx.child(handle) is not None


def _substitute(text: str, ledger: TurnLedger) -> str:
    return PLACEHOLDER_RE.sub(lambda m: ledger.facts.get(m.group(1)).display, text)


def _check_placeholders(text: str, ctx: TurnContext, ledger: TurnLedger) -> _Problems:
    problems = _Problems()
    for fid in PLACEHOLDER_RE.findall(text or ""):
        fact = ledger.facts.get(fid)
        if fact is None:
            problems.add(P_UNKNOWN_FACT, f"unknown fact id {fid}")
        elif not _child_ok(ctx, fact.child):
            problems.add(P_FOREIGN_FACT, f"fact {fid} is not for a child on this account")
        elif fact.kind is FactKind.NO_DATA:
            problems.add(P_NO_DATA_FACT,
                         f"fact {fid} records missing data; use the card or no_answer")
    # Stray braces that are not valid placeholders (e.g. "{c1}", "{amount}").
    if re.search(r"\{(?!f[1-9][0-9]*\})[^}]*\}", text or ""):
        problems.add(P_BAD_BRACES, "only {fN} fact placeholders are allowed in braces")
    return problems


def _split_text(chunks: Sequence[str]) -> list[str]:
    """Join chunks with blank lines into messages of at most WA_TEXT_MAX."""
    out: list[str] = []
    current = ""
    for chunk in chunks:
        chunk = chunk.strip()
        if not chunk:
            continue
        while len(chunk) > WA_TEXT_MAX:
            if current:
                out.append(current)
                current = ""
            out.append(chunk[:WA_TEXT_MAX])
            chunk = chunk[WA_TEXT_MAX:]
        candidate = f"{current}\n\n{chunk}" if current else chunk
        if len(candidate) > WA_TEXT_MAX:
            out.append(current)
            current = chunk
        else:
            current = candidate
    if current:
        out.append(current)
    return out


def _deliverable_replies(refs: Sequence[str], ledger: TurnLedger) -> list[MenuResponse]:
    out: list[MenuResponse] = []
    for ref in refs:
        item = ledger.deliverables[ref]
        if item.part_kind == "image":
            out.append(ImageReply(image_bytes=b"", mime_type="image/jpeg",
                                  caption=item.caption, recipe=item.recipe))
        else:
            out.append(DocumentReply(file_bytes=b"", mime_type="application/pdf", filename="",
                                     caption=item.caption, recipe=item.recipe))
    return out


def contact_available(tenant) -> bool:
    from app.services.contact_service import whatsapp_contact_enabled

    return whatsapp_contact_enabled(tenant)


def no_answer_reply(reason: str, locale: str, *, contact: bool,
                    can_switch: bool = False) -> MenuResponse:
    """The fixed no-answer text with quick buttons, so it is never a dead
    end: Main menu, Switch school (several schools on the number),
    Contact the school (when the school has it on and it is relevant)."""
    from app.services.whatsapp_school_switch import with_quick_buttons

    return with_quick_buttons(fixed_text(reason, locale), can_switch=can_switch,
                              contact=contact and reason in _CONTACT_RELEVANT, locale=locale)


def _clarification_with_message(message_texts: list[str], clar: MenuResponse,
                                ctx: TurnContext, *, contact: bool) -> MenuResponse | None:
    """One bubble for "prose + clarification question" (the model often
    writes the question in both places): the prose and the question
    together in the clarification's own message, the question dropped
    when the prose already asks it. A free-text question gets the quick
    buttons. None when it cannot be one message (cards in between, or
    longer than an interactive body)."""
    from app.services.whatsapp_school_switch import INTERACTIVE_BODY_MAX, with_quick_buttons

    if len(message_texts) > 1:
        return None
    message = message_texts[0] if message_texts else ""
    question = clar.body
    squash = lambda t: " ".join(re.sub(r"[^\w\s]", " ", t.casefold()).split())  # noqa: E731
    if message and squash(question) and squash(question) in squash(message):
        body = message
    else:
        body = "\n\n".join(t for t in (message, question) if t)
    if isinstance(clar, TextReply):
        if len(body) > WA_TEXT_MAX:
            return None
        return with_quick_buttons(body, can_switch=ctx.multi_school, contact=contact,
                                  locale=ctx.locale)
    if len(body) > INTERACTIVE_BODY_MAX:
        return None
    if isinstance(clar, ButtonReply):
        return ButtonReply(body=body, buttons=clar.buttons, header=clar.header,
                           footer=clar.footer)
    return ListReply(body=body, button_text=clar.button_text, sections=clar.sections,
                     header=clar.header, footer=clar.footer)


def _clarification_reply(clar: Clarification, ctx: TurnContext, ledger: TurnLedger,
                         ) -> tuple[MenuResponse | None, _Problems]:
    problems = _Problems()
    options: list[tuple[str, str]] = []
    if clar.kind == "FREE_TEXT":
        if clar.options:
            problems.add(P_FREE_TEXT_OPTIONS, "FREE_TEXT clarification takes no options")
    elif clar.kind == "CHILD_CHOICE":
        for opt in clar.options:
            child = ctx.child(opt)
            if child is None:
                problems.add(P_BAD_CHILD_OPTION,
                             f"option {opt} is not a child handle on this account")
            else:
                options.append((f"{CLARIFY_PREFIX}child:{child.handle}", child.first_name))
        if not problems and len(options) < 2:
            problems.add(P_TOO_FEW_CHILDREN, "CHILD_CHOICE needs at least two children")
    else:  # INVOICE_CHOICE
        for opt in clar.options:
            fact = ledger.facts.get(opt)
            if fact is None or fact.kind is not FactKind.INVOICE_REF or not _child_ok(ctx, fact.child):
                problems.add(P_BAD_INVOICE_OPTION,
                             f"option {opt} is not an invoice fact from this turn")
            else:
                options.append((f"{CLARIFY_PREFIX}inv:{fact.value}", fact.display))
        if not problems and len(options) < 2:
            problems.add(P_TOO_FEW_INVOICES, "INVOICE_CHOICE needs at least two invoices")
    problems.extend(_check_placeholders(clar.question, ctx, ledger))
    if problems:
        return None, problems
    question = _substitute(clar.question, ledger)
    if not options:
        return TextReply(body=question), problems
    if len(options) <= MAX_BUTTONS:
        return ButtonReply(body=question, buttons=[
            {"id": oid, "title": title[:BUTTON_TITLE_MAX]} for oid, title in options
        ]), problems
    return ListReply(
        body=question, button_text="Choose",
        sections=[{"title": "Options", "rows": [
            {"id": oid, "title": title[:LIST_TITLE_MAX]} for oid, title in options
        ]}],
    ), problems




# ---------------------------------------------------------------------------
# Answer modes: what the turn used (design §10.5)
# ---------------------------------------------------------------------------

KNOWLEDGE_SOURCE: Final = "knowledge_search"
_DATA_KINDS: Final = frozenset({"READ", "DELIVERABLE"})


def _source_kind(source: str) -> str:
    """The capability kind of a fact's source (READ / DELIVERABLE / DRAFT
    / KNOWLEDGE). An unknown source counts as data (the strict side)."""
    from app.services.wa_bot.capabilities import catalogue, registry

    catalogue.load()
    try:
        return registry.get(source).kind.value
    except registry.UnknownCapabilityError:
        return "READ"


def _is_data_fact(fact: Fact) -> bool:
    return fact.source != KNOWLEDGE_SOURCE and _source_kind(fact.source) in _DATA_KINDS


@dataclass(frozen=True, slots=True)
class KnowledgeHit:
    """One knowledge hit as the ledger holds it: its excerpt fact
    (``UNTRUSTED_TEXT``) and citation fact (``CITATION``), paired by the
    provenance JSON the capability put in each fact's value."""

    search: int                    # which knowledge_search call this turn (0, 1, …)
    ref: str                       # "k1", "k2" in order of relevance
    excerpt: Fact
    citation: Fact | None
    provenance: dict[str, Any]

    @property
    def document_id(self) -> str | None:
        return self.provenance.get("document_id")

    @property
    def score(self) -> float:
        try:
            return float(self.provenance.get("score") or 0.0)
        except (TypeError, ValueError):
            return 0.0

    @property
    def cross_language(self) -> bool:
        return bool(self.provenance.get("cross_language"))

    @property
    def language(self) -> str:
        return str(self.provenance.get("language") or "en")

    @property
    def fact_ids(self) -> frozenset[str]:
        return frozenset({self.excerpt.id} | ({self.citation.id} if self.citation else set()))

    def record(self) -> dict[str, Any]:
        """The ``whatsapp_bot_turns.citations`` entry (ids and score, no text)."""
        p = self.provenance
        return {"document_id": p.get("document_id"), "version_id": p.get("version_id"),
                "version_no": p.get("version_no"), "section_id": p.get("section_id"),
                "page_start": p.get("page_start"), "page_end": p.get("page_end"),
                "retrieval": p.get("retrieval"), "score": p.get("score")}


def _provenance(fact: Fact) -> dict[str, Any]:
    try:
        data = json.loads(fact.value) if isinstance(fact.value, str) else {}
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def knowledge_hits(ledger: TurnLedger) -> list[list[KnowledgeHit]]:
    """This turn's knowledge hits, grouped per search call, in ledger order.
    A search's facts are consecutive (excerpt, citation per hit, refs from
    k1); a new ``k1`` excerpt starts the next search."""
    groups: list[list[KnowledgeHit]] = []
    pending: KnowledgeHit | None = None
    for fact in ledger.facts:
        if fact.source != KNOWLEDGE_SOURCE:
            continue
        info = _provenance(fact)
        if fact.kind is FactKind.UNTRUSTED_TEXT:
            ref = str(info.get("ref") or "")
            if ref == "k1" or not groups:
                groups.append([])
            pending = KnowledgeHit(search=len(groups) - 1, ref=ref, excerpt=fact,
                                   citation=None, provenance=info)
            groups[-1].append(pending)
        elif fact.kind is FactKind.CITATION and pending is not None \
                and info.get("ref") == pending.ref:
            hit = KnowledgeHit(search=pending.search, ref=pending.ref, excerpt=pending.excerpt,
                               citation=fact, provenance=pending.provenance)
            groups[-1][-1] = hit
            pending = None
    return [g for g in groups if g]


def close_second(group: Sequence[KnowledgeHit]) -> KnowledgeHit | None:
    """The second hit of a search when it must be shown with the first
    (design §10.7): another document, score ≥ ``CLOSE_SCORE_RATIO`` × top."""
    if len(group) < 2:
        return None
    top, second = group[0], group[1]
    if not top.document_id or top.document_id == second.document_id:
        return None
    if top.score <= 0:
        return second if second.score >= top.score else None
    # Integer-ish comparison: 0.72 vs 0.9 × 0.80 must count as close
    # (0.9 * 0.8 is 0.7200000000000001 in floating point).
    return second if second.score * 100 >= CLOSE_SCORE_RATIO * 100 * top.score - 1e-9 else None


@dataclass(frozen=True, slots=True)
class AnswerUse:
    """What a ``respond`` call (with this turn's ledger) used."""

    mode: AnswerMode
    data_returned: bool            # a READ / DELIVERABLE capability returned data
    data_referenced: bool          # the reply references data (facts, cards, deliverables)
    hits: tuple[KnowledgeHit, ...]           # knowledge hits used, in display order
    close_added: tuple[KnowledgeHit, ...]    # of which: added by the close-score rule
    missing_cards: tuple[str, ...]           # cards of referenced data the model left out
    knowledge_first: bool          # the message mentions knowledge before data
    # A knowledge search ran this turn and every search found nothing.
    knowledge_not_found: bool = False

    def citations(self) -> tuple[dict[str, Any], ...]:
        seen: set[tuple[Any, Any]] = set()
        out = []
        for hit in self.hits:
            record = hit.record()
            key = (record["version_id"], record["section_id"])
            if key not in seen:
                seen.add(key)
                out.append(record)
        return tuple(out)


def _ledger_has_data(ledger: TurnLedger) -> bool:
    if ledger.cards or ledger.deliverables:
        return True
    return any(f.kind is not FactKind.NO_DATA and _is_data_fact(f) for f in ledger.facts)


def answer_use(respond: RespondInput, ledger: TurnLedger) -> AnswerUse:
    """Derive the answer mode (design §10.5) and what must be shown."""
    if respond.no_answer is not None:
        return AnswerUse(AnswerMode.NO_ANSWER, _ledger_has_data(ledger), False, (), (), (),
                         False)
    texts = [respond.message]
    if respond.needs_clarification is not None:
        texts.append(respond.needs_clarification.question)
    refs = [fid for t in texts for fid in PLACEHOLDER_RE.findall(t or "")]
    ref_set = set(refs)
    facts = [f for f in (ledger.facts.get(fid) for fid in refs) if f is not None]
    data_refs = [f.id for f in facts if _is_data_fact(f)]
    knowledge_refs = [f.id for f in facts if f.source == KNOWLEDGE_SOURCE]
    data_referenced = bool(data_refs or respond.cards or respond.deliverables)
    data_returned = data_referenced or _ledger_has_data(ledger)

    groups = knowledge_hits(ledger)
    used: list[KnowledgeHit] = [h for g in groups for h in g if h.fact_ids & ref_set]
    if (not used and groups and respond.needs_clarification is None
            and not data_referenced):
        # Prose with no reference at all after a search: the summary came
        # from the latest search's top hit, which is then shown and cited.
        used = [groups[-1][0]]
    close_added: list[KnowledgeHit] = []
    for group in groups:
        second = close_second(group)
        if second is None:
            continue
        top_used = any(h is group[0] for h in used)
        second_used = any(h is second for h in used)
        if top_used and not second_used:
            used.insert(used.index(group[0]) + 1, second)
            close_added.append(second)
        elif second_used and not top_used:
            used.insert(used.index(second), group[0])
            close_added.append(group[0])

    knowledge_used = bool(used)
    is_data = data_referenced or (data_returned and not knowledge_used)
    if is_data and knowledge_used:
        mode = AnswerMode.MIXED
    elif is_data:
        mode = AnswerMode.DATA
    elif knowledge_used:
        mode = AnswerMode.KNOWLEDGE
    else:
        mode = AnswerMode.CONVERSATIONAL

    missing: list[str] = []
    if data_refs:
        listed = set(respond.cards)
        for outcome in ledger.outcomes:
            ref = outcome.card_ref
            if (ref and ref in ledger.cards and ref not in listed and ref not in missing
                    and any(f.id in ref_set for f in outcome.facts)):
                missing.append(ref)
    first_k = min((refs.index(r) for r in knowledge_refs), default=None)
    first_d = min((refs.index(r) for r in data_refs), default=None)
    knowledge_first = first_k is not None and (first_d is None or first_k < first_d)
    return AnswerUse(mode, data_returned, data_referenced, tuple(used), tuple(close_added),
                     tuple(missing), knowledge_first,
                     knowledge_not_found=not groups and _knowledge_searched(ledger))


def _knowledge_searched(ledger: TurnLedger) -> bool:
    """A knowledge search ran and found nothing (its NO_DATA fact)."""
    return any(f.source == KNOWLEDGE_SOURCE and f.kind is FactKind.NO_DATA for f in ledger.facts)


def _knowledge_block(hit: KnowledgeHit, shown: set[str], locale: str) -> str | None:
    """The app-rendered excerpt (original language; labelled when it is in
    the other language) and citation, minus what the message already shows."""
    lines: list[str] = []
    if hit.excerpt.id not in shown:
        if hit.cross_language and hit.language in ("en", "af"):
            lines.append(fixed_text(f"original_excerpt_{hit.language}", locale))
        lines.append(hit.excerpt.display)
    if hit.citation is not None and hit.citation.id not in shown:
        lines.append(hit.citation.display)
    return "\n".join(lines) if lines else None


def _completions(use: AnswerUse, shown: set[str]) -> tuple[str, ...]:
    out: list[str] = [C_CARD_APPENDED] * len(use.missing_cards)
    for hit in use.hits:
        if hit.excerpt.id not in shown:
            out.append(C_EXCERPT_APPENDED)
        if hit.citation is not None and hit.citation.id not in shown:
            out.append(C_CITATION_APPENDED)
    out += [C_CLOSE_HIT_SHOWN] * len(use.close_added)
    return tuple(out)


# A capitalised word before 's that is a contraction or a common word, not
# a person: "Here's Zaria's balance", "It's", "Today's".
_POSSESSIVE_RE: Final = re.compile(r"\b([A-Z][A-Za-z\-]+)['’]s\b")
_NOT_A_NAME: Final = frozenset({
    "here", "there", "it", "that", "this", "what", "who", "where", "when", "how", "let",
    "he", "she", "today", "tomorrow", "yesterday", "everyone", "everybody", "nobody",
    "school", "term", "week", "month", "year", "teacher", "principal", "class",
})
_SENTENCE_RE: Final = re.compile(r"[^.!?\n]+[.!?]?")


def wrong_child_names(message: str, ctx: TurnContext, ledger: TurnLedger) -> tuple[str, ...]:
    """Names in a sentence that carries a child's fact placeholder but
    don't belong to a child whose facts that sentence uses (design §10.4:
    "Lerato's balance is {f1}" with f1 = Zaria's balance). Checks the
    possessive form and the first names of the other children in this
    turn. Deterministic; a name outside the possessive form is not judged."""
    names = {c.handle: c.first_name for c in ctx.children}
    bad: list[str] = []
    for sentence in _SENTENCE_RE.findall(message or ""):
        handles = {f.child for fid in PLACEHOLDER_RE.findall(sentence)
                   if (f := ledger.facts.get(fid)) is not None and f.child}
        if not handles:
            continue
        allowed = {names[h].casefold() for h in handles if h in names}
        prose = PLACEHOLDER_RE.sub(" ", sentence)
        for word in _POSSESSIVE_RE.findall(prose):
            w = word.casefold()
            if w not in allowed and w not in _NOT_A_NAME:
                bad.append(word)
        for h, first in names.items():
            if h not in handles and first and re.search(
                    rf"\b{re.escape(first)}\b", prose, re.IGNORECASE):
                bad.append(first)
    return tuple(dict.fromkeys(bad))


def _mode_problems(respond: RespondInput, use: AnswerUse, *,
                   has_draft: bool = False,
                   wrong_names: tuple[str, ...] = ()) -> tuple[_Problems, bool]:
    """Answer-mode limits (design §10.6 step 3) and the prose check (step
    4). Returns the problems and whether a prose check failed."""
    problems = _Problems()
    prose_failed = False
    texts = [respond.message]
    if respond.needs_clarification is not None:
        texts.append(respond.needs_clarification.question)
    found = sorted({v for t in texts for v in prose_violations(t)})
    if found:
        problems.add(P_PROSE_VALUES, f"the prose states values directly ({', '.join(found)})")
        prose_failed = True
    if use.data_returned and any(status_implications(t) for t in texts):
        problems.add(P_STATUS_IMPLIED,
                     "the prose implies a status (e.g. 'all sorted', 'up to date'); describe "
                     "nothing about the data yourself, let the cards show it")
        prose_failed = True
    if wrong_names:
        problems.add(P_WRONG_CHILD,
                     "a sentence names a child the facts in it don't belong to; put each "
                     "child's facts in a sentence about that child only (or use the cards)")
        prose_failed = True
    limit = PROSE_LIMITS[use.mode]
    if prose_length(respond.message) > limit:
        problems.add(P_PROSE_TOO_LONG,
                     f"the message is too long for this answer (at most {limit} characters "
                     "outside placeholders); keep it short and let the cards and excerpts "
                     "carry the content")
    if (use.mode is AnswerMode.DATA and not use.data_referenced
            and respond.needs_clarification is None and not has_draft):
        problems.add(P_DATA_NOT_SHOWN,
                     "you looked up data but the answer shows none of it; attach the card(s) "
                     "or use the fact placeholders")
    if (use.knowledge_not_found and use.mode is AnswerMode.CONVERSATIONAL
            and respond.needs_clarification is None and not has_draft):
        # Design §9.5: no qualifying hit → the fixed KNOWLEDGE_NOT_FOUND
        # text; free prose here could only be invented policy.
        problems.add(P_KNOWLEDGE_NOT_FOUND,
                     "the school's information has nothing on this; answer with no_answer "
                     "KNOWLEDGE_NOT_FOUND")
    return problems, prose_failed


def compose(raw: Any, ctx: TurnContext, ledger: TurnLedger, *,
            contact: bool, answer_modes: bool | None = None) -> Composition:
    """Validate a ``respond`` call and build the replies (see module doc).
    ``answer_modes`` overrides the ``WA_ANSWER_MODES`` setting (tests)."""
    modes = answer_modes_enabled(answer_modes)
    try:
        respond = RespondInput.model_validate(raw if isinstance(raw, dict) else {})
    except ValidationError:
        return _reject(_one(P_BAD_SCHEMA, "the respond input did not match its schema"))

    if respond.no_answer is not None:
        return Composition(ok=True, kind="no_answer", replies=[
            no_answer_reply(respond.no_answer.reason, ctx.locale, contact=contact,
                            can_switch=ctx.multi_school),
        ], answer_mode=AnswerMode.NO_ANSWER.value)

    problems = _check_placeholders(respond.message, ctx, ledger)
    prose_texts = [respond.message]
    for ref in respond.cards:
        if ref not in ledger.cards or not _child_ok(ctx, ledger.card_children.get(ref)):
            problems.add(P_UNKNOWN_CARD, f"unknown card {ref}")
    for ref in respond.deliverables:
        if ref not in ledger.deliverables or not _child_ok(ctx, ledger.deliverable_children.get(ref)):
            problems.add(P_UNKNOWN_DELIVERABLE, f"unknown deliverable {ref}")
    clar_reply = None
    if respond.needs_clarification is not None:
        prose_texts.append(respond.needs_clarification.question)
        clar_reply, clar_problems = _clarification_reply(respond.needs_clarification, ctx, ledger)
        problems.extend(clar_problems)
    if problems:
        return _reject(problems)

    use = answer_use(respond, ledger)
    if modes:
        mode_problems, prose_failed = _mode_problems(
            respond, use, has_draft=bool(ledger.drafts),
            wrong_names=wrong_child_names(respond.message, ctx, ledger))
        if mode_problems:
            return _reject(mode_problems, prose=prose_failed)
    else:
        prose = sorted({v for t in prose_texts for v in prose_violations(t)})
        if prose:
            return _reject(_one(P_PROSE_VALUES,
                                f"the prose states values directly ({', '.join(prose)})"),
                           prose=True)

    message = _substitute(respond.message, ledger).strip()
    card_refs = list(dict.fromkeys(respond.cards))
    completions: tuple[str, ...] = ()
    citations: tuple[dict[str, Any], ...] = use.citations()
    if modes:
        shown = set(PLACEHOLDER_RE.findall(respond.message or ""))
        card_texts = [ledger.cards[r] for r in [*card_refs, *use.missing_cards]]
        blocks = [b for b in (_knowledge_block(h, shown, ctx.locale) for h in use.hits) if b]
        body = [*blocks, *card_texts] if use.knowledge_first else [*card_texts, *blocks]
        completions = _completions(use, shown)
    else:
        body = [ledger.cards[r] for r in card_refs]
    clar_text = clar_reply.body if clar_reply is not None else None
    if clar_reply is not None and not body:
        # The prose and the question are one message, never two bubbles
        # ("Sure — what would you like to switch to?" + "What would you
        # like to switch to?" was two replies to one parent message).
        merged = _clarification_with_message(_split_text([message]), clar_reply, ctx,
                                             contact=contact)
        if merged is not None:
            message, clar_reply, clar_text = "", merged, merged.body
    texts = _split_text([message, *body])
    replies: list[MenuResponse] = [TextReply(body=t) for t in texts]
    if clar_reply is not None:
        replies.append(clar_reply)
    replies.extend(ledger.drafts)
    replies.extend(_deliverable_replies(list(dict.fromkeys(respond.deliverables)), ledger))
    if not replies:
        return _reject(_one(P_EMPTY, "the answer is empty"))
    return Composition(ok=True, replies=replies,
                       kind="clarification" if clar_reply is not None else "answer",
                       clarification=respond.needs_clarification if clar_reply is not None
                       else None,
                       clarification_text=clar_text,
                       answer_mode=use.mode.value, citations=citations,
                       completions=completions)


def _fallback_hits(ledger: TurnLedger) -> list[KnowledgeHit]:
    """The latest search's top hit, plus a close second (design §10.7)."""
    groups = knowledge_hits(ledger)
    if not groups:
        return []
    group = groups[-1]
    second = close_second(group)
    return [group[0], *([second] if second is not None else [])]


def fallback(ctx: TurnContext, ledger: TurnLedger, *, contact: bool = False,
             answer_modes: bool | None = None) -> Composition | None:
    """Deterministic answer after a second rejection: a neutral intro and
    every card from this turn's READ results (plus drafts and prepared
    deliverables); with answer modes on, also the latest knowledge
    search's top excerpt(s) with their citations, or — when the only
    thing the turn did was a knowledge search that found nothing — the
    fixed KNOWLEDGE_NOT_FOUND text. None when the turn produced nothing
    to show."""
    modes = answer_modes_enabled(answer_modes)
    card_texts = list(ledger.cards.values())
    deliverables = _deliverable_replies(list(ledger.deliverables), ledger)
    hits = _fallback_hits(ledger) if modes else []
    blocks = [b for b in (_knowledge_block(h, set(), ctx.locale) for h in hits) if b]
    if not card_texts and not deliverables and not ledger.drafts and not blocks:
        if modes and _knowledge_searched(ledger) and not knowledge_hits(ledger):
            return Composition(ok=True, kind="fallback",
                               replies=[no_answer_reply("KNOWLEDGE_NOT_FOUND", ctx.locale,
                                                        contact=contact,
                                                        can_switch=ctx.multi_school)],
                               answer_mode=AnswerMode.NO_ANSWER.value)
        return None
    texts = _split_text([fixed_text("fallback_intro", ctx.locale), *card_texts, *blocks])
    replies: list[MenuResponse] = [TextReply(body=t) for t in texts]
    replies.extend(ledger.drafts)
    replies.extend(deliverables)
    data = bool(card_texts or deliverables)
    if data and blocks:
        mode = AnswerMode.MIXED
    elif data:
        mode = AnswerMode.DATA
    elif blocks:
        mode = AnswerMode.KNOWLEDGE
    else:
        mode = AnswerMode.CONVERSATIONAL
    use = AnswerUse(mode, data, data, tuple(hits), (), (), False)
    return Composition(ok=True, replies=replies, kind="fallback", answer_mode=mode.value,
                       citations=use.citations(),
                       completions=(C_EXCERPT_APPENDED,) * len(blocks))
