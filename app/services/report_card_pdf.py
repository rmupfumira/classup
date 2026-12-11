"""Term report card PDF (design §7): the reference card's information order,
school branding, one A4 page for up to ~12 subjects.

Renders a card *snapshot* (``report_card_service.compose`` / the published
``published_snapshot``) — never recomputes. WeasyPrint with
``templates/report_cards/pdf.html`` (logo embedded as a data: URI; no
network fetches), fpdf2 fallback where WeasyPrint isn't installed.
``include_fees`` only for the parent's copy (D4: teachers never see fees).
"""

from __future__ import annotations

import asyncio
import base64
import logging
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from app.services.pdf_share import safe_pdf_filename

logger = logging.getLogger(__name__)

_APP_DIR = Path(__file__).resolve().parent.parent
_env: Environment | None = None


def _jinja() -> Environment:
    global _env
    if _env is None:
        _env = Environment(loader=FileSystemLoader(str(_APP_DIR / "templates")),
                           autoescape=select_autoescape(["html"]))
    return _env


def filename(snap: dict) -> str:
    lr, s = snap.get("learner") or {}, snap.get("series") or {}
    return safe_pdf_filename(lr.get("first_name"), lr.get("last_name"), "Report",
                             f"Term {s.get('term')}", s.get("academic_year"), default="report-card")


def _fmt(v) -> str:
    if v is None:
        return ""
    return f"{v:g}" if isinstance(v, float) else str(v)


def view_context(snap: dict, *, include_fees: bool) -> dict:
    snap = dict(snap)
    if not include_fees:
        snap["fees"] = None
    return {"c": snap, "fmt": _fmt}


def _render_sync(snap: dict, include_fees: bool) -> bytes:
    from app.services.pdf_brand import load_logo
    from app.services.report_pdf import _local_only_url_fetcher, _try_import_weasyprint

    logo = load_logo((snap.get("school") or {}).get("logo_path"))
    weasy = _try_import_weasyprint()
    if weasy is not None:
        ctx = view_context(snap, include_fees=include_fees)
        ctx["logo_uri"] = (f"data:image/{'png' if logo[:4] == bytes.fromhex('89504e47') else 'jpeg'};base64,"
                           + base64.b64encode(logo).decode()) if logo else None
        html = _jinja().get_template("report_cards/pdf.html").render(**ctx)
        return weasy.HTML(string=html, base_url=str(_APP_DIR),
                          url_fetcher=_local_only_url_fetcher(weasy, _APP_DIR)).write_pdf()
    return _render_fpdf(snap, include_fees, logo)


async def render(snap: dict, *, include_fees: bool = False) -> bytes:
    return await asyncio.to_thread(_render_sync, snap, include_fees)


def _render_fpdf(snap: dict, include_fees: bool, logo: bytes | None) -> bytes:
    from app.services.pdf_brand import NAVY_50, NAVY_500, NAVY_900, BrandedPDF, draw_header, fit, safe

    school, series, lr = snap.get("school") or {}, snap.get("series") or {}, snap.get("learner") or {}
    pdf = BrandedPDF(footer_text=f"Issued by {safe(school.get('name') or '')} with ClassUp")
    pdf.set_auto_page_break(auto=True, margin=20)
    pdf.add_page()
    draw_header(pdf, org_name=school.get("name") or "", org_lines=[],
                doc_title="REPORT CARD", doc_subtitle=f"Term {series.get('term')} {series.get('academic_year')}",
                logo=logo)
    w = pdf.w - pdf.l_margin - pdf.r_margin

    def line(label, value, bold=False):
        pdf.set_font("Helvetica", "B" if bold else "", 9)
        pdf.set_text_color(*NAVY_500)
        pdf.cell(38, 5.5, safe(label))
        pdf.set_text_color(*NAVY_900)
        pdf.cell(w - 38, 5.5, fit(pdf, safe(value), w - 38), new_x="LMARGIN", new_y="NEXT")

    pdf.set_font("Helvetica", "B", 13)
    pdf.set_text_color(*NAVY_900)
    pdf.cell(w, 8, fit(pdf, safe(f"{lr.get('first_name', '')} {lr.get('last_name', '')}"), w),
             new_x="LMARGIN", new_y="NEXT")
    klass = (snap.get("class") or {}).get("name") or ""
    line("Class", f"{klass}{' · ' + snap['grade'] if snap.get('grade') else ''}")
    if lr.get("admission_number"):
        line("Admission no.", lr["admission_number"])
    if series.get("term_ends_on"):
        line("Term ends", series["term_ends_on"])
    pos = snap.get("positions") or {}
    if pos.get("class"):
        line("Position in class", f"{pos['class']['position']} of {pos['class']['population']}")
    if pos.get("grade"):
        line("Position in grade", f"{pos['grade']['position']} of {pos['grade']['population']}")
    pdf.ln(3)

    lay = snap.get("layout") or {}
    units_scale = bool(lay.get("units_scale"))       # grades 1-9: the grade column is the unit
    show_units = bool(lay.get("show_units")) and not units_scale
    cols = [("Subject", 0.24), ("Marks", 0.18), ("%", 0.08), ("Units" if units_scale else "Grade", 0.08)]
    cols += [("Units", 0.07), ("Comment", 0.35)] if show_units else [("Comment", 0.42)]
    pdf.set_fill_color(*NAVY_50)
    pdf.set_font("Helvetica", "B", 8)
    for name, frac in cols:
        pdf.cell(w * frac, 6, name, fill=True)
    pdf.ln(6)
    pdf.set_font("Helvetica", "", 8)
    for s in snap.get("subjects") or []:
        comps = s.get("components") or []
        marks = ", ".join(
            (f"P{i + 1} " if len(comps) > 1 else "")
            + ("Absent" if c.get("status") == "ABSENT" else "Exempt" if c.get("status") == "EXEMPT"
               else f"{_fmt(c.get('obtained'))}/{_fmt(c.get('possible'))}")
            for i, c in enumerate(comps))
        state = {"EXEMPT": "Exempt", "INCOMPLETE": "-", "NOT_ASSESSED": "Not assessed"}.get(s.get("state"))
        vals = [s.get("name"), marks, state or _fmt(s.get("percentage")), "" if state else s.get("grade")]
        vals += (["" if state else _fmt(s.get("units"))] if show_units else []) + [s.get("comment") or ""]
        for (_, frac), v in zip(cols, vals):
            pdf.cell(w * frac, 5.5, fit(pdf, safe(v or ""), w * frac - 1))
        pdf.ln(5.5)
    t = snap.get("totals") or {}
    pdf.set_font("Helvetica", "B", 8)
    pdf.cell(w * 0.24, 6, "Total", fill=True)
    pdf.cell(w * 0.18, 6, f"{_fmt(t.get('obtained'))} / {_fmt(t.get('possible'))}", fill=True)
    pdf.cell(w * 0.08, 6, _fmt(t.get("percentage")), fill=True)
    pdf.cell(w * 0.08, 6, _fmt(t.get("units")) if units_scale else "", fill=True)
    if show_units:
        pdf.cell(w * 0.07, 6, _fmt(t.get("units")), fill=True)
    pdf.cell(w * (0.35 if show_units else 0.42), 6, safe(snap.get("outcome") or ""), fill=True)
    pdf.ln(9)

    att = snap.get("attendance")
    if att:
        line("Attendance", f"Present {att.get('present', 0)} · Late {att.get('late', 0)} · "
                           f"Absent {att.get('absent', 0)} · Excused {att.get('excused', 0)}")
    for ex in snap.get("extras") or []:
        if ex.get("value"):
            line(ex.get("label"), ex.get("value"))
    for key, label in (("class_remark", "Class teacher"), ("head_comment", "Head")):
        r = snap.get(key) or {}
        if r.get("text"):
            pdf.ln(1)
            pdf.set_font("Helvetica", "B", 9)
            pdf.cell(w, 5, safe(f"{label}{' - ' + r['by'] if r.get('by') else ''}"), new_x="LMARGIN", new_y="NEXT")
            pdf.set_font("Helvetica", "", 9)
            pdf.multi_cell(w, 4.5, safe(r["text"]))
    fees = snap.get("fees") if include_fees else None
    if fees:
        pdf.ln(2)
        if fees.get("owing") is not None:
            line("Fees owing", fees.get("owing_label") or _fmt(fees["owing"]), bold=True)
        if fees.get("next_term") is not None:
            line("Next term fees", fees.get("next_term_label") or _fmt(fees["next_term"]), bold=True)
    appr = snap.get("approved") or {}
    if appr.get("by"):
        pdf.ln(2)
        pdf.set_font("Helvetica", "I", 8)
        pdf.set_text_color(*NAVY_500)
        pdf.cell(w, 5, safe(f"Approved by {appr['by']} on {(appr.get('at') or '')[:10]}"))
    return bytes(pdf.output())
