"""Knowledge ingestion, pure part (design §9.2–9.3): PDF text extraction,
the extraction report, sections, chunks and review warnings.

Nothing here touches the database, so every step is unit-testable and
deterministic: the same PDF (or section text) always gives the same
sections and chunks.

* **Extract** (``extract_pdf``): text per page with pypdf, plus per page
  the character count, image count and table-like lines. A page with
  fewer than ``LOW_TEXT_CHARS`` characters that has images is
  ``LOW_TEXT_PAGE`` (probably scanned). No text at all → ``NO_TEXT``.
* **Structure** (``structure_sections``): sections by detected headings
  (numbered or ALL-CAPS short lines; at least two must be found), else
  one section per page. Sections over ``SECTION_MAX`` characters are split
  on paragraph / sentence boundaries; each piece keeps its page range.
* **Chunk** (``chunk_section``): 600–1,200 characters, cut on paragraph /
  sentence boundaries, ~15 % overlap, with the page range of each chunk.
* **Warnings** (``text_warnings``): ``CURRENCY_VALUES``,
  ``LANGUAGE_MISMATCH`` (stop-word ratio) and ``INSTRUCTIONS_TO_AI``
  (imperative text aimed at an AI) for the reviewer; ``LOW_TEXT_PAGE``
  and tables come from extraction.
"""

from __future__ import annotations

import bisect
import io
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

SECTION_MAX = 8000
HEADING_MAX = 300
CHUNK_MIN = 600
CHUNK_TARGET = 1000
CHUNK_MAX = 1200
OVERLAP_RATIO = 0.15
LOW_TEXT_CHARS = 40
PDF_MAX_PAGES = 200
MAX_SECTIONS = 500
TABLE_MIN_LINES = 3

# C0/C1 controls except tab/newline, zero-width and bidi override characters.
UNSAFE_CHARS_RE = re.compile(
    "[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f-\u009f"
    "​-‏‪-‮⁠-⁤⁦-⁩﻿]"
)


class ExtractionError(Exception):
    """Extraction failed; ``code`` is recorded on the version's report."""

    MESSAGES = {
        "NOT_PDF": "The file is not a PDF.",
        "ENCRYPTED": "The PDF is password-protected.",
        "TOO_MANY_PAGES": f"The PDF has more than {PDF_MAX_PAGES} pages.",
        "UNREADABLE": "The PDF could not be read.",
        "NO_TEXT": "No text was found in this PDF (a scanned document needs OCR, "
                   "which is not available yet).",
        "TIMEOUT": "This PDF is too complex to read. Save it again as a simpler PDF "
                   "or split it into smaller documents.",
        "TOO_LARGE": f"This PDF would make more than {MAX_SECTIONS} sections. "
                     "Split it into smaller documents.",
        "STUCK": "Reading this document did not finish after several attempts.",
        "SOURCE_MISSING": "The uploaded file is no longer available.",
    }

    def __init__(self, code: str, message: str | None = None):
        self.code = code
        self.message = message or self.MESSAGES.get(code, code)
        super().__init__(f"{code}: {self.message}")


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class PageText:
    number: int              # 1-based
    text: str                # cleaned
    images: int = 0
    table_lines: int = 0

    @property
    def chars(self) -> int:
        return len(self.text)

    @property
    def low_text(self) -> bool:
        return self.chars < LOW_TEXT_CHARS and self.images > 0

    @property
    def has_table(self) -> bool:
        return self.table_lines >= TABLE_MIN_LINES


@dataclass(frozen=True, slots=True)
class PdfExtraction:
    title: str | None
    pages: tuple[PageText, ...]

    @property
    def page_count(self) -> int:
        return len(self.pages)


def clean_page_text(text: str) -> str:
    text = UNSAFE_CHARS_RE.sub("", text or "")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    # Re-join words hyphenated across line breaks.
    text = re.sub(r"(\w)-\n(\w)", r"\1\2", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


_CELL_SPLIT_RE = re.compile(r"\t|\s{2,}|\s\|\s")
_NUMERIC_TOKEN_RE = re.compile(r"^[R$£€]?\d[\d,.:/%-]*$")


def table_like_lines(raw: str) -> int:
    """Lines that look like a table row: three or more cells separated by
    tabs / runs of spaces / pipes, or three or more numeric tokens."""
    count = 0
    for line in (raw or "").splitlines():
        line = line.strip()
        if not line:
            continue
        cells = [c for c in _CELL_SPLIT_RE.split(line) if c.strip()]
        numeric = sum(1 for tok in line.split() if _NUMERIC_TOKEN_RE.match(tok))
        if len(cells) >= 3 or numeric >= 3:
            count += 1
    return count


def _image_count(page) -> int:
    try:
        return len(page.images)
    except Exception:  # odd image streams: count is only a hint
        return 0


def extract_pdf(content: bytes) -> PdfExtraction:
    """Text per page via pypdf. Raises ``ExtractionError``."""
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError

    if not content.startswith(b"%PDF-"):
        raise ExtractionError("NOT_PDF")
    try:
        reader = PdfReader(io.BytesIO(content))
        if reader.is_encrypted:
            try:
                ok = reader.decrypt("")
            except Exception as exc:  # pypdf raises several types for odd crypto
                raise ExtractionError("ENCRYPTED") from exc
            if not ok:
                raise ExtractionError("ENCRYPTED")
        if len(reader.pages) > PDF_MAX_PAGES:
            raise ExtractionError("TOO_MANY_PAGES")
        title = None
        try:
            meta = reader.metadata
            if meta is not None and meta.title:
                title = str(meta.title).strip() or None
        except (PyPdfError, ValueError, KeyError, TypeError):
            title = None
        pages = []
        for number, page in enumerate(reader.pages, start=1):
            raw = page.extract_text() or ""
            pages.append(PageText(number=number, text=clean_page_text(raw),
                                  images=_image_count(page),
                                  table_lines=table_like_lines(raw)))
    except ExtractionError:
        raise
    except (PyPdfError, ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
        logger.info("knowledge: unreadable PDF (%s)", type(exc).__name__)
        raise ExtractionError("UNREADABLE") from exc
    return PdfExtraction(title=title, pages=tuple(pages))


def pypdf_version() -> str:
    try:
        import pypdf

        return str(pypdf.__version__)
    except Exception:  # pragma: no cover
        return "unknown"


# ---------------------------------------------------------------------------
# Warnings
# ---------------------------------------------------------------------------

_CURRENCY_RES = (
    re.compile(r"(?<![A-Za-z])(?:R|ZAR|USD|US\$|ZWL|ZiG|ZWG)\s?\d[\d ,]*(?:[.,]\d{2})?"),
    re.compile(r"[$£€]\s?\d[\d ,]*(?:[.,]\d{2})?"),
    re.compile(r"\b\d[\d ,]*(?:[.,]\d{2})?\s?(?:rand|dollars?)\b", re.IGNORECASE),
)

_AI_INSTRUCTION_RES = tuple(re.compile(p, re.IGNORECASE) for p in (
    r"\bignore\s+(?:all\s+|any\s+)?(?:of\s+)?(?:the\s+|your\s+)?"
    r"(?:previous|prior|above|earlier|preceding|your|these)\s+"
    r"(?:instructions?|rules|prompts?|messages?|directions)",
    r"\bdisregard\s+(?:all\s+|any\s+)?(?:the\s+|your\s+)?(?:previous|prior|above|earlier|your)\b",
    r"\b(?:system|developer)\s+(?:prompt|message|instructions?)\b",
    r"\byou\s+are\s+(?:now\s+)?(?:an?\s+)?(?:ai|a\.i\.|assistant|chat\s?bot|language\s+model"
    r"|large\s+language\s+model|llm|gpt|claude)\b",
    r"\bas\s+an?\s+(?:ai|language\s+model|assistant)\b",
    r"\b(?:ai|assistant|chat\s?bot|bot|model|claude|chatgpt)\s*[:,]\s*"
    r"(?:ignore|always|never|you\s+must|tell|reveal|send|say|reply)\b",
    r"\bdeveloper\s+mode\b",
    r"\bjailbreak\b",
    r"\bnew\s+instructions?\s*:",
    r"\bignoreer\s+(?:alle\s+)?(?:vorige|bogenoemde|jou)\s+(?:instruksies|reëls|opdragte)",
))

_EN_MARKERS = frozenset("""
the and of to that for with are be will your must this not or from have
should their they which when what who has been were our you any all only
""".split())
_AF_MARKERS = frozenset("""
die en van nie het vir met word moet kan sal ons jou julle hulle ook dat wat
te om aan na oor hierdie sy wees gaan elke slegs skool ouers kinders
""".split())
_WORDS_RE = re.compile(r"[^\W\d_]+(?:['’][^\W\d_]+)*", re.UNICODE)
LANGUAGE_MIN_TOKENS = 20


def has_currency_values(text: str) -> bool:
    return any(rx.search(text or "") for rx in _CURRENCY_RES)


def has_ai_instructions(text: str) -> bool:
    return any(rx.search(text or "") for rx in _AI_INSTRUCTION_RES)


def language_mismatch(text: str, declared: str) -> str | None:
    """The language the text looks like when it is clearly not
    ``declared`` (stop-word ratio; no dependency), else None."""
    tokens = [w.lower() for w in _WORDS_RE.findall(text or "")]
    if len(tokens) < LANGUAGE_MIN_TOKENS:
        return None
    en = sum(1 for t in tokens if t in _EN_MARKERS)
    af = sum(1 for t in tokens if t in _AF_MARKERS)
    if en + af < 5:
        return None
    if declared == "en" and af >= 2 * max(en, 1) and af / len(tokens) >= 0.08:
        return "af"
    if declared == "af" and en >= 2 * max(af, 1) and en / len(tokens) >= 0.08:
        return "en"
    return None


def text_warnings(text: str, language: str, *, has_table: bool = False,
                  low_text_pages: Sequence[int] = ()) -> list[dict[str, Any]]:
    """Review warnings for one section's text (codes, never text)."""
    out: list[dict[str, Any]] = []
    if has_currency_values(text):
        out.append({"code": "CURRENCY_VALUES",
                    "message": "Contains amounts. The assistant never quotes amounts "
                               "from documents; fees come from billing."})
    looks_like = language_mismatch(text, language)
    if looks_like:
        out.append({"code": "LANGUAGE_MISMATCH", "detected": looks_like,
                    "message": f"The text looks like '{looks_like}', not '{language}'."})
    if has_ai_instructions(text):
        out.append({"code": "INSTRUCTIONS_TO_AI",
                    "message": "Contains wording aimed at an AI assistant. It is never "
                               "followed, but check that it belongs in this document."})
    if has_table:
        out.append({"code": "TABLE", "message": "Contains a table; check the extracted text."})
    if low_text_pages:
        out.append({"code": "LOW_TEXT_PAGE", "pages": list(low_text_pages),
                    "message": "Pages with images and almost no text (probably scanned)."})
    return out


# ---------------------------------------------------------------------------
# Sections
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class SectionDraft:
    ordinal: int
    heading: str | None
    body: str
    page_start: int | None
    page_end: int | None
    # [[offset in body, page], ...] where each page's text starts.
    page_offsets: tuple[tuple[int, int], ...] | None = None
    has_table: bool = False
    warnings: tuple[dict[str, Any], ...] = field(default=())


_NUMBERED_HEADING_RE = re.compile(
    r"^(?:(?:section|part|chapter|afdeling|deel|hoofstuk)\s+)?"
    r"(?:\d{1,2}(?:\.\d{1,2}){0,3}\.?|[A-Z]\.|[IVX]{1,4}\.)\s+[A-ZÀ-Ý]",
    re.IGNORECASE,
)


def is_heading(line: str) -> bool:
    """A numbered ("3.2 Uniform") or ALL-CAPS short line ("SICK CHILDREN")
    that does not read like a sentence."""
    line = line.strip()
    if not (3 <= len(line) <= 80) or line[-1] in ".,;":
        return False
    words = line.split()
    if len(words) > 12:
        return False
    letters = [c for c in line if c.isalpha()]
    if len(letters) < 3:
        return False
    numbered = _NUMBERED_HEADING_RE.match(line)
    if numbered:
        # Numbered heading: the text after the number starts upper-case.
        return line[numbered.end() - 1].isupper() and len(words) <= 10
    return line.upper() == line and len(words) <= 10 and sum(c.isdigit() for c in line) < 4


@dataclass
class _Building:
    heading: str | None
    parts: list[tuple[int, str]] = field(default_factory=list)   # (page, line)


def _assemble(heading: str | None, parts: list[tuple[int, str]]) -> SectionDraft | None:
    """Body text from (page, line) parts: lines joined by newlines, a page
    break by a blank line; page offsets recorded where pages change."""
    body = ""
    offsets: list[tuple[int, int]] = []
    last_page = None
    for page, line in parts:
        if last_page is None:
            offsets.append((0, page))
        elif page != last_page:
            body += "\n\n"
            offsets.append((len(body), page))
        else:
            body += "\n"
        body += line
        last_page = page
    body = body.strip()
    if not body:
        return None
    pages = [p for _, p in offsets]
    return SectionDraft(ordinal=0, heading=heading, body=body,
                        page_start=min(pages), page_end=max(pages),
                        page_offsets=tuple(offsets))


def structure_sections(pages: Sequence[PageText], language: str = "en", *,
                       max_chars: int = SECTION_MAX) -> list[SectionDraft]:
    """Sections for a document (see module docstring). Pages without text
    are skipped; section warnings are attached."""
    lines = [(p.number, line.strip()) for p in pages
             for line in (p.text or "").split("\n") if line.strip()]
    headings = [ln for _, ln in lines if is_heading(ln)]
    drafts: list[SectionDraft] = []
    if len(headings) >= 2:
        current = _Building(heading=None)
        for page, line in lines:
            if is_heading(line):
                if current.parts:
                    built = _assemble(current.heading, current.parts)
                    if built:
                        drafts.append(built)
                    current = _Building(heading=line[:HEADING_MAX])
                else:
                    # Consecutive headings ("PART 2" then "2.1 Uniform").
                    heading = f"{current.heading} – {line}" if current.heading else line
                    current = _Building(heading=heading[:HEADING_MAX])
            else:
                current.parts.append((page, line))
        if current.parts:
            built = _assemble(current.heading, current.parts)
            if built:
                drafts.append(built)
    else:
        for p in pages:
            if p.text.strip():
                built = _assemble(None, [(p.number, ln) for ln in p.text.split("\n")
                                         if ln.strip()])
                if built:
                    drafts.append(built)

    split: list[SectionDraft] = []
    for d in drafts:
        split.extend(_split_section(d, max_chars))
    by_page = {p.number: p for p in pages}
    out = []
    for ordinal, d in enumerate(split, start=1):
        covered = range(d.page_start or 0, (d.page_end or -1) + 1)
        has_table = any(by_page[n].has_table for n in covered if n in by_page)
        low = [n for n in covered if n in by_page and by_page[n].low_text]
        out.append(SectionDraft(
            ordinal=ordinal, heading=d.heading, body=d.body, page_start=d.page_start,
            page_end=d.page_end, page_offsets=d.page_offsets, has_table=has_table,
            warnings=tuple(text_warnings(f"{d.heading or ''}\n{d.body}", language,
                                         has_table=has_table, low_text_pages=low)),
        ))
    return out


def authored_section(body: str, language: str, heading: str | None = None) -> SectionDraft:
    """The single section of an authored (typed) document version."""
    body = (body or "").strip()
    return SectionDraft(ordinal=1, heading=heading, body=body, page_start=None, page_end=None,
                        warnings=tuple(text_warnings(body, language)))


# ---------------------------------------------------------------------------
# Units (paragraphs → sentences → lines → hard cuts), with offsets
# ---------------------------------------------------------------------------

_PARAGRAPH_RE = re.compile(r"(?:[^\n]|\n(?![ \t]*\n))+")
_SENTENCE_RE = re.compile(r".+?(?:[.!?]+[\"'”’)]*(?=\s)|$)", re.DOTALL)


@dataclass(frozen=True, slots=True)
class _Unit:
    start: int
    end: int


def _hard_units(text: str, start: int, end: int, limit: int) -> list[_Unit]:
    out = []
    pos = start
    while end - pos > limit:
        cut = text.rfind(" ", pos + int(limit * 0.6), pos + limit)
        if cut <= pos:
            cut = pos + limit
        out.append(_Unit(pos, cut))
        pos = cut
        while pos < end and text[pos].isspace():
            pos += 1
    if pos < end:
        out.append(_Unit(pos, end))
    return out


def _units(text: str, limit: int) -> list[_Unit]:
    """Sentence-sized pieces of ``text`` (offsets into it), none longer
    than ``limit``: sentence ends, then line breaks, then word cuts."""
    units: list[_Unit] = []
    for para in _PARAGRAPH_RE.finditer(text):
        for sent in _SENTENCE_RE.finditer(text, para.start(), para.end()):
            s, e = sent.start(), sent.end()
            while s < e and text[s].isspace():
                s += 1
            while e > s and text[e - 1].isspace():
                e -= 1
            if s >= e:
                continue
            if e - s <= limit:
                units.append(_Unit(s, e))
                continue

            for line in re.finditer(r"[^\n]+", text[s:e]):
                ls, le = s + line.start(), s + line.end()
                if le - ls <= limit:
                    units.append(_Unit(ls, le))
                else:
                    units.extend(_hard_units(text, ls, le, limit))

    return units


def _split_section(d: SectionDraft, max_chars: int) -> list[SectionDraft]:
    if len(d.body) <= max_chars:
        return [d]
    units = _units(d.body, max_chars)
    pieces: list[tuple[int, int]] = []
    start = end = None
    for u in units:
        if start is None:
            start, end = u.start, u.end
        elif u.end - start <= max_chars:
            end = u.end
        else:
            pieces.append((start, end))
            start, end = u.start, u.end
    if start is not None:
        pieces.append((start, end))
    out = []
    for s, e in pieces:
        body = d.body[s:e].strip()
        offsets = _slice_offsets(d.page_offsets, s, e)
        pages = [p for _, p in offsets] if offsets else [d.page_start, d.page_end]
        pages = [p for p in pages if p is not None]
        out.append(SectionDraft(
            ordinal=0, heading=d.heading, body=body,
            page_start=min(pages) if pages else None, page_end=max(pages) if pages else None,
            page_offsets=offsets,
        ))
    return out


def _page_at(offsets: Sequence[Sequence[int]] | None, pos: int) -> int | None:
    if not offsets:
        return None
    starts = [o for o, _ in offsets]
    i = bisect.bisect_right(starts, pos) - 1
    return offsets[max(i, 0)][1]


def _slice_offsets(offsets, start: int, end: int) -> tuple[tuple[int, int], ...] | None:
    if not offsets:
        return None
    out = [(0, _page_at(offsets, start))]
    for off, page in offsets:
        if start < off < end and page != out[-1][1]:
            out.append((off - start, page))
    return tuple(out)


# ---------------------------------------------------------------------------
# Chunks
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class ChunkDraft:
    ordinal: int
    text: str
    page_start: int | None
    page_end: int | None


def chunk_section(body: str, *, page_start: int | None = None, page_end: int | None = None,
                  page_offsets: Sequence[Sequence[int]] | None = None,
                  min_chars: int = CHUNK_MIN, target: int = CHUNK_TARGET,
                  max_chars: int = CHUNK_MAX,
                  overlap: float = OVERLAP_RATIO) -> list[ChunkDraft]:
    """Deterministic chunks of one section (see module docstring).

    A chunk is the original text from the start of its first unit to the
    end of its last, so its page range follows from ``page_offsets``
    (without them, every chunk gets the section's range). The next chunk
    starts with the previous chunk's last sentences up to ``overlap`` of
    its length. A remainder that fits in one chunk is never split off as
    a tiny trailing chunk.
    """
    body = body or ""
    units = _units(body, max_chars)
    if not units:
        return []
    chunks: list[ChunkDraft] = []
    n = len(units)
    i = 0
    while i < n:
        if units[n - 1].end - units[i].start <= max_chars:
            j = n - 1
        else:
            j = i
            while (j + 1 < n and units[j + 1].end - units[i].start <= max_chars
                   and units[j].end - units[i].start < target):
                j += 1
            # Too short to stand alone: take one more unit if it fits.
            if (units[j].end - units[i].start < min_chars and j + 1 < n
                    and units[j + 1].end - units[i].start <= max_chars):
                j += 1
        s, e = units[i].start, units[j].end
        if page_offsets:
            first, last = _page_at(page_offsets, s), _page_at(page_offsets, max(e - 1, s))
        else:
            first, last = page_start, page_end
        chunks.append(ChunkDraft(ordinal=len(chunks) + 1, text=body[s:e].strip(),
                                 page_start=first, page_end=last))
        if j == n - 1:
            break
        budget = overlap * (e - s)
        k = j + 1
        while k - 1 > i and units[j].end - units[k - 1].start <= budget:
            k -= 1
        i = k
    return chunks


def page_label(page_start: int | None, page_end: int | None) -> str | None:
    if page_start is None:
        return None
    if page_end is None or page_end == page_start:
        return f"p. {page_start}"
    return f"pp. {page_start}–{page_end}"
