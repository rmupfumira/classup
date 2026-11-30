"""Which term a report card belongs to (N-07).

One rule for the parent reports list, the report card's info grid, the
PDF header and the PDF file name, so a parent can say "the Term 2
report" and find the same words everywhere:

1. The report date falls inside a term on the school calendar
   → that term.
2. The date is within ``END_OF_TERM_GRACE`` (6 weeks) after a term
   ended → that term (cards are often written after closing day).
3. Otherwise the school's own terms (``tenant.settings.academic_terms``),
   with the same two checks.
4. Otherwise, for a TERMLY template, "Term n" by the report's order
   among that child's reports from the same template in that year.

Anything else (daily reports aside, which get no label) falls back to
the month, "August 2026" — never a guessed term.

Presentation only: nothing here writes to the database.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

END_OF_TERM_GRACE = timedelta(weeks=6)
_TERM_TYPES = ("REPORT_CARD", "PROGRESS_REPORT")


@dataclass(frozen=True)
class TermLabel:
    """``name`` is "Term 2" (or "August" for the month fallback)."""
    name: str
    year: int
    is_term: bool
    source: str = "calendar"  # calendar | school | ordinal | month

    def __str__(self) -> str:  # "Term 2 2026" / "August 2026"
        return f"{self.name} {self.year}"

    @property
    def title(self) -> str:  # "Term 2 · 2026"
        return f"{self.name} · {self.year}"


@dataclass(frozen=True)
class _Span:
    name: str
    start: date
    end: date


def _match(spans: Iterable[_Span], d: date) -> _Span | None:
    """Rule 1 then rule 2 over one set of terms."""
    spans = [s for s in spans if s.start and s.end]
    for s in spans:
        if s.start <= d <= s.end:
            return s
    ended = [s for s in spans if s.end < d <= s.end + END_OF_TERM_GRACE]
    return max(ended, key=lambda s: s.end) if ended else None


def _strip_year(label: str, year: int) -> str:
    """"Term 1 2026" → "Term 1" (school terms usually carry the year)."""
    text = (label or "").strip()
    for suffix in (f" {year}", f" · {year}", f", {year}"):
        if text.endswith(suffix):
            return text[: -len(suffix)].strip()
    return text


def resolve_term_labels(
    reports: list[dict],
    calendars: dict[int, Any],
    school_terms: list[Any] | None = None,
) -> dict:
    """Pure rule engine: {report_id: TermLabel} for term-type reports.

    ``reports`` are dicts with ``id``, ``report_date``, ``report_type``
    and, for rule 4, ``template_frequency`` / ``template_id`` /
    ``student_id``. ``calendars`` maps year → calendar_service.Calendar
    (or None). ``school_terms`` are academic_terms.AcademicTerm rows.
    """
    school_spans = [
        _Span(_strip_year(t.label, t.year) or f"Term {t.number}", t.start, t.end)
        for t in (school_terms or []) if t.start and t.end
    ]
    out: dict = {}
    termly_unlabelled: list[dict] = []
    for r in reports:
        d = r.get("report_date")
        if not d or r.get("report_type") not in _TERM_TYPES:
            continue
        cal = calendars.get(d.year)
        cal_spans = [_Span(t.name, t.start, t.end) for t in (cal.terms if cal else ())]
        hit, source = _match(cal_spans, d), "calendar"
        if hit is None:
            hit, source = _match(school_spans, d), "school"
        if hit is not None:
            out[r["id"]] = TermLabel(hit.name, hit.end.year, True, source)
        elif str(r.get("template_frequency") or "").upper() == "TERMLY":
            termly_unlabelled.append(r)
        else:
            out[r["id"]] = TermLabel(d.strftime("%B"), d.year, False, "month")

    # Rule 4: "Term n" by order within the year, per child + template.
    groups: dict[tuple, list[dict]] = {}
    for r in reports:
        d = r.get("report_date")
        if not d or r.get("report_type") not in _TERM_TYPES:
            continue
        if str(r.get("template_frequency") or "").upper() != "TERMLY":
            continue
        key = (r.get("student_id"), r.get("template_id"), d.year)
        groups.setdefault(key, []).append(r)
    for r in termly_unlabelled:
        d = r["report_date"]
        siblings = sorted(
            groups.get((r.get("student_id"), r.get("template_id"), d.year), [r]),
            key=lambda x: (x["report_date"], str(x["id"])),
        )
        n = next((i for i, x in enumerate(siblings, 1) if x["id"] == r["id"]), 1)
        out[r["id"]] = TermLabel(f"Term {n}", d.year, True, "ordinal")
    return out


async def term_label_info(db: AsyncSession, reports: list[dict], tenant=None) -> dict:
    """{report_id: TermLabel}: loads the calendars for every year involved
    (one read) and the tenant's own terms, then applies the rules."""
    try:
        from app.models import Tenant
        from app.services import calendar_service
        from app.services.academic_terms import AcademicTerm
        from app.utils.tenant_context import get_tenant_id

        wanted = [r for r in reports
                  if r.get("report_date") and r.get("report_type") in _TERM_TYPES]
        if not wanted:
            return {}
        if tenant is None:
            tenant = await db.get(Tenant, get_tenant_id())
        settings = (tenant.settings if tenant else None) or {}
        country = str(settings.get("country") or "ZA").upper()
        # One read for every year in play (a trend spans several years).
        calendars: dict[int, Any] = await calendar_service.get_calendars(
            db, country, {r["report_date"].year for r in wanted},
        )
        school_terms = [
            AcademicTerm.from_dict(t) for t in (settings.get("academic_terms") or [])
            if isinstance(t, dict)
        ]
        return resolve_term_labels(reports, calendars, school_terms)
    except Exception:
        logger.exception("term labels: resolution failed; showing dates only")
        return {}


async def report_term_label(db: AsyncSession, report, tenant=None) -> TermLabel | None:
    """The TermLabel for one report (card view, PDF header, file name).

    When rule 4 applies (TERMLY template, no term matched) the child's
    other published reports from that template and year are read (one
    query) so the ordinal matches the reports list.
    """
    template = getattr(report, "template", None)
    report_type = getattr(template, "report_type", None) if template else None
    if not report.report_date or report_type not in _TERM_TYPES:
        return None
    frequency = getattr(template, "frequency", None)
    row = {
        "id": report.id, "report_date": report.report_date, "report_type": report_type,
        "template_frequency": frequency, "template_id": getattr(report, "template_id", None),
        "student_id": getattr(report, "student_id", None),
    }
    label = (await term_label_info(db, [row], tenant)).get(report.id)
    if label is not None and label.source == "ordinal":
        try:
            rows = [row] + await _sibling_rows(db, report, report_type, frequency)
            label = (await term_label_info(db, rows, tenant)).get(report.id) or label
        except Exception:
            logger.exception("term label: sibling lookup failed for report %s", report.id)
    return label


async def _sibling_rows(db: AsyncSession, report, report_type: str, frequency) -> list[dict]:
    from app.models import DailyReport
    from app.utils.tenant_context import get_tenant_id

    year = report.report_date.year
    rows = (await db.execute(
        select(DailyReport.id, DailyReport.report_date)
        .where(
            DailyReport.tenant_id == get_tenant_id(),
            DailyReport.student_id == report.student_id,
            DailyReport.template_id == report.template_id,
            DailyReport.deleted_at.is_(None),
            DailyReport.status == "FINALIZED",
            DailyReport.report_date >= date(year, 1, 1),
            DailyReport.report_date <= date(year, 12, 31),
            DailyReport.id != report.id,
        )
    )).all()
    return [
        {"id": rid, "report_date": d, "report_type": report_type,
         "template_frequency": frequency, "template_id": report.template_id,
         "student_id": report.student_id}
        for rid, d in rows
    ]
