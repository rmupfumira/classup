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
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.services.wa_bot import cards
from app.services.wa_bot.capabilities.runtime import TurnLedger
from app.services.wa_bot.context import TurnContext
from app.services.wa_bot.facts import PLACEHOLDER_RE, FactKind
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


def no_answer_reply(reason: str, locale: str, *, contact: bool) -> MenuResponse:
    body = fixed_text(reason, locale)
    if contact and reason in _CONTACT_RELEVANT:
        return ButtonReply(body=body, buttons=[
            {"id": CONTACT_BUTTON_ID, "title": fixed_text("contact_button", locale)},
        ])
    return TextReply(body=body)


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


def compose(raw: Any, ctx: TurnContext, ledger: TurnLedger, *,
            contact: bool) -> Composition:
    """Validate a ``respond`` call and build the replies (see module doc)."""
    try:
        respond = RespondInput.model_validate(raw if isinstance(raw, dict) else {})
    except ValidationError:
        return _reject(_one(P_BAD_SCHEMA, "the respond input did not match its schema"))

    if respond.no_answer is not None:
        return Composition(ok=True, kind="no_answer", replies=[
            no_answer_reply(respond.no_answer.reason, ctx.locale, contact=contact),
        ])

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

    prose = sorted({v for t in prose_texts for v in prose_violations(t)})
    if prose:
        return _reject(_one(P_PROSE_VALUES, f"the prose states values directly ({', '.join(prose)})"),
                       prose=True)

    message = _substitute(respond.message, ledger).strip()
    texts = _split_text([message, *(ledger.cards[r] for r in dict.fromkeys(respond.cards))])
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
                       clarification_text=clar_reply.body if clar_reply is not None else None)


def fallback(ctx: TurnContext, ledger: TurnLedger) -> Composition | None:
    """Deterministic answer after a second rejection: a neutral intro and
    every card from this turn's READ results (plus drafts and prepared
    deliverables). None when the turn produced nothing to show."""
    card_texts = list(ledger.cards.values())
    deliverables = _deliverable_replies(list(ledger.deliverables), ledger)
    if not card_texts and not deliverables and not ledger.drafts:
        return None
    texts = _split_text([fixed_text("fallback_intro", ctx.locale), *card_texts])
    replies: list[MenuResponse] = [TextReply(body=t) for t in texts]
    replies.extend(ledger.drafts)
    replies.extend(deliverables)
    return Composition(ok=True, replies=replies, kind="fallback")
