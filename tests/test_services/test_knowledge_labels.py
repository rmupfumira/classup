"""Plain-language labels for the knowledge pages (``app.web.knowledge_labels``)
and the page logic built on them (``app.web.knowledge``): every state,
flag, warning, failure and event maps to friendly text in English and
Afrikaans; no internal code ever reaches the screen."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from app.models.knowledge import (
    KnowledgeDocument,
    KnowledgeDocumentVersion,
    KnowledgeEventType,
    VersionStatus,
    WarningCode,
)
from app.services.knowledge_service import DocumentView
from app.web import knowledge as web
from app.web import knowledge_labels as kl

TODAY = date(2027, 3, 1)
ROOT = Path(__file__).resolve().parents[2]


def _doc(**kw) -> KnowledgeDocument:
    kw.setdefault("language", "en")
    return KnowledgeDocument(id=uuid.uuid4(), tenant_id=uuid.uuid4(), title="Handbook",
                             origin="UPLOAD", **kw)


def _version(doc, status, no=1, **kw) -> KnowledgeDocumentVersion:
    kw.setdefault("mime_type", "application/pdf")
    kw.setdefault("effective_from", TODAY - timedelta(days=10))
    kw.setdefault("review_due_at", TODAY + timedelta(days=200))
    kw.setdefault("self_approved", False)
    kw.setdefault("updated_at", datetime.now(UTC))
    return KnowledgeDocumentVersion(id=uuid.uuid4(), tenant_id=doc.tenant_id, document_id=doc.id,
                                    version_no=no, status=status, **kw)


def _published(doc, **kw):
    v = _version(doc, VersionStatus.PUBLISHED.value, **kw)
    doc.published_version_id = v.id
    return v


# ---------------------------------------------------------------------------
# Translations
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("lang", ["en", "af"])
def test_every_label_key_is_translated(lang):
    data = json.loads((ROOT / "translations" / lang / "messages.json").read_text(encoding="utf-8"))
    missing = [k for k in kl.label_keys() if k.split(".", 1)[1] not in data["knowledge"]]
    assert missing == []


@pytest.mark.parametrize("lang", ["en", "af"])
def test_every_template_key_is_translated(lang):
    """Static ``t('knowledge.…')`` keys, dynamic prefixes and the JS strings."""
    import re

    data = json.loads((ROOT / "translations" / lang / "messages.json").read_text(encoding="utf-8"))
    keys: set[str] = set()
    for path in (ROOT / "app" / "templates" / "knowledge").glob("*.html"):
        text = path.read_text(encoding="utf-8")
        keys |= set(re.findall(r"t\('knowledge\.([A-Za-z0-9_]+)'", text))
        for block in re.findall(r"i18n_json\(\[(.*?)\]", text, re.S):
            keys |= set(re.findall(r"'([A-Za-z0-9_]+)'", block))
    keys -= {"approve_blocked_", "filter_", "lang_", "next_", "origin_"}   # prefixes below
    keys |= {f"filter_{f}" for f in web.STATE_FILTERS}
    keys |= {f"next_{s}" for s in kl.STATES}
    keys |= {"approve_blocked_SECOND_APPROVER", "approve_blocked_SELF_APPROVAL_OFF",
             "origin_UPLOAD", "origin_AUTHORED", "lang_en", "lang_af"}
    assert sorted(k for k in keys if k not in data["knowledge"]) == []


def test_no_internal_codes_in_labels():
    for state in kl.STATES:
        label = kl.state_badge(state, "en", on=TODAY).label
        assert label and "_" not in label and label != f"knowledge.state_{state}"
    for code in WarningCode:
        text = kl.warning_label({"code": code.value, "pages": [3]}, "en", document_language="en")
        assert code.value not in text and "knowledge." not in text
    for code in kl.FAILURE_CODES:
        text = kl.failure_label({"code": code, "message": "raw"}, "en")
        assert code not in text and "knowledge." not in text and "{{" not in text
    for event in KnowledgeEventType:
        text = kl.event_label(event.value, {}, "en")
        assert event.value not in text and "knowledge." not in text


# ---------------------------------------------------------------------------
# States
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("status,mime,expected", [
    ("UPLOADED", "application/pdf", "processing"),
    ("EXTRACTING", "application/pdf", "processing"),
    ("EXTRACTION_FAILED", "application/pdf", "failed"),
    ("EXTRACTED", "application/pdf", "needs_review"),
    ("EXTRACTED", None, "draft"),
    ("IN_REVIEW", None, "in_review"),
    ("APPROVED", None, "approved"),
    ("PUBLISHED", None, "published"),
    ("SUPERSEDED", None, "replaced"),
    ("WITHDRAWN", None, "withdrawn"),
    ("ARCHIVED", None, "archived"),
])
def test_version_state(status, mime, expected):
    assert kl.version_state(_version(_doc(), status, mime_type=mime), TODAY) == expected


def test_future_approved_version_says_when_it_publishes():
    v = _version(_doc(), "APPROVED", effective_from=date(2027, 4, 5))
    badge = kl.version_badge(v, TODAY, "en")
    assert badge.state == "scheduled" and badge.label == "Approved — publishes on 5 Apr 2027"
    assert "5 Apr 2027" in kl.version_badge(v, TODAY, "af").label


def test_page_range_and_dates():
    assert kl.page_range(3, 3) == "p. 3"
    assert kl.page_range(3, 4) == "pp. 3–4"
    assert kl.page_range(None, None) == ""
    assert kl.page_range(2, 5, "af") == "bl. 2–5"
    assert kl.format_date(date(2027, 1, 5)) == "5 Jan 2027"


# ---------------------------------------------------------------------------
# Library rows
# ---------------------------------------------------------------------------

def test_summary_published_with_version_in_review():
    doc = _doc()
    pub = _published(doc)
    open_v = _version(doc, "IN_REVIEW", no=2)
    s = kl.summarise(DocumentView(doc, [open_v, pub]), TODAY, "en")
    assert s.badge.state == "published" and s.served
    assert s.open_badge.label == "Version 2: In review"
    assert s.states == {"published", "in_review"} and s.attention


def test_summary_flags():
    doc = _doc()
    pub = _published(doc, stale_reason="REVIEW_OVERDUE", self_approved=True)
    s = kl.summarise(DocumentView(doc, [pub]), TODAY, "en")
    keys = [f.key for f in s.flags]
    assert keys == ["stale_REVIEW_OVERDUE", "countersign"] and s.attention and not s.served
    assert "not answering parents" in s.flags[0].label

    doc2 = _doc()
    soon = _published(doc2, review_due_at=TODAY + timedelta(days=5))
    s2 = kl.summarise(DocumentView(doc2, [soon]), TODAY, "en")
    assert [f.key for f in s2.flags] == ["review_soon"]

    doc3 = _doc()
    ended = _published(doc3, effective_to=TODAY - timedelta(days=1))
    assert [f.key for f in kl.summarise(DocumentView(doc3, [ended]), TODAY, "en").flags] == ["ended"]

    doc4 = _doc()
    pub4 = _published(doc4)
    failed = _version(doc4, "EXTRACTION_FAILED", no=2)
    s4 = kl.summarise(DocumentView(doc4, [failed, pub4]), TODAY, "en")
    assert "failed" in [f.key for f in s4.flags] and s4.open_badge.state == "failed"


def test_summary_quiet_and_archived_documents():
    doc = _doc()
    pub = _published(doc)
    quiet = kl.summarise(DocumentView(doc, [pub]), TODAY, "en")
    assert quiet.flags == [] and not quiet.attention

    doc2 = _doc(archived_at=datetime.now(UTC))
    v = _version(doc2, "ARCHIVED")
    archived = kl.summarise(DocumentView(doc2, [v]), TODAY, "en")
    assert archived.badge.state == "archived" and not archived.attention

    doc3 = _doc()
    withdrawn = _version(doc3, "WITHDRAWN")
    assert kl.summarise(DocumentView(doc3, [withdrawn]), TODAY, "en").badge.state == "withdrawn"


def test_filter_summaries():
    a, b, c = _doc(), _doc(language="af"), _doc()
    rows = [
        kl.summarise(DocumentView(a, [_published(a)]), TODAY, "en"),
        kl.summarise(DocumentView(b, [_version(b, "IN_REVIEW")]), TODAY, "en"),
        kl.summarise(DocumentView(c, [_version(c, "APPROVED", effective_from=date(2027, 9, 1))]),
                     TODAY, "en"),
    ]
    assert len(web.filter_summaries(rows, "all", None)) == 3
    assert [r.document for r in web.filter_summaries(rows, "attention", None)] == [b]
    assert [r.document for r in web.filter_summaries(rows, "approved", None)] == [c]
    assert [r.document for r in web.filter_summaries(rows, "published", None)] == [a]
    assert [r.document for r in web.filter_summaries(rows, "all", "af")] == [b]


# ---------------------------------------------------------------------------
# Warnings, failures, events
# ---------------------------------------------------------------------------

def test_warning_labels():
    assert kl.warning_label({"code": "CURRENCY_VALUES"}, "en") == (
        "Contains amounts — the bot never quotes fees from documents; fees come from Billing")
    assert kl.warning_label({"code": "LOW_TEXT_PAGE", "pages": [3]}, "en") == (
        "Page 3 had little readable text")
    assert kl.warning_label({"code": "LOW_TEXT_PAGE", "pages": [3, 5]}, "en") == (
        "Pages 3, 5 had little readable text")
    assert kl.warning_label({"code": "LANGUAGE_MISMATCH", "detected": "af"}, "en",
                            document_language="en") == (
        "This text looks like Afrikaans, but the document is set to English")
    assert "AI" in kl.warning_label({"code": "INSTRUCTIONS_TO_AI"}, "en")
    assert "table" in kl.warning_label({"code": "TABLE"}, "en")
    assert kl.warning_label({"code": "SOMETHING_NEW"}, "en") == "Check this section"
    assert "Bevat bedrae" in kl.warning_label({"code": "CURRENCY_VALUES"}, "af")


def test_failure_labels():
    assert kl.failure_label({"code": "NO_TEXT"}, "en") == (
        "This PDF has no readable text — it looks like a scan, and scanned documents can't be "
        "read yet. Upload the Word document, save it from Word or Google Docs as PDF, or type "
        "the policy instead.")
    # Word documents get their own wording where the PDF one would mislead.
    assert kl.failure_label({"code": "UNREADABLE"}, "en", fmt="docx").startswith(
        "This Word document couldn't be opened")
    assert "Word document" in kl.failure_label({"code": "NO_TEXT"}, "en", fmt="docx")
    assert "isn't a Word document" in kl.failure_label({"code": "NOT_DOCX"}, "en", fmt="docx")
    assert "PDF" not in kl.failure_label({"code": "WHO_KNOWS"}, "en", fmt="docx")
    assert kl.failure_label({"code": "STUCK"}, "en", fmt="docx") == kl.failure_label(
        {"code": "STUCK"}, "en")
    assert "Word-dokument" in kl.failure_label({"code": "UNREADABLE"}, "af", fmt="docx")
    for code in kl.DOCX_FAILURE_CODES:
        assert "PDF" not in kl.failure_label({"code": code}, "en", fmt="docx").split(".")[0]


def test_scanned_pages_notice():
    assert kl.scanned_pages_notice([4, 7], "en") == (
        "Pages 4, 7 look like scans — their text wasn't read.")
    assert kl.scanned_pages_notice([4], "en") == "Page 4 looks like a scan — its text wasn't read."
    assert kl.scanned_pages_notice([], "en") is None
    assert "skandering" in kl.scanned_pages_notice([2], "af")
    assert "200" in kl.failure_label({"code": "TOO_MANY_PAGES"}, "en")
    assert "password" in kl.failure_label({"code": "ENCRYPTED"}, "en")
    assert kl.failure_label(None, "en") == kl.failure_label({"code": "WHO_KNOWS"}, "en")
    assert "skandering" in kl.failure_label({"code": "NO_TEXT"}, "af")


def test_event_labels():
    assert kl.event_label("APPROVED", {"self_approved": True}, "en").endswith("(self-approved)")
    assert kl.event_label("APPROVED", {"self_approved": False}, "en") == "Approved"
    assert kl.event_label("SECTION_EDITED", {"ordinal": 4}, "en") == "Edited section 4"
    assert kl.event_label("WITHDRAWN", {"reason": "Outdated"}, "en") == "Withdrawn: Outdated"
    assert kl.event_label("RETURNED", {"reason": None}, "en") == "Returned to draft"
    assert kl.event_label("NEW_KIND", {}, "en") == "New kind"


# ---------------------------------------------------------------------------
# Version page actions
# ---------------------------------------------------------------------------

def _acts(doc, version, others=(), approval=None, stuck=False):
    view = DocumentView(doc, [version, *others])
    return web.available_actions(view, version, TODAY, approval or {"can_countersign": True},
                                 stuck=stuck)


def test_actions_per_state():
    doc = _doc()
    assert _acts(doc, _version(doc, "EXTRACTED")) == {
        "submit", "edit_sections", "edit_dates", "delete", "archive"}
    assert _acts(doc, _version(doc, "IN_REVIEW")) == {"return", "approve", "archive"}
    assert _acts(doc, _version(doc, "EXTRACTION_FAILED")) == {
        "retry", "replace_file", "delete", "archive"}
    assert _acts(doc, _version(doc, "UPLOADED")) == {"delete", "archive"}
    assert "retry" in _acts(doc, _version(doc, "EXTRACTING"), stuck=True)
    assert _acts(doc, _version(doc, "APPROVED")) == {"publish", "archive"}
    future = _version(doc, "APPROVED", effective_from=TODAY + timedelta(days=3))
    assert _acts(doc, future) == {"scheduled", "archive"}

    doc2 = _doc()
    pub = _published(doc2, self_approved=True)
    assert _acts(doc2, pub) == {"withdraw", "renew_review", "new_version", "archive",
                                "countersign"}
    assert "countersign" not in _acts(doc2, pub, approval={"can_countersign": False})
    assert "new_version" not in _acts(doc2, pub, others=[_version(doc2, "EXTRACTED", no=2)])
    gone = _published(_doc(), stale_reason="SOURCE_DELETED")
    assert "renew_review" not in _acts(_doc(), gone)

    archived = _doc(archived_at=datetime.now(UTC))
    assert _acts(archived, _version(archived, "ARCHIVED")) == set()
    assert _acts(doc, _version(doc, "SUPERSEDED"), others=[pub]) == {"new_version", "archive"}


def test_stuck_and_report_summary():
    doc = _doc()
    old = _version(doc, "EXTRACTING", updated_at=datetime.now(UTC) - timedelta(hours=1))
    assert web.is_stuck(old) and not web.is_stuck(_version(doc, "EXTRACTING"))
    assert not web.is_stuck(_version(doc, "EXTRACTED",
                                     updated_at=datetime.now(UTC) - timedelta(hours=1)))
    v = _version(doc, "EXTRACTED", extraction_report={
        "page_count": 2, "pages": [{"page": 1, "chars": 1200}, {"page": 2, "chars": 30}],
        "low_text_pages": [2], "empty_pages": [], "table_pages": [], "sections": 3})
    assert web.report_summary(v) == {"pages": 2, "chars": 1230, "low_text_pages": [2],
                                     "empty_pages": [], "table_pages": [], "sections": 3}
    assert web.report_summary(_version(doc, "EXTRACTED")) is None
