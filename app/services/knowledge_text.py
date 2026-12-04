"""Knowledge ingestion, pure part (design §9.2–9.3): PDF and Word (DOCX)
text extraction, the extraction report, sections, chunks and review
warnings.

Nothing here touches the database, so every step is unit-testable and
deterministic: the same file (or section text) always gives the same
sections and chunks.

* **Sniff** (``sniff_format`` / ``check_docx``): ``%PDF-`` is a PDF; a
  zip whose ``[Content_Types].xml`` declares a Word document main part and
  that holds ``word/document.xml`` is a DOCX (python-magic, when present,
  must agree it is a zip / Word file). Macro documents, templates, other
  Office files and zip bombs are refused.
* **Extract PDF** (``extract_pdf``): text per page with pypdf, plus per
  page the character count, image count and table-like lines. A page with
  fewer than ``LOW_TEXT_CHARS`` characters that has images is
  ``LOW_TEXT_PAGE`` (probably scanned): its text is not used, the report
  lists it. No usable text at all → ``NO_TEXT``. Pages that look like they
  hold a table are re-read in pypdf's layout mode so aligned columns become
  ``cell · cell · cell`` rows.
* **Extract DOCX** (``extract_docx``): paragraphs and tables in document
  order with python-docx (headers and footers ignored). ``Title`` and
  ``Heading 1``–``Heading 3`` paragraphs are headings; table rows become
  ``cell · cell · cell`` lines. DOCX has no pages.
* **Structure** (``structure_sections`` / ``structure_docx``): sections by
  detected headings (PDF: numbered or ALL-CAPS short lines, at least two
  must be found, else one section per page; DOCX: heading styles, else the
  same text rule, else one section). Sections over ``SECTION_MAX``
  characters are split on paragraph / sentence boundaries; each piece
  keeps its page range.
* **Chunk** (``chunk_section``): 600–1,200 characters, cut on paragraph /
  sentence boundaries, ~15 % overlap, with the page range of each chunk.
  A run of table rows stays in one chunk when it fits; a row is never cut.
* **Warnings** (``text_warnings``): ``CURRENCY_VALUES``,
  ``LANGUAGE_MISMATCH`` (stop-word ratio) and ``INSTRUCTIONS_TO_AI``
  (imperative text aimed at an AI) for the reviewer; ``LOW_TEXT_PAGE``
  and ``TABLE`` come from extraction.
"""

from __future__ import annotations

import bisect
import io
import logging
import re
import zipfile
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
# Table cells in extracted text ("Grade 1 · R2 500 · R7 500").
CELL_SEP = " · "
# A page whose plain text has this many short lines (or table-like lines)
# is re-read in layout mode to find aligned columns.
LAYOUT_SHORT_LINES = 6
LAYOUT_SHORT_LINE_CHARS = 40

PDF_MIME = "application/pdf"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_DOCX_MAIN_TYPE = b"application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
# Zip-bomb guard: the parts of a DOCX unpacked, at most.
DOCX_MAX_UNPACKED = 100 * 1024 * 1024
DOCX_MAX_PARTS = 2000
# Text cap for a Word document (a 10 MB DOCX of text is ~ this much).
DOCX_MAX_CHARS = 2_000_000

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
        "NOT_DOCX": "The file is not a Word (.docx) document.",
    }
    DOCX_MESSAGES = {
        "UNREADABLE": "The Word document could not be read.",
        "NO_TEXT": "No text was found in this Word document.",
        "TIMEOUT": "This Word document is too complex to read.",
        "TOO_LARGE": f"This Word document would make more than {MAX_SECTIONS} sections, "
                     "or is too large unpacked.",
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
    format = "pdf"
    extractor = "pypdf"

    @property
    def page_count(self) -> int:
        return len(self.pages)

    @property
    def low_text_pages(self) -> list[int]:
        return [p.number for p in self.pages if p.low_text]

    @property
    def usable_pages(self) -> list[PageText]:
        """Pages whose text is used: some text, and not a probable scan."""
        return [p for p in self.pages if p.text.strip() and not p.low_text]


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


_LAYOUT_CELL_RE = re.compile(r"\S+(?: \S+)*")


def _layout_cells(line: str) -> list[tuple[int, str]]:
    """(column, text) of the cells of one layout-mode line: runs of text
    separated by two or more spaces."""
    return [(m.start(), m.group()) for m in _LAYOUT_CELL_RE.finditer(line)]


def _aligned(a: list[tuple[int, str]], b: list[tuple[int, str]]) -> bool:
    """Two rows share a column start (other than the first cell), ±1."""
    starts = {c for c, _ in a[1:]}
    return any(abs(c - s) <= 1 for c, _ in b[1:] for s in starts)


def layout_table_text(layout: str) -> tuple[str, int]:
    """Page text from pypdf layout-mode output: runs of at least
    ``TABLE_MIN_LINES`` lines with two or more cells whose columns line up
    become ``cell · cell`` rows; everything else is plain text. Returns
    (text, table rows); ("", 0) when no table run is found."""
    lines = layout.splitlines()
    cells = [_layout_cells(ln) for ln in lines]
    is_row = [False] * len(lines)
    i = 0
    while i < len(lines):
        if len(cells[i]) < 2:
            i += 1
            continue
        j = i
        while (j + 1 < len(lines) and len(cells[j + 1]) >= 2
               and _aligned(cells[j], cells[j + 1])):
            j += 1
        if j - i + 1 >= TABLE_MIN_LINES:
            for k in range(i, j + 1):
                is_row[k] = True
        i = j + 1
    rows = sum(is_row)
    if not rows:
        return "", 0
    out = [CELL_SEP.join(t for _, t in cells[n]) if is_row[n] else " ".join(lines[n].split())
           for n in range(len(lines))]
    return "\n".join(out), rows


def _needs_layout(raw: str) -> bool:
    short = sum(1 for ln in raw.splitlines()
                if ln.strip() and len(ln.strip()) <= LAYOUT_SHORT_LINE_CHARS)
    return short >= LAYOUT_SHORT_LINES or table_like_lines(raw) >= TABLE_MIN_LINES


def _page_text(page) -> tuple[str, int]:
    """(raw text, table rows) of one page. Pages that may hold a table
    are re-read in layout mode; aligned columns become ``cell · cell``
    rows. Layout mode failing on an odd page falls back to plain text."""
    raw = page.extract_text() or ""
    if _needs_layout(raw):
        try:
            text, rows = layout_table_text(page.extract_text(extraction_mode="layout") or "")
        except Exception:  # layout mode is a refinement only
            text, rows = "", 0
        if rows:
            return text, rows
    return raw, table_like_lines(raw)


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
            raw, table_lines = _page_text(page)
            pages.append(PageText(number=number, text=clean_page_text(raw),
                                  images=_image_count(page), table_lines=table_lines))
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
# Format sniffing
# ---------------------------------------------------------------------------

_MAGIC_OK_FOR_DOCX = frozenset({
    "application/zip", "application/x-zip-compressed", "application/octet-stream", DOCX_MIME,
})
OLE_SIGNATURE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"   # .doc, or an encrypted Office file


def _magic_mime(content: bytes) -> str | None:
    """python-magic's view of the first bytes, or None where libmagic is
    not installed (the zip check below then decides alone)."""
    try:
        import magic  # type: ignore

        return magic.from_buffer(content[:2048], mime=True) or None
    except Exception:
        return None


def check_docx(content: bytes) -> str | None:
    """Why ``content`` is not an acceptable DOCX, or None when it is:
    ``NOT_ZIP`` (not a zip at all), ``NOT_WORD`` (another zip or Office
    file, a macro document or a template), ``TOO_LARGE`` (unpacks beyond
    ``DOCX_MAX_UNPACKED`` — a zip bomb guard)."""
    if not content.startswith(b"PK\x03\x04"):
        return "NOT_ZIP"
    detected = _magic_mime(content)
    if detected is not None and detected not in _MAGIC_OK_FOR_DOCX:
        return "NOT_ZIP"
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as zf:
            infos = zf.infolist()
            if len(infos) > DOCX_MAX_PARTS:
                return "TOO_LARGE"
            if sum(i.file_size for i in infos) > DOCX_MAX_UNPACKED:
                return "TOO_LARGE"
            names = {i.filename: i for i in infos}
            types = names.get("[Content_Types].xml")
            if "word/document.xml" not in names or types is None or types.file_size > 1_000_000:
                return "NOT_WORD"
            if _DOCX_MAIN_TYPE not in zf.read(types):
                return "NOT_WORD"
    except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError, ValueError, KeyError,
            NotImplementedError, RuntimeError):
        return "NOT_ZIP"
    return None


def sniff_format(content: bytes) -> str | None:
    """``"pdf"``, ``"docx"`` or None, from the bytes (never the name)."""
    if content.startswith(b"%PDF-"):
        return "pdf"
    if check_docx(content) is None:
        return "docx"
    return None


# ---------------------------------------------------------------------------
# DOCX extraction
# ---------------------------------------------------------------------------

DOCX_HEADING_STYLES = {"Title": 0, "Heading 1": 1, "Heading 2": 2, "Heading 3": 3}


@dataclass(frozen=True, slots=True)
class DocxBlock:
    kind: str                 # "heading" | "para" | "table"
    text: str                 # heading / paragraph text; table rows joined by "\n"
    level: int = 0            # heading level (0 = Title)
    rows: int = 0             # table rows
    list_item: bool = False


@dataclass(frozen=True, slots=True)
class DocxExtraction:
    title: str | None
    blocks: tuple[DocxBlock, ...]
    format = "docx"
    extractor = "python-docx"
    page_count = None
    low_text_pages: tuple[int, ...] = ()

    @property
    def paragraphs(self) -> int:
        return sum(1 for b in self.blocks if b.kind != "table")

    @property
    def tables(self) -> int:
        return sum(1 for b in self.blocks if b.kind == "table")

    @property
    def headings(self) -> int:
        return sum(1 for b in self.blocks if b.kind == "heading")

    @property
    def chars(self) -> int:
        return sum(len(b.text) for b in self.blocks)


def docx_version() -> str:
    try:
        from importlib.metadata import version

        return version("python-docx")
    except Exception:  # pragma: no cover
        return "unknown"


def _one_line(text: str) -> str:
    return " ".join(clean_page_text(text).split())


def _cell_text(tc, qn) -> str:
    """A table cell's text: its paragraphs, and nested tables' rows
    (`` / ``-separated), on one line."""
    parts: list[str] = []
    for child in tc.iterchildren():
        if child.tag == qn("w:p"):
            parts.append("".join(t.text or "" for t in child.iter(qn("w:t"))))
        elif child.tag == qn("w:tbl"):
            parts.append(" / ".join(_table_rows(child, qn)))
    return _one_line(" ".join(p for p in parts if p))


def _table_rows(tbl, qn) -> list[str]:
    """``cell · cell · cell`` per row; empty cells and rows dropped, a cell
    merged across columns (gridSpan) appears once."""
    rows = []
    for tr in tbl.iterchildren(qn("w:tr")):
        cells = [_cell_text(tc, qn) for tc in tr.iter(qn("w:tc"))
                 if tc.getparent() is tr or tc.getparent().tag == qn("w:sdtContent")]
        cells = [c for c in cells if c]
        if cells:
            rows.append(CELL_SEP.join(cells))
    return rows


def _body_elements(parent, qn):
    """Paragraphs and tables in document order, looking inside block-level
    content controls (``w:sdt``). Headers, footers, footnotes, comments
    and text boxes are other parts / nested, so they are never read."""
    for child in parent.iterchildren():
        if child.tag in (qn("w:p"), qn("w:tbl")):
            yield child
        elif child.tag == qn("w:sdt"):
            content = child.find(qn("w:sdtContent"))
            if content is not None:
                yield from _body_elements(content, qn)


def _docx_block(el, document, qn, paragraph_cls) -> DocxBlock | None:
    if el.tag == qn("w:tbl"):
        rows = _table_rows(el, qn)
        return DocxBlock(kind="table", text="\n".join(rows), rows=len(rows)) if rows else None
    para = paragraph_cls(el, document)
    text = clean_page_text(para.text)
    if not text:
        return None
    try:
        style = (para.style.name if para.style is not None else "") or ""
    except Exception:  # a style id missing from styles.xml
        style = ""
    level = DOCX_HEADING_STYLES.get(style)
    if level is not None:
        return DocxBlock(kind="heading", text=_one_line(text)[:HEADING_MAX], level=level)
    ppr = el.pPr
    listed = (ppr is not None and ppr.numPr is not None) or style.startswith("List")
    return DocxBlock(kind="para", text=text, list_item=listed)


def extract_docx(content: bytes) -> DocxExtraction:
    """Paragraphs and tables of a DOCX in order. Raises ``ExtractionError``."""
    problem = check_docx(content)
    if problem == "TOO_LARGE":
        raise ExtractionError("TOO_LARGE", ExtractionError.DOCX_MESSAGES["TOO_LARGE"])
    if problem is not None:
        raise ExtractionError("NOT_DOCX")
    try:
        from docx import Document
        from docx.oxml.ns import qn
        from docx.text.paragraph import Paragraph

        document = Document(io.BytesIO(content))
        title = None
        try:
            title = (document.core_properties.title or "").strip() or None
        except Exception:  # core properties are optional metadata
            title = None
        blocks: list[DocxBlock] = []
        chars = 0
        for el in _body_elements(document.element.body, qn):
            block = _docx_block(el, document, qn, Paragraph)
            if block is None:
                continue
            blocks.append(block)
            chars += len(block.text)
            if chars > DOCX_MAX_CHARS:
                raise ExtractionError("TOO_LARGE", ExtractionError.DOCX_MESSAGES["TOO_LARGE"])
    except ExtractionError:
        raise
    except Exception as exc:  # python-docx / lxml raise many types for broken parts
        logger.info("knowledge: unreadable DOCX (%s)", type(exc).__name__)
        raise ExtractionError("UNREADABLE", ExtractionError.DOCX_MESSAGES["UNREADABLE"]) from exc
    return DocxExtraction(title=title, blocks=tuple(blocks))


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
    if CELL_SEP in line:            # a table row ("GRADE · TERM · YEAR") is not a heading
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
    and probable scans (``low_text``: their few characters are a page
    number or a stamp, not policy text) are skipped; section warnings are
    attached."""
    all_pages = pages
    pages = [p for p in pages if not p.low_text]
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
    by_page = {p.number: p for p in all_pages}
    out = []
    for ordinal, d in enumerate(split, start=1):
        covered = range(d.page_start or 0, (d.page_end or -1) + 1)
        has_table = any(by_page[n].has_table for n in covered if n in by_page)
        if has_table and any(CELL_SEP in by_page[n].text for n in covered if n in by_page):
            # Columns were found (layout mode): only the section holding the rows.
            has_table = any(CELL_SEP in ln and is_table_row(ln) for ln in d.body.splitlines())
        low = [n for n in covered if n in by_page and by_page[n].low_text]
        out.append(SectionDraft(
            ordinal=ordinal, heading=d.heading, body=d.body, page_start=d.page_start,
            page_end=d.page_end, page_offsets=d.page_offsets, has_table=has_table,
            warnings=tuple(text_warnings(f"{d.heading or ''}\n{d.body}", language,
                                         has_table=has_table, low_text_pages=low)),
        ))
    return out


def _docx_body(parts: Sequence[DocxBlock]) -> str:
    """Paragraphs and tables separated by a blank line; consecutive list
    items by a single line break."""
    body = ""
    prev: DocxBlock | None = None
    for b in parts:
        if prev is not None:
            body += "\n" if (b.list_item and prev.list_item) else "\n\n"
        body += f"• {b.text}" if b.list_item else b.text
        prev = b
    return body.strip()


def structure_docx(extraction: DocxExtraction, language: str = "en", *,
                   max_chars: int = SECTION_MAX) -> list[SectionDraft]:
    """Sections for a Word document: a ``Title`` / ``Heading 1``–``3``
    paragraph starts a section and is its heading. A heading directly
    after another joins it (``Part 2 – Uniform``), except after the
    document ``Title``, which it replaces. Without heading styles, the PDF
    text rule (numbered or ALL-CAPS lines, at least two); else one section.
    No page numbers: citations use the heading."""
    blocks = list(extraction.blocks)
    if not any(b.kind == "heading" for b in blocks):
        textual = [b for b in blocks if b.kind == "para" and not b.list_item and is_heading(b.text)]
        if len(textual) >= 2:
            blocks = [DocxBlock(kind="heading", text=b.text[:HEADING_MAX], level=1)
                      if b in textual else b for b in blocks]
    drafts: list[SectionDraft] = []
    heading: str | None = None
    level: int | None = None
    parts: list[DocxBlock] = []

    def flush() -> None:
        body = _docx_body(parts)
        if body:
            drafts.append(SectionDraft(ordinal=0, heading=heading, body=body, page_start=None,
                                       page_end=None,
                                       has_table=any(p.kind == "table" for p in parts)))

    for b in blocks:
        if b.kind != "heading":
            parts.append(b)
            continue
        if parts:
            flush()
            parts = []
            heading, level = b.text, b.level
        elif heading is None or level == 0:
            heading, level = b.text, b.level
        else:
            heading, level = f"{heading} – {b.text}"[:HEADING_MAX], b.level
    if parts:
        flush()

    out = []
    for d in drafts:
        for piece in _split_section(d, max_chars):
            has_table = d.has_table and any(is_table_row(ln) for ln in piece.body.splitlines())
            out.append(SectionDraft(
                ordinal=len(out) + 1, heading=d.heading, body=piece.body, page_start=None,
                page_end=None, has_table=has_table,
                warnings=tuple(text_warnings(f"{d.heading or ''}\n{piece.body}", language,
                                             has_table=has_table)),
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


TABLE_RUN_MIN_ROWS = 2


def is_table_row(line: str) -> bool:
    """A line of extracted text that reads as a table row: ``cell · cell``
    (DOCX tables, PDF layout columns), pipe-separated cells, or three or
    more numeric tokens (a flattened fee / timetable row)."""
    line = line.strip()
    if not line:
        return False
    if CELL_SEP.strip() in line and CELL_SEP in line:
        return True
    if line.count(" | ") >= 2:
        return True
    return sum(1 for tok in line.split() if _NUMERIC_TOKEN_RE.match(tok)) >= 3


def _segments(text: str, start: int, end: int) -> list[tuple[int, int, bool]]:
    """(start, end, is_table) pieces of one paragraph: runs of at least
    ``TABLE_RUN_MIN_ROWS`` table rows, and the prose between them."""
    lines = [(m.start(), m.end()) for m in re.finditer(r"[^\n]+", text[start:end])]
    rows = [is_table_row(text[start + s:start + e]) for s, e in lines]
    out: list[tuple[int, int, bool]] = []
    i = 0
    while i < len(lines):
        j = i
        while j + 1 < len(lines) and rows[j + 1] == rows[i]:
            j += 1
        table = rows[i] and j - i + 1 >= TABLE_RUN_MIN_ROWS
        s, e = start + lines[i][0], start + lines[j][1]
        if out and not table and not out[-1][2]:
            out[-1] = (out[-1][0], e, False)          # merge prose pieces
        else:
            out.append((s, e, table))
        i = j + 1
    return out


def _table_units(text: str, start: int, end: int, limit: int) -> list[_Unit]:
    """A table run is one unit when it fits; else one unit per row (a row
    longer than ``limit`` is the only thing ever cut)."""
    if end - start <= limit:
        return [_Unit(start, end)]
    units: list[_Unit] = []
    for m in re.finditer(r"[^\n]+", text[start:end]):
        s, e = start + m.start(), start + m.end()
        units.extend([_Unit(s, e)] if e - s <= limit else _hard_units(text, s, e, limit))
    return units


def _units(text: str, limit: int) -> list[_Unit]:
    """Sentence-sized pieces of ``text`` (offsets into it), none longer
    than ``limit``: sentence ends, then line breaks, then word cuts. A run
    of table rows is kept whole when it fits, else split between rows."""
    units: list[_Unit] = []
    for para in _PARAGRAPH_RE.finditer(text):
        for seg_start, seg_end, table in _segments(text, para.start(), para.end()):
            if table:
                units.extend(_table_units(text, seg_start, seg_end, limit))
            else:
                units.extend(_sentence_units(text, seg_start, seg_end, limit))
    return units


def _sentence_units(text: str, start: int, end: int, limit: int) -> list[_Unit]:
    units: list[_Unit] = []
    for sent in _SENTENCE_RE.finditer(text, start, end):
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
