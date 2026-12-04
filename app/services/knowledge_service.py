"""School knowledge articles: authoring, approval, staleness and search
(design §13).

Policy prose only. Structured facts (hours, contacts, term dates, fees)
come from READ capabilities; fee and attendance questions never use
these articles.

**Lifecycle** (versions are rows, ``article_key`` is the identity):
``DRAFT → IN_REVIEW → PUBLISHED → ARCHIVED``. Publishing a version
archives the previously published one in the same transaction (the
partial unique index allows only one PUBLISHED row per key). Editing a
published article means creating a new DRAFT version.

**Approval:** a SCHOOL_ADMIN approves. When the school has two or more
active admins the approver must differ from the author (tenant setting
``settings.knowledge.require_second_approver``, default on). A PDF
upload only proposes drafts.

**Eligibility** for retrieval: PUBLISHED, not deleted, ``effective_from
<= today``, ``effective_to`` null or ``>= today``, ``review_due_at >=
today``, ``stale_reason`` null, and the source file (when there is one)
still exists. "Today" is the school's local date. Stale articles are
never served, not even with a warning.

**Search** (``search``): each article's ``search`` tsvector is built with
its language's configuration (``SEARCH_CONFIGS``). The query is reduced
to lexemes with the same configuration; a hit qualifies only when both
``ts_rank_cd >= min_rank`` and ``matched lexemes / query lexemes >=
min_coverage``. No qualifying hit in the parent's language → the other
language is tried (the answer is then translated by the model, with the
citation). Still nothing → no answer. The Afrikaans configuration and all
thresholds come from ``scripts/eval_knowledge_search.py`` (numbers in the
``SEARCH_CONFIGS`` comment).
"""

from __future__ import annotations

import asyncio
import calendar
import io
import logging
import re
import threading
import unicodedata
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime

from sqlalchemy import (
    Text,
    and_,
    cast,
    exists,
    func,
    literal_column,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY, TSQUERY, Range
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import (
    ConflictException,
    ForbiddenException,
    NotFoundException,
    ValidationException,
)
from app.models.file_entity import FileCategory, FileEntity
from app.models.knowledge_article import (
    KNOWLEDGE_BODY_MAX,
    KnowledgeArticle,
    KnowledgeStaleReason,
    KnowledgeStatus,
)
from app.models.tenant import Tenant
from app.models.user import Role, User
from app.services.jurisdiction_service import restrict_language, tenant_languages
from app.utils.tenant_context import (
    get_current_user_id,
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
_CANDIDATE_LIMIT = 20

# PDF import limits.
PDF_MAX_PAGES = 200
PDF_MAX_BYTES = 10 * 1024 * 1024
PDF_MAX_DRAFTS = 200  # one draft per page (plus pieces of very long pages)
# pypdf parsing is CPU-bound pure Python: it runs in a worker thread with a
# deadline, and at most PDF_PARSE_CONCURRENCY parses run per process (a
# parse that overruns keeps its slot until its thread really ends).
PDF_PARSE_TIMEOUT_S = 60.0
PDF_PARSE_CONCURRENCY = 2
_pdf_parse_slots = threading.BoundedSemaphore(PDF_PARSE_CONCURRENCY)

# Notification type for "articles need review" (string column).
NOTIFICATION_TYPE = "KNOWLEDGE_REVIEW_DUE"
NOTIFICATION_REFERENCE = "knowledge_article"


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
    that are not in the school's vocabulary to the closest lexeme by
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


# Chosen by scripts/eval_knowledge_search.py on tests/fixtures/knowledge_eval.json
# (2026-12-03; 68 in-language questions per language for calibration, then
# all 71/72 with fallback). Phase 1 hit@3 (2-fold CV) per Afrikaans config:
# simple 0.72 (0.70), dutch 0.80 (0.78), simple+unaccent 0.72 (0.66),
# dutch+unaccent 0.80 (0.78), simple+unaccent+trgm 0.84 (0.84),
# dutch+unaccent+trgm 0.88 (0.86); simple without a stop list 0.38.
# Production search (with fallback; all 71 en / 72 af questions):
#   en: english + fuzzy, rank >= 0.75, coverage >= 0.25:
#       hit@3 0.943, answer precision 0.922, no-answer precision 0.850,
#       no-answer recall 0.944
#   af: dutch + accent folding + Afrikaans stop list + fuzzy, rank >= 0.75,
#       coverage >= 0.34: hit@3 0.889, answer precision 0.920,
#       no-answer precision 0.773, no-answer recall 0.944
#   cross-tenant hits 0. Accent folding and trigram similarity run in the
#   app, so neither the unaccent nor the pg_trgm extension is needed.
# OPEN (tracker T6): no-answer precision (correct declines / all declines)
#   is below 0.9 in both languages; the wrong declines are answerable
#   questions with no hit (Afrikaans compounds, paraphrases), which
#   thresholds cannot fix. Needs af compound splitting or pgvector, or an
#   owner waiver.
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

_WORD_RE = re.compile(r"[^\W_]+(?:['’][^\W_]+)*", re.UNICODE)
# C0/C1 controls except tab/newline, zero-width and bidi override characters.
_UNSAFE_CHARS_RE = re.compile(
    "[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f-\u009f"
    "​-‏‪-‮⁠-⁤⁦-⁩﻿]"
)


def fold_accents(text: str) -> str:
    """Strip diacritics (ê → e, ë → e, ô → o), like Postgres ``unaccent``."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _index_text(text: str, cfg: SearchConfig) -> str:
    return fold_accents(text) if cfg.fold_accents else text


def _query_words(query: str, language: str, cfg: SearchConfig) -> list[str]:
    """Query words with stop words and question noise removed."""
    drop = cfg.stopwords | _QUERY_NOISE.get(language, frozenset())
    drop_folded = {fold_accents(s) for s in drop}
    words = []
    for w in _WORD_RE.findall(query.lower()):
        w = w.replace("’", "'")
        if w in drop or fold_accents(w) in drop_folded:
            continue
        words.append(_index_text(w, cfg))
    return words


def sanitize_untrusted(text: str, max_chars: int = EXCERPT_MAX_CHARS) -> str:
    """Article text made safe to hand to the model and the parent.

    Control, zero-width and bidi characters go, whitespace collapses, and
    braces become parentheses so article text can never look like a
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


def _tsquery_literal(lexemes: Iterable[str]) -> str:
    """An OR tsquery over already-normalised lexemes (cast, not parsed by a
    dictionary, so a stem is never stemmed twice)."""
    parts = []
    for lex in lexemes:
        escaped = lex.replace("\\", "\\\\").replace("'", "''")
        parts.append(f"'{escaped}'")
    return " | ".join(parts)


def _regconfig(cfg: SearchConfig):
    # ts_config is validated against a fixed whitelist in SearchConfig.
    return literal_column(f"'{cfg.ts_config}'::regconfig")


def add_months(d: date, months: int) -> date:
    month_index = d.month - 1 + months
    year = d.year + month_index // 12
    month = month_index % 12 + 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class KnowledgeHit:
    article_id: uuid.UUID
    article_key: uuid.UUID
    title: str
    version: int
    language: str
    category: str | None
    effective_from: date
    effective_to: date | None
    excerpt: str                         # sanitised, capped (untrusted)
    source_file_id: uuid.UUID | None
    source_pages: tuple[int, int] | None  # first, last page (1-based, inclusive)
    rank: float
    coverage: float
    cross_language: bool = False


@dataclass(frozen=True, slots=True)
class Candidate:
    """A matching eligible article before thresholds (used by evaluation)."""

    hit: KnowledgeHit
    tenant_id: uuid.UUID
    matched: int
    query_lexemes: int


@dataclass(frozen=True, slots=True)
class KnowledgeSearchResult:
    query_language: str
    hits: tuple[KnowledgeHit, ...] = ()
    searched_languages: tuple[str, ...] = ()
    # The query had no searchable words at all (only stop words / noise).
    empty_query: bool = False

    @property
    def no_answer(self) -> bool:
        return not self.hits

    @property
    def cross_language(self) -> bool:
        return bool(self.hits) and self.hits[0].cross_language


@dataclass
class PdfImport:
    file: FileEntity
    articles: list[KnowledgeArticle] = field(default_factory=list)
    pages: int = 0
    replaced_articles: int = 0


def pages_tuple(value) -> tuple[int, int] | None:
    """``source_pages`` (a ``[first, last+1)`` range) as ``(first, last)``."""
    if value is None:
        return None
    lower = getattr(value, "lower", None)
    upper = getattr(value, "upper", None)
    if lower is None or upper is None:
        return None
    if getattr(value, "upper_inc", False):
        upper += 1
    if not getattr(value, "lower_inc", True):
        lower += 1
    return int(lower), int(upper) - 1


def pages_range(first: int, last: int) -> Range:
    if first < 1 or last < first:
        raise ValueError("invalid page range")
    return Range(first, last + 1, bounds="[)")


# ---------------------------------------------------------------------------
# PDF extraction
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class PdfSection:
    title: str
    body: str
    first_page: int
    last_page: int


def _clean_page_text(text: str) -> str:
    text = _UNSAFE_CHARS_RE.sub("", text or "")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    # Re-join words hyphenated across line breaks.
    text = re.sub(r"(\w)-\n(\w)", r"\1\2", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def extract_pdf_pages(content: bytes) -> tuple[str | None, list[str]]:
    """(document title from the metadata, text per page) via pypdf.

    Raises ``ValidationException`` for something that is not a readable
    PDF, an encrypted one, or one over ``PDF_MAX_PAGES``.
    """
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError

    if not content.startswith(b"%PDF-"):
        raise ValidationException([{"field": "file", "message": "The file is not a PDF."}])
    try:
        reader = PdfReader(io.BytesIO(content))
        if reader.is_encrypted:
            try:
                ok = reader.decrypt("")
            except Exception as exc:  # pypdf raises several types for odd crypto
                raise ValidationException([{
                    "field": "file", "message": "The PDF is password-protected.",
                }]) from exc
            if not ok:
                raise ValidationException([{
                    "field": "file", "message": "The PDF is password-protected.",
                }])
        count = len(reader.pages)
        if count > PDF_MAX_PAGES:
            raise ValidationException([{
                "field": "file",
                "message": f"The PDF has {count} pages; the limit is {PDF_MAX_PAGES}.",
            }])
        title = None
        try:
            meta = reader.metadata
            if meta is not None and meta.title:
                title = str(meta.title).strip() or None
        except (PyPdfError, ValueError, KeyError, TypeError):
            title = None
        pages = [_clean_page_text(page.extract_text() or "") for page in reader.pages]
    except ValidationException:
        raise
    except (PyPdfError, ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
        logger.info("knowledge: unreadable PDF (%s)", type(exc).__name__)
        raise ValidationException([{
            "field": "file", "message": "The PDF could not be read.",
        }]) from exc
    return title, pages


def _extract_in_slot(content: bytes) -> tuple[str | None, list[str]]:
    """Worker-thread body: parse, then give the parse slot back (also when
    the caller has already given up on a parse that overran)."""
    try:
        return extract_pdf_pages(content)
    finally:
        _pdf_parse_slots.release()


async def extract_pdf_pages_async(
    content: bytes, *, timeout: float = PDF_PARSE_TIMEOUT_S,
) -> tuple[str | None, list[str]]:
    """``extract_pdf_pages`` off the event loop, with a deadline.

    The parse runs in the default thread pool so the loop keeps serving
    other requests (and the WhatsApp webhook) meanwhile. Too many parses
    at once → ``ConflictException``; one that overruns ``timeout`` →
    ``ValidationException`` ("too complex"). An overrun thread cannot be
    killed, but it keeps its slot until it ends, so runaway parses can't
    pile up beyond ``PDF_PARSE_CONCURRENCY``.
    """
    if not _pdf_parse_slots.acquire(blocking=False):
        raise ConflictException(
            "Another PDF is still being read. Try again in a minute.")
    loop = asyncio.get_running_loop()
    try:
        future = loop.run_in_executor(None, _extract_in_slot, content)
    except BaseException:
        _pdf_parse_slots.release()  # never started, so the thread won't release
        raise
    try:
        return await asyncio.wait_for(future, timeout=timeout)
    except TimeoutError as exc:
        logger.warning("knowledge: PDF parse overran %.0fs (%d bytes)", timeout, len(content))
        raise ValidationException([{
            "field": "file",
            "message": "This PDF is too complex to read. Save it again as a simpler "
                       "PDF or split it into smaller documents.",
        }]) from exc


def split_pdf_sections(
    pages: Sequence[str], doc_title: str, max_chars: int = KNOWLEDGE_BODY_MAX,
) -> list[PdfSection]:
    """One draft section per page, so each topic is cited, approved and
    expired on its own (owner ruling 2026-12-04; pages used to be grouped
    up to ``max_chars``). A page that is longer than ``max_chars`` is split
    on paragraph (then sentence, then hard) boundaries; every piece keeps
    that page's number. Pages without text are skipped.
    """
    sections: list[PdfSection] = []
    for number, text in enumerate(pages, start=1):
        text = (text or "").strip()
        if not text:
            continue
        if len(text) > max_chars:
            for piece in _split_long(text, max_chars):
                sections.append(PdfSection("", piece, number, number))
        else:
            sections.append(PdfSection("", text, number, number))

    base = (doc_title or "Document").strip()[: TITLE_MAX - 24] or "Document"
    titled = []
    for s in sections:
        pages_label = f"p. {s.first_page}" if s.first_page == s.last_page else (
            f"pp. {s.first_page}–{s.last_page}")
        titled.append(replace(s, title=f"{base} ({pages_label})"[:TITLE_MAX]))
    # Two pieces of the same page get a part number.
    seen: dict[str, int] = {}
    out = []
    for s in titled:
        n = seen.get(s.title, 0) + 1
        seen[s.title] = n
        out.append(s if n == 1 else replace(s, title=f"{s.title} {n}"[:TITLE_MAX]))
    return out


def _split_long(text: str, max_chars: int) -> list[str]:
    pieces: list[str] = []
    current = ""
    units = re.split(r"(?<=\n\n)|(?<=[.!?])\s+", text)
    for unit in units:
        unit = unit.strip()
        if not unit:
            continue
        while len(unit) > max_chars:
            if current:
                pieces.append(current)
                current = ""
            pieces.append(unit[:max_chars])
            unit = unit[max_chars:]
        candidate = f"{current} {unit}".strip() if current else unit
        if len(candidate) > max_chars:
            pieces.append(current)
            current = unit
        else:
            current = candidate
    if current:
        pieces.append(current)
    return pieces


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

_EDITABLE_FIELDS = ("title", "body", "category", "language", "effective_from",
                    "effective_to", "review_due_at")


class KnowledgeService:
    """Authoring, approval and search for knowledge articles."""

    # ----------------------------------------------------------------- reads

    async def get_article(self, db: AsyncSession, article_id: uuid.UUID) -> KnowledgeArticle:
        tenant_id = get_tenant_id()
        article = (await db.execute(
            select(KnowledgeArticle).where(
                KnowledgeArticle.id == article_id,
                KnowledgeArticle.tenant_id == tenant_id,
                KnowledgeArticle.deleted_at.is_(None),
            )
        )).scalar_one_or_none()
        if article is None:
            raise NotFoundException("Article")
        return article

    async def list_articles(
        self,
        db: AsyncSession,
        *,
        status: str | None = None,
        language: str | None = None,
        stale_only: bool = False,
    ) -> list[KnowledgeArticle]:
        """The latest non-archived version per article (or every version
        with ``status``), newest first."""
        tenant_id = get_tenant_id()
        conds = [KnowledgeArticle.tenant_id == tenant_id, KnowledgeArticle.deleted_at.is_(None)]
        if status:
            if status not in KnowledgeStatus.__members__:
                raise ValidationException([{"field": "status", "message": "Unknown status."}])
            conds.append(KnowledgeArticle.status == status)
        if language:
            conds.append(KnowledgeArticle.language == normalise_language(language))
        if stale_only:
            conds.append(KnowledgeArticle.stale_reason.is_not(None))
        rows = list((await db.execute(
            select(KnowledgeArticle).where(*conds)
            .order_by(KnowledgeArticle.updated_at.desc(), KnowledgeArticle.version.desc())
        )).scalars().all())
        if status:
            return rows
        # One row per key: the newest version that isn't archived (or the
        # newest archived one when everything is archived).
        best: dict[uuid.UUID, KnowledgeArticle] = {}
        for row in rows:
            cur = best.get(row.article_key)
            if cur is None or _list_rank(row) > _list_rank(cur):
                best[row.article_key] = row
        return sorted(best.values(), key=lambda a: a.updated_at or a.created_at, reverse=True)

    async def versions(self, db: AsyncSession, article_key: uuid.UUID) -> list[KnowledgeArticle]:
        tenant_id = get_tenant_id()
        return list((await db.execute(
            select(KnowledgeArticle).where(
                KnowledgeArticle.tenant_id == tenant_id,
                KnowledgeArticle.article_key == article_key,
                KnowledgeArticle.deleted_at.is_(None),
            ).order_by(KnowledgeArticle.version.desc())
        )).scalars().all())

    async def counts(self, db: AsyncSession) -> dict[str, int]:
        tenant_id = get_tenant_id()
        rows = (await db.execute(
            select(KnowledgeArticle.status, func.count()).where(
                KnowledgeArticle.tenant_id == tenant_id,
                KnowledgeArticle.deleted_at.is_(None),
            ).group_by(KnowledgeArticle.status)
        )).all()
        out = {s.value: 0 for s in KnowledgeStatus}
        out.update({status: n for status, n in rows})
        out["STALE"] = (await db.execute(
            select(func.count()).select_from(KnowledgeArticle).where(
                KnowledgeArticle.tenant_id == tenant_id,
                KnowledgeArticle.deleted_at.is_(None),
                KnowledgeArticle.status == KnowledgeStatus.PUBLISHED.value,
                KnowledgeArticle.stale_reason.is_not(None),
            )
        )).scalar_one()
        return out

    # --------------------------------------------------------------- authoring

    async def create_draft(
        self,
        db: AsyncSession,
        *,
        title: str,
        body: str,
        language: str,
        effective_from: date | None = None,
        effective_to: date | None = None,
        review_due_at: date | None = None,
        category: str | None = None,
        source_file_id: uuid.UUID | None = None,
        source_pages: tuple[int, int] | None = None,
        commit: bool = True,
    ) -> KnowledgeArticle:
        """A new article (version 1) in DRAFT."""
        tenant_id = get_tenant_id()
        user_id = get_current_user_id()
        tenant = await self._tenant(db, tenant_id)
        today = tenant_today(tenant)
        await self._check_language(db, tenant, language)
        fields = self._validated(
            title=title, body=body, language=language, category=category,
            effective_from=effective_from or today, effective_to=effective_to,
            review_due_at=review_due_at,
        )
        article = KnowledgeArticle(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            article_key=uuid.uuid4(),
            version=1,
            status=KnowledgeStatus.DRAFT.value,
            authored_by=user_id,
            source_file_id=source_file_id,
            source_pages=pages_range(*source_pages) if source_pages else None,
            **fields,
        )
        db.add(article)
        await db.flush()
        await self._refresh_search(db, article)
        if commit:
            await db.commit()
        return article

    async def update_draft(self, db: AsyncSession, article_id: uuid.UUID, data: dict) -> KnowledgeArticle:
        """Edit a DRAFT. The editor becomes the version's author."""
        article = await self._locked(db, article_id)
        if article.status != KnowledgeStatus.DRAFT.value:
            raise ConflictException("Only a draft can be edited. Create a new version instead.")
        merged = {k: data.get(k, getattr(article, k)) for k in _EDITABLE_FIELDS}
        if data.get("language") is not None:
            await self._check_language(db, await self._tenant(db, article.tenant_id),
                                        data["language"])
        if "review_due_at" not in data and "effective_from" in data:
            merged["review_due_at"] = None  # recompute from the new start date
        fields = self._validated(**merged)
        for key, value in fields.items():
            setattr(article, key, value)
        article.authored_by = get_current_user_id()
        article.updated_at = datetime.now(UTC)
        await db.flush()
        await self._refresh_search(db, article)
        await db.commit()
        return article

    async def submit_for_review(self, db: AsyncSession, article_id: uuid.UUID) -> KnowledgeArticle:
        article = await self._locked(db, article_id)
        if article.status != KnowledgeStatus.DRAFT.value:
            raise ConflictException("Only a draft can be submitted for review.")
        if article.stale_reason in (KnowledgeStaleReason.SOURCE_DELETED.value,
                                    KnowledgeStaleReason.SOURCE_REPLACED.value):
            raise ConflictException(
                "The source document of this draft was deleted or replaced. "
                "Import the new document instead.")
        article.status = KnowledgeStatus.IN_REVIEW.value
        article.submitted_at = datetime.now(UTC)
        article.updated_at = article.submitted_at
        await db.commit()
        return article

    async def return_to_draft(self, db: AsyncSession, article_id: uuid.UUID) -> KnowledgeArticle:
        article = await self._locked(db, article_id)
        if article.status != KnowledgeStatus.IN_REVIEW.value:
            raise ConflictException("Only an article in review can go back to draft.")
        article.status = KnowledgeStatus.DRAFT.value
        article.submitted_at = None
        article.updated_at = datetime.now(UTC)
        await db.commit()
        return article

    async def approve(self, db: AsyncSession, article_id: uuid.UUID) -> KnowledgeArticle:
        """Publish an IN_REVIEW version; the previous PUBLISHED version of
        the same article is archived in the same transaction."""
        tenant_id = get_tenant_id()
        approver_id = get_current_user_id()
        article = await self._locked(db, article_id, key_lock=True)
        if article.status != KnowledgeStatus.IN_REVIEW.value:
            raise ConflictException("Only an article in review can be approved.")
        await self._check_language(db, await self._tenant(db, tenant_id), article.language)
        if article.stale_reason in (KnowledgeStaleReason.SOURCE_DELETED.value,
                                    KnowledgeStaleReason.SOURCE_REPLACED.value):
            raise ConflictException(
                "The source document of this article was deleted or replaced.")
        await self._check_approver(db, tenant_id, article, approver_id)

        # Lock every version of this article so two approvals can't race.
        siblings = list((await db.execute(
            select(KnowledgeArticle).where(
                KnowledgeArticle.tenant_id == tenant_id,
                KnowledgeArticle.article_key == article.article_key,
                KnowledgeArticle.id != article.id,
                KnowledgeArticle.deleted_at.is_(None),
            ).with_for_update().execution_options(populate_existing=True)
        )).scalars().all())
        # Publishing archives the current version at once, but a version
        # dated in the future is not served until its start date: approving
        # it now would leave the article unanswered in between. (Keeping
        # both PUBLISHED until the switch-over needs a schema change: the
        # partial unique index allows one PUBLISHED row per key.)
        published = next((s for s in siblings
                          if s.status == KnowledgeStatus.PUBLISHED.value), None)
        if published is not None:
            today = tenant_today(await self._tenant(db, tenant_id))
            if article.effective_from > today:
                raise ConflictException(
                    f"This version starts on {article.effective_from.isoformat()}. "
                    f"Version {published.version} is still published and keeps answering "
                    "until then: approve this version on or after its start date, or "
                    "move its start date to today.")
        now = datetime.now(UTC)
        for sibling in siblings:
            if sibling.status == KnowledgeStatus.PUBLISHED.value:
                sibling.status = KnowledgeStatus.ARCHIVED.value
                sibling.updated_at = now
        await db.flush()  # archive first: one PUBLISHED row per key
        article.status = KnowledgeStatus.PUBLISHED.value
        article.approved_by = approver_id
        article.approved_at = now
        article.updated_at = now
        if article.stale_reason == KnowledgeStaleReason.REVIEW_OVERDUE.value:
            article.stale_reason = None
        await db.flush()
        await self._refresh_search(db, article)
        await db.commit()
        logger.info("knowledge: published article %s v%s (tenant %s)",
                    article.article_key, article.version, tenant_id)
        return article

    async def archive(self, db: AsyncSession, article_id: uuid.UUID) -> KnowledgeArticle:
        """Take a PUBLISHED version off the assistant."""
        article = await self._locked(db, article_id)
        if article.status != KnowledgeStatus.PUBLISHED.value:
            raise ConflictException("Only a published article can be archived.")
        article.status = KnowledgeStatus.ARCHIVED.value
        article.updated_at = datetime.now(UTC)
        await db.commit()
        return article

    async def new_version(self, db: AsyncSession, article_id: uuid.UUID) -> KnowledgeArticle:
        """A DRAFT copy of ``article_id`` as the next version. The source
        link is only kept while the source document is still current."""
        tenant_id = get_tenant_id()
        source = await self._locked(db, article_id, key_lock=True)
        if source.status not in (KnowledgeStatus.PUBLISHED.value, KnowledgeStatus.ARCHIVED.value):
            raise ConflictException("New versions are made from a published or archived article.")
        versions = list((await db.execute(
            select(KnowledgeArticle).where(
                KnowledgeArticle.tenant_id == tenant_id,
                KnowledgeArticle.article_key == source.article_key,
            ).with_for_update().execution_options(populate_existing=True)
        )).scalars().all())
        open_version = next((v for v in versions if v.deleted_at is None and v.status in (
            KnowledgeStatus.DRAFT.value, KnowledgeStatus.IN_REVIEW.value)), None)
        if open_version is not None:
            raise ConflictException(
                f"Version {open_version.version} of this article is already being edited.")
        keep_source = source.source_file_id is not None and source.stale_reason is None
        tenant = await self._tenant(db, tenant_id)
        today = tenant_today(tenant)
        review = source.review_due_at if source.review_due_at > today else add_months(
            today, DEFAULT_REVIEW_MONTHS)
        draft = KnowledgeArticle(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            article_key=source.article_key,
            version=max(v.version for v in versions) + 1,
            status=KnowledgeStatus.DRAFT.value,
            title=source.title,
            body=source.body,
            category=source.category,
            language=source.language,
            effective_from=max(source.effective_from, today),
            effective_to=source.effective_to,
            review_due_at=review,
            source_file_id=source.source_file_id if keep_source else None,
            source_pages=source.source_pages if keep_source else None,
            authored_by=get_current_user_id(),
        )
        if draft.effective_to is not None and draft.effective_to < draft.effective_from:
            draft.effective_to = None
        db.add(draft)
        await db.flush()
        await self._refresh_search(db, draft)
        await db.commit()
        return draft

    async def renew_review(
        self, db: AsyncSession, article_id: uuid.UUID, review_due_at: date | None = None,
    ) -> KnowledgeArticle:
        """An admin confirms a published article is still accurate: the
        review date moves on and a REVIEW_OVERDUE mark is cleared."""
        tenant_id = get_tenant_id()
        article = await self._locked(db, article_id)
        if article.status != KnowledgeStatus.PUBLISHED.value:
            raise ConflictException("Only a published article can be re-reviewed.")
        if article.stale_reason not in (None, KnowledgeStaleReason.REVIEW_OVERDUE.value):
            raise ConflictException(
                "The source document of this article was deleted or replaced; "
                "create a new version instead.")
        today = tenant_today(await self._tenant(db, tenant_id))
        new_due = review_due_at or add_months(today, DEFAULT_REVIEW_MONTHS)
        if new_due <= today:
            raise ValidationException([{"field": "review_due_at",
                                        "message": "The next review must be in the future."}])
        article.review_due_at = new_due
        article.stale_reason = None
        article.updated_at = datetime.now(UTC)
        await db.commit()
        return article

    async def delete_draft(self, db: AsyncSession, article_id: uuid.UUID) -> None:
        article = await self._locked(db, article_id)
        if article.status not in (KnowledgeStatus.DRAFT.value, KnowledgeStatus.IN_REVIEW.value):
            raise ConflictException(
                "Only drafts can be deleted. Archive a published article instead.")
        article.deleted_at = datetime.now(UTC)
        await db.commit()

    async def get_settings(self, db: AsyncSession) -> dict:
        tenant = await self._tenant(db, get_tenant_id())
        return _knowledge_settings(tenant)

    async def update_settings(self, db: AsyncSession, *, require_second_approver: bool) -> dict:
        tenant = await self._tenant(db, get_tenant_id())
        settings = dict(tenant.settings or {})
        knowledge = dict(settings.get("knowledge") or {})
        knowledge["require_second_approver"] = bool(require_second_approver)
        settings["knowledge"] = knowledge
        tenant.settings = settings
        await db.commit()
        return _knowledge_settings(tenant)

    async def approval_rule(self, db: AsyncSession) -> dict:
        """Whether this school's approver must differ from the author now."""
        tenant_id = get_tenant_id()
        tenant = await self._tenant(db, tenant_id)
        admins = await self._active_admin_count(db, tenant_id)
        setting = _knowledge_settings(tenant)["require_second_approver"]
        return {"require_second_approver": setting, "active_admins": admins,
                "second_approver_required": setting and admins >= 2}

    # ------------------------------------------------------------- PDF import

    async def import_pdf(
        self,
        db: AsyncSession,
        *,
        content: bytes,
        filename: str,
        language: str,
        category: str | None = None,
        effective_from: date | None = None,
        replaces_file_id: uuid.UUID | None = None,
    ) -> PdfImport:
        """Store a policy PDF and propose one DRAFT per page.

        Drafts carry ``source_file_id`` and ``source_pages``. With
        ``replaces_file_id`` every article from the old document is marked
        SOURCE_REPLACED (published ones stop being served at once).
        """
        from app.config import settings as app_settings
        from app.services.file_service import get_file_service

        tenant_id = get_tenant_id()
        user_id = get_current_user_id()
        if len(content) > min(PDF_MAX_BYTES, app_settings.max_upload_size_bytes):
            raise ValidationException([{"field": "file", "message": "The PDF is too large."}])
        await self._check_language(db, await self._tenant(db, tenant_id), language)
        replaced_file = None
        if replaces_file_id is not None:
            replaced_file = (await db.execute(
                select(FileEntity).where(
                    FileEntity.id == replaces_file_id,
                    FileEntity.tenant_id == tenant_id,
                )
            )).scalar_one_or_none()
            if replaced_file is None:
                raise NotFoundException("Source document")

        doc_title, pages = await extract_pdf_pages_async(content)
        stem = re.sub(r"\.pdf$", "", (filename or "document").rsplit("/", 1)[-1],
                      flags=re.IGNORECASE).replace("_", " ").strip()
        sections = split_pdf_sections(pages, doc_title or stem or "Document")
        if not sections:
            raise ValidationException([{
                "field": "file",
                "message": "No text was found in this PDF (a scanned document needs OCR first).",
            }])
        if len(sections) > PDF_MAX_DRAFTS:
            raise ValidationException([{
                "field": "file",
                "message": f"This PDF would make {len(sections)} drafts; the limit is "
                           f"{PDF_MAX_DRAFTS}. Split it into smaller documents.",
            }])

        file_service = get_file_service()
        file_id = uuid.uuid4()
        safe_name = re.sub(r"[^\w.\- ]+", "_", filename or "document.pdf")[:200] or "document.pdf"
        storage_path = f"{tenant_id}/{FileCategory.DOCUMENT.value}/knowledge/{file_id}.pdf"
        await file_service.put_object(storage_path, content, "application/pdf")
        file_entity = FileEntity(
            id=file_id,
            tenant_id=tenant_id,
            storage_path=storage_path,
            original_name=safe_name,
            content_type="application/pdf",
            file_size=len(content),
            file_category=FileCategory.DOCUMENT.value,
            uploaded_by=user_id,
        )
        db.add(file_entity)
        await db.flush()

        result = PdfImport(file=file_entity, pages=len(pages))
        if replaced_file is not None:
            result.replaced_articles = await self.mark_source_stale(
                db, replaced_file.id, KnowledgeStaleReason.SOURCE_REPLACED, commit=False)

        for section in sections:
            article = await self.create_draft(
                db,
                title=section.title,
                body=section.body,
                language=language,
                category=category,
                effective_from=effective_from,
                source_file_id=file_entity.id,
                source_pages=(section.first_page, section.last_page),
                commit=False,
            )
            result.articles.append(article)
        await db.commit()
        logger.info("knowledge: PDF import made %d drafts from %d pages (tenant %s)",
                    len(result.articles), result.pages, tenant_id)
        return result

    # -------------------------------------------------------------- staleness

    async def mark_source_stale(
        self,
        db: AsyncSession,
        file_id: uuid.UUID,
        reason: KnowledgeStaleReason,
        *,
        commit: bool = False,
    ) -> int:
        """Mark every live version made from ``file_id`` stale. Returns the
        count. Called when the source file is deleted or replaced."""
        tenant_id = get_tenant_id()
        result = await db.execute(
            update(KnowledgeArticle)
            .where(
                KnowledgeArticle.tenant_id == tenant_id,
                KnowledgeArticle.source_file_id == file_id,
                KnowledgeArticle.deleted_at.is_(None),
                KnowledgeArticle.status != KnowledgeStatus.ARCHIVED.value,
                or_(KnowledgeArticle.stale_reason.is_(None),
                    KnowledgeArticle.stale_reason == KnowledgeStaleReason.REVIEW_OVERDUE.value),
            )
            .values(stale_reason=reason.value, updated_at=datetime.now(UTC))
            .execution_options(synchronize_session=False)
        )
        count = result.rowcount or 0
        if count:
            logger.info("knowledge: %d article(s) marked %s (tenant %s)",
                        count, reason.value, tenant_id)
        if commit:
            await db.commit()
        return count

    async def run_staleness(
        self, db: AsyncSession, tenant_id: uuid.UUID, *, today: date | None = None,
        notify: bool = True,
    ) -> dict[str, int] | None:
        """Daily: mark published articles past their review date
        REVIEW_OVERDUE, and those whose source document is gone
        SOURCE_DELETED; notify the school's admins about new ones.
        Idempotent: already-marked articles are left alone."""
        tenant = await self._tenant(db, tenant_id)
        today = today or tenant_today(tenant)
        now = datetime.now(UTC)
        base = and_(
            KnowledgeArticle.tenant_id == tenant_id,
            KnowledgeArticle.deleted_at.is_(None),
            KnowledgeArticle.status == KnowledgeStatus.PUBLISHED.value,
            KnowledgeArticle.stale_reason.is_(None),
        )
        source_gone = or_(
            and_(KnowledgeArticle.source_pages.is_not(None),
                 KnowledgeArticle.source_file_id.is_(None)),
            exists().where(
                FileEntity.id == KnowledgeArticle.source_file_id,
                FileEntity.deleted_at.is_not(None),
            ),
        )
        # Each UPDATE re-checks its whole condition and reports what it
        # changed (RETURNING), so an admin's renew/archive committed between
        # the job's start and its write is never overwritten.
        deleted_ids = list((await db.execute(
            update(KnowledgeArticle)
            .where(base, source_gone)
            .values(stale_reason=KnowledgeStaleReason.SOURCE_DELETED.value, updated_at=now)
            .returning(KnowledgeArticle.id)
            .execution_options(synchronize_session=False)
        )).scalars().all())
        overdue_ids = list((await db.execute(
            update(KnowledgeArticle)
            .where(base, KnowledgeArticle.review_due_at < today)
            .values(stale_reason=KnowledgeStaleReason.REVIEW_OVERDUE.value, updated_at=now)
            .returning(KnowledgeArticle.id)
            .execution_options(synchronize_session=False)
        )).scalars().all())
        total = len(deleted_ids) + len(overdue_ids)
        if not total:
            return None
        if notify:
            await self._notify_admins(db, tenant, total,
                                      first_id=(overdue_ids or deleted_ids)[0])
        return {"review_overdue": len(overdue_ids), "source_deleted": len(deleted_ids)}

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

    # ----------------------------------------------------------------- search

    async def search(
        self,
        db: AsyncSession,
        tenant_id: uuid.UUID,
        query: str,
        language: str | None,
        *,
        limit: int = MAX_HITS,
        today: date | None = None,
        configs: dict[str, SearchConfig] | None = None,
        cross_language: bool = True,
    ) -> KnowledgeSearchResult:
        """Qualifying hits for ``query`` in ``language``, falling back to
        the other language. Only this tenant's eligible articles."""
        self._check_tenant(tenant_id)
        configs = configs or SEARCH_CONFIGS
        tenant = await self._tenant(db, tenant_id)
        allowed = await self.languages_for(db, tenant)
        lang = restrict_language(normalise_language(language), allowed)
        query = (query or "").strip()[:QUERY_MAX_CHARS]
        if today is None:
            today = tenant_today(tenant)
        order = [lang] + ([lx for lx in allowed if lx != lang] if cross_language else [])
        searched: list[str] = []
        any_words = False
        for article_lang in order:
            # The query is in the parent's language: its stop words go by
            # that language's rules, then the remaining words are matched
            # with the article language's configuration.
            cfg = configs[article_lang]
            candidates, had_words = await self._candidates(
                db, tenant_id, query, lang, article_lang, cfg, today, query_cfg=configs[lang])
            any_words = any_words or had_words
            searched.append(article_lang)
            qualifying = [c.hit for c in candidates
                          if c.hit.rank >= cfg.min_rank and c.hit.coverage >= cfg.min_coverage]
            if qualifying:
                is_cross = article_lang != lang
                hits = tuple(replace(h, cross_language=is_cross) for h in qualifying[:limit])
                return KnowledgeSearchResult(query_language=lang, hits=hits,
                                             searched_languages=tuple(searched))
        return KnowledgeSearchResult(query_language=lang, searched_languages=tuple(searched),
                                     empty_query=not any_words)

    async def has_servable_articles(
        self, db: AsyncSession, tenant_id: uuid.UUID, *, today: date | None = None,
    ) -> bool:
        """True when search could return anything for this school today:
        at least one article, in any language, that ``search`` serves
        (published, in effect, reviewed, not stale). The WhatsApp AI is
        offered the knowledge tool only then."""
        self._check_tenant(tenant_id)
        tenant = await self._tenant(db, tenant_id)
        if today is None:
            today = tenant_today(tenant)
        allowed = await self.languages_for(db, tenant)
        found = (await db.execute(
            select(KnowledgeArticle.id)
            .where(or_(*(self._eligible(tenant_id, lang, today) for lang in allowed)))
            .limit(1)
        )).first()
        return found is not None

    async def search_candidates(
        self,
        db: AsyncSession,
        tenant_id: uuid.UUID,
        query: str,
        language: str,
        cfg: SearchConfig,
        *,
        today: date,
        query_language: str | None = None,
    ) -> list[Candidate]:
        """Every matching eligible article with its scores, before the
        thresholds (for evaluation and calibration)."""
        self._check_tenant(tenant_id)
        candidates, _ = await self._candidates(
            db, tenant_id, (query or "")[:QUERY_MAX_CHARS], query_language or language,
            normalise_language(language), cfg, today)
        return candidates

    async def _candidates(
        self,
        db: AsyncSession,
        tenant_id: uuid.UUID,
        query: str,
        query_language: str,
        article_language: str,
        cfg: SearchConfig,
        today: date,
        *,
        query_cfg: SearchConfig | None = None,
    ) -> tuple[list[Candidate], bool]:
        qcfg = query_cfg or cfg
        words = _query_words(query, query_language, qcfg)
        if words and qcfg is not cfg:
            # Cross-language: drop the query language's dictionary stop
            # words too, then index the rest like the articles.
            own = await self._word_lexemes(db, words, qcfg)
            words = [_index_text(w, cfg) for w in words if own.get(w)]
        if not words:
            return [], False
        per_word = await self._word_lexemes(db, words, cfg)
        if not any(per_word.values()):
            return [], False
        eligible = self._eligible(tenant_id, article_language, today)
        if cfg.fuzzy:
            per_word = await self._correct(db, eligible, per_word, cfg)
        qset = {lx for lexes in per_word.values() for lx in lexes}
        if not qset:
            return [], False
        tsq = cast(_tsquery_literal(sorted(qset)), TSQUERY)
        rank = func.ts_rank_cd(KnowledgeArticle.search, tsq).label("rank")
        rows = (await db.execute(
            select(KnowledgeArticle, rank,
                   func.tsvector_to_array(KnowledgeArticle.search).label("lexemes"))
            .where(eligible, KnowledgeArticle.search.op("@@")(tsq))
            .order_by(rank.desc(), KnowledgeArticle.effective_from.desc())
            .limit(_CANDIDATE_LIMIT)
        )).all()
        out: list[Candidate] = []
        for article, score, doc_lexemes in rows:
            matched = len(qset & set(doc_lexemes or ()))
            coverage = matched / len(qset)
            hit = KnowledgeHit(
                article_id=article.id,
                article_key=article.article_key,
                title=article.title,
                version=article.version,
                language=article.language,
                category=article.category,
                effective_from=article.effective_from,
                effective_to=article.effective_to,
                excerpt=build_excerpt(article.body, qset, cfg),
                source_file_id=article.source_file_id,
                source_pages=pages_tuple(article.source_pages),
                rank=float(score or 0.0),
                coverage=coverage,
            )
            out.append(Candidate(hit=hit, tenant_id=article.tenant_id, matched=matched,
                                 query_lexemes=len(qset)))
        out.sort(key=lambda c: (c.hit.coverage, c.hit.rank), reverse=True)
        return out, True

    def _eligible(self, tenant_id: uuid.UUID, language: str, today: date):
        return and_(
            KnowledgeArticle.tenant_id == tenant_id,
            KnowledgeArticle.language == language,
            KnowledgeArticle.status == KnowledgeStatus.PUBLISHED.value,
            KnowledgeArticle.deleted_at.is_(None),
            KnowledgeArticle.stale_reason.is_(None),
            KnowledgeArticle.effective_from <= today,
            or_(KnowledgeArticle.effective_to.is_(None), KnowledgeArticle.effective_to >= today),
            KnowledgeArticle.review_due_at >= today,
            KnowledgeArticle.search.is_not(None),
            # A PDF-derived article whose file was hard-deleted (FK set null).
            or_(KnowledgeArticle.source_pages.is_(None),
                KnowledgeArticle.source_file_id.is_not(None)),
            or_(
                KnowledgeArticle.source_file_id.is_(None),
                exists().where(
                    FileEntity.id == KnowledgeArticle.source_file_id,
                    FileEntity.tenant_id == tenant_id,
                    FileEntity.deleted_at.is_(None),
                ),
            ),
        )

    async def _word_lexemes(self, db: AsyncSession, words: Sequence[str],
                            cfg: SearchConfig) -> dict[str, tuple[str, ...]]:
        """Each distinct query word → its lexemes under ``cfg`` (empty for a
        dictionary stop word). Words never contain hyphens (``_WORD_RE``),
        so a compound counts once."""
        distinct = list(dict.fromkeys(words))
        word = func.unnest(cast(distinct, ARRAY(Text))).column_valued("w")
        rows = (await db.execute(
            select(word, func.tsvector_to_array(func.to_tsvector(_regconfig(cfg), word)))
        )).all()
        found = {w: tuple(lexes or ()) for w, lexes in rows}
        return {w: found.get(w, ()) for w in distinct}

    async def _correct(self, db: AsyncSession, eligible, per_word: dict[str, tuple[str, ...]],
                       cfg: SearchConfig) -> dict[str, tuple[str, ...]]:
        """Correct typos: a query word whose lexemes no eligible article
        uses is replaced by the closest word the articles do use (pg_trgm
        similarity on the surface words, so stemming can't hide a match),
        then re-lexed."""
        stem_vocab = set((await db.execute(
            select(func.unnest(func.tsvector_to_array(KnowledgeArticle.search)))
            .where(eligible).distinct()
        )).scalars().all())
        unknown = [w for w, lexes in per_word.items()
                   if lexes and len(w) >= 5 and not w.isdigit()
                   and not set(lexes) <= stem_vocab]
        if not unknown or not stem_vocab:
            return per_word
        # Surface words of the eligible articles ('simple' = lower-cased tokens).
        raw_text = func.concat_ws(" ", KnowledgeArticle.title, KnowledgeArticle.category,
                                  KnowledgeArticle.body)
        surface_rows = (await db.execute(
            select(func.unnest(func.tsvector_to_array(
                func.to_tsvector(literal_column("'simple'::regconfig"), raw_text))))
            .where(eligible).distinct()
        )).scalars().all()
        surface = {_index_text(w, cfg) for w in surface_rows}
        surface = {w for w in surface if len(w) >= 4 and w not in cfg.stopwords
                   and not w.isdigit() and "-" not in w}
        replacements: dict[str, str] = {}
        for word in unknown:
            best, best_sim = None, 0.0
            for cand in surface:
                if abs(len(cand) - len(word)) > 3:
                    continue
                sim = trigram_similarity(word, cand)
                if sim > best_sim or (sim == best_sim and best is not None and cand < best):
                    best, best_sim = cand, sim
            if best is not None and best_sim >= cfg.fuzzy_min_similarity:
                replacements[word] = best
        if not replacements:
            return per_word
        relexed = await self._word_lexemes(db, list(replacements.values()), cfg)
        out = dict(per_word)
        for word, fixed in replacements.items():
            if relexed.get(fixed):
                out[word] = relexed[fixed]
        return out

    async def _refresh_search(self, db: AsyncSession, article: KnowledgeArticle,
                              cfg: SearchConfig | None = None) -> None:
        """(Re)build ``search`` with the article language's configuration:
        title weight A, category C, body B."""
        cfg = cfg or search_config(article.language)
        rc = _regconfig(cfg)
        title = _index_text(article.title or "", cfg)
        body = _index_text(article.body or "", cfg)
        category = _index_text(article.category or "", cfg)
        vector = (
            func.setweight(func.to_tsvector(rc, title), literal_column("'A'"))
            .op("||")(func.setweight(func.to_tsvector(rc, category), literal_column("'C'")))
            .op("||")(func.setweight(func.to_tsvector(rc, body), literal_column("'B'")))
        )
        await db.execute(
            update(KnowledgeArticle)
            .where(KnowledgeArticle.id == article.id,
                   KnowledgeArticle.tenant_id == article.tenant_id)
            # Re-indexing is not an edit: keep updated_at as it is.
            .values(search=vector, updated_at=KnowledgeArticle.updated_at)
            .execution_options(synchronize_session=False)
        )

    async def reindex(self, db: AsyncSession, tenant_id: uuid.UUID,
                      configs: dict[str, SearchConfig] | None = None) -> int:
        """Rebuild ``search`` for every article of a tenant (after a
        configuration change). Returns the count."""
        self._check_tenant(tenant_id)
        configs = configs or SEARCH_CONFIGS
        articles = list((await db.execute(
            select(KnowledgeArticle).where(KnowledgeArticle.tenant_id == tenant_id)
        )).scalars().all())
        for article in articles:
            await self._refresh_search(db, article, configs[normalise_language(article.language)])
        return len(articles)

    # -------------------------------------------------------------- internals

    def _check_tenant(self, tenant_id: uuid.UUID) -> None:
        current = get_tenant_id_or_none()
        if current is not None and current != tenant_id:
            raise ForbiddenException("Knowledge search is scoped to the current school.")

    async def languages_for(self, db: AsyncSession, tenant: Tenant) -> tuple[str, ...]:
        """Article languages this school may use: Afrikaans only for
        South African schools (jurisdiction rule), English always."""
        allowed = await tenant_languages(db, tenant)
        return tuple(lang for lang in LANGUAGES if lang in allowed) or ("en",)

    async def _check_language(self, db: AsyncSession, tenant: Tenant, language: str | None) -> None:
        lang = (language or "").strip().lower()
        if lang in LANGUAGES and lang not in await self.languages_for(db, tenant):
            raise ValidationException([{
                "field": "language",
                "message": "Afrikaans articles are only available for schools in South Africa.",
            }])

    async def _tenant(self, db: AsyncSession, tenant_id: uuid.UUID) -> Tenant:
        tenant = (await db.execute(
            select(Tenant).where(Tenant.id == tenant_id)
            .execution_options(populate_existing=True)
        )).scalar_one_or_none()
        if tenant is None:
            raise NotFoundException("School")
        return tenant

    async def _locked(self, db: AsyncSession, article_id: uuid.UUID, *,
                      key_lock: bool = False) -> KnowledgeArticle:
        """The article row, locked FOR UPDATE.

        ``key_lock`` first takes the per-article advisory lock (every
        version of the article), before any row lock, so callers that
        touch several versions (approve, new_version) queue on the key in
        one order and can't deadlock on each other's row locks.
        """
        tenant_id = get_tenant_id()
        if key_lock:
            article_key = (await db.execute(
                select(KnowledgeArticle.article_key).where(
                    KnowledgeArticle.id == article_id,
                    KnowledgeArticle.tenant_id == tenant_id,
                    KnowledgeArticle.deleted_at.is_(None),
                )
            )).scalar_one_or_none()
            if article_key is None:
                raise NotFoundException("Article")
            await self._lock_key(db, tenant_id, article_key)
        article = (await db.execute(
            select(KnowledgeArticle).where(
                KnowledgeArticle.id == article_id,
                KnowledgeArticle.tenant_id == tenant_id,
                KnowledgeArticle.deleted_at.is_(None),
            ).with_for_update().execution_options(populate_existing=True)
        )).scalar_one_or_none()
        if article is None:
            raise NotFoundException("Article")
        return article

    async def _lock_key(self, db: AsyncSession, tenant_id: uuid.UUID,
                        article_key: uuid.UUID) -> None:
        """Transaction-scoped advisory lock on one article (all versions)."""
        await db.execute(
            select(func.pg_advisory_xact_lock(
                func.hashtextextended(f"knowledge:{tenant_id}:{article_key}", 0)))
        )

    async def _active_admin_count(self, db: AsyncSession, tenant_id: uuid.UUID) -> int:
        return (await db.execute(
            select(func.count()).select_from(User).where(
                User.tenant_id == tenant_id,
                User.role == Role.SCHOOL_ADMIN.value,
                User.is_active.is_(True),
                User.deleted_at.is_(None),
            )
        )).scalar_one()

    async def _check_approver(self, db: AsyncSession, tenant_id: uuid.UUID,
                              article: KnowledgeArticle, approver_id: uuid.UUID) -> None:
        if approver_id != article.authored_by:
            return
        tenant = await self._tenant(db, tenant_id)
        if not _knowledge_settings(tenant)["require_second_approver"]:
            return
        if await self._active_admin_count(db, tenant_id) >= 2:
            raise ForbiddenException(
                "Another school admin must approve this article (you wrote this version).")

    def _validated(
        self,
        *,
        title: str | None,
        body: str | None,
        language: str | None,
        category: str | None,
        effective_from: date | None,
        effective_to: date | None,
        review_due_at: date | None,
    ) -> dict:
        errors = []
        title = (title or "").strip()
        body = (body or "").strip()
        if not title:
            errors.append({"field": "title", "message": "A title is required."})
        elif len(title) > TITLE_MAX:
            errors.append({"field": "title", "message": f"At most {TITLE_MAX} characters."})
        if not body:
            errors.append({"field": "body", "message": "The article text is required."})
        elif len(body) > KNOWLEDGE_BODY_MAX:
            errors.append({"field": "body",
                           "message": f"At most {KNOWLEDGE_BODY_MAX} characters."})
        lang = (language or "").strip().lower()
        if lang not in LANGUAGES:
            errors.append({"field": "language", "message": "Language must be en or af."})
        category = (category or "").strip() or None
        if category and len(category) > CATEGORY_MAX:
            errors.append({"field": "category", "message": f"At most {CATEGORY_MAX} characters."})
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
            "title": title,
            "body": body,
            "language": lang,
            "category": category,
            "effective_from": effective_from,
            "effective_to": effective_to,
            "review_due_at": review_due_at or add_months(effective_from, DEFAULT_REVIEW_MONTHS),
        }


def _list_rank(article: KnowledgeArticle) -> tuple[int, int]:
    live = article.status != KnowledgeStatus.ARCHIVED.value
    return (1 if live else 0, article.version)


def _knowledge_settings(tenant: Tenant) -> dict:
    knowledge = (tenant.settings or {}).get("knowledge") or {}
    return {"require_second_approver": bool(knowledge.get("require_second_approver", True))}


def _lexeme_hits(sentence: str, lexemes: set[str]) -> int:
    words = _WORD_RE.findall(sentence)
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


_service: KnowledgeService | None = None


def get_knowledge_service() -> KnowledgeService:
    global _service
    if _service is None:
        _service = KnowledgeService()
    return _service
