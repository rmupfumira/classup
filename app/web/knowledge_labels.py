"""Plain-language labels for the school knowledge pages.

School admins never see internal codes: version states, flags, section
warnings, extraction failures and audit events are mapped here to
translation keys under ``knowledge.*`` (``translations/{en,af}``) and a
chip style. Pure functions over the K1 models so they are unit-tested and
shared by the library list and the version review page.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from app.models.knowledge import (
    KnowledgeDocument,
    KnowledgeDocumentVersion,
    KnowledgeEventType,
    VersionStatus,
    WarningCode,
)
from app.services.i18n_service import get_i18n_service
from app.services.knowledge_service import DocumentView, is_served
from app.services.knowledge_text import MAX_SECTIONS, PDF_MAX_PAGES

# How close a review date must be before the library flags it.
REVIEW_SOON_DAYS = 30

# Friendly states (the ``state`` filter on the library page uses these).
STATES: tuple[str, ...] = (
    "processing", "failed", "draft", "needs_review", "in_review", "approved", "scheduled",
    "published", "replaced", "withdrawn", "archived",
)

# Chip style per state. Class names written out in full (prebuilt CSS).
_TONE: dict[str, str] = {
    "processing": "cu-chip-neutral",
    "failed": "cu-chip-rose",
    "draft": "cu-chip-neutral",
    "needs_review": "cu-chip-gold",
    "in_review": "cu-chip-gold",
    "approved": "cu-chip-gold",
    "scheduled": "cu-chip-gold",
    "published": "cu-chip-emerald",
    "replaced": "cu-chip-navy",
    "withdrawn": "cu-chip-rose",
    "archived": "cu-chip-navy",
}

FAILURE_CODES: tuple[str, ...] = (
    "NOT_PDF", "ENCRYPTED", "TOO_MANY_PAGES", "UNREADABLE", "NO_TEXT", "TIMEOUT",
    "TOO_LARGE", "STUCK", "SOURCE_MISSING", "NOT_DOCX",
)
# Failures worded for a Word document (``failure_<code>_docx``); the rest
# (stuck, file gone, not a Word file) read the same for both formats.
DOCX_FAILURE_CODES: tuple[str, ...] = ("UNREADABLE", "NO_TEXT", "TIMEOUT", "TOO_LARGE")

_LANGUAGE_KEYS = {"en": "knowledge.lang_en", "af": "knowledge.lang_af"}


def _t(key: str, lang: str, **kwargs) -> str:
    return get_i18n_service().t(key, lang, **kwargs)


def format_date(d: date | datetime | None) -> str:
    """``5 Jan 2027`` (no leading zero; the same on every platform)."""
    if d is None:
        return ""
    return f"{d.day} {d.strftime('%b %Y')}"


def page_range(start: int | None, end: int | None, lang: str = "en") -> str:
    """``p. 3`` / ``pp. 3–4`` / ``""`` (typed documents have no pages)."""
    if not start:
        return ""
    if end and end != start:
        return _t("knowledge.pages_range", lang, start=start, end=end)
    return _t("knowledge.page_single", lang, page=start)


# ---------------------------------------------------------------------------
# States
# ---------------------------------------------------------------------------

def version_state(version: KnowledgeDocumentVersion, today: date) -> str:
    """The friendly state of one version (a key of ``STATES``)."""
    status = version.status
    if status in (VersionStatus.UPLOADED.value, VersionStatus.EXTRACTING.value):
        return "processing"
    if status == VersionStatus.EXTRACTION_FAILED.value:
        return "failed"
    if status == VersionStatus.EXTRACTED.value:
        # Text read from a PDF needs checking; a typed one is the admin's draft.
        return "needs_review" if version.mime_type else "draft"
    if status == VersionStatus.IN_REVIEW.value:
        return "in_review"
    if status == VersionStatus.APPROVED.value:
        return "scheduled" if version.effective_from > today else "approved"
    if status == VersionStatus.PUBLISHED.value:
        return "published"
    if status == VersionStatus.SUPERSEDED.value:
        return "replaced"
    if status == VersionStatus.WITHDRAWN.value:
        return "withdrawn"
    return "archived"


@dataclass(frozen=True)
class Badge:
    state: str
    label: str
    tone: str


def state_badge(state: str, lang: str, *, on: date | None = None) -> Badge:
    if state == "scheduled":
        label = _t("knowledge.state_scheduled", lang, date=format_date(on))
    else:
        label = _t(f"knowledge.state_{state}", lang)
    return Badge(state, label, _TONE.get(state, "cu-chip-neutral"))


def version_badge(version: KnowledgeDocumentVersion, today: date, lang: str) -> Badge:
    return state_badge(version_state(version, today), lang, on=version.effective_from)


def needs_countersign(version: KnowledgeDocumentVersion) -> bool:
    return (version.self_approved and version.countersigned_at is None
            and version.status in (VersionStatus.APPROVED.value, VersionStatus.PUBLISHED.value))


@dataclass(frozen=True)
class Flag:
    key: str
    label: str
    tone: str


@dataclass
class DocumentSummary:
    """One row of the library list."""

    view: DocumentView
    badge: Badge
    open_badge: Badge | None             # "Version 2: In review" next to a published one
    flags: list[Flag] = field(default_factory=list)
    attention: bool = False
    states: frozenset[str] = frozenset()   # what the state filter matches
    served: bool = False

    @property
    def document(self) -> KnowledgeDocument:
        return self.view.document


def version_flags(document: KnowledgeDocument, version: KnowledgeDocumentVersion,
                  today: date, lang: str) -> list[Flag]:
    """Problems with a version an admin should act on."""
    flags: list[Flag] = []
    if version.stale_reason:
        flags.append(Flag(f"stale_{version.stale_reason}",
                          _t(f"knowledge.flag_stale_{version.stale_reason}", lang),
                          "cu-chip-rose"))
    elif (version.status == VersionStatus.PUBLISHED.value
          and document.published_version_id == version.id
          and version.effective_to is not None and version.effective_to < today):
        flags.append(Flag("ended", _t("knowledge.flag_ended", lang), "cu-chip-rose"))
    elif (version.status == VersionStatus.PUBLISHED.value
          and version.review_due_at <= today + timedelta(days=REVIEW_SOON_DAYS)):
        flags.append(Flag("review_soon", _t("knowledge.flag_review_soon", lang,
                                            date=format_date(version.review_due_at)),
                          "cu-chip-gold"))
    if needs_countersign(version):
        flags.append(Flag("countersign", _t("knowledge.flag_countersign", lang), "cu-chip-gold"))
    return flags


def summarise(view: DocumentView, today: date, lang: str) -> DocumentSummary:
    doc = view.document
    published, open_version = view.published, view.open_version
    if doc.archived_at is not None:
        badge = state_badge("archived", lang)
    elif published is not None:
        badge = version_badge(published, today, lang)
    elif open_version is not None:
        badge = version_badge(open_version, today, lang)
    elif view.latest is not None:
        badge = version_badge(view.latest, today, lang)
    else:
        badge = state_badge("draft", lang)
    open_badge = None
    if open_version is not None and published is not None and doc.archived_at is None:
        inner = version_badge(open_version, today, lang)
        open_badge = Badge(inner.state, _t("knowledge.version_state", lang,
                                           n=open_version.version_no, state=inner.label),
                           inner.tone)
    flags: list[Flag] = []
    if doc.archived_at is None:
        if published is not None:
            flags += version_flags(doc, published, today, lang)
        if open_version is not None:
            if open_version.status == VersionStatus.EXTRACTION_FAILED.value:
                flags.append(Flag("failed", _t("knowledge.flag_failed", lang), "cu-chip-rose"))
            if needs_countersign(open_version):
                flags.append(Flag("countersign", _t("knowledge.flag_countersign", lang),
                                  "cu-chip-gold"))
    states = {badge.state} | ({open_badge.state} if open_badge else set())
    waiting = {"failed", "needs_review", "in_review", "approved"}
    attention = doc.archived_at is None and (bool(flags) or bool(states & waiting))
    return DocumentSummary(
        view=view, badge=badge, open_badge=open_badge, flags=flags, attention=attention,
        states=frozenset(states),
        served=published is not None and is_served(doc, published, today),
    )


# ---------------------------------------------------------------------------
# Section warnings, extraction failures, events
# ---------------------------------------------------------------------------

def warning_label(warning: dict, lang: str, *, document_language: str | None = None) -> str:
    """One section (or report) warning in plain language."""
    code = str(warning.get("code") or "")
    if code == WarningCode.LOW_TEXT_PAGE.value:
        pages = [int(p) for p in (warning.get("pages") or []) if str(p).isdigit()]
        if len(pages) == 1:
            return _t("knowledge.warning_LOW_TEXT_PAGE_one", lang, page=pages[0])
        if pages:
            return _t("knowledge.warning_LOW_TEXT_PAGE_many", lang,
                      pages=", ".join(str(p) for p in pages))
        return _t("knowledge.warning_LOW_TEXT_PAGE", lang)
    if code == WarningCode.LANGUAGE_MISMATCH.value:
        detected = _t(_LANGUAGE_KEYS.get(str(warning.get("detected")), "knowledge.lang_other"),
                      lang)
        declared = _t(_LANGUAGE_KEYS.get(document_language or "", "knowledge.lang_other"), lang)
        return _t("knowledge.warning_LANGUAGE_MISMATCH_named", lang, detected=detected,
                  declared=declared)
    if code in WarningCode.__members__:
        return _t(f"knowledge.warning_{code}", lang)
    return _t("knowledge.warning_other", lang)


def failure_label(failure: dict | None, lang: str, *, fmt: str | None = None) -> str:
    """Why a PDF or Word document (``fmt="docx"``) could not be read, and
    what to do about it."""
    code = str((failure or {}).get("code") or "")
    docx = fmt == "docx"
    if code not in FAILURE_CODES:
        return _t("knowledge.failure_other_docx" if docx else "knowledge.failure_other", lang)
    key = f"knowledge.failure_{code}_docx" if docx and code in DOCX_FAILURE_CODES \
        else f"knowledge.failure_{code}"
    return _t(key, lang, max_pages=PDF_MAX_PAGES, max_sections=MAX_SECTIONS)


def scanned_pages_notice(pages: Iterable, lang: str) -> str | None:
    """"Pages 4, 7 look like scans — their text wasn't read" (or None)."""
    numbers = [int(p) for p in pages if str(p).isdigit()]
    if not numbers:
        return None
    key = "knowledge.scanned_pages_one" if len(numbers) == 1 else "knowledge.scanned_pages_many"
    return _t(key, lang, pages=", ".join(str(p) for p in numbers))


EVENT_TYPES: tuple[str, ...] = tuple(e.value for e in KnowledgeEventType)


def event_label(event: str, detail: dict | None, lang: str) -> str:
    detail = detail or {}
    if event == KnowledgeEventType.APPROVED.value and detail.get("self_approved"):
        return _t("knowledge.event_APPROVED_self", lang)
    if event == KnowledgeEventType.SECTION_EDITED.value and detail.get("ordinal"):
        return _t("knowledge.event_SECTION_EDITED_n", lang, n=detail["ordinal"])
    if event == KnowledgeEventType.WITHDRAWN.value and detail.get("reason"):
        return _t("knowledge.event_WITHDRAWN_reason", lang, reason=detail["reason"])
    if event == KnowledgeEventType.RETURNED.value and detail.get("reason"):
        return _t("knowledge.event_RETURNED_reason", lang, reason=detail["reason"])
    if event in EVENT_TYPES:
        return _t(f"knowledge.event_{event}", lang)
    return event.replace("_", " ").capitalize()


def label_keys() -> Iterable[str]:
    """Every translation key this module can produce (tests check them)."""
    yield from (f"knowledge.state_{s}" for s in STATES)
    yield from ("knowledge.version_state", "knowledge.pages_range", "knowledge.page_single",
                "knowledge.flag_stale_REVIEW_OVERDUE", "knowledge.flag_stale_SOURCE_DELETED",
                "knowledge.flag_ended", "knowledge.flag_review_soon",
                "knowledge.flag_countersign", "knowledge.flag_failed",
                "knowledge.warning_LOW_TEXT_PAGE_one", "knowledge.warning_LOW_TEXT_PAGE_many",
                "knowledge.warning_LANGUAGE_MISMATCH_named", "knowledge.warning_other",
                "knowledge.lang_other", "knowledge.failure_other",
                "knowledge.failure_other_docx", "knowledge.scanned_pages_one",
                "knowledge.scanned_pages_many",
                "knowledge.event_APPROVED_self", "knowledge.event_SECTION_EDITED_n",
                "knowledge.event_WITHDRAWN_reason", "knowledge.event_RETURNED_reason")
    yield from (f"knowledge.warning_{c.value}" for c in WarningCode)
    yield from (f"knowledge.failure_{c}" for c in FAILURE_CODES)
    yield from (f"knowledge.failure_{c}_docx" for c in DOCX_FAILURE_CODES)
    yield from (f"knowledge.event_{e}" for e in EVENT_TYPES)
