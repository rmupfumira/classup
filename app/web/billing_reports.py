"""Fee reports pages (school-finance phase 7): thin HTML views over
``billing_report_service`` for the principal and the bursar, each with a
CSV export and a print layout. School admins only; mounted behind the
billing feature gate. GET only (nothing is audited: reads are never
audited)."""

from __future__ import annotations

import csv
import io
import uuid
from datetime import date, datetime

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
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
}
STATUS_WORDS = {
    "DRAFT": "Draft (not sent)", "SENT": "Awaiting payment", "PARTIALLY_PAID": "Part-paid",
    "PAID": "Paid in full", "OVERDUE": "Overdue", "CANCELLED": "Cancelled",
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
        "generated_at": datetime.now(),
        "status_words": STATUS_WORDS,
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


# ---------------------------------------------------------------------------
# CSV export (every row, with a totals line)
# ---------------------------------------------------------------------------

def _m(value) -> str:
    return f"{value:.2f}"


def _d(value) -> str:
    return value.isoformat() if value else ""


def csv_rows(slug: str, data: dict, tenant) -> list[list]:
    learner = term_for(tenant, "student", cap=True)
    klass = term_for(tenant, "class", cap=True)
    if slug == "":
        ov, exp = data["overview"], data["expected"]
        rows = [["Figure", "Amount"],
                ["Fees billed", _m(ov.billed)],
                ["Credit notes on those invoices", _m(ov.credited)],
                ["Fees collected", _m(ov.collected)],
                ["Fee collection rate (%)", "" if ov.collection_rate is None else ov.collection_rate],
                ["Outstanding school fees", _m(ov.outstanding)],
                ["Overdue school fees", _m(ov.overdue)],
                ["Refunds paid", _m(ov.refunds)],
                ["Account credit held", _m(ov.account_credit)],
                [f"Expected income ({exp.label})", _m(exp.total)],
                [], ["Fee category", "Fees billed"]]
        rows += [[c["category"], _m(c["billed"])] for c in ov.by_category]
        rows += [[], [f"Fee category (expected {exp.label})", "Expected income"]]
        rows += [[c["category"], _m(c["amount"])] for c in exp.by_category]
        return rows
    rep = data["report"]
    if slug == "outstanding":
        rows = [[learner, klass, "Grade", "Parent", "Phone", "Email",
                 *[label for _, label in AGE_BUCKETS], "Outstanding", "Oldest due date"]]
        for r in rep["rows"]:
            p = r["parents"][0] if r["parents"] else {}
            rows.append([r["student_name"], r["class_name"], r["grade_name"], p.get("name", ""),
                         p.get("phone", ""), p.get("email", ""),
                         *[_m(r[k]) for k, _ in AGE_BUCKETS], _m(r["outstanding"]), _d(r["oldest_due"])])
        t = rep["totals"]
        rows.append(["Totals", "", "", "", "", "", *[_m(t[k]) for k, _ in AGE_BUCKETS],
                     _m(t["outstanding"]), ""])
        return rows
    if slug == "invoices":
        rows = [["Issued", "Invoice", learner, klass, "Status", "Due date", "Amount",
                 "Credit notes", "Paid", "Still owed"]]
        rows += [[_d(r["issued_on"]), r["invoice_number"], r["student_name"], r["class_name"],
                  STATUS_WORDS.get(r["status"], r["status"]), _d(r["due_date"]), _m(r["total"]),
                  _m(r["credited"]), _m(r["paid"]), _m(r["balance"])] for r in rep["rows"]]
        t = rep["totals"]
        rows.append(["Fees billed (not drafts or cancelled)", "", "", "", "", "", _m(t["billed"]),
                     _m(t["credited"]), _m(t["paid"]), _m(t["outstanding"])])
        return rows
    if slug == "payments":
        head = ["Date", learner, klass, "Method", "Reference", "Amount", "Matched to invoices",
                "Not yet matched", "Invoices", "Reversed on", "Reason"]
        rows = [head]
        for r in [*rep["rows"], *rep["reversed"]]:
            rows.append([_d(r["payment_date"]), r["student_name"], r["class_name"],
                         payment_method_label(r["method"]), r["reference"], _m(r["amount"]),
                         _m(r["matched"]), _m(r["unmatched"]), r["invoices"],
                         _d(r["reversed_on"]), r["reversal_reason"]])
        t = rep["totals"]
        rows.append(["Payments that stood", "", "", "", "", _m(t["standing"]), _m(t["matched"]),
                     _m(t["unmatched"]), "", "", ""])
        rows.append(["Reversed", "", "", "", "", _m(t["reversed"]), "", "", "", "", ""])
        return rows
    if slug == "credits":
        rows = [["Credit notes"], ["Date", "Credit note", learner, klass, "Invoice", "Reason",
                                   "Amount", "Counted", "Issued by"]]
        rows += [[_d(r["issued_on"]), r["number"], r["student_name"], r["class_name"],
                  r["invoice_number"], r["reason"], _m(r["amount"]),
                  "Yes" if r["counted"] else "No (invoice cancelled)", r["issued_by"]]
                 for r in rep["credit_notes"]]
        t = rep["totals"]
        rows.append(["Total credit notes", "", "", "", "", "", _m(t["credit_notes"]), "", ""])
        rows += [[], ["Refunds"], ["Date", learner, klass, "Method", "Reference", "Reason",
                                   "Amount", "Paid by"]]
        rows += [[_d(r["refund_date"]), r["student_name"], r["class_name"],
                  payment_method_label(r["method"]), r["reference"], r["reason"], _m(r["amount"]),
                  r["refunded_by"]] for r in rep["refunds"]]
        rows.append(["Total refunds", "", "", "", "", "", _m(t["refunds"]), ""])
        return rows
    if slug == "discounts":
        rows = [["Type", "Lines", term_for(tenant, "students", cap=True), "Amount"]]
        rows += [[t["label"], t["lines"], t["learners"], _m(t["amount"])] for t in rep["by_type"]]
        rows.append(["Total", rep["totals"]["lines"], rep["totals"]["learners"],
                     _m(rep["totals"]["amount"])])
        rows += [[], [learner, klass, "Types", "Amount"]]
        rows += [[r["student_name"], r["class_name"], r["types"], _m(r["amount"])]
                 for r in rep["by_learner"]]
        return rows
    if slug == "monthly":
        rows = [["Month", "Fees billed", "Collected", "Credit notes", "Refunds", "Closing balance owed"],
                ["Opening balance", "", "", "", "", _m(rep["opening"])]]
        rows += [[m["label"], _m(m["billed"]), _m(m["collected"]), _m(m["credits"]),
                  _m(m["refunds"]), _m(m["closing"])] for m in rep["months"]]
        t = rep["totals"]
        rows.append(["Totals", _m(t["billed"]), _m(t["collected"]), _m(t["credits"]),
                     _m(t["refunds"]), _m(rep["closing"])])
        return rows
    raise NotFoundException("Report not found")


_CSV_NAMES = {
    "overview": "", "outstanding": "outstanding", "invoices": "invoices", "payments": "payments",
    "credits": "credits", "discounts": "discounts", "monthly": "monthly",
}
_CSV_FILES = {
    "": "fee_overview", "outstanding": "outstanding_fees_by_age", "invoices": "invoices_register",
    "payments": "payments_register", "credits": "credit_notes_and_refunds",
    "discounts": "discounts_and_bursaries", "monthly": "monthly_fee_summary",
}


@router.get("/{report}/export.csv")
async def export_csv(report: str, request: Request, db: AsyncSession = Depends(get_db)):
    if report not in _CSV_NAMES:
        raise NotFoundException("Report not found")
    redirect, _user = await _guard(request, db)
    if redirect:
        return redirect
    slug = _CSV_NAMES[report]
    f = filters_from(request)
    tenant = await _get_tenant(db, request)
    data = await _data(db, request, slug, f, screen=False)
    out = io.StringIO()
    writer = csv.writer(out)
    for row in csv_rows(slug, data, tenant):
        writer.writerow(row)
    name = f"{_CSV_FILES[slug]}_{date.today().isoformat()}.csv"
    return StreamingResponse(
        iter([out.getvalue()]), media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={name}"},
    )
