"""Fee reports pages (school-finance phase 7): thin HTML views over
``billing_report_service`` for the principal and the bursar, each with a
CSV and an Excel export and a print layout. School admins only; mounted
behind the billing feature gate. GET only (nothing is audited: reads are never
audited)."""

from __future__ import annotations

import csv
import io
import uuid
from datetime import date, datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.exceptions import ForbiddenException, NotFoundException
from app.models.grade_level import GradeLevel
from app.models.school_class import SchoolClass
from app.models.user import Role
from app.services import billing_report_service as reports
from app.services.billing_report_service import ADJUSTMENT_WORDS, AGE_BUCKETS, ReportFilters
from app.services.document_pdf import payment_method_label
from app.services.jurisdiction_service import billing_currency_code
from app.services.terminology import term_for
from app.templates_config import templates
from app.utils.permissions import PermissionChecker
from app.utils.tenant_context import get_current_language, get_current_user_role, get_tenant_id
from app.web.billing import _get_current_user, _get_tenant, _require_auth

router = APIRouter(prefix="/billing/reports")

# (slug, menu label, the question the report answers)
REPORTS = (
    ("", "Fee overview", "How is the school doing on fees?"),
    ("outstanding", "Outstanding by age", "Which families owe, and for how long?"),
    ("invoices", "Invoices", "What did we bill?"),
    ("payments", "Payments", "What money came in?"),
    ("credits", "Credit notes and refunds", "What did we credit or pay back?"),
    ("discounts", "Discounts and bursaries", "Who gets discounts and bursaries, and how much?"),
    ("monthly", "Monthly summary", "How did each month go?"),
    ("arrangements", "Payment arrangements",
     "Which families are on an arrangement, and are they keeping to it?"),
)
# Filters each report offers (the rest don't apply to it).
FILTERS = {
    "": ("dates", "class", "grade", "category", "month"),
    "outstanding": ("class", "grade", "category"),
    "invoices": ("dates", "class", "grade", "category", "status"),
    "payments": ("dates", "class", "grade", "method"),
    "credits": ("dates", "class", "grade"),
    "discounts": ("dates", "class", "grade", "category"),
    "monthly": ("dates", "class", "grade"),
    "arrangements": ("dates", "class", "grade", "plan_status"),
}
STATUS_WORDS = {
    "DRAFT": "Draft (not sent)", "SENT": "Awaiting payment", "PARTIALLY_PAID": "Part-paid",
    "PAID": "Paid in full", "OVERDUE": "Overdue", "CANCELLED": "Cancelled",
}
# Payment-arrangement status in the filter and the report (report order).
PLAN_STATUS_WORDS = {
    "BROKEN": "Broken: an instalment was missed",
    "ACTIVE": "Active",
    "COMPLETED": "Completed",
    "CANCELLED": "Cancelled",
}


# ---------------------------------------------------------------------------
# Request parsing (lenient: empty form fields mean "any")
# ---------------------------------------------------------------------------

def _uuid(value: str | None) -> uuid.UUID | None:
    try:
        return uuid.UUID(value) if value else None
    except ValueError:
        return None


def _date(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


def filters_from(request: Request) -> ReportFilters:
    q = request.query_params
    return ReportFilters(
        date_from=_date(q.get("date_from")), date_to=_date(q.get("date_to")),
        class_id=_uuid(q.get("class_id")), grade_level_id=_uuid(q.get("grade_level_id")),
        category_id=_uuid(q.get("category_id")),
        status=(q.get("status") or "").upper() or None,
        method=(q.get("method") or "").upper() or None,
        plan_status=(q.get("plan_status") or "").upper() or None,
    )


def month_from(request: Request) -> tuple[int | None, int | None]:
    value = request.query_params.get("month") or ""
    try:
        y, m = (int(x) for x in value.split("-", 1))
        date(y, m, 1)
        return y, m
    except (TypeError, ValueError):
        return None, None


async def _guard(request: Request, db: AsyncSession):
    """(redirect, user): signed-in school admins only."""
    redirect = _require_auth(request)
    if redirect:
        return redirect, None
    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302), None
    if get_current_user_role() not in (Role.SCHOOL_ADMIN.value, Role.SUPER_ADMIN.value):
        raise ForbiddenException("Fee reports are for the school office")
    return None, user


async def _choices(db: AsyncSession) -> dict:
    """Classes, grades and fee categories for the filter pickers (three
    light reads)."""
    from app.services import fee_setup_service

    tid = get_tenant_id()
    classes = (await db.execute(
        select(SchoolClass.id, SchoolClass.name).where(
            SchoolClass.tenant_id == tid, SchoolClass.deleted_at.is_(None),
            SchoolClass.is_active.is_(True)).order_by(SchoolClass.name)
    )).all()
    grades = (await db.execute(
        select(GradeLevel.id, GradeLevel.name).where(
            GradeLevel.tenant_id == tid, GradeLevel.deleted_at.is_(None),
            GradeLevel.is_active.is_(True)).order_by(GradeLevel.display_order, GradeLevel.name)
    )).all()
    categories = await fee_setup_service.list_categories(db)
    return {"classes": classes, "grades": grades,
            "categories": [(c.id, c.name) for c in categories]}


async def _context(request: Request, db: AsyncSession, user, slug: str, f: ReportFilters) -> dict:
    tenant = await _get_tenant(db, request)
    title, question = next((label, q) for s, label, q in REPORTS if s == slug)
    query = request.url.query
    return {
        "request": request,
        "user": user,
        "tenant": tenant,
        "currency": await billing_currency_code(db, tenant),
        "reports_menu": REPORTS,
        "slug": slug,
        "report_title": title,
        "report_question": question,
        "show": FILTERS[slug],
        "f": f,
        "q": request.query_params,
        "csv_url": f"/billing/reports/{slug or 'overview'}/export.csv" + (f"?{query}" if query else ""),
        "xlsx_url": f"/billing/reports/{slug or 'overview'}/export.xlsx" + (f"?{query}" if query else ""),
        "generated_at": datetime.now(),
        "status_words": STATUS_WORDS,
        "plan_status_words": PLAN_STATUS_WORDS,
        "age_buckets": AGE_BUCKETS,
        "adjustment_words": ADJUSTMENT_WORDS,
        "current_language": get_current_language(),
        "permissions": PermissionChecker(user.role),
        **await _choices(db),
    }


def _filter_words(ctx: dict) -> str:
    """The filters in force, in words (print header and CSV)."""
    f: ReportFilters = ctx["f"]
    parts = []
    if f.date_from or f.date_to:
        parts.append(f"{f.date_from or 'start'} to {f.date_to or 'today'}")
    names = {
        "class": dict(ctx["classes"]).get(f.class_id),
        "grade": dict(ctx["grades"]).get(f.grade_level_id),
        "category": dict(ctx["categories"]).get(f.category_id),
    }
    parts += [v for v in names.values() if v]
    if f.status and "status" in ctx["show"]:
        parts.append(STATUS_WORDS.get(f.status, f.status))
    if f.method and "method" in ctx["show"]:
        parts.append(payment_method_label(f.method))
    if f.plan_status and "plan_status" in ctx["show"]:
        parts.append(PLAN_STATUS_WORDS.get(f.plan_status, f.plan_status))
    return ", ".join(parts) or "All"


async def _data(db: AsyncSession, request: Request, slug: str, f: ReportFilters, *,
                screen: bool = True) -> dict:
    limit = reports.SCREEN_ROWS if screen else None
    if slug == "":
        y, m = month_from(request)
        return {"overview": await reports.overview(db, f),
                "expected": await reports.expected_income(db, y, m, f)}
    if slug == "outstanding":
        return {"report": await reports.outstanding_by_age(db, f)}
    if slug == "invoices":
        return {"report": await reports.invoice_register(db, f, limit=limit)}
    if slug == "payments":
        return {"report": await reports.payment_register(db, f, limit=limit)}
    if slug == "credits":
        return {"report": await reports.credit_register(db, f, limit=limit)}
    if slug == "discounts":
        return {"report": await reports.discounts(db, f)}
    if slug == "monthly":
        return {"report": await reports.monthly_summary(db, f)}
    if slug == "arrangements":
        return {"report": await reports.arrangements(db, f, limit=limit)}
    raise NotFoundException("Report not found")


async def _page(request: Request, db: AsyncSession, slug: str):
    redirect, user = await _guard(request, db)
    if redirect:
        return redirect
    f = filters_from(request)
    ctx = await _context(request, db, user, slug, f)
    ctx.update(await _data(db, request, slug, f))
    ctx["filter_words"] = _filter_words(ctx)
    return templates.TemplateResponse(f"billing/reports/{slug or 'overview'}.html", ctx)


@router.get("", response_class=HTMLResponse)
async def overview_page(request: Request, db: AsyncSession = Depends(get_db)):
    return await _page(request, db, "")


@router.get("/outstanding", response_class=HTMLResponse)
async def outstanding_page(request: Request, db: AsyncSession = Depends(get_db)):
    return await _page(request, db, "outstanding")


@router.get("/invoices", response_class=HTMLResponse)
async def invoices_page(request: Request, db: AsyncSession = Depends(get_db)):
    return await _page(request, db, "invoices")


@router.get("/payments", response_class=HTMLResponse)
async def payments_page(request: Request, db: AsyncSession = Depends(get_db)):
    return await _page(request, db, "payments")


@router.get("/credits", response_class=HTMLResponse)
async def credits_page(request: Request, db: AsyncSession = Depends(get_db)):
    return await _page(request, db, "credits")


@router.get("/discounts", response_class=HTMLResponse)
async def discounts_page(request: Request, db: AsyncSession = Depends(get_db)):
    return await _page(request, db, "discounts")


@router.get("/monthly", response_class=HTMLResponse)
async def monthly_page(request: Request, db: AsyncSession = Depends(get_db)):
    return await _page(request, db, "monthly")


@router.get("/arrangements", response_class=HTMLResponse)
async def arrangements_page(request: Request, db: AsyncSession = Depends(get_db)):
    return await _page(request, db, "arrangements")


# ---------------------------------------------------------------------------
# CSV and Excel export (every row, with the totals lines)
# ---------------------------------------------------------------------------
#
# ``table_rows`` builds each report once as typed cells (Decimal money,
# ``date`` dates, int counts, str words) tagged by row kind; the CSV
# writer turns them into text and the Excel writer into real numbers and
# dates with a bold, frozen header and bold totals.

HEAD, ROW, TOTAL, TITLE, BLANK = "head", "row", "total", "title", "blank"


def _plan_instalments(r: dict) -> str:
    """'3 monthly' / '4 on agreed dates' (count and how often)."""
    return f"{r['instalment_count']} {r['frequency']}".strip()


def table_rows(slug: str, data: dict, tenant) -> list[tuple[str, list]]:
    learner = term_for(tenant, "student", cap=True)
    klass = term_for(tenant, "class", cap=True)
    if slug == "":
        ov, exp = data["overview"], data["expected"]
        rows = [(HEAD, ["Figure", "Amount"]),
                (ROW, ["Fees billed", ov.billed]),
                (ROW, ["Credit notes on those invoices", ov.credited]),
                (ROW, ["Fees collected", ov.collected]),
                (ROW, ["Fee collection rate (%)", ov.collection_rate]),
                (ROW, ["Outstanding school fees", ov.outstanding]),
                (ROW, ["Overdue school fees", ov.overdue]),
                (ROW, ["Refunds paid", ov.refunds]),
                (ROW, ["Account credit held", ov.account_credit]),
                (ROW, [f"Expected income ({exp.label})", exp.total]),
                (BLANK, []), (HEAD, ["Fee category", "Fees billed"])]
        rows += [(ROW, [c["category"], c["billed"]]) for c in ov.by_category]
        rows += [(BLANK, []), (HEAD, [f"Fee category (expected {exp.label})", "Expected income"])]
        rows += [(ROW, [c["category"], c["amount"]]) for c in exp.by_category]
        return rows
    rep = data["report"]
    if slug == "outstanding":
        rows = [(HEAD, [learner, klass, "Grade", "Parent", "Phone", "Email",
                        *[label for _, label in AGE_BUCKETS], "Outstanding", "Oldest due date"])]
        for r in rep["rows"]:
            p = r["parents"][0] if r["parents"] else {}
            rows.append((ROW, [r["student_name"], r["class_name"], r["grade_name"], p.get("name", ""),
                               p.get("phone", ""), p.get("email", ""),
                               *[r[k] for k, _ in AGE_BUCKETS], r["outstanding"], r["oldest_due"]]))
        t = rep["totals"]
        rows.append((TOTAL, ["Totals", "", "", "", "", "", *[t[k] for k, _ in AGE_BUCKETS],
                             t["outstanding"], None]))
        return rows
    if slug == "invoices":
        cat = rep.get("category_name")
        extra = [f"{cat} fees on the invoice"] if cat else []
        rows = [(HEAD, ["Issued", "Invoice", learner, klass, "Status", "Due date", "Amount",
                        *extra, "Credit notes", "Paid", "Still owed"])]
        rows += [(ROW, [r["issued_on"], r["invoice_number"], r["student_name"], r["class_name"],
                        STATUS_WORDS.get(r["status"], r["status"]), r["due_date"], r["total"],
                        *([r["category_amount"]] if cat else []),
                        r["credited"], r["paid"], r["balance"]]) for r in rep["rows"]]
        t = rep["totals"]
        rows.append((TOTAL, ["Fees billed (not drafts or cancelled)", "", "", "", "", None,
                             t["billed"], *([t["category_amount"]] if cat else []),
                             t["credited"], t["paid"], t["outstanding"]]))
        return rows
    if slug == "payments":
        head = ["Date", learner, klass, "Method", "Reference", "Amount", "Matched to invoices",
                "Not yet matched", "Invoices", "Reversed on", "Reason"]
        rows = [(HEAD, head)]
        for r in [*rep["rows"], *rep["reversed"]]:
            rows.append((ROW, [r["payment_date"], r["student_name"], r["class_name"],
                               payment_method_label(r["method"]), r["reference"], r["amount"],
                               r["matched"], r["unmatched"], r["invoices"],
                               r["reversed_on"], r["reversal_reason"]]))
        t = rep["totals"]
        rows.append((TOTAL, ["Payments that stood", "", "", "", "", t["standing"], t["matched"],
                             t["unmatched"], "", None, ""]))
        rows.append((TOTAL, ["Reversed", "", "", "", "", t["reversed"], None, None, "", None, ""]))
        return rows
    if slug == "credits":
        rows = [(TITLE, ["Credit notes"]),
                (HEAD, ["Date", "Credit note", learner, klass, "Invoice", "Reason",
                        "Amount", "Counted", "Issued by"])]
        rows += [(ROW, [r["issued_on"], r["number"], r["student_name"], r["class_name"],
                        r["invoice_number"], r["reason"], r["amount"],
                        "Yes" if r["counted"] else "No (invoice cancelled)", r["issued_by"]])
                 for r in rep["credit_notes"]]
        t = rep["totals"]
        rows.append((TOTAL, ["Total credit notes", "", "", "", "", "", t["credit_notes"], "", ""]))
        rows += [(BLANK, []), (TITLE, ["Refunds"]),
                 (HEAD, ["Date", learner, klass, "Method", "Reference", "Reason", "Amount", "Paid by"])]
        rows += [(ROW, [r["refund_date"], r["student_name"], r["class_name"],
                        payment_method_label(r["method"]), r["reference"], r["reason"], r["amount"],
                        r["refunded_by"]]) for r in rep["refunds"]]
        rows.append((TOTAL, ["Total refunds", "", "", "", "", "", t["refunds"], ""]))
        return rows
    if slug == "discounts":
        rows = [(HEAD, ["Type", "Lines", term_for(tenant, "students", cap=True), "Amount"])]
        rows += [(ROW, [t["label"], t["lines"], t["learners"], t["amount"]]) for t in rep["by_type"]]
        rows.append((TOTAL, ["Total", rep["totals"]["lines"], rep["totals"]["learners"],
                             rep["totals"]["amount"]]))
        rows += [(BLANK, []), (HEAD, [learner, klass, "Types", "Amount"])]
        rows += [(ROW, [r["student_name"], r["class_name"], r["types"], r["amount"]])
                 for r in rep["by_learner"]]
        return rows
    if slug == "monthly":
        rows = [(HEAD, ["Month", "Fees billed", "Collected", "Credit notes", "Refunds",
                        "Closing balance owed"]),
                (ROW, ["Opening balance", None, None, None, None, rep["opening"]])]
        rows += [(ROW, [m["label"], m["billed"], m["collected"], m["credits"],
                        m["refunds"], m["closing"]]) for m in rep["months"]]
        t = rep["totals"]
        rows.append((TOTAL, ["Totals", t["billed"], t["collected"], t["credits"],
                             t["refunds"], rep["closing"]]))
        return rows
    if slug == "arrangements":
        rows = [(HEAD, [learner, klass, "Agreed on", "Amount covered", "Instalments",
                        "Instalment amount", "Paid so far", "Still to pay", "Next instalment due",
                        "Missed instalments", "Status"])]
        rows += [(ROW, [r["student_name"], r["class_name"], r["agreed_on"], r["total"],
                        _plan_instalments(r),
                        r["instalment_amount"] if r["instalment_amount"] is not None else "Varies",
                        r["paid"], r["remaining"], r["next_due"], r["missed"],
                        PLAN_STATUS_WORDS.get(r["status"], r["status"])]) for r in rep["rows"]]
        t = rep["totals"]
        rows.append((TOTAL, [f"Totals ({t['count']} arrangement{'s' if t['count'] != 1 else ''})",
                             "", None, t["total"], "", None, t["paid"], t["remaining"], None,
                             t["missed"], ""]))
        return rows
    raise NotFoundException("Report not found")


def _csv_cell(value) -> str | int:
    if value is None:
        return ""
    if isinstance(value, Decimal):
        return f"{value:.2f}"
    if isinstance(value, date):
        return value.isoformat()
    return value


def csv_rows(slug: str, data: dict, tenant) -> list[list]:
    """The report as CSV rows (money as 0.00 text, dates as YYYY-MM-DD)."""
    return [[_csv_cell(v) for v in cells] for _kind, cells in table_rows(slug, data, tenant)]


MONEY_FORMAT = "#,##0.00"
DATE_FORMAT = "dd mmm yyyy"


def xlsx_bytes(slug: str, data: dict, tenant, *, title: str, about: list[tuple[str, str]]) -> bytes:
    """The report as an Excel workbook: the table on the first sheet (bold
    frozen header, money as numbers with two decimals, real dates, bold
    totals) and what it shows on an "About" sheet."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    bold = Font(bold=True)
    head_fill = PatternFill("solid", fgColor="E8EAF2")
    wb = Workbook()
    ws = wb.active
    ws.title = title[:31]
    widths: dict[int, int] = {}
    frozen = False
    for n, (kind, cells) in enumerate(table_rows(slug, data, tenant), start=1):
        for col, value in enumerate(cells, start=1):
            if isinstance(value, Decimal):
                cell = ws.cell(row=n, column=col, value=float(value))
                cell.number_format = MONEY_FORMAT
                shown = len(f"{value:,.2f}")
            elif isinstance(value, date):
                cell = ws.cell(row=n, column=col, value=value)
                cell.number_format = DATE_FORMAT
                shown = 11
            else:
                cell = ws.cell(row=n, column=col, value=value if value != "" else None)
                if isinstance(value, str) and value.startswith("="):
                    cell.data_type = "s"  # typed text (a reference, a reason) is never a formula
                shown = len(str(value)) if value is not None else 0
            if kind in (HEAD, TOTAL, TITLE):
                cell.font = bold
            if kind == HEAD:
                cell.fill = head_fill
            widths[col] = max(widths.get(col, 0), shown)
        if kind == HEAD and not frozen:
            ws.freeze_panes = ws.cell(row=n + 1, column=1)
            frozen = True
    for col, width in widths.items():
        ws.column_dimensions[get_column_letter(col)].width = min(max(width + 2, 10), 50)

    info = wb.create_sheet("About")
    for n, (label, value) in enumerate(about, start=1):
        info.cell(row=n, column=1, value=label).font = bold
        info.cell(row=n, column=2, value=value)
    info.column_dimensions["A"].width = 18
    info.column_dimensions["B"].width = 60
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


_CSV_NAMES = {
    "overview": "", "outstanding": "outstanding", "invoices": "invoices", "payments": "payments",
    "credits": "credits", "discounts": "discounts", "monthly": "monthly",
    "arrangements": "arrangements",
}
_CSV_FILES = {
    "": "fee_overview", "outstanding": "outstanding_fees_by_age", "invoices": "invoices_register",
    "payments": "payments_register", "credits": "credit_notes_and_refunds",
    "discounts": "discounts_and_bursaries", "monthly": "monthly_fee_summary",
    "arrangements": "payment_arrangements",
}
_XLSX_FILES = {
    "": "fee_overview", "outstanding": "outstanding_fees", "invoices": "invoices",
    "payments": "payments", "credits": "credit_notes_and_refunds",
    "discounts": "discounts_and_bursaries", "monthly": "monthly_summary",
    "arrangements": "payment_arrangements",
}


def xlsx_filename(slug: str, f: ReportFilters) -> str:
    """``payments_2026-01-01_to_2026-03-31.xlsx``; an open end reads as
    today, no dates at all as ``payments_<today>.xlsx``."""
    base = _XLSX_FILES[slug]
    if f.date_from or f.date_to:
        start = f.date_from.isoformat() if f.date_from else "start"
        end = (f.date_to or date.today()).isoformat()
        return f"{base}_{start}_to_{end}.xlsx"
    return f"{base}_{date.today().isoformat()}.xlsx"


async def _export_data(report: str, request: Request, db: AsyncSession):
    """(redirect, slug, filters, tenant, data) for an export."""
    if report not in _CSV_NAMES:
        raise NotFoundException("Report not found")
    redirect, _user = await _guard(request, db)
    if redirect:
        return redirect, None, None, None, None
    slug = _CSV_NAMES[report]
    f = filters_from(request)
    tenant = await _get_tenant(db, request)
    data = await _data(db, request, slug, f, screen=False)
    return None, slug, f, tenant, data


@router.get("/{report}/export.csv")
async def export_csv(report: str, request: Request, db: AsyncSession = Depends(get_db)):
    redirect, slug, _f, tenant, data = await _export_data(report, request, db)
    if redirect:
        return redirect
    out = io.StringIO()
    writer = csv.writer(out)
    for row in csv_rows(slug, data, tenant):
        writer.writerow(row)
    name = f"{_CSV_FILES[slug]}_{date.today().isoformat()}.csv"
    return StreamingResponse(
        iter([out.getvalue()]), media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={name}"},
    )


XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@router.get("/{report}/export.xlsx")
async def export_xlsx(report: str, request: Request, db: AsyncSession = Depends(get_db)):
    redirect, slug, f, tenant, data = await _export_data(report, request, db)
    if redirect:
        return redirect
    title = next(label for s, label, _q in REPORTS if s == slug)
    classes = await _choices(db)
    words = _filter_words({"f": f, "show": FILTERS[slug], **classes})
    about = [
        ("School", tenant.name if tenant else ""),
        ("Report", title),
        ("Showing", words),
        ("Amounts in", await billing_currency_code(db, tenant) or ""),
        ("Downloaded", datetime.now().strftime("%d %b %Y %H:%M")),
    ]
    body = xlsx_bytes(slug, data, tenant, title=title, about=about)
    return Response(
        content=body, media_type=XLSX_TYPE,
        headers={"Content-Disposition": f"attachment; filename={xlsx_filename(slug, f)}"},
    )
