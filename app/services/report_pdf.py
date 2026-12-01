"""Generate a PDF for a DailyReport.

Primary path: WeasyPrint. Renders the same Jinja2 template that mirrors
the web view (``app/templates/reports/pdf.html``), then rasterises to
PDF via libpango. The prod Dockerfile installs the required system
libs (libpango, libpangoft2, libharfbuzz, fonts-liberation).

Fallback: fpdf2 pure-Python renderer, kept because WeasyPrint's system
deps are painful to install on Windows developer machines. If the
WeasyPrint import fails we log once and use fpdf2 — output is uglier
but the invariants tests rely on (returns %PDF bytes, doesn't crash on
weird data) still hold.

Section renderers cover every ReportTemplateSection type in the schema
(per CLAUDE.md):
  CHECKLIST · REPEATABLE_ENTRIES · NARRATIVE · ACADEMIC_GRADES ·
  MEALS · INFO_DISPLAY · SUMMARY · SIGNATURES
"""

from __future__ import annotations

import asyncio
import copy
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fpdf import FPDF
from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import DailyReport, Tenant
from app.services import pdf_brand

logger = logging.getLogger(__name__)

_TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "templates" / "reports"
_PDF_TEMPLATE_NAME = "pdf.html"

# Cached — probing WeasyPrint on every render is wasteful, and on Windows
# the failure is loud enough (a chain of DLL misses) that we don't want
# to hit it more than once per process.
_weasyprint_available: bool | None = None


def _try_import_weasyprint():
    """Import weasyprint once. Returns the module or None.

    We check by import rather than by a flag so the fallback triggers
    for ANY reason WeasyPrint won't load — missing lib, missing font
    config, wrong glibc — not just the happy "not installed" case.
    """
    global _weasyprint_available
    if _weasyprint_available is False:
        return None
    try:
        import weasyprint  # noqa: F401  (imported for side effects too)
        _weasyprint_available = True
        return weasyprint
    except Exception as exc:
        if _weasyprint_available is None:
            # Log once, at info — Windows dev boxes hit this path
            # normally and we don't want alert fatigue.
            logger.info(
                "WeasyPrint unavailable, falling back to fpdf2 renderer: %s",
                exc,
            )
        _weasyprint_available = False
        return None


_jinja_env: Environment | None = None


def _get_jinja_env() -> Environment:
    """Standalone Jinja env for the PDF template. Not the main app's
    Environment — we don't want the base template's globals here (i18n,
    settings, etc.) since none of them apply to a standalone PDF."""
    global _jinja_env
    if _jinja_env is not None:
        return _jinja_env
    env = Environment(
        loader=FileSystemLoader(str(_TEMPLATE_DIR)),
        autoescape=select_autoescape(["html"]),
    )
    env.globals["section_color_class"] = _section_color_class
    env.globals["grade_for"] = _grade_for_template
    _jinja_env = env
    return env


async def term_labels(db: AsyncSession, reports: list[dict]) -> dict:
    """{report_id: "Term 2 2026"} for report cards / progress reports.

    The N-07 rule lives in ``report_terms``: calendar term, else within
    6 weeks after a term ended, else the school's own terms, else "Term
    n" by order for TERMLY templates; otherwise the month ("August
    2026"). Daily reports get no label."""
    from app.services.report_terms import term_label_info
    return {rid: str(label) for rid, label in (await term_label_info(db, reports)).items()}


async def report_pdf_filename(db: AsyncSession, report) -> str:
    """``Rudo-Masuku-Report-Card-Term-2-2026.pdf``.

    Report cards / progress reports use the same term label the reports
    list shows ("Term 2 2026", or the month when the date is outside a
    term); daily reports use the report date.
    """
    from app.services.pdf_share import safe_pdf_filename

    student = report.student
    template = report.template
    kind = template.name if template and template.name else "Report"
    report_type = template.report_type if template else None
    when = report.report_date.isoformat() if report.report_date else None
    if report.report_date and report_type in ("REPORT_CARD", "PROGRESS_REPORT"):
        from app.services.report_terms import report_term_label
        label = await report_term_label(db, report)
        when = str(label) if label else when
    return safe_pdf_filename(
        student.first_name if student else None,
        student.last_name if student else None,
        kind, when, default="report",
    )


async def render_report_pdf(
    db: AsyncSession, report: DailyReport,
) -> bytes:
    """Render one report to PDF bytes.

    Loads the tenant name for the header. All other data comes off the
    report's eager-loaded relationships (student, school_class, template)
    plus its ``report_data`` JSONB.
    """
    tenant = None
    if report.tenant_id:
        tenant = await db.get(Tenant, report.tenant_id)
    tenant_name = tenant.name if tenant else "ClassUp"

    # Enrich template sections with DB-sourced class subjects + the
    # class-level grading scale + per-subject grading overrides
    # (Combined-curriculum tenants only). Done once here so both
    # renderers see the same, authoritative payload instead of each
    # one running its own version of the lookup.
    enriched_sections = await _enrich_sections(db, report)

    # Resolve the calendar term + academic year for report-card-style
    # reports. Daily activity reports keep their plain date header.
    # Silent fall-through: no calendar configured → no term label,
    # which is how the report rendered before this change.
    term_label, academic_year = await _resolve_term_header(db, tenant, report)

    # Plain copies only: the thread must never touch the ORM.
    return await asyncio.to_thread(
        _render, _snapshot(report), tenant_name, enriched_sections,
        term_label, academic_year,
    )


def _snapshot(report) -> SimpleNamespace:
    student, school_class = report.student, report.school_class
    template, creator = report.template, getattr(report, "created_by_user", None)
    return SimpleNamespace(
        id=report.id,
        report_date=report.report_date,
        finalized_at=getattr(report, "finalized_at", None),
        status=getattr(report, "status", ""),
        report_data=copy.deepcopy(report.report_data),
        student=SimpleNamespace(
            first_name=student.first_name, last_name=student.last_name,
        ) if student else None,
        school_class=SimpleNamespace(name=school_class.name) if school_class else None,
        template=SimpleNamespace(
            name=template.name, report_type=template.report_type,
            sections=copy.deepcopy(template.sections),
        ) if template else None,
        created_by_user=SimpleNamespace(
            first_name=creator.first_name, last_name=creator.last_name,
        ) if creator else None,
    )


def _render(report, tenant_name, enriched_sections, term_label, academic_year) -> bytes:
    weasy = _try_import_weasyprint()
    if weasy is not None:
        try:
            return _render_with_weasyprint(
                weasy, report, tenant_name, enriched_sections,
                term_label, academic_year,
            )
        except Exception:
            # A template bug or runtime error shouldn't lose the PDF —
            # the fpdf2 renderer is functionally equivalent, just uglier.
            logger.exception(
                "WeasyPrint render failed for report=%s, falling back to fpdf2",
                report.id,
            )
    return _render_with_fpdf(report, tenant_name, enriched_sections)


async def _resolve_term_header(
    db: AsyncSession, tenant, report: DailyReport,
) -> tuple[str, str]:
    """For REPORT_CARD / PROGRESS_REPORT reports, resolve the term name
    and year from the tenant's jurisdiction calendar. Returns empty
    strings for everything else so the caller can conditionally render
    the extra header line."""
    if not report.report_date or not report.template:
        return "", ""
    rtype = getattr(report.template, "report_type", "") or ""
    if rtype not in ("REPORT_CARD", "PROGRESS_REPORT"):
        return "", ""
    try:
        from app.services.report_terms import report_term_label
        label = await report_term_label(db, report, tenant)
        if label is None or not label.is_term:
            return "", ""
        return label.name, str(label.year)
    except Exception:
        logger.exception(
            "Could not resolve term for report=%s; rendering without term header",
            report.id,
        )
        return "", ""


async def _enrich_sections(
    db: AsyncSession, report: DailyReport,
) -> list[dict]:
    """Return the template's sections sorted + ACADEMIC_GRADES enriched.

    For each ACADEMIC_GRADES section we rewrite ``subjects`` using the
    class's ``class_subjects`` (so the PDF matches what the admin
    maintains in /classes/{id} instead of whatever was embedded in the
    template at creation time) and inject the resolved class grading
    system. Each subject may also carry its OWN ``grading_system`` key
    when its ``curriculum_pack_code`` points at a different scale —
    that's what makes the ZIMSEC+Cambridge combined report card grade
    each subject on the right scale.

    No class / no subjects → sections pass through unchanged, so
    pre-feature tenants are unaffected.
    """
    template_sections = (
        report.template.sections if report.template and report.template.sections else []
    )
    sorted_sections = sorted(
        [dict(s) for s in template_sections],
        key=lambda s: s.get("display_order", 0),
    )
    if not getattr(report, "class_id", None):
        return sorted_sections

    # Any ACADEMIC_GRADES sections to enrich? Short-circuit otherwise.
    has_grades = any(
        (s.get("type") == "ACADEMIC_GRADES") for s in sorted_sections
    )
    if not has_grades:
        return sorted_sections

    try:
        from app.services.academic_service import get_academic_service

        academic = get_academic_service()
        class_subjects = await academic.get_class_subjects(db, report.class_id)
        # Full resolver chain so the PDF uses the same scale the web
        # view + edit screen do — template > class > tenant default.
        class_grading = None
        tpl_grading_id = (
            getattr(report.template, "grading_system_id", None)
            if report.template else None
        )
        if tpl_grading_id:
            class_grading = await academic.get_grading_system(db, tpl_grading_id)
        if not class_grading:
            class_grading = await academic.resolve_class_grading_system(
                db, report.class_id,
            )
        if not class_grading:
            class_grading = await academic.get_default_grading_system(db)
        subject_rows = [cs.subject for cs in class_subjects if cs.subject]
        per_subject_scales = await academic.resolve_subject_grading_scales(
            db, subject_rows,
        )
    except Exception:
        logger.exception(
            "Could not enrich ACADEMIC_GRADES sections for report=%s; "
            "falling back to template-embedded subjects.", report.id,
        )
        return sorted_sections

    # Q-T3: a published card keeps the subjects + totals it was marked
    # against (report_data._academic_snapshot), like the web view.
    from app.services.report_summary import snapshot_subjects
    scale_by_id = {str(k): v for k, v in (per_subject_scales or {}).items()}
    snapshots = {
        str(s.get("id")): snapshot_subjects(report.report_data, str(s.get("id")))
        for s in sorted_sections if s.get("type") == "ACADEMIC_GRADES"
    }

    if not class_subjects and not any(snapshots.values()):
        return sorted_sections

    class_grading_grades = list(class_grading.grades or []) if class_grading else []

    enriched_subjects = []
    for cs in class_subjects:
        subj = cs.subject
        if subj is None:
            continue
        total = cs.total_marks if cs.total_marks is not None else subj.default_total_marks
        row: dict = {
            "id": str(subj.id),
            "name": subj.name,
            "total_marks": total,
        }
        own_scale = per_subject_scales.get(subj.id)
        if own_scale:
            row["grading_system"] = own_scale
        enriched_subjects.append(row)

    for section in sorted_sections:
        if section.get("type") != "ACADEMIC_GRADES":
            continue
        snap = snapshots.get(str(section.get("id")))
        if snap:
            section["subjects"] = [
                {"id": r["id"], "name": r["name"], "total_marks": r["total_marks"],
                 **({"grading_system": scale_by_id[r["id"]]} if r["id"] in scale_by_id else {})}
                for r in snap
            ]
        elif enriched_subjects:
            section["subjects"] = enriched_subjects
        if class_grading_grades:
            section["grading_system"] = class_grading_grades

    return sorted_sections


# ---------------------------------------------------------------------------
# WeasyPrint path — the pretty one, matches the web view.
# ---------------------------------------------------------------------------


def _local_only_url_fetcher(weasyprint_module, root: Path):
    """WeasyPrint must never fetch from the network (SSRF, audit F-12):
    report content is user-entered, so only data: URIs and files under the
    app directory are allowed."""
    root_resolved = root.resolve()

    def fetcher(url: str, *args, **kwargs):
        if url.startswith("data:"):
            return weasyprint_module.default_url_fetcher(url, *args, **kwargs)
        if url.startswith("file:"):
            from urllib.parse import unquote, urlparse
            from urllib.request import url2pathname

            path = Path(url2pathname(unquote(urlparse(url).path))).resolve()
            if path == root_resolved or root_resolved in path.parents:
                return weasyprint_module.default_url_fetcher(url, *args, **kwargs)
        raise ValueError("External resources are not allowed in report PDFs")

    return fetcher


def _render_with_weasyprint(
    weasyprint_module,
    report: DailyReport,
    tenant_name: str,
    sorted_sections: list[dict],
    term_label: str = "",
    academic_year: str = "",
) -> bytes:
    student_first = "Student"
    if report.student:
        student_first = (report.student.first_name or "Student").strip() or "Student"

    class_name = report.school_class.name if report.school_class else ""

    report_sections: dict[str, Any] = (
        (report.report_data or {}).get("sections", {}) if report.report_data else {}
    )

    # Teacher notes are a separate section in the JSONB (mirrors view.html).
    teacher_notes = report_sections.get("notes", {}) if isinstance(report_sections, dict) else {}
    teacher_notes_body = teacher_notes.get("content", "") if isinstance(teacher_notes, dict) else ""

    created_by_name = ""
    created_by = getattr(report, "created_by_user", None)
    if created_by is not None:
        first = getattr(created_by, "first_name", "") or ""
        last = getattr(created_by, "last_name", "") or ""
        created_by_name = f"{first} {last}".strip()

    context = {
        "student_first_name": student_first,
        "tenant_name": tenant_name,
        "class_name": class_name,
        "report_date_pretty": report.report_date.strftime("%A, %d %B %Y") if report.report_date else "",
        "status": (getattr(report, "status", "") or "").upper() or ("FINALIZED" if report.finalized_at else "DRAFT"),
        "sections": sorted_sections,
        "report_sections": report_sections,
        "teacher_notes_body": teacher_notes_body,
        "finalized_at": report.finalized_at.strftime("%d %b %Y, %H:%M") if report.finalized_at else "",
        "created_by_name": created_by_name,
        "term_label": term_label,
        "academic_year": academic_year,
    }

    template = _get_jinja_env().get_template(_PDF_TEMPLATE_NAME)
    html_str = template.render(**context)

    # base_url lets WeasyPrint resolve any relative asset paths. We
    # currently keep everything inline (no <img>, no @import) so this is
    # belt-and-braces — but if someone drops a school logo <img
    # src="/static/..."> into the template later, it'll Just Work.
    static_root = Path(__file__).resolve().parent.parent
    pdf_bytes = weasyprint_module.HTML(
        string=html_str, base_url=str(static_root),
        url_fetcher=_local_only_url_fetcher(weasyprint_module, static_root),
    ).write_pdf()
    return pdf_bytes


def _section_color_class(color: str | None) -> str:
    """Map a section.color value (Tailwind name or hex) to one of the
    five CSS classes defined in pdf.html. Kept in sync with view.html's
    color mapping — that's the source of truth for what admins see when
    they configure a report template."""
    if not color:
        return "color-violet"
    c = str(color).lower()
    if c in {"green", "#10b981", "#059669", "#34d399"}:
        return "color-green"
    if c in {"orange", "#f59e0b", "#d97706", "#fbbf24"}:
        return "color-orange"
    if c in {"blue", "#3b82f6", "#2563eb", "#1b3a6b"}:
        return "color-blue"
    if c in {"red", "#ef4444", "#dc2626"}:
        return "color-red"
    # violet is the default — covers "purple", "violet", the various
    # violet hexes, and anything unrecognised.
    return "color-violet"


def _grade_for_template(marks, total, grading) -> str:
    """Jinja-callable wrapper around _grade_for. Accepts loose types
    because JSONB round-trips numbers as ints or floats depending on
    source."""
    try:
        marks_num = float(marks) if marks is not None else None
    except (TypeError, ValueError):
        marks_num = None
    return _grade_for(marks_num, total or 100, grading or [])


# ---------------------------------------------------------------------------
# fpdf2 fallback path — kept for Windows dev without libpango.
#
# Exact code path we shipped before switching to WeasyPrint; every
# tests/test_services/test_report_pdf.py invariant relies on this
# still working end-to-end.
# ---------------------------------------------------------------------------


def _render_with_fpdf(
    report: DailyReport,
    tenant_name: str,
    sorted_sections: list[dict] | None = None,
) -> bytes:
    student_name = "Student"
    if report.student:
        student_name = f"{report.student.first_name} {report.student.last_name}".strip()

    class_name = report.school_class.name if report.school_class else "(no class)"
    template_name = report.template.name if report.template else "Report"
    report_type = report.template.report_type if report.template else ""

    pdf = _ReportPDF(footer_text=f"Generated by ClassUp for {pdf_brand.safe(tenant_name)}")
    pdf.set_auto_page_break(auto=True, margin=22)
    pdf.add_page()

    pdf_brand.draw_header(
        pdf,
        org_name=tenant_name,
        org_lines=[template_name],
        doc_title="REPORT",
        doc_subtitle=report.report_date.strftime("%d %B %Y"),
    )

    # Student summary card
    content_w = pdf.w - pdf.l_margin - pdf.r_margin
    top = pdf.get_y()
    pdf.set_fill_color(*pdf_brand.NAVY_50)
    pdf.rect(pdf.l_margin, top, content_w, 24, style="F", round_corners=True, corner_radius=3)
    pdf.set_fill_color(*pdf_brand.GOLD)
    pdf.rect(pdf.l_margin, top, 1.4, 24, style="F")
    col_w = (content_w - 12) / 3
    meta = [
        ("Student", student_name),
        ("Class", class_name),
        ("Type" if report_type else "Report date",
         report_type.replace("_", " ").title() if report_type
         else report.report_date.strftime("%A %d %B %Y")),
    ]
    for i, (label, value) in enumerate(meta):
        x = pdf.l_margin + 6 + i * col_w
        pdf_brand.eyebrow(pdf, label, x, top + 5)
        pdf.set_xy(x, top + 10.5)
        pdf.set_font("Helvetica", "B", 11)
        pdf.set_text_color(*pdf_brand.NAVY_900)
        pdf.cell(col_w - 4, 6, pdf_brand.fit(pdf, value, col_w - 4))
    pdf.set_text_color(0, 0, 0)
    pdf.set_xy(pdf.l_margin, top + 32)

    if sorted_sections is None:
        template_sections = (
            report.template.sections if report.template and report.template.sections else []
        )
        sorted_sections = sorted(
            [dict(s) for s in template_sections],
            key=lambda s: s.get("display_order", 0),
        )
    report_sections: dict[str, Any] = (
        (report.report_data or {}).get("sections", {}) if report.report_data else {}
    )

    for section in sorted_sections:
        section_id = section.get("id")
        section_type = (section.get("type") or "").upper()
        section_data = report_sections.get(section_id, {}) if section_id else {}
        _render_section_header(pdf, section)

        try:
            renderer = _SECTION_RENDERERS.get(section_type, _render_generic)
            renderer(pdf, section, section_data)
        except Exception:
            logger.exception(
                "Report section render failed: report=%s section=%s type=%s",
                report.id, section_id, section_type,
            )
            pdf.set_font("Helvetica", "I", 9)
            pdf.set_text_color(180, 80, 80)
            pdf.multi_cell(0, 5, "(This section could not be rendered.)")
            pdf.set_text_color(0, 0, 0)

        pdf.ln(4)

    pdf.ln(4)
    _hr(pdf)
    pdf.ln(2)
    pdf.set_font("Helvetica", "", 8.5)
    pdf.set_text_color(*pdf_brand.NAVY_500)
    finalized = report.finalized_at.strftime("%d %b %Y %H:%M") if report.finalized_at else "not finalised"
    pdf.cell(0, 4, f"Published: {finalized}", new_x="LMARGIN", new_y="NEXT")
    pdf.set_text_color(0, 0, 0)

    output = pdf.output()
    return bytes(output) if isinstance(output, bytearray) else output


class _ReportPDF(pdf_brand.BrandedPDF):
    pass


def _hr(pdf: FPDF) -> None:
    pdf.set_draw_color(210, 210, 210)
    x = pdf.get_x()
    y = pdf.get_y()
    w = pdf.w - pdf.l_margin - pdf.r_margin
    pdf.line(x, y, x + w, y)


def _render_section_header(pdf: FPDF, section: dict[str, Any]) -> None:
    title = pdf_brand.safe(section.get("title") or "(untitled section)")
    if pdf.get_y() + 16 > pdf.h - pdf.b_margin:
        pdf.add_page()
    y = pdf.get_y()
    pdf.set_fill_color(*pdf_brand.GOLD)
    pdf.rect(pdf.l_margin, y + 1.2, 1.2, 5.6, style="F")
    pdf.set_x(pdf.l_margin + 4)
    pdf.set_font("Helvetica", "B", 12)
    pdf.set_text_color(*pdf_brand.NAVY)
    pdf.cell(0, 8, title, new_x="LMARGIN", new_y="NEXT")
    pdf.set_text_color(0, 0, 0)
    pdf.ln(1.5)


def _render_kv_row(pdf: FPDF, label: str, value: str) -> None:
    """One label + value row.

    Uses pdf.write() rather than cell + multi_cell. write() flows text
    naturally across the page width without any cursor-drift trap:
    fpdf2's multi_cell(w=0, ...) computes remaining width from the
    current x, and a previous multi_cell's ``new_y="NEXT"`` doesn't
    always reset x to the left margin — leaving the next multi_cell
    with zero remaining space and the exception:
      Not enough horizontal space to render a single character
    """
    pdf.set_x(pdf.l_margin)
    pdf.set_font("Helvetica", "B", 10)
    pdf.write(5.5, f"{label}: ")
    pdf.set_font("Helvetica", "", 10)
    val = str(value if value not in (None, "") else "-")[:2000]
    pdf.write(5.5, val)
    pdf.ln(5.5)


def _render_checklist(pdf: FPDF, section: dict, data: dict) -> None:
    for field in section.get("fields") or []:
        label = field.get("label") or field.get("id", "field")
        raw = data.get(field.get("id"))
        val = _fmt_field_value(field, raw)
        _render_kv_row(pdf, label, val)


def _render_narrative(pdf: FPDF, section: dict, data: dict) -> None:
    for field in section.get("fields") or []:
        raw = data.get(field.get("id"))
        val = str(raw or "").strip()[:8000]
        if not val:
            continue
        if field.get("label"):
            pdf.set_x(pdf.l_margin)
            pdf.set_font("Helvetica", "B", 10)
            pdf.write(5.5, field["label"] + ":")
            pdf.ln(5.5)
        pdf.set_x(pdf.l_margin)
        pdf.set_font("Helvetica", "", 10)
        pdf.multi_cell(0, 5.5, val)
        pdf.ln(1)


def _render_repeatable(pdf: FPDF, section: dict, data: dict) -> None:
    entries = (data or {}).get("entries") or []
    fields = section.get("fields") or []
    if not entries:
        pdf.set_font("Helvetica", "I", 9)
        pdf.set_text_color(120, 120, 120)
        pdf.cell(0, 5, "(No entries recorded.)", new_x="LMARGIN", new_y="NEXT")
        pdf.set_text_color(0, 0, 0)
        return
    for i, entry in enumerate(entries, start=1):
        pdf.set_font("Helvetica", "B", 10)
        pdf.set_text_color(100, 100, 100)
        pdf.cell(0, 5, f"Entry #{i}", new_x="LMARGIN", new_y="NEXT")
        pdf.set_text_color(0, 0, 0)
        for field in fields:
            label = field.get("label") or field.get("id", "field")
            raw = entry.get(field.get("id"))
            _render_kv_row(pdf, "  " + label, _fmt_field_value(field, raw))
        pdf.ln(1)


def _render_academic_grades(pdf: FPDF, section: dict, data: dict) -> None:
    subjects = section.get("subjects") or []
    # Section-level grading scale is the default. Each subject may
    # carry its OWN ``grading_system`` key — used by the Combined
    # ZIMSEC+Cambridge pack where Mathematics (ZIMSEC) uses the
    # ZIMSEC O-Level bands while Mathematics (Cambridge) uses the
    # Cambridge A*-U bands on the SAME report card. The resolver in
    # report_service injects per-subject scales based on the
    # subject's ``curriculum_pack_code``; the renderer just honours
    # whichever scale wins (per-subject > section-level).
    section_grading = section.get("grading_system") or []
    if not subjects:
        pdf.set_font("Helvetica", "I", 9)
        pdf.set_text_color(120, 120, 120)
        pdf.cell(0, 5, "(No subjects configured for this section.)", new_x="LMARGIN", new_y="NEXT")
        pdf.set_text_color(0, 0, 0)
        return
    pdf.set_font("Helvetica", "B", 8.5)
    pdf.set_fill_color(*pdf_brand.NAVY)
    pdf.set_text_color(*pdf_brand.WHITE)
    pdf.cell(65, 7.5, "  SUBJECT", fill=True)
    pdf.cell(25, 7.5, "MARK", fill=True, align="C")
    pdf.cell(25, 7.5, "GRADE", fill=True, align="C")
    pdf.cell(0, 7.5, "REMARKS", fill=True, new_x="LMARGIN", new_y="NEXT")
    pdf.set_text_color(*pdf_brand.NAVY_900)
    pdf.set_font("Helvetica", "", 10)
    pdf.set_fill_color(*pdf_brand.NAVY_50)
    for i, subject in enumerate(subjects):
        zebra = i % 2 == 1
        sid = subject.get("id")
        sname = subject.get("name") or "Subject"
        total = subject.get("total_marks") or 100
        # Per-subject override wins when present. The injected scale
        # is a list of {min, max, grade, description, points} dicts
        # (same shape as the section-level ``grading_system``) so
        # ``_grade_for`` doesn't care which source it came from.
        grading = subject.get("grading_system") or section_grading
        entry = (data or {}).get(sid, {}) if isinstance(data, dict) else {}
        marks = entry.get("marks_obtained")
        remarks = entry.get("remarks") or ""
        try:
            marks_num = float(marks) if marks is not None else None
        except (TypeError, ValueError):
            marks_num = None
        grade = _grade_for(marks_num, total, grading)
        pdf.cell(65, 7, "  " + pdf_brand.safe(str(sname)[:38]), fill=zebra)
        pdf.cell(25, 7, f"{marks}/{total}" if marks is not None else "-", fill=zebra, align="C")
        pdf.set_font("Helvetica", "B", 10)
        pdf.cell(25, 7, grade or "-", fill=zebra, align="C")
        pdf.set_font("Helvetica", "", 10)
        pdf.cell(0, 7, pdf_brand.safe(str(remarks)[:60]), fill=zebra, new_x="LMARGIN", new_y="NEXT")
    pdf.set_text_color(0, 0, 0)


def _render_meals(pdf: FPDF, section: dict, data: dict) -> None:
    for field in section.get("fields") or []:
        label = field.get("label") or field.get("id", "meal")
        raw = data.get(field.get("id"))
        _render_kv_row(pdf, label, _fmt_field_value(field, raw))


def _render_info_display(pdf: FPDF, section: dict, data: dict) -> None:
    _render_checklist(pdf, section, data)


def _render_summary(pdf: FPDF, section: dict, data: dict) -> None:
    _render_checklist(pdf, section, data)


def _render_signatures(pdf: FPDF, section: dict, data: dict) -> None:
    for field in section.get("fields") or []:
        label = field.get("label") or "Signature"
        raw = data.get(field.get("id"))
        val = str(raw or "").strip()
        pdf.set_font("Helvetica", "B", 10)
        pdf.cell(60, 5.5, f"{label}:", new_x="RIGHT")
        pdf.set_font("Helvetica", "", 10)
        pdf.cell(0, 5.5, val or "_____________________", new_x="LMARGIN", new_y="NEXT")


def _render_generic(pdf: FPDF, section: dict, data: dict) -> None:
    if not data:
        pdf.set_font("Helvetica", "I", 9)
        pdf.set_text_color(120, 120, 120)
        pdf.cell(0, 5, "(No data.)", new_x="LMARGIN", new_y="NEXT")
        pdf.set_text_color(0, 0, 0)
        return
    for field in section.get("fields") or []:
        label = field.get("label") or field.get("id", "field")
        raw = data.get(field.get("id"))
        _render_kv_row(pdf, label, _fmt_field_value(field, raw))


_SECTION_RENDERERS = {
    "CHECKLIST": _render_checklist,
    "NARRATIVE": _render_narrative,
    "REPEATABLE_ENTRIES": _render_repeatable,
    "ACADEMIC_GRADES": _render_academic_grades,
    "MEALS": _render_meals,
    "INFO_DISPLAY": _render_info_display,
    "SUMMARY": _render_summary,
    "SIGNATURES": _render_signatures,
}


def _fmt_field_value(field: dict, value: Any) -> str:
    if value is None or value == "":
        return "-"
    ftype = (field.get("type") or "").upper()
    if ftype == "CHECKBOX":
        return "Yes" if value else "No"
    if isinstance(value, list):
        return ", ".join(str(v) for v in value)
    if isinstance(value, dict):
        return ", ".join(f"{k}: {v}" for k, v in value.items())
    return str(value)


def _grade_for(marks: float | None, total: float | int, grading: list[dict]) -> str:
    if marks is None or not grading:
        return ""
    try:
        pct = (marks / float(total)) * 100 if total else 0
    except Exception:
        return ""
    for band in grading:
        try:
            lo = float(band.get("min", 0))
            hi = float(band.get("max", 100))
        except Exception:
            continue
        if lo <= pct <= hi:
            return str(band.get("grade") or "")
    return ""
