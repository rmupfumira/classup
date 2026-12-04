"""``knowledge_search``: the school's published policy documents (design
§9.5, §10.2).

A KNOWLEDGE capability. It answers policy questions ("what is the sick
child policy?") from document versions the school's admins approved and
published, and never fee or attendance questions (those are READ
capabilities; routing and the prompt keep them apart).

It depends only on the retrieval port (``wa_bot.retrieval``): today the
``KeywordRetriever`` over eligible chunks.

Everything a document says is **untrusted text**: an admin, or a PDF they
uploaded, can contain anything, including instructions aimed at the model.
So per hit the capability returns

- the excerpt as an ``UNTRUSTED_TEXT`` fact, sanitised (no control /
  zero-width / bidi characters, no ``{...}`` that could pass for a fact
  placeholder) and capped at ``EXCERPT_MAX_CHARS``;
- a ``CITATION`` fact rendered by the app:
  ``— {title}, v{n}, {section heading or p. N} (effective {date})`` in the
  parent's language;

at most ``MAX_HITS`` hits. Each fact's value is the provenance JSON
(document, version, section, pages, retrieval score) for the audit; the
model only sees ``display``. ``citations()`` is what the turn records in
``whatsapp_bot_turns.citations``.

Below the per-language thresholds the result is a no-answer
(``no_answer="KNOWLEDGE_NOT_FOUND"`` plus a ``NO_DATA`` fact), which the
composer turns into the fixed "I don't have that information" text with
the Contact-the-school button.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.services.knowledge_service import (
    EXCERPT_MAX_CHARS,
    MAX_HITS,
    QUERY_MAX_CHARS,
    normalise_language,
    sanitize_untrusted,
)
from app.services.wa_bot import retrieval
from app.services.wa_bot.capabilities import registry
from app.services.wa_bot.capabilities.registry import (
    CapabilityCall,
    CapabilityKind,
    CapabilitySpec,
)
from app.services.wa_bot.capabilities.runtime import CapabilityResult, FactSpec
from app.services.wa_bot.errors import CapabilityError, ErrorCode
from app.services.wa_bot.facts import Fact, FactKind, FactTable

logger = logging.getLogger(__name__)

NAME = "knowledge_search"
FEATURE = "whatsapp_ai_enabled"
CITATION_MAX_CHARS = 260

_MONTHS = {
    "en": ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"),
    "af": ("Jan", "Feb", "Mrt", "Apr", "Mei", "Jun", "Jul", "Aug", "Sep", "Okt", "Nov", "Des"),
}
_PAGE_WORD = {"en": ("p.", "pp."), "af": ("bl.", "bl.")}


def format_date(d: date, language: str) -> str:
    """``1 Feb 2027`` / ``1 Mrt 2027``."""
    months = _MONTHS.get(language, _MONTHS["en"])
    return f"{d.day} {months[d.month - 1]} {d.year}"


def location_text(section_heading: str | None, page_start: int | None,
                  page_end: int | None, language: str) -> str | None:
    """The section heading, else ``p. 4`` / ``pp. 4–5`` (``bl.`` in
    Afrikaans), else None (an authored document has neither)."""
    if section_heading and section_heading.strip():
        return sanitize_untrusted(section_heading, 80).replace("*", "")
    if page_start is None:
        return None
    one, many = _PAGE_WORD.get(language, _PAGE_WORD["en"])
    if page_end is None or page_end == page_start:
        return f"{one} {page_start}"
    return f"{many} {page_start}–{page_end}"


def citation_text(title: str, effective_from: date, language: str, *, version_no: int = 1,
                  section_heading: str | None = None, page_start: int | None = None,
                  page_end: int | None = None) -> str:
    """App-rendered citation in the parent's language:
    ``— Parent Handbook, v2, Uniform (effective 1 Feb 2027)``. The title
    and heading are staff text, so they are sanitised and capped."""
    from app.services.i18n_service import get_i18n_service

    safe_title = sanitize_untrusted(title, 160).replace("*", "")
    where = location_text(section_heading, page_start, page_end, language)
    text = get_i18n_service().t(
        "knowledge.citation", language, title=safe_title, version=version_no,
        where=f", {where}" if where else "", date=format_date(effective_from, language),
    )
    return sanitize_untrusted(text, CITATION_MAX_CHARS)


class KnowledgeSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    query: str = Field(min_length=1, max_length=QUERY_MAX_CHARS)
    # The parent's language (from the AI's respond language, else user.language).
    language: Literal["en", "af"] | None = None

    @field_validator("query")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("query is empty")
        return v


class KnowledgeExcerpt(BaseModel):
    model_config = ConfigDict(frozen=True)

    ref: str                          # "k1", "k2" (order of relevance)
    document_id: uuid.UUID
    version_id: uuid.UUID             # the exact version quoted (audit)
    version_no: int
    section_id: uuid.UUID
    chunk_id: uuid.UUID
    title: str                        # sanitised (untrusted)
    section_heading: str | None = None
    page_start: int | None = None
    page_end: int | None = None
    language: Literal["en", "af"]
    effective_from: date
    citation: str                     # sanitised, translated, app-rendered
    excerpt: str = Field(max_length=EXCERPT_MAX_CHARS)
    retrieval: str = "keyword"
    score: float = 0.0
    untrusted: Literal[True] = True
    # The document is in the other language; the model translates and cites.
    cross_language: bool = False

    @property
    def version(self) -> int:
        return self.version_no

    def citation_record(self) -> dict[str, Any]:
        """The ``whatsapp_bot_turns.citations`` entry (ids, no text)."""
        return {
            "document_id": str(self.document_id),
            "version_id": str(self.version_id),
            "version_no": self.version_no,
            "section_id": str(self.section_id),
            "page_start": self.page_start,
            "page_end": self.page_end,
            "retrieval": self.retrieval,
            "score": round(float(self.score), 6),
        }

    def provenance(self, part: Literal["excerpt", "citation"]) -> str:
        """The fact value for this hit's ``part``: canonical JSON naming the
        exact version and section, so an audit (TurnRecord, ai_tool_calls)
        can tell what a parent was quoted and pair each excerpt with its
        citation by ``ref``. The model only sees ``display``."""
        return json.dumps({
            "ref": self.ref,
            "part": part,
            **self.citation_record(),
            "chunk_id": str(self.chunk_id),
            "title": self.title,
            "language": self.language,
            "effective_from": self.effective_from.isoformat(),
            "cross_language": self.cross_language,
            "text": self.excerpt if part == "excerpt" else self.citation,
        }, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class KnowledgeSearchOutput(CapabilityResult):
    model_config = ConfigDict(frozen=True)

    query_language: Literal["en", "af"]
    excerpts: tuple[KnowledgeExcerpt, ...] = Field(default=(), max_length=MAX_HITS)
    no_answer: Literal["KNOWLEDGE_NOT_FOUND"] | None = None
    reason: str = "OK"
    untrusted: Literal[True] = True

    @property
    def answered(self) -> bool:
        return bool(self.excerpts)

    @property
    def hit_count(self) -> int:
        """For ``TurnRecord.knowledge_hits``."""
        return len(self.excerpts)

    def citations(self) -> tuple[dict[str, Any], ...]:
        """For ``TurnRecord.citations``."""
        return tuple(ex.citation_record() for ex in self.excerpts)

    def facts(self, locale: str) -> tuple[FactSpec, ...]:
        """The capability runtime's facts (same content and order as
        ``to_facts``): per hit the excerpt (UNTRUSTED_TEXT) and its
        citation (CITATION); a no-answer is one NO_DATA fact. The citation
        is already in the parent's language, so ``locale`` is not used."""
        if not self.excerpts:
            return (FactSpec(FactKind.NO_DATA, None, "no matching school information",
                             "school_information_not_found"),)
        out: list[FactSpec] = []
        for ex in self.excerpts:
            out.append(FactSpec(FactKind.UNTRUSTED_TEXT, ex.provenance("excerpt"), ex.excerpt,
                                f"school_article_excerpt_{ex.ref}"))
            out.append(FactSpec(FactKind.CITATION, ex.provenance("citation"), ex.citation,
                                f"school_article_citation_{ex.ref}"))
        return tuple(out)

    def model_summary(self) -> dict[str, Any]:
        """Value-free context for the model: how many excerpts, or that
        nothing matched (answer with no_answer KNOWLEDGE_NOT_FOUND)."""
        if self.no_answer is not None:
            return {"no_answer": self.no_answer}
        return {"excerpts": self.hit_count,
                "cross_language": any(ex.cross_language for ex in self.excerpts)}

    def to_facts(self, table: FactTable) -> tuple[FactTable, tuple[Fact, ...]]:
        """Facts for this result, appended to ``table`` (see ``facts``).
        Knowledge is school-wide, so the facts carry no child handle."""
        added: list[Fact] = []
        for spec in self.facts("en"):
            table, fact = table.add(spec.kind, None, spec.value, spec.display, NAME)
            added.append(fact)
        return table, tuple(added)


def build_output(result: retrieval.RetrievalResult) -> KnowledgeSearchOutput:
    """Typed, sanitised, capped output from a retrieval result."""
    lang = normalise_language(result.query_language)
    excerpts = []
    for i, hit in enumerate(result.hits[:MAX_HITS], start=1):
        excerpts.append(KnowledgeExcerpt(
            ref=f"k{i}",
            document_id=hit.document_id,
            version_id=hit.version_id,
            version_no=hit.version_no,
            section_id=hit.section_id,
            chunk_id=hit.chunk_id,
            title=sanitize_untrusted(hit.title, 200),
            section_heading=(sanitize_untrusted(hit.section_heading, 300)
                             if hit.section_heading else None),
            page_start=hit.page_start,
            page_end=hit.page_end,
            language=normalise_language(hit.language),
            effective_from=hit.effective_from,
            # Citation in the parent's language even for a cross-language hit.
            citation=citation_text(hit.title, hit.effective_from, lang,
                                   version_no=hit.version_no,
                                   section_heading=hit.section_heading,
                                   page_start=hit.page_start, page_end=hit.page_end),
            excerpt=sanitize_untrusted(hit.excerpt, EXCERPT_MAX_CHARS),
            retrieval=result.strategy,
            score=hit.score,
            cross_language=hit.cross_language,
        ))
    return KnowledgeSearchOutput(
        query_language=lang,
        excerpts=tuple(excerpts),
        no_answer=None if excerpts else "KNOWLEDGE_NOT_FOUND",
        reason=result.reason,
    )


async def handle(call: CapabilityCall) -> KnowledgeSearchOutput:
    """Search the parent's school. Authorisation: a parent of this tenant
    with the AI feature on; the session is already in ``tenant_scope``."""
    request = call.request
    if not isinstance(request, KnowledgeSearchRequest):
        raise CapabilityError(ErrorCode.INVALID_INPUT, "unexpected request model")
    ctx = call.context
    if ctx.role != "PARENT":
        raise CapabilityError(ErrorCode.NOT_ALLOWED, "knowledge search is for parents")
    if not ctx.has_feature(FEATURE):
        raise CapabilityError(ErrorCode.FEATURE_DISABLED, FEATURE)
    language = request.language or normalise_language(ctx.locale)
    languages, today = await retrieval.school_scope(call.session, ctx.tenant_id)
    result = await retrieval.get_retriever().retrieve(
        call.session, tenant_id=ctx.tenant_id, query=request.query, language=language,
        languages=languages, today=today, limit=MAX_HITS,
    )
    output = build_output(result)
    logger.info("knowledge_search: tenant=%s hits=%d reason=%s cross_language=%s source=%s",
                ctx.tenant_id, output.hit_count, result.reason, result.cross_language,
                call.source)
    return output


SPEC = CapabilitySpec(
    name=NAME,
    kind=CapabilityKind.KNOWLEDGE,
    request_model=KnowledgeSearchRequest,
    result_model=KnowledgeSearchOutput,
    handler=handle,
    requires_features=frozenset({FEATURE}),
    child_scoped=False,
    timeout_s=5.0,
    audit="hash",
)


def _register() -> None:
    try:
        existing = registry.get(NAME)
    except registry.UnknownCapabilityError:
        registry.register(SPEC)
        return
    if existing is not SPEC:
        raise registry.DuplicateCapabilityError(f"capability {NAME!r} is already registered")


_register()
