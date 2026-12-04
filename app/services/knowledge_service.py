"""School knowledge: documents, versions and their lifecycle (design §8.3,
§9.2–9.8, K1), plus the text-search configuration shared by ingestion and
the keyword retriever.

Policy prose only. Structured facts (hours, contacts, term dates, fees)
come from READ capabilities; fee and attendance questions never use
knowledge.

**Model:** a *document* ("Parent Handbook") has *versions*; a version has
*sections* (what reviewers read and the bot cites) and derived *chunks*
(what search indexes). ``knowledge_documents.published_version_id`` is the
only switch for what is searchable, and only chunks of the version's
``index_generation`` are live.

**Version states** (§9.6)::

    UPLOADED → EXTRACTING → EXTRACTED | EXTRACTION_FAILED   (knowledge_ingest job)
    EXTRACTED → IN_REVIEW (submit) → EXTRACTED (return) | APPROVED (approve)
    APPROVED → PUBLISHED (publish now, or the daily lifecycle job on effective_from)
    PUBLISHED → SUPERSEDED (newer version published) | WITHDRAWN | ARCHIVED

An authored (typed) document skips extraction: version 1 is created
``EXTRACTED`` with one section. Every transition runs in one transaction
under a per-document advisory lock and writes a ``knowledge_events`` row.
Publishing swaps the pointer and supersedes the previous version in the
same transaction, so a replacement keeps the old version served until the
new one is published (ADR-17).

**Approval** (§9.8, option C): a SCHOOL_ADMIN approves. When the approver
is an author of the version (uploaded/created, submitted or edited it):
refused if the school set ``allow_self_approval = false``; refused while
``require_second_approver`` is on and the school has two or more active
admins; otherwise allowed and recorded as ``self_approved``. A different
admin can later countersign a self-approved version.

**Search configuration** (``SEARCH_CONFIGS``): per language text-search
config, accent folding, stop words, fuzzy correction and thresholds, used
by ``knowledge_ingest`` (index) and ``wa_bot.retrieval.keyword`` (query).
"""

from __future__ import annotations

import asyncio
import calendar
import hashlib
import logging
import re
import threading
import unicodedata
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import and_, delete, exists, func, insert, literal_column, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import (
    ClassUpException,
    ConflictException,
    ForbiddenException,
    NotFoundException,
    ValidationException,
)
from app.models.file_entity import FileCategory, FileEntity
from app.models.knowledge import (
    OPEN_STATUSES,
    SECTION_BODY_MAX,
    WITHDRAW_REASON_MAX,
    DocumentOrigin,
    KnowledgeChunk,
    KnowledgeDocument,
    KnowledgeDocumentVersion,
    KnowledgeEvent,
    KnowledgeEventType,
    KnowledgeSection,
    StaleReason,
    VersionStatus,
)
from app.models.tenant import Tenant
from app.models.user import Role, User
from app.services import knowledge_text as kt
from app.services.jurisdiction_service import tenant_languages
from app.utils.tenant_context import (
    get_current_user_id,
    get_current_user_id_or_none,
    get_tenant_id,
    get_tenant_id_or_none,
)
from app.utils.tenant_dates import tenant_today

logger = logging.getLogger(__name__)

LANGUAGES: tuple[str, ...] = ("en", "af")
TITLE_MAX = 200
CATEGORY_MAX = 40
QUERY_MAX_CHARS = 300
DEFAULT_REVIEW_MONTHS = 12
EXCERPT_MAX_CHARS = 700
MAX_HITS = 3
KNOWLEDGE_BODY_MAX = SECTION_BODY_MAX  # an authored document's text (one section)

# Upload limits (PDF and DOCX alike). Parsing happens in the
# knowledge_ingest job.
PDF_MAX_PAGES = kt.PDF_MAX_PAGES
PDF_MAX_BYTES = 10 * 1024 * 1024
UPLOAD_MAX_BYTES = PDF_MAX_BYTES
# Parsing (pypdf, python-docx) is CPU-bound: it runs in a worker thread with
# a deadline, and at most PDF_PARSE_CONCURRENCY parses of either format run
# per process (a parse that overruns keeps its slot until its thread ends).
PDF_PARSE_TIMEOUT_S = 120.0
PDF_PARSE_CONCURRENCY = 2
_pdf_parse_slots = threading.BoundedSemaphore(PDF_PARSE_CONCURRENCY)

# Notification type for "knowledge needs review" (string column).
NOTIFICATION_TYPE = "KNOWLEDGE_REVIEW_DUE"
NOTIFICATION_REFERENCE = "knowledge_document"

# Version states in which the content exists as sections (and is indexed).
INDEXED_STATUSES: tuple[str, ...] = (
    VersionStatus.EXTRACTED.value, VersionStatus.IN_REVIEW.value,
    VersionStatus.APPROVED.value, VersionStatus.PUBLISHED.value,
)


# ---------------------------------------------------------------------------
# Search configuration
# ---------------------------------------------------------------------------

# Afrikaans function words. ``simple`` has no stop list and ``dutch`` only
# overlaps in part, so these are removed from queries before they are
# turned into lexemes (documents keep them: positions stay intact).
AF_STOPWORDS: frozenset[str] = frozenset("""
aan al alle almal alleen ander as asb asseblief by daar daardie dan dat die dié dis
dit dus een eers en ek elke enige gaan gedoen gee gesê het hier hoe hom hulle hul
is ja jou jy julle kan kom kry maar mag me meer met mekaar moet my my nee nie
nog nou of om ons onder oor op sal se sê self sien so sodat sonder sy tog toe tot
twee u van vir waar wanneer wat watter wie wil word wys ook baie net soos tussen
daarna daarvan hierdie iemand iets niks reeds steeds weer was were wees
n 'n s na
""".split())

# Words a parent puts in nearly every question (who, the school, question
# phrasing); they carry no topic, so they neither match nor count.
_QUERY_NOISE: dict[str, frozenset[str]] = {
    "en": frozenset({
        "please", "school", "child", "children", "kid", "kids", "son", "daughter", "tell",
        "know", "need", "want", "can", "may", "us", "policy", "rule", "rules",
        "happen", "happens", "get", "come", "back", "find", "go", "much", "many",
        "someone", "something", "anything", "thing", "things", "allowed",
    }),
    "af": frozenset({
        "skool", "kind", "kinders", "kindjie", "beleid", "reël", "reëls", "weet", "nodig",
        "graag", "vertel", "seun", "dogter", "gebeur", "kry", "kom", "terug", "hoeveel",
        "iets", "iemand", "ding", "dinge", "toegelaat", "mag",
    }),
}

_ALLOWED_TS_CONFIGS = frozenset({"english", "simple", "dutch"})


@dataclass(frozen=True, slots=True)
class SearchConfig:
    """How one language is indexed and queried.

    ``fold_accents`` strips diacritics in the app (what ``unaccent`` would
    do, without needing the extension). ``fuzzy`` corrects query words
    that are not in the school's vocabulary to the closest word by
    trigram similarity (pg_trgm's measure, computed in the app).
    """

    ts_config: str
    fold_accents: bool = False
    stopwords: frozenset[str] = frozenset()
    fuzzy: bool = False
    fuzzy_min_similarity: float = 0.45
    min_rank: float = 0.0
    min_coverage: float = 0.5

    def __post_init__(self) -> None:
        if self.ts_config not in _ALLOWED_TS_CONFIGS:
            raise ValueError(f"unsupported text-search config {self.ts_config!r}")
        if not (0.0 <= self.min_coverage <= 1.0):
            raise ValueError("min_coverage must be in [0, 1]")
        if self.min_rank < 0:
            raise ValueError("min_rank must be >= 0")


# Chosen by scripts/eval_knowledge_search.py on tests/fixtures/knowledge_eval.json.
# Article model (2026-12-03): en hit@3 0.943, no-answer precision 0.850;
#   af hit@3 0.889, no-answer precision 0.773; cross-tenant hits 0.
# Chunk model (K1, 2026-12-05) — re-calibrated on chunks with the same
#   script and fixture: phase 1 picks the same configs and thresholds, so
#   nothing changed. Production retriever: en hit@3 0.943, no-answer
#   precision 0.850, recall 0.944; af 0.889 / 0.773 / 0.944; cross-tenant 0
#   (also with --handbook). Answer precision 0.920–0.941 depending on how an
#   exact score tie between two documents falls (design §9.5).
# OPEN (tracker T6): no-answer precision is below 0.9 in both languages
#   (answerable questions with no hit: Afrikaans compounds, paraphrases).
# Accent folding and trigram similarity run in the app, so neither the
# unaccent nor the pg_trgm extension is needed.
SEARCH_CONFIGS: dict[str, SearchConfig] = {
    "en": SearchConfig(
        ts_config="english", fold_accents=False, fuzzy=True,
        min_rank=0.75, min_coverage=0.25,
    ),
    "af": SearchConfig(
        ts_config="dutch", fold_accents=True, stopwords=AF_STOPWORDS, fuzzy=True,
        min_rank=0.75, min_coverage=0.34,
    ),
}


def search_config(language: str) -> SearchConfig:
    return SEARCH_CONFIGS[normalise_language(language)]


def normalise_language(language: str | None) -> str:
    """``en`` or ``af`` (anything else reads as English)."""
    lang = (language or "en").strip().lower()[:2]
    return lang if lang in LANGUAGES else "en"


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------

WORD_RE = re.compile(r"[^\W_]+(?:['’][^\W_]+)*", re.UNICODE)
_UNSAFE_CHARS_RE = kt.UNSAFE_CHARS_RE


def fold_accents(text: str) -> str:
    """Strip diacritics (ê → e, ë → e, ô → o), like Postgres ``unaccent``."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def index_text(text: str, cfg: SearchConfig) -> str:
    return fold_accents(text) if cfg.fold_accents else text


def query_words(query: str, language: str, cfg: SearchConfig) -> list[str]:
    """Query words with stop words and question noise removed."""
    drop = cfg.stopwords | _QUERY_NOISE.get(language, frozenset())
    drop_folded = {fold_accents(s) for s in drop}
    words = []
    for w in WORD_RE.findall(query.lower()):
        w = w.replace("’", "'")
        if w in drop or fold_accents(w) in drop_folded:
            continue
        words.append(index_text(w, cfg))
    return words


def sanitize_untrusted(text: str, max_chars: int = EXCERPT_MAX_CHARS) -> str:
    """Document text made safe to hand to the model and the parent.

    Control, zero-width and bidi characters go, whitespace collapses, and
    braces become parentheses so document text can never look like a
    ``{fN}`` fact placeholder. Capped at ``max_chars`` with an ellipsis.
    """
    cleaned = _UNSAFE_CHARS_RE.sub("", text or "")
    cleaned = cleaned.replace("{", "(").replace("}", ")")
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\s*\n\s*", "\n", cleaned).strip()
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    if len(cleaned) > max_chars:
        cut = cleaned[: max_chars - 1]
        space = cut.rfind(" ")
        if space > max_chars * 0.6:
            cut = cut[:space]
        cleaned = cut.rstrip(" ,;:.") + "…"
    return cleaned


def trigrams(word: str) -> frozenset[str]:
    """pg_trgm's trigram set for one word (two leading blanks, one trailing)."""
    padded = f"  {word.lower()} "
    return frozenset(padded[i:i + 3] for i in range(len(padded) - 2))


def trigram_similarity(a: str, b: str) -> float:
    """pg_trgm ``similarity()`` for two single words."""
    ta, tb = trigrams(a), trigrams(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def tsquery_literal(lexemes: Iterable[str]) -> str:
    """An OR tsquery over already-normalised lexemes (cast, not parsed by a
    dictionary, so a stem is never stemmed twice)."""
    parts = []
    for lex in lexemes:
        escaped = lex.replace("\\", "\\\\").replace("'", "''")
        parts.append(f"'{escaped}'")
    return " | ".join(parts)


def regconfig(cfg: SearchConfig):
    # ts_config is validated against a fixed whitelist in SearchConfig.
    return literal_column(f"'{cfg.ts_config}'::regconfig")


def add_months(d: date, months: int) -> date:
    month_index = d.month - 1 + months
    year = d.year + month_index // 12
    month = month_index % 12 + 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def _lexeme_hits(sentence: str, lexemes: set[str]) -> int:
    words = WORD_RE.findall(sentence)
    score = 0
    for lex in lexemes:
        stem = lex[: max(4, len(lex) - 1)] if len(lex) > 4 else lex
        if any(w.startswith(stem) or (len(w) >= 4 and lex.startswith(w)) for w in words):
            score += 1
    return score


def build_excerpt(body: str, lexemes: set[str], cfg: SearchConfig,
                  max_chars: int = EXCERPT_MAX_CHARS) -> str:
    """The passage of ``body`` that best covers the query, grown around the
    best sentence up to ``max_chars``, sanitised (untrusted text)."""
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", body or "") if s.strip()]
    if not sentences:
        return ""
    folded = [fold_accents(s).lower() for s in sentences]
    lex = {fold_accents(x).lower() for x in lexemes}
    scores = [_lexeme_hits(f, lex) for f in folded]
    best = max(range(len(sentences)), key=lambda i: (scores[i], -i))
    lo = hi = best
    length = len(sentences[best])
    while True:
        grew = False
        if hi + 1 < len(sentences) and length + 1 + len(sentences[hi + 1]) <= max_chars:
            hi += 1
            length += 1 + len(sentences[hi])
            grew = True
        if lo > 0 and length + 1 + len(sentences[lo - 1]) <= max_chars and (
                scores[lo - 1] > 0 or not grew):
            lo -= 1
            length += 1 + len(sentences[lo])
            grew = True
        if not grew:
            break
    return sanitize_untrusted(" ".join(sentences[lo:hi + 1]), max_chars)


# ---------------------------------------------------------------------------
# Index building (used by the service, the ingest job and re-index)
# ---------------------------------------------------------------------------

_INSERT_BATCH = 200


def _vector(cfg: SearchConfig, heading_text: str, text: str, category: str):
    """tsvector: document title + section heading A, category C, text B."""
    rc = regconfig(cfg)
    return (
        func.setweight(func.to_tsvector(rc, index_text(heading_text, cfg)), literal_column("'A'"))
        .op("||")(func.setweight(func.to_tsvector(rc, index_text(category, cfg)),
                                 literal_column("'C'")))
        .op("||")(func.setweight(func.to_tsvector(rc, index_text(text, cfg)),
                                 literal_column("'B'")))
    )


async def next_generation(db: AsyncSession, version: KnowledgeDocumentVersion) -> int:
    highest = (await db.execute(
        select(func.max(KnowledgeChunk.generation)).where(
            KnowledgeChunk.tenant_id == version.tenant_id,
            KnowledgeChunk.version_id == version.id,
        )
    )).scalar_one_or_none() or 0
    return max(highest, version.index_generation or 0) + 1


async def index_chunks(
    db: AsyncSession,
    *,
    document: KnowledgeDocument,
    version: KnowledgeDocumentVersion,
    sections: Sequence[KnowledgeSection],
    generation: int,
    configs: dict[str, SearchConfig] | None = None,
) -> int:
    """Insert the chunks of every section for ``generation`` (in the
    caller's transaction; the caller switches ``index_generation``).
    Returns the number of chunks."""
    cfg = (configs or SEARCH_CONFIGS)[normalise_language(document.language)]
    rows: list[dict[str, Any]] = []
    ordinal = 0
    for section in sorted(sections, key=lambda s: s.ordinal):
        heading_text = " ".join(x for x in (document.title, section.heading) if x)
        for chunk in kt.chunk_section(section.body, page_start=section.page_start,
                                      page_end=section.page_end,
                                      page_offsets=section.page_offsets):
            ordinal += 1
            rows.append({
                "id": uuid.uuid4(),
                "tenant_id": version.tenant_id,
                "version_id": version.id,
                "section_id": section.id,
                "generation": generation,
                "ordinal": ordinal,
                "text": chunk.text,
                "page_start": chunk.page_start,
                "page_end": chunk.page_end,
                "language": normalise_language(document.language),
                "search": _vector(cfg, heading_text, chunk.text, document.category or ""),
            })
    for start in range(0, len(rows), _INSERT_BATCH):
        await db.execute(insert(KnowledgeChunk).values(rows[start:start + _INSERT_BATCH]))
    return len(rows)


# ---------------------------------------------------------------------------
# Upload format (design §9.3)
# ---------------------------------------------------------------------------

FORMAT_MIME = {"pdf": kt.PDF_MIME, "docx": kt.DOCX_MIME}
UPLOAD_MESSAGES = {
    "bad_type": "Only Word (.docx) and PDF files can be added.",
    "old_word": "This looks like an older Word file (.doc) or a password-protected "
                "document. Save it as a Word document (.docx) without a password, or as PDF.",
    "not_docx": "This file is named .docx but is not a Word document. Save it again from "
                "Word or Google Docs, or save it as PDF.",
    "not_pdf": "This file is named .pdf but is not a PDF. Save it again as PDF, or upload "
               "the Word document (.docx).",
    "docx_too_large": "This Word document is too large once unpacked. Save it as PDF, or "
                      "split it into smaller documents.",
    "docx_off": "Word documents can't be added at the moment. Save it as PDF and upload that.",
}


def validate_upload_format(content: bytes, filename: str | None, *,
                           docx_enabled: bool = True) -> str:
    """``"pdf"`` or ``"docx"`` from the bytes (``%PDF-``; a zip that is a
    Word document, python-magic agreeing), or ``ValidationException``. A
    ``.pdf`` / ``.docx`` file name that contradicts the content is refused
    (a renamed file); other names are judged by content alone."""
    def refuse(key: str):
        return ValidationException([{"field": "file", "message": UPLOAD_MESSAGES[key]}])

    name = (filename or "").strip().lower()
    claimed = "pdf" if name.endswith(".pdf") else "docx" if name.endswith(".docx") else None
    if content.startswith(b"%PDF-"):
        fmt = "pdf"
    else:
        problem = kt.check_docx(content)
        if problem is None:
            fmt = "docx"
        elif problem == "TOO_LARGE":
            raise refuse("docx_too_large")
        elif content.startswith(kt.OLE_SIGNATURE):
            raise refuse("old_word")
        elif claimed == "docx":
            raise refuse("not_docx")
        elif claimed == "pdf":
            raise refuse("not_pdf")
        else:
            raise refuse("bad_type")
    if claimed is not None and claimed != fmt:
        raise refuse("not_docx" if claimed == "docx" else "not_pdf")
    if fmt == "docx" and not docx_enabled:
        raise refuse("docx_off")
    return fmt


# ---------------------------------------------------------------------------
# PDF parsing off the event loop
# ---------------------------------------------------------------------------

def _extract_in_slot(content: bytes, extractor: str = "extract_pdf"):
    """Worker-thread body: parse, then give the parse slot back (also when
    the caller has already given up on a parse that overran)."""
    try:
        return getattr(kt, extractor)(content)
    finally:
        _pdf_parse_slots.release()


async def _parse_async(content: bytes, extractor: str, *, timeout: float,
                       slot_wait: float | None):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + (timeout if slot_wait is None else slot_wait)
    while not _pdf_parse_slots.acquire(blocking=False):
        if loop.time() >= deadline:
            raise kt.ExtractionError("TIMEOUT")
        await asyncio.sleep(0.25)
    try:
        future = loop.run_in_executor(None, _extract_in_slot, content, extractor)
    except BaseException:
        _pdf_parse_slots.release()  # never started, so the thread won't release
        raise
    try:
        return await asyncio.wait_for(future, timeout=timeout)
    except TimeoutError as exc:
        logger.warning("knowledge: %s overran %.0fs (%d bytes)", extractor, timeout, len(content))
        raise kt.ExtractionError("TIMEOUT") from exc


async def extract_pdf_async(content: bytes, *, timeout: float = PDF_PARSE_TIMEOUT_S,
                            slot_wait: float | None = None) -> kt.PdfExtraction:
    """``knowledge_text.extract_pdf`` in a worker thread with a deadline.

    Waits up to ``slot_wait`` seconds (default: ``timeout``) for one of the
    ``PDF_PARSE_CONCURRENCY`` parse slots; an overrun raises
    ``ExtractionError("TIMEOUT")``. An overrun thread cannot be killed,
    but it keeps its slot until it ends, so runaway parses can't pile up.
    """
    return await _parse_async(content, "extract_pdf", timeout=timeout, slot_wait=slot_wait)


async def extract_docx_async(content: bytes, *, timeout: float = PDF_PARSE_TIMEOUT_S,
                             slot_wait: float | None = None) -> kt.DocxExtraction:
    """``knowledge_text.extract_docx`` under the same slots and deadline."""
    return await _parse_async(content, "extract_docx", timeout=timeout, slot_wait=slot_wait)


# "Similar published content": sections compared per version, and the words
# of a section that make up its comparison query.
SIMILAR_MAX_SECTIONS = 60
SIMILAR_QUERY_WORDS = 25


def similarity_query(heading: str | None, body: str) -> str:
    """A section's heading plus the start of its text, as a search query."""
    words = (body or "").split()[:SIMILAR_QUERY_WORDS]
    return " ".join(filter(None, [(heading or "").strip(), " ".join(words)]))[:QUERY_MAX_CHARS]


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------

@dataclass
class DocumentView:
    """A document with its (non-deleted) versions, newest first."""

    document: KnowledgeDocument
    versions: list[KnowledgeDocumentVersion] = field(default_factory=list)

    @property
    def published(self) -> KnowledgeDocumentVersion | None:
        pid = self.document.published_version_id
        return next((v for v in self.versions if v.id == pid), None)

    @property
    def latest(self) -> KnowledgeDocumentVersion | None:
        return self.versions[0] if self.versions else None

    @property
    def open_version(self) -> KnowledgeDocumentVersion | None:
        return next((v for v in self.versions if v.status in OPEN_STATUSES), None)


def is_served(document: KnowledgeDocument, version: KnowledgeDocumentVersion,
              today: date, *, file_ok: bool = True) -> bool:
    """Would retrieval serve this version today (§9.6 eligibility, minus
    the language rule and chunk generation, which the retriever adds)."""
    return (
        document.deleted_at is None and document.archived_at is None
        and document.published_version_id == version.id
        and version.status == VersionStatus.PUBLISHED.value
        and version.deleted_at is None
        and version.stale_reason is None
        and version.effective_from <= today
        and (version.effective_to is None or version.effective_to >= today)
        and version.review_due_at >= today
        and file_ok
    )


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

class KnowledgeService:
    """Authoring, ingestion hand-off, governance and lifecycle."""

    # ----------------------------------------------------------------- reads

    async def get_document(self, db: AsyncSession, document_id: uuid.UUID) -> KnowledgeDocument:
        tenant_id = get_tenant_id()
        doc = (await db.execute(
            select(KnowledgeDocument).where(
                KnowledgeDocument.id == document_id,
                KnowledgeDocument.tenant_id == tenant_id,
                KnowledgeDocument.deleted_at.is_(None),
            ).execution_options(populate_existing=True)
        )).scalar_one_or_none()
        if doc is None:
            raise NotFoundException("Document")
        return doc

    async def get_version(self, db: AsyncSession,
                          version_id: uuid.UUID) -> KnowledgeDocumentVersion:
        tenant_id = get_tenant_id()
        version = (await db.execute(
            select(KnowledgeDocumentVersion).where(
                KnowledgeDocumentVersion.id == version_id,
                KnowledgeDocumentVersion.tenant_id == tenant_id,
                KnowledgeDocumentVersion.deleted_at.is_(None),
            ).execution_options(populate_existing=True)
        )).scalar_one_or_none()
        if version is None:
            raise NotFoundException("Version")
        return version

    async def document_view(self, db: AsyncSession, document_id: uuid.UUID) -> DocumentView:
        doc = await self.get_document(db, document_id)
        return DocumentView(doc, await self._versions(db, doc.tenant_id, [doc.id]))

    async def _versions(self, db: AsyncSession, tenant_id: uuid.UUID,
                        document_ids: Sequence[uuid.UUID]) -> list[KnowledgeDocumentVersion]:
        if not document_ids:
            return []
        return list((await db.execute(
            select(KnowledgeDocumentVersion).where(
                KnowledgeDocumentVersion.tenant_id == tenant_id,
                KnowledgeDocumentVersion.document_id.in_(list(document_ids)),
                KnowledgeDocumentVersion.deleted_at.is_(None),
            ).order_by(KnowledgeDocumentVersion.version_no.desc())
            .execution_options(populate_existing=True)
        )).scalars().all())

    async def list_documents(
        self,
        db: AsyncSession,
        *,
        status: str | None = None,
        language: str | None = None,
        stale_only: bool = False,
        needs_countersign: bool = False,
        include_archived: bool = True,
    ) -> list[DocumentView]:
        """Documents with their versions, most recently changed first.
        ``status`` keeps documents that have a version in that state."""
        tenant_id = get_tenant_id()
        if status and status not in VersionStatus.__members__:
            raise ValidationException([{"field": "status", "message": "Unknown status."}])
        conds = [KnowledgeDocument.tenant_id == tenant_id, KnowledgeDocument.deleted_at.is_(None)]
        if language:
            conds.append(KnowledgeDocument.language == normalise_language(language))
        if not include_archived:
            conds.append(KnowledgeDocument.archived_at.is_(None))
        docs = list((await db.execute(
            select(KnowledgeDocument).where(*conds)
            .order_by(KnowledgeDocument.updated_at.desc(), KnowledgeDocument.id)
        )).scalars().all())
        versions = await self._versions(db, tenant_id, [d.id for d in docs])
        by_doc: dict[uuid.UUID, list[KnowledgeDocumentVersion]] = {}
        for v in versions:
            by_doc.setdefault(v.document_id, []).append(v)
        views = [DocumentView(d, by_doc.get(d.id, [])) for d in docs]
        if status:
            views = [v for v in views if any(x.status == status for x in v.versions)]
        if stale_only:
            views = [v for v in views if v.published and v.published.stale_reason]
        if needs_countersign:
            views = [v for v in views if any(
                x.self_approved and x.countersigned_at is None
                and x.status in (VersionStatus.APPROVED.value, VersionStatus.PUBLISHED.value)
                for x in v.versions)]
        return views

    async def sections(self, db: AsyncSession,
                       version_id: uuid.UUID) -> list[KnowledgeSection]:
        tenant_id = get_tenant_id()
        return list((await db.execute(
            select(KnowledgeSection).where(
                KnowledgeSection.tenant_id == tenant_id,
                KnowledgeSection.version_id == version_id,
            ).order_by(KnowledgeSection.ordinal)
            .execution_options(populate_existing=True)
        )).scalars().all())

    async def events(self, db: AsyncSession, document_id: uuid.UUID, *,
                     version_id: uuid.UUID | None = None) -> list[KnowledgeEvent]:
        tenant_id = get_tenant_id()
        conds = [KnowledgeEvent.tenant_id == tenant_id, KnowledgeEvent.document_id == document_id]
        if version_id is not None:
            conds.append(KnowledgeEvent.version_id == version_id)
        return list((await db.execute(
            select(KnowledgeEvent).where(*conds)
            .order_by(KnowledgeEvent.created_at, KnowledgeEvent.id)
        )).scalars().all())

    async def chunk_count(self, db: AsyncSession, version: KnowledgeDocumentVersion) -> int:
        return (await db.execute(
            select(func.count()).select_from(KnowledgeChunk).where(
                KnowledgeChunk.tenant_id == version.tenant_id,
                KnowledgeChunk.version_id == version.id,
                KnowledgeChunk.generation == version.index_generation,
            )
        )).scalar_one()

    async def counts(self, db: AsyncSession) -> dict[str, int]:
        """Versions per status, plus published-but-stale and documents."""
        tenant_id = get_tenant_id()
        rows = (await db.execute(
            select(KnowledgeDocumentVersion.status, func.count()).where(
                KnowledgeDocumentVersion.tenant_id == tenant_id,
                KnowledgeDocumentVersion.deleted_at.is_(None),
            ).group_by(KnowledgeDocumentVersion.status)
        )).all()
        out = {s.value: 0 for s in VersionStatus}
        out.update({status: n for status, n in rows})
        out["STALE"] = (await db.execute(
            select(func.count()).select_from(KnowledgeDocumentVersion).where(
                KnowledgeDocumentVersion.tenant_id == tenant_id,
                KnowledgeDocumentVersion.deleted_at.is_(None),
                KnowledgeDocumentVersion.status == VersionStatus.PUBLISHED.value,
                KnowledgeDocumentVersion.stale_reason.is_not(None),
            )
        )).scalar_one()
        return out

    async def file_available(self, db: AsyncSession,
                             version: KnowledgeDocumentVersion) -> bool:
        if version.source_file_id is None:
            return version.mime_type is None   # authored; an upload whose file row is gone fails
        return (await db.execute(
            select(exists().where(
                FileEntity.tenant_id == version.tenant_id,
                FileEntity.id == version.source_file_id,
                FileEntity.deleted_at.is_(None),
            ))
        )).scalar_one()

    # --------------------------------------------------------------- authoring

    async def create_authored(
        self,
        db: AsyncSession,
        *,
        title: str,
        body: str,
        language: str,
        category: str | None = None,
        effective_from: date | None = None,
        effective_to: date | None = None,
        review_due_at: date | None = None,
    ) -> KnowledgeDocumentVersion:
        """A typed document: version 1 ``EXTRACTED`` with one section,
        indexed (generation 1), ready to submit."""
        tenant_id = get_tenant_id()
        user_id = get_current_user_id()
        tenant = await self._tenant(db, tenant_id)
        await self._check_language(db, tenant, language)
        meta = self._validated_meta(title=title, category=category, language=language)
        body = self._validated_body(body)
        dates = self._validated_dates(effective_from or tenant_today(tenant), effective_to,
                                      review_due_at)
        doc = KnowledgeDocument(id=uuid.uuid4(), tenant_id=tenant_id, origin=DocumentOrigin.AUTHORED.value,
                                created_by=user_id, **meta)
        db.add(doc)
        await db.flush()
        version = KnowledgeDocumentVersion(
            id=uuid.uuid4(), tenant_id=tenant_id, document_id=doc.id, version_no=1,
            status=VersionStatus.EXTRACTED.value, created_by=user_id, extractor="authored",
            **dates,
        )
        db.add(version)
        await db.flush()
        draft = kt.authored_section(body, doc.language)
        await self._replace_sections(db, doc, version, [draft])
        await self._event(db, doc, version, KnowledgeEventType.CREATED, user_id,
                          {"origin": DocumentOrigin.AUTHORED.value})
        await db.commit()
        return version

    async def new_authored_version(
        self,
        db: AsyncSession,
        document_id: uuid.UUID,
        *,
        body: str | None = None,
        effective_from: date | None = None,
        effective_to: date | None = None,
        review_due_at: date | None = None,
    ) -> KnowledgeDocumentVersion:
        """The next version of a document, ``EXTRACTED``: a copy of the
        published (else latest) version's sections, or one section with
        ``body``. The published version keeps serving until this one is
        published."""
        tenant_id = get_tenant_id()
        user_id = get_current_user_id()
        await self._lock_document(db, tenant_id, document_id)
        doc = await self._doc_for_update(db, document_id)
        tenant = await self._tenant(db, tenant_id)
        today = tenant_today(tenant)
        versions = await self._versions(db, tenant_id, [doc.id])
        await self._refuse_open(versions)
        base = next((v for v in versions if v.id == doc.published_version_id), None) or (
            versions[0] if versions else None)
        if body is None and base is None:
            raise ValidationException([{"field": "body", "message": "The text is required."}])
        start = effective_from or max(base.effective_from if base else today, today)
        due = review_due_at
        if due is None and base is not None and base.review_due_at > today:
            due = base.review_due_at
        dates = self._validated_dates(start, effective_to if effective_to is not None
                                      else (base.effective_to if base else None), due)
        if dates["effective_to"] is not None and dates["effective_to"] < dates["effective_from"]:
            dates["effective_to"] = None
        version = KnowledgeDocumentVersion(
            id=uuid.uuid4(), tenant_id=tenant_id, document_id=doc.id,
            version_no=max((v.version_no for v in await self._all_versions(db, doc)), default=0) + 1,
            status=VersionStatus.EXTRACTED.value, created_by=user_id, extractor="authored",
            **dates,
        )
        db.add(version)
        await db.flush()
        if body is not None:
            drafts = [kt.authored_section(self._validated_body(body), doc.language)]
        else:
            drafts = [kt.SectionDraft(ordinal=s.ordinal, heading=s.heading, body=s.body,
                                      page_start=s.page_start, page_end=s.page_end,
                                      page_offsets=tuple(tuple(x) for x in s.page_offsets)
                                      if s.page_offsets else None,
                                      has_table=s.has_table, warnings=tuple(s.warnings or ()))
                      for s in await self.sections(db, base.id)]
        await self._replace_sections(db, doc, version, drafts)
        doc.updated_at = datetime.now(UTC)
        await self._event(db, doc, version, KnowledgeEventType.CREATED, user_id,
                          {"from_version": base.version_no if base and body is None else None})
        await self._commit_unique(db)
        return version

    async def upload(
        self,
        db: AsyncSession,
        *,
        content: bytes,
        filename: str,
        language: str | None = None,
        title: str | None = None,
        category: str | None = None,
        effective_from: date | None = None,
        effective_to: date | None = None,
        review_due_at: date | None = None,
        document_id: uuid.UUID | None = None,
    ) -> KnowledgeDocumentVersion:
        """Store a policy PDF or Word (DOCX) file and create its version
        ``UPLOADED``; the ``knowledge_ingest`` job extracts it. With
        ``document_id`` it is a new version of that document (the published
        one keeps serving until this one is published). Refuses other file
        types (by content, and a ``.pdf`` / ``.docx`` name that contradicts
        the content), files over the size limit and a file already in this
        school's library."""
        from app.config import settings as app_settings
        from app.services.file_service import get_file_service

        tenant_id = get_tenant_id()
        user_id = get_current_user_id()
        tenant = await self._tenant(db, tenant_id)
        if len(content) > min(UPLOAD_MAX_BYTES, app_settings.max_upload_size_bytes):
            raise ValidationException([{"field": "file", "message": "The file is too large."}])
        fmt = validate_upload_format(content, filename,
                                     docx_enabled=app_settings.knowledge_docx_enabled)
        mime, ext = FORMAT_MIME[fmt], f".{fmt}"
        doc: KnowledgeDocument | None = None
        if document_id is not None:
            await self._lock_document(db, tenant_id, document_id)
            doc = await self._doc_for_update(db, document_id)
            if doc.archived_at is not None:
                raise ConflictException("This document is archived.")
            language = doc.language
            await self._refuse_open(await self._versions(db, tenant_id, [doc.id]))
        if not language:
            raise ValidationException([{"field": "language", "message": "Language is required."}])
        await self._check_language(db, tenant, language)
        stem = re.sub(r"\.(?:pdf|docx)$", "", (filename or "document").rsplit("/", 1)[-1],
                      flags=re.IGNORECASE).replace("_", " ").strip()
        meta = self._validated_meta(title=title or stem or "Document", category=category,
                                    language=language)
        dates = self._validated_dates(effective_from or tenant_today(tenant), effective_to,
                                      review_due_at)
        sha = hashlib.sha256(content).hexdigest()
        await self._refuse_duplicate(db, tenant_id, sha)

        file_id = uuid.uuid4()
        safe_name = re.sub(r"[^\w.\- ]+", "_", filename or f"document{ext}")[:200] \
            or f"document{ext}"
        storage_path = f"{tenant_id}/{FileCategory.DOCUMENT.value}/knowledge/{file_id}{ext}"
        try:
            await get_file_service().put_object(storage_path, content, mime)
        except Exception as exc:
            logger.warning("knowledge: storing an upload failed (%s)", type(exc).__name__)
            raise ClassUpException("The file could not be stored. Please try again.",
                                   status_code=503) from exc
        db.add(FileEntity(
            id=file_id, tenant_id=tenant_id, storage_path=storage_path, original_name=safe_name,
            content_type=mime, file_size=len(content),
            file_category=FileCategory.DOCUMENT.value, uploaded_by=user_id,
        ))
        if doc is None:
            doc = KnowledgeDocument(id=uuid.uuid4(), tenant_id=tenant_id,
                                    origin=DocumentOrigin.UPLOAD.value, created_by=user_id, **meta)
            db.add(doc)
            version_no = 1
        else:
            version_no = max((v.version_no for v in await self._all_versions(db, doc)),
                             default=0) + 1
            doc.updated_at = datetime.now(UTC)
        await db.flush()
        version = KnowledgeDocumentVersion(
            id=uuid.uuid4(), tenant_id=tenant_id, document_id=doc.id, version_no=version_no,
            status=VersionStatus.UPLOADED.value, source_file_id=file_id, content_sha256=sha,
            mime_type=mime, created_by=user_id, **dates,
        )
        db.add(version)
        await db.flush()
        await self._event(db, doc, version, KnowledgeEventType.UPLOADED, user_id,
                          {"file_id": str(file_id), "bytes": len(content), "sha256": sha,
                           "format": fmt})
        await self._commit_unique(db, sha=sha)
        await self.enqueue_ingest(version)
        return version

    async def enqueue_ingest(self, version: KnowledgeDocumentVersion) -> str:
        from app.jobs import enqueue

        return await enqueue("knowledge_ingest", version_id=str(version.id),
                             tenant_id=str(version.tenant_id))

    async def retry_ingestion(self, db: AsyncSession,
                              version_id: uuid.UUID) -> KnowledgeDocumentVersion:
        """Run extraction again for a failed (or stuck) upload."""
        from app.services.knowledge_ingest import STUCK_AFTER

        version, doc = await self._locked_version(db, version_id)
        stuck = (version.status in (VersionStatus.UPLOADED.value, VersionStatus.EXTRACTING.value)
                 and version.updated_at < datetime.now(UTC) - STUCK_AFTER)
        if version.status != VersionStatus.EXTRACTION_FAILED.value and not stuck:
            raise ConflictException("Only a failed or stuck upload can be retried.")
        version.status = VersionStatus.UPLOADED.value
        version.ingest_attempts = 0
        version.updated_at = datetime.now(UTC)
        await db.commit()
        await self.enqueue_ingest(version)
        return version

    async def update_document(self, db: AsyncSession, document_id: uuid.UUID, *,
                              title: str | None = None,
                              category: str | None = None) -> KnowledgeDocument:
        """Rename / re-categorise a document. Its chunks carry the title
        and category, so the live versions are re-indexed in the same
        transaction."""
        tenant_id = get_tenant_id()
        await self._lock_document(db, tenant_id, document_id)
        doc = await self._doc_for_update(db, document_id)
        meta = self._validated_meta(title=title if title is not None else doc.title,
                                    category=category if category is not None else doc.category,
                                    language=doc.language)
        doc.title, doc.category = meta["title"], meta["category"]
        doc.updated_at = datetime.now(UTC)
        await db.flush()
        for v in await self._versions(db, tenant_id, [doc.id]):
            if v.status in INDEXED_STATUSES and v.index_generation > 0:
                await self._reindex_locked(db, doc, v, actor=get_current_user_id_or_none(),
                                           reason="document_renamed")
        await db.commit()
        return doc

    async def update_version(self, db: AsyncSession, version_id: uuid.UUID,
                             data: dict) -> KnowledgeDocumentVersion:
        """Change a version's dates before it is submitted."""
        version, doc = await self._locked_version(db, version_id)
        if version.status not in (VersionStatus.UPLOADED.value, VersionStatus.EXTRACTING.value,
                                  VersionStatus.EXTRACTION_FAILED.value,
                                  VersionStatus.EXTRACTED.value):
            raise ConflictException("Dates can only be changed before the version is submitted.")
        start = data.get("effective_from", version.effective_from)
        due = data.get("review_due_at")
        if due is None and "effective_from" not in data:
            due = version.review_due_at
        dates = self._validated_dates(start, data.get("effective_to", version.effective_to), due)
        for key, value in dates.items():
            setattr(version, key, value)
        version.updated_at = datetime.now(UTC)
        await db.commit()
        return version

    async def edit_section(
        self,
        db: AsyncSession,
        version_id: uuid.UUID,
        section_id: uuid.UUID,
        *,
        body: str,
        heading: str | None = None,
    ) -> KnowledgeSection:
        """A reviewer's correction of one section (``EXTRACTED`` only). The
        version is re-chunked into a new generation in the same transaction."""
        user_id = get_current_user_id()
        version, doc = await self._locked_version(db, version_id)
        if version.status != VersionStatus.EXTRACTED.value:
            raise ConflictException("Sections can only be edited before the version is "
                                    "submitted (return it from review first).")
        section = (await db.execute(
            select(KnowledgeSection).where(
                KnowledgeSection.tenant_id == version.tenant_id,
                KnowledgeSection.version_id == version.id,
                KnowledgeSection.id == section_id,
            ).with_for_update().execution_options(populate_existing=True)
        )).scalar_one_or_none()
        if section is None:
            raise NotFoundException("Section")
        body = self._validated_body(body)
        if heading is not None:
            heading = heading.strip()[:kt.HEADING_MAX] or None
            section.heading = heading
        changed = body != section.body
        section.body = body
        if changed:
            section.page_offsets = None
        section.warnings = kt.text_warnings(f"{section.heading or ''}\n{body}", doc.language,
                                            has_table=section.has_table)
        now = datetime.now(UTC)
        section.edited_by, section.edited_at, section.updated_at = user_id, now, now
        version.updated_at = now
        await db.flush()
        await self._event(db, doc, version, KnowledgeEventType.SECTION_EDITED, user_id,
                          {"section_id": str(section.id), "ordinal": section.ordinal,
                           "chars": len(body)})
        await self._reindex_locked(db, doc, version, actor=user_id, reason="section_edited",
                                   event=False)
        await db.commit()
        return section

    async def delete_version(self, db: AsyncSession, version_id: uuid.UUID) -> None:
        """Remove a version that was never approved. A document left with
        no versions is removed too."""
        user_id = get_current_user_id()
        version, doc = await self._locked_version(db, version_id)
        if version.status not in (VersionStatus.UPLOADED.value, VersionStatus.EXTRACTION_FAILED.value,
                                  VersionStatus.EXTRACTED.value, VersionStatus.EXTRACTING.value):
            raise ConflictException("Only a version that is not in review or approved can be "
                                    "deleted. Withdraw or archive a published one instead.")
        now = datetime.now(UTC)
        version.deleted_at = now
        version.status = VersionStatus.ARCHIVED.value
        version.archived_at = now
        await db.flush()
        await self._event(db, doc, version, KnowledgeEventType.DELETED, user_id, {})
        others = [v for v in await self._versions(db, doc.tenant_id, [doc.id]) if v.id != version.id]
        if not others:
            doc.deleted_at = now
        await db.commit()

    # ------------------------------------------------------------- lifecycle

    async def submit(self, db: AsyncSession, version_id: uuid.UUID) -> KnowledgeDocumentVersion:
        user_id = get_current_user_id()
        version, doc = await self._locked_version(db, version_id)
        if version.status != VersionStatus.EXTRACTED.value:
            raise ConflictException("Only an extracted version can be submitted for review.")
        if version.stale_reason == StaleReason.SOURCE_DELETED.value:
            raise ConflictException("The source file of this version was deleted. "
                                    "Upload the document again.")
        if version.index_generation <= 0 or not await self.sections(db, version.id):
            raise ConflictException("This version has no text to review yet.")
        await self._check_language(db, await self._tenant(db, doc.tenant_id), doc.language)
        now = datetime.now(UTC)
        version.status = VersionStatus.IN_REVIEW.value
        version.submitted_by, version.submitted_at, version.updated_at = user_id, now, now
        await self._event(db, doc, version, KnowledgeEventType.SUBMITTED, user_id, {})
        await db.commit()
        return version

    async def return_to_author(self, db: AsyncSession, version_id: uuid.UUID, *,
                               reason: str | None = None) -> KnowledgeDocumentVersion:
        """IN_REVIEW → EXTRACTED (sections can be edited again)."""
        user_id = get_current_user_id()
        version, doc = await self._locked_version(db, version_id)
        if version.status != VersionStatus.IN_REVIEW.value:
            raise ConflictException("Only a version in review can be returned.")
        version.status = VersionStatus.EXTRACTED.value
        version.submitted_at = None
        version.updated_at = datetime.now(UTC)
        await self._event(db, doc, version, KnowledgeEventType.RETURNED, user_id,
                          {"reason": (reason or "").strip()[:WITHDRAW_REASON_MAX] or None})
        await db.commit()
        return version

    async def approve(self, db: AsyncSession, version_id: uuid.UUID) -> KnowledgeDocumentVersion:
        """IN_REVIEW → APPROVED under the approval rule (module docstring).
        Not searchable until published."""
        approver = get_current_user_id()
        version, doc = await self._locked_version(db, version_id)
        if version.status != VersionStatus.IN_REVIEW.value:
            raise ConflictException("Only a version in review can be approved.")
        tenant = await self._tenant(db, doc.tenant_id)
        await self._check_language(db, tenant, doc.language)
        if version.stale_reason == StaleReason.SOURCE_DELETED.value:
            raise ConflictException("The source file of this version was deleted.")
        self_approved = await self._check_approver(db, tenant, version, approver)
        now = datetime.now(UTC)
        version.status = VersionStatus.APPROVED.value
        version.approved_by, version.approved_at = approver, now
        version.self_approved = self_approved
        version.updated_at = now
        await self._event(db, doc, version, KnowledgeEventType.APPROVED, approver,
                          {"self_approved": self_approved})
        await db.commit()
        return version

    async def publish(self, db: AsyncSession, version_id: uuid.UUID) -> KnowledgeDocumentVersion:
        """APPROVED → PUBLISHED now: pointer swap + the previous version
        SUPERSEDED in one transaction. A version that starts later is
        published by the daily lifecycle job on its start date."""
        actor = get_current_user_id()
        version, doc = await self._locked_version(db, version_id)
        if version.status != VersionStatus.APPROVED.value:
            raise ConflictException("Only an approved version can be published.")
        if doc.archived_at is not None:
            raise ConflictException("This document is archived.")
        tenant = await self._tenant(db, doc.tenant_id)
        await self._check_language(db, tenant, doc.language)
        today = tenant_today(tenant)
        if version.effective_from > today:
            raise ConflictException(
                f"This version starts on {version.effective_from.isoformat()} and is published "
                "automatically on that day; the current version keeps answering until then.")
        if version.effective_to is not None and version.effective_to < today:
            raise ConflictException("This version's end date has passed.")
        if version.stale_reason == StaleReason.SOURCE_DELETED.value:
            raise ConflictException("The source file of this version was deleted.")
        await self._do_publish(db, doc, version, actor, scheduled=False)
        await db.commit()
        logger.info("knowledge: published document %s v%s (tenant %s)",
                    doc.id, version.version_no, doc.tenant_id)
        return version

    async def _do_publish(self, db: AsyncSession, doc: KnowledgeDocument,
                          version: KnowledgeDocumentVersion, actor: uuid.UUID | None, *,
                          scheduled: bool) -> None:
        now = datetime.now(UTC)
        previous = None
        if doc.published_version_id and doc.published_version_id != version.id:
            previous = (await db.execute(
                select(KnowledgeDocumentVersion).where(
                    KnowledgeDocumentVersion.tenant_id == doc.tenant_id,
                    KnowledgeDocumentVersion.id == doc.published_version_id,
                ).with_for_update().execution_options(populate_existing=True)
            )).scalar_one_or_none()
        if previous is not None and previous.status == VersionStatus.PUBLISHED.value:
            previous.status = VersionStatus.SUPERSEDED.value
            previous.superseded_at = now
            previous.updated_at = now
            await self._event(db, doc, previous, KnowledgeEventType.SUPERSEDED, actor,
                              {"by_version": version.version_no})
        version.status = VersionStatus.PUBLISHED.value
        version.published_at = now
        version.updated_at = now
        doc.published_version_id = version.id
        doc.updated_at = now
        await db.flush()
        await self._event(db, doc, version, KnowledgeEventType.PUBLISHED, actor,
                          {"scheduled": scheduled,
                           "superseded_version": previous.version_no if previous else None})

    async def withdraw(self, db: AsyncSession, version_id: uuid.UUID, *,
                       reason: str) -> KnowledgeDocumentVersion:
        """Stop serving a published version **now** (e.g. a legally wrong
        policy). The document then has no published version."""
        actor = get_current_user_id()
        reason = (reason or "").strip()
        if not reason:
            raise ValidationException([{"field": "reason", "message": "Give a reason."}])
        version, doc = await self._locked_version(db, version_id)
        if version.status != VersionStatus.PUBLISHED.value:
            raise ConflictException("Only a published version can be withdrawn.")
        now = datetime.now(UTC)
        version.status = VersionStatus.WITHDRAWN.value
        version.withdrawn_by, version.withdrawn_at = actor, now
        version.withdraw_reason = reason[:WITHDRAW_REASON_MAX]
        version.updated_at = now
        if doc.published_version_id == version.id:
            doc.published_version_id = None
        doc.updated_at = now
        await self._event(db, doc, version, KnowledgeEventType.WITHDRAWN, actor,
                          {"reason": version.withdraw_reason})
        await db.commit()
        return version

    async def archive_document(self, db: AsyncSession,
                               document_id: uuid.UUID) -> KnowledgeDocument:
        """Take a document out of use: its published and open versions
        become ARCHIVED (history is kept)."""
        actor = get_current_user_id()
        tenant_id = get_tenant_id()
        await self._lock_document(db, tenant_id, document_id)
        doc = await self._doc_for_update(db, document_id)
        if doc.archived_at is not None:
            raise ConflictException("This document is already archived.")
        now = datetime.now(UTC)
        versions = list((await db.execute(
            select(KnowledgeDocumentVersion).where(
                KnowledgeDocumentVersion.tenant_id == tenant_id,
                KnowledgeDocumentVersion.document_id == doc.id,
                KnowledgeDocumentVersion.deleted_at.is_(None),
            ).with_for_update().execution_options(populate_existing=True)
        )).scalars().all())
        archived = []
        for v in versions:
            if v.status == VersionStatus.PUBLISHED.value or v.status in OPEN_STATUSES:
                v.status = VersionStatus.ARCHIVED.value
                v.archived_at = now
                v.updated_at = now
                archived.append(v.version_no)
        doc.published_version_id = None
        doc.archived_at = now
        doc.updated_at = now
        await db.flush()
        await self._event(db, doc, None, KnowledgeEventType.ARCHIVED, actor,
                          {"versions": sorted(archived)})
        await db.commit()
        return doc

    async def countersign(self, db: AsyncSession,
                          version_id: uuid.UUID) -> KnowledgeDocumentVersion:
        """A second admin confirms a self-approved version."""
        actor = get_current_user_id()
        version, doc = await self._locked_version(db, version_id)
        if not version.self_approved:
            raise ConflictException("Only a self-approved version needs a countersignature.")
        if version.countersigned_at is not None:
            raise ConflictException("This version is already countersigned.")
        if version.status not in (VersionStatus.APPROVED.value, VersionStatus.PUBLISHED.value):
            raise ConflictException("Only an approved or published version can be countersigned.")
        if actor == version.approved_by or actor in await self._authors(db, version):
            raise ForbiddenException("A different school admin must countersign.")
        now = datetime.now(UTC)
        version.countersigned_by, version.countersigned_at = actor, now
        version.updated_at = now
        await self._event(db, doc, version, KnowledgeEventType.COUNTERSIGNED, actor, {})
        await db.commit()
        return version

    async def renew_review(self, db: AsyncSession, version_id: uuid.UUID,
                           review_due_at: date | None = None) -> KnowledgeDocumentVersion:
        """An admin confirms a published (or approved) version is still
        accurate: the review date moves on, REVIEW_OVERDUE is cleared."""
        actor = get_current_user_id()
        version, doc = await self._locked_version(db, version_id)
        if version.status not in (VersionStatus.PUBLISHED.value, VersionStatus.APPROVED.value):
            raise ConflictException("Only a published or approved version can be re-reviewed.")
        if version.stale_reason not in (None, StaleReason.REVIEW_OVERDUE.value):
            raise ConflictException("The source file of this version was deleted; "
                                    "upload the document again instead.")
        today = tenant_today(await self._tenant(db, doc.tenant_id))
        new_due = review_due_at or add_months(today, DEFAULT_REVIEW_MONTHS)
        if new_due <= today:
            raise ValidationException([{"field": "review_due_at",
                                        "message": "The next review must be in the future."}])
        version.review_due_at = new_due
        version.stale_reason = None
        version.updated_at = datetime.now(UTC)
        await self._event(db, doc, version, KnowledgeEventType.REVIEW_RENEWED, actor,
                          {"review_due_at": new_due.isoformat()})
        await db.commit()
        return version

    # ----------------------------------------------------------- settings

    async def get_settings(self, db: AsyncSession) -> dict:
        return knowledge_settings(await self._tenant(db, get_tenant_id()))

    async def update_settings(self, db: AsyncSession, *,
                              require_second_approver: bool | None = None,
                              allow_self_approval: bool | None = None) -> dict:
        tenant = await self._tenant(db, get_tenant_id())
        settings = dict(tenant.settings or {})
        knowledge = dict(settings.get("knowledge") or {})
        if require_second_approver is not None:
            knowledge["require_second_approver"] = bool(require_second_approver)
        if allow_self_approval is not None:
            knowledge["allow_self_approval"] = bool(allow_self_approval)
        settings["knowledge"] = knowledge
        tenant.settings = settings
        await db.commit()
        return knowledge_settings(tenant)

    async def approval_rule(self, db: AsyncSession) -> dict:
        """The school's approval settings and what they mean right now."""
        tenant_id = get_tenant_id()
        tenant = await self._tenant(db, tenant_id)
        admins = await self._active_admin_count(db, tenant_id)
        s = knowledge_settings(tenant)
        return {**s, "active_admins": admins,
                "second_approver_required": (not s["allow_self_approval"])
                or (s["require_second_approver"] and admins >= 2)}

    async def approval_check(self, db: AsyncSession,
                             version: KnowledgeDocumentVersion) -> dict:
        """What the approval rule (§9.8) means for the current admin and
        this version, so the review page can explain a block before the
        admin presses Approve. ``reason``: ``SELF_APPROVAL_OFF`` or
        ``SECOND_APPROVER`` when blocked."""
        user_id = get_current_user_id()
        tenant = await self._tenant(db, version.tenant_id)
        authors = await self._authors(db, version)
        is_author = user_id in authors
        rule = knowledge_settings(tenant)
        out = {"is_author": is_author, "allowed": True, "self_approval": is_author,
               "reason": None,
               "can_countersign": user_id != version.approved_by and not is_author}
        if is_author and not rule["allow_self_approval"]:
            out.update(allowed=False, reason="SELF_APPROVAL_OFF")
        elif (is_author and rule["require_second_approver"]
              and await self._active_admin_count(db, tenant.id) >= 2):
            out.update(allowed=False, reason="SECOND_APPROVER")
        return out

    async def similar_published(self, db: AsyncSession, version_id: uuid.UUID, *,
                                per_section: int = 2,
                                max_sections: int = SIMILAR_MAX_SECTIONS) -> list[dict]:
        """"Similar published content" (§10.7): for each section of a
        version, the closest live sections of the school's **other**
        documents, found with the keyword retriever (same eligibility and
        thresholds as the WhatsApp assistant; no fuzzy correction).
        Returns ``[{section, hits}]`` for sections with a match only."""
        from dataclasses import replace

        from app.services.wa_bot.retrieval.keyword import KeywordRetriever
        from app.services.wa_bot.retrieval.port import school_scope

        tenant_id = get_tenant_id()
        version = await self.get_version(db, version_id)
        doc = await self.get_document(db, version.document_id)
        languages, today = await school_scope(db, tenant_id)
        if doc.language not in languages:
            return []
        retriever = KeywordRetriever(
            {lang: replace(cfg, fuzzy=False) for lang, cfg in SEARCH_CONFIGS.items()})
        out: list[dict] = []
        for section in (await self.sections(db, version.id))[:max_sections]:
            query = similarity_query(section.heading, section.body)
            if not query:
                continue
            result = await retriever.retrieve(
                db, tenant_id=tenant_id, query=query, language=doc.language,
                languages=(doc.language,), today=today, limit=MAX_HITS + per_section)
            hits = [h for h in result.hits if h.document_id != doc.id][:per_section]
            if hits:
                out.append({"section": section, "hits": hits})
        return out

    # ----------------------------------------------------------- lifecycle job

    async def run_lifecycle(
        self, db: AsyncSession, tenant_id: uuid.UUID, *, today: date | None = None,
        notify: bool = True,
    ) -> dict[str, int] | None:
        """Daily (``knowledge_lifecycle``), idempotent:

        1. publish APPROVED versions whose start date has come (pointer
           swap + supersede, one transaction per document);
        2. mark published versions past their review date REVIEW_OVERDUE
           and those whose source file is gone SOURCE_DELETED (they stop
           being served) and notify the school's admins about new ones.
        """
        tenant = await self._tenant(db, tenant_id)
        today = today or tenant_today(tenant)
        published = await self._publish_due(db, tenant_id, today)
        now = datetime.now(UTC)
        kdv = KnowledgeDocumentVersion
        base = and_(
            kdv.tenant_id == tenant_id, kdv.deleted_at.is_(None),
            kdv.status == VersionStatus.PUBLISHED.value, kdv.stale_reason.is_(None),
        )
        source_gone = and_(
            kdv.mime_type.is_not(None),
            or_(kdv.source_file_id.is_(None),
                exists().where(FileEntity.tenant_id == tenant_id,
                               FileEntity.id == kdv.source_file_id,
                               FileEntity.deleted_at.is_not(None))),
        )
        # Each UPDATE re-checks its whole condition (RETURNING), so an
        # admin's renewal committed meanwhile is never overwritten.
        deleted = list((await db.execute(
            update(kdv).where(base, source_gone)
            .values(stale_reason=StaleReason.SOURCE_DELETED.value, updated_at=now)
            .returning(kdv.id, kdv.document_id)
            .execution_options(synchronize_session=False)
        )).all())
        overdue = list((await db.execute(
            update(kdv).where(base, kdv.review_due_at < today)
            .values(stale_reason=StaleReason.REVIEW_OVERDUE.value, updated_at=now)
            .returning(kdv.id, kdv.document_id)
            .execution_options(synchronize_session=False)
        )).all())
        for rows, reason in ((deleted, StaleReason.SOURCE_DELETED),
                             (overdue, StaleReason.REVIEW_OVERDUE)):
            for vid, did in rows:
                db.add(KnowledgeEvent(id=uuid.uuid4(), tenant_id=tenant_id, document_id=did,
                                      version_id=vid, event=KnowledgeEventType.MARKED_STALE.value,
                                      detail={"reason": reason.value, "job": True}))
        await db.flush()
        stale = len(deleted) + len(overdue)
        if stale and notify:
            await self._notify_admins(db, tenant, stale,
                                      first_id=(overdue or deleted)[0][1])
        await db.commit()
        if not (stale or published):
            return None
        return {"published": published, "review_overdue": len(overdue),
                "source_deleted": len(deleted)}

    async def _publish_due(self, db: AsyncSession, tenant_id: uuid.UUID, today: date) -> int:
        kdv, kdoc = KnowledgeDocumentVersion, KnowledgeDocument
        due = list((await db.execute(
            select(kdv.id, kdv.document_id).join(
                kdoc, and_(kdoc.tenant_id == kdv.tenant_id, kdoc.id == kdv.document_id))
            .where(kdv.tenant_id == tenant_id, kdoc.tenant_id == tenant_id,
                   kdv.deleted_at.is_(None), kdoc.deleted_at.is_(None), kdoc.archived_at.is_(None),
                   kdv.status == VersionStatus.APPROVED.value,
                   kdv.stale_reason.is_(None),
                   kdv.effective_from <= today,
                   or_(kdv.effective_to.is_(None), kdv.effective_to >= today))
            .order_by(kdv.effective_from, kdv.id)
        )).all())
        count = 0
        for version_id, document_id in due:
            await self._lock_document(db, tenant_id, document_id)
            doc = (await db.execute(
                select(kdoc).where(kdoc.tenant_id == tenant_id, kdoc.id == document_id)
                .with_for_update().execution_options(populate_existing=True)
            )).scalar_one()
            version = (await db.execute(
                select(kdv).where(kdv.tenant_id == tenant_id, kdv.id == version_id)
                .with_for_update().execution_options(populate_existing=True)
            )).scalar_one()
            if version.status != VersionStatus.APPROVED.value or doc.archived_at is not None:
                continue
            await self._do_publish(db, doc, version, None, scheduled=True)
            await db.commit()
            count += 1
            logger.info("knowledge: scheduled publish of document %s v%s (tenant %s)",
                        doc.id, version.version_no, tenant_id)
        return count

    async def mark_source_deleted(self, db: AsyncSession, file_id: uuid.UUID) -> int:
        """The source file was deleted: its versions stop being served
        (SOURCE_DELETED; in the caller's transaction). Returns the count."""
        tenant_id = get_tenant_id()
        kdv = KnowledgeDocumentVersion
        rows = list((await db.execute(
            update(kdv).where(
                kdv.tenant_id == tenant_id, kdv.source_file_id == file_id, kdv.deleted_at.is_(None),
                kdv.status.not_in((VersionStatus.SUPERSEDED.value, VersionStatus.WITHDRAWN.value,
                                 VersionStatus.ARCHIVED.value)),
                or_(kdv.stale_reason.is_(None), kdv.stale_reason == StaleReason.REVIEW_OVERDUE.value),
            )
            .values(stale_reason=StaleReason.SOURCE_DELETED.value, updated_at=datetime.now(UTC))
            .returning(kdv.id, kdv.document_id)
            .execution_options(synchronize_session=False)
        )).all())
        actor = get_current_user_id_or_none()
        for vid, did in rows:
            db.add(KnowledgeEvent(id=uuid.uuid4(), tenant_id=tenant_id, document_id=did,
                                  version_id=vid, actor_user_id=actor,
                                  event=KnowledgeEventType.MARKED_STALE.value,
                                  detail={"reason": StaleReason.SOURCE_DELETED.value}))
        if rows:
            logger.info("knowledge: %d version(s) marked SOURCE_DELETED (tenant %s)",
                        len(rows), tenant_id)
        return len(rows)

    async def _notify_admins(self, db: AsyncSession, tenant: Tenant, count: int,
                             first_id: uuid.UUID) -> None:
        from app.services.i18n_service import get_i18n_service
        from app.services.notification_service import get_notification_service

        admins = list((await db.execute(
            select(User.id, User.language).where(
                User.tenant_id == tenant.id,
                User.role == Role.SCHOOL_ADMIN.value,
                User.is_active.is_(True),
                User.deleted_at.is_(None),
            )
        )).all())
        if not admins:
            return
        i18n = get_i18n_service()
        svc = get_notification_service()
        by_lang: dict[str, list[uuid.UUID]] = {}
        for admin_id, lang in admins:
            by_lang.setdefault(normalise_language(lang), []).append(admin_id)
        for lang, ids in by_lang.items():
            await svc.create_bulk_notifications(
                db, ids,
                title=i18n.t("knowledge.notify_stale_title", lang),
                body=i18n.t("knowledge.notify_stale_body", lang, count=count),
                notification_type=NOTIFICATION_TYPE,
                reference_type=NOTIFICATION_REFERENCE,
                reference_id=first_id,
                tenant_id=tenant.id,
                commit=False,
            )

    # ----------------------------------------------------------- servability

    async def has_servable_documents(
        self, db: AsyncSession, tenant_id: uuid.UUID, *, today: date | None = None,
    ) -> bool:
        """True when retrieval could return anything for this school today
        (a published, eligible, indexed version in an allowed language).
        The WhatsApp AI is offered the knowledge tool only then."""
        from app.services.wa_bot.retrieval import eligibility

        self._check_tenant(tenant_id)
        tenant = await self._tenant(db, tenant_id)
        today = today or tenant_today(tenant)
        languages = await self.languages_for(db, tenant)
        return await eligibility.any_eligible(db, tenant_id, languages, today)

    # Kept for callers written against the article model.
    has_servable_articles = has_servable_documents

    # -------------------------------------------------------------- internals

    def _check_tenant(self, tenant_id: uuid.UUID) -> None:
        current = get_tenant_id_or_none()
        if current is not None and current != tenant_id:
            raise ForbiddenException("Knowledge search is scoped to the current school.")

    async def languages_for(self, db: AsyncSession, tenant: Tenant) -> tuple[str, ...]:
        """Document languages this school may use: Afrikaans only for
        South African schools (jurisdiction rule), English always."""
        allowed = await tenant_languages(db, tenant)
        return tuple(lang for lang in LANGUAGES if lang in allowed) or ("en",)

    async def _check_language(self, db: AsyncSession, tenant: Tenant, language: str | None) -> None:
        lang = (language or "").strip().lower()
        if lang in LANGUAGES and lang not in await self.languages_for(db, tenant):
            raise ValidationException([{
                "field": "language",
                "message": "Afrikaans documents are only available for schools in South Africa.",
            }])

    async def _tenant(self, db: AsyncSession, tenant_id: uuid.UUID) -> Tenant:
        tenant = (await db.execute(
            select(Tenant).where(Tenant.id == tenant_id)
            .execution_options(populate_existing=True)
        )).scalar_one_or_none()
        if tenant is None:
            raise NotFoundException("School")
        return tenant

    async def _lock_document(self, db: AsyncSession, tenant_id: uuid.UUID,
                             document_id: uuid.UUID) -> None:
        """Transaction-scoped advisory lock on one document (all versions),
        taken before any row lock so every transition queues in one order."""
        await db.execute(
            select(func.pg_advisory_xact_lock(
                func.hashtextextended(f"knowledge:{tenant_id}:{document_id}", 0)))
        )

    async def _doc_for_update(self, db: AsyncSession,
                              document_id: uuid.UUID) -> KnowledgeDocument:
        tenant_id = get_tenant_id()
        doc = (await db.execute(
            select(KnowledgeDocument).where(
                KnowledgeDocument.id == document_id,
                KnowledgeDocument.tenant_id == tenant_id,
                KnowledgeDocument.deleted_at.is_(None),
            ).with_for_update().execution_options(populate_existing=True)
        )).scalar_one_or_none()
        if doc is None:
            raise NotFoundException("Document")
        return doc

    async def _locked_version(
        self, db: AsyncSession, version_id: uuid.UUID,
    ) -> tuple[KnowledgeDocumentVersion, KnowledgeDocument]:
        """The version and its document, locked (advisory lock on the
        document first, then the rows)."""
        tenant_id = get_tenant_id()
        document_id = (await db.execute(
            select(KnowledgeDocumentVersion.document_id).where(
                KnowledgeDocumentVersion.id == version_id,
                KnowledgeDocumentVersion.tenant_id == tenant_id,
                KnowledgeDocumentVersion.deleted_at.is_(None),
            )
        )).scalar_one_or_none()
        if document_id is None:
            raise NotFoundException("Version")
        await self._lock_document(db, tenant_id, document_id)
        doc = await self._doc_for_update(db, document_id)
        version = (await db.execute(
            select(KnowledgeDocumentVersion).where(
                KnowledgeDocumentVersion.id == version_id,
                KnowledgeDocumentVersion.tenant_id == tenant_id,
                KnowledgeDocumentVersion.deleted_at.is_(None),
            ).with_for_update().execution_options(populate_existing=True)
        )).scalar_one_or_none()
        if version is None:
            raise NotFoundException("Version")
        return version, doc

    async def _all_versions(self, db: AsyncSession,
                            doc: KnowledgeDocument) -> list[KnowledgeDocumentVersion]:
        """Every version incl. deleted ones (version numbers are never reused)."""
        return list((await db.execute(
            select(KnowledgeDocumentVersion).where(
                KnowledgeDocumentVersion.tenant_id == doc.tenant_id,
                KnowledgeDocumentVersion.document_id == doc.id,
            )
        )).scalars().all())

    async def _refuse_open(self, versions: Sequence[KnowledgeDocumentVersion]) -> None:
        open_version = next((v for v in versions if v.status in OPEN_STATUSES), None)
        if open_version is not None:
            raise ConflictException(
                f"Version {open_version.version_no} of this document is still being prepared "
                f"({open_version.status}). Finish, publish or delete it first.")

    async def _refuse_duplicate(self, db: AsyncSession, tenant_id: uuid.UUID, sha: str) -> None:
        """Same file as a live version of this school? (Never compared
        across schools.)"""
        row = (await db.execute(
            select(KnowledgeDocument.title, KnowledgeDocumentVersion.version_no,
                   KnowledgeDocumentVersion.status)
            .join(KnowledgeDocument, and_(
                KnowledgeDocument.tenant_id == KnowledgeDocumentVersion.tenant_id,
                KnowledgeDocument.id == KnowledgeDocumentVersion.document_id))
            .where(KnowledgeDocumentVersion.tenant_id == tenant_id,
                   KnowledgeDocument.tenant_id == tenant_id,
                   KnowledgeDocumentVersion.content_sha256 == sha,
                   KnowledgeDocumentVersion.status != VersionStatus.ARCHIVED.value,
                   KnowledgeDocumentVersion.deleted_at.is_(None))
            .limit(1)
        )).first()
        if row is not None:
            raise ConflictException(
                f"This file is already in the library as {row.title} v{row.version_no}.")

    async def _commit_unique(self, db: AsyncSession, *, sha: str | None = None) -> None:
        """Commit; a lost race on a unique index becomes a Conflict."""
        try:
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            text = str(exc.orig) if exc.orig is not None else str(exc)
            if "uq_kdv_sha256" in text:
                raise ConflictException("This file is already in the library.") from None
            if "uq_kdv_one_open" in text or "uq_kdv_document_version" in text:
                raise ConflictException(
                    "Another version of this document is being prepared.") from None
            raise

    async def _replace_sections(self, db: AsyncSession, doc: KnowledgeDocument,
                                version: KnowledgeDocumentVersion,
                                drafts: Sequence[kt.SectionDraft], *,
                                configs: dict[str, SearchConfig] | None = None) -> int:
        """Replace the version's sections with ``drafts`` and index them as
        the next generation (caller commits). Returns the chunk count."""
        await db.execute(delete(KnowledgeSection).where(
            KnowledgeSection.tenant_id == version.tenant_id,
            KnowledgeSection.version_id == version.id,
        ))
        sections = []
        for ordinal, d in enumerate(drafts, start=1):
            section = KnowledgeSection(
                id=uuid.uuid4(), tenant_id=version.tenant_id, version_id=version.id,
                ordinal=ordinal, heading=d.heading, body=d.body, page_start=d.page_start,
                page_end=d.page_end,
                page_offsets=[list(x) for x in d.page_offsets] if d.page_offsets else None,
                has_table=d.has_table, warnings=list(d.warnings),
            )
            db.add(section)
            sections.append(section)
        await db.flush()
        generation = await next_generation(db, version)
        count = await index_chunks(db, document=doc, version=version, sections=sections,
                                   generation=generation, configs=configs)
        version.index_generation = generation
        await db.flush()
        return count

    async def _reindex_locked(self, db: AsyncSession, doc: KnowledgeDocument,
                              version: KnowledgeDocumentVersion, *, actor: uuid.UUID | None,
                              reason: str, event: bool = True,
                              configs: dict[str, SearchConfig] | None = None) -> int:
        """Build generation g+1 of ``version`` from its sections and switch
        ``index_generation`` (caller holds the document lock and commits).
        Old generations stay until ``knowledge_ingest_sweep`` deletes them;
        readers see all of g or all of g+1."""
        sections = await self.sections_for(db, version)
        generation = await next_generation(db, version)
        count = await index_chunks(db, document=doc, version=version, sections=sections,
                                   generation=generation, configs=configs)
        version.index_generation = generation
        await db.flush()
        if event:
            await self._event(db, doc, version, KnowledgeEventType.REINDEXED, actor,
                              {"generation": generation, "chunks": count, "reason": reason})
        return count

    async def sections_for(self, db: AsyncSession,
                           version: KnowledgeDocumentVersion) -> list[KnowledgeSection]:
        return list((await db.execute(
            select(KnowledgeSection).where(
                KnowledgeSection.tenant_id == version.tenant_id,
                KnowledgeSection.version_id == version.id,
            ).order_by(KnowledgeSection.ordinal)
            .execution_options(populate_existing=True)
        )).scalars().all())

    async def _event(self, db: AsyncSession, doc: KnowledgeDocument,
                     version: KnowledgeDocumentVersion | None, event: KnowledgeEventType,
                     actor: uuid.UUID | None, detail: dict[str, Any]) -> None:
        db.add(KnowledgeEvent(
            id=uuid.uuid4(), tenant_id=doc.tenant_id, document_id=doc.id,
            version_id=version.id if version is not None else None,
            actor_user_id=actor, event=event.value,
            detail={k: v for k, v in detail.items() if v is not None},
        ))
        await db.flush()

    async def _active_admin_count(self, db: AsyncSession, tenant_id: uuid.UUID) -> int:
        return (await db.execute(
            select(func.count()).select_from(User).where(
                User.tenant_id == tenant_id,
                User.role == Role.SCHOOL_ADMIN.value,
                User.is_active.is_(True),
                User.deleted_at.is_(None),
            )
        )).scalar_one()

    async def _authors(self, db: AsyncSession,
                       version: KnowledgeDocumentVersion) -> set[uuid.UUID]:
        """Who wrote this version: its creator, submitter and section editors."""
        editors = (await db.execute(
            select(KnowledgeSection.edited_by).where(
                KnowledgeSection.tenant_id == version.tenant_id,
                KnowledgeSection.version_id == version.id,
                KnowledgeSection.edited_by.is_not(None),
            ).distinct()
        )).scalars().all()
        return {u for u in (version.created_by, version.submitted_by, *editors) if u is not None}

    async def _check_approver(self, db: AsyncSession, tenant: Tenant,
                              version: KnowledgeDocumentVersion, approver: uuid.UUID) -> bool:
        """Raise when this approver may not approve; return whether it is a
        self-approval."""
        if approver not in await self._authors(db, version):
            return False
        s = knowledge_settings(tenant)
        if not s["allow_self_approval"]:
            raise ForbiddenException(
                "Another school admin must approve this version (self-approval is off).")
        if s["require_second_approver"] and await self._active_admin_count(db, tenant.id) >= 2:
            raise ForbiddenException(
                "Another school admin must approve this version (you worked on it).")
        return True

    def _validated_meta(self, *, title: str | None, category: str | None,
                        language: str | None) -> dict:
        errors = []
        title = (title or "").strip()
        if not title:
            errors.append({"field": "title", "message": "A title is required."})
        elif len(title) > TITLE_MAX:
            errors.append({"field": "title", "message": f"At most {TITLE_MAX} characters."})
        lang = (language or "").strip().lower()
        if lang not in LANGUAGES:
            errors.append({"field": "language", "message": "Language must be en or af."})
        category = (category or "").strip() or None
        if category and len(category) > CATEGORY_MAX:
            errors.append({"field": "category", "message": f"At most {CATEGORY_MAX} characters."})
        if errors:
            raise ValidationException(errors)
        return {"title": title, "category": category, "language": lang}

    def _validated_body(self, body: str | None) -> str:
        body = (body or "").strip()
        if not body:
            raise ValidationException([{"field": "body", "message": "The text is required."}])
        if len(body) > SECTION_BODY_MAX:
            raise ValidationException([{"field": "body",
                                        "message": f"At most {SECTION_BODY_MAX} characters."}])
        return body

    def _validated_dates(self, effective_from: date | None, effective_to: date | None,
                         review_due_at: date | None) -> dict:
        errors = []
        if effective_from is None:
            errors.append({"field": "effective_from", "message": "A start date is required."})
        if effective_from and effective_to and effective_to < effective_from:
            errors.append({"field": "effective_to",
                           "message": "The end date is before the start date."})
        if effective_from and review_due_at and review_due_at < effective_from:
            errors.append({"field": "review_due_at",
                           "message": "The review date is before the start date."})
        if errors:
            raise ValidationException(errors)
        return {
            "effective_from": effective_from,
            "effective_to": effective_to,
            "review_due_at": review_due_at or add_months(effective_from, DEFAULT_REVIEW_MONTHS),
        }


def knowledge_settings(tenant: Tenant) -> dict:
    knowledge = (tenant.settings or {}).get("knowledge") or {}
    return {"require_second_approver": bool(knowledge.get("require_second_approver", True)),
            "allow_self_approval": bool(knowledge.get("allow_self_approval", True))}


_service: KnowledgeService | None = None


def get_knowledge_service() -> KnowledgeService:
    global _service
    if _service is None:
        _service = KnowledgeService()
    return _service
