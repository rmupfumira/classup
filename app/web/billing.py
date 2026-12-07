"""Billing web routes for HTML pages."""

import asyncio
import logging
import csv
import io
import uuid
from decimal import Decimal
from datetime import date

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.exceptions import ForbiddenException
from app.models.user import Role, User
from app.services.auth_service import get_auth_service
from app.services import billing_plan_service
from app.services.billing_service import get_billing_service
from app.services.class_service import get_class_service
from app.services.document_pdf import (
    PAYMENT_METHOD_LABELS,
    StatementRow,
    generate_statement_pdf,
    invoice_document,
    payment_method_label,
    receipt_document,
    school_info,
)
from app.services.jurisdiction_service import billing_currency_code
from app.services.pdf_share import audit_pdf, pdf_response, safe_pdf_filename
from app.services.student_service import get_student_service
from app.templates_config import templates
from app.utils.permissions import PermissionChecker
from app.utils.tenant_context import (
    get_current_language,
    get_current_user_id_or_none,
    get_current_user_role,
    get_tenant_id,
)
from app.web._parent_context import (
    SELECTED_CHILD_COOKIE,
    get_parent_child_context,
    balance_money,
    is_own_child,
    money,
    remember_child,
    requested_child_id,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/billing")


async def _get_current_user(db: AsyncSession) -> User | None:
    """Get the current user from the database."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return None
    auth_service = get_auth_service()
    try:
        return await auth_service.get_current_user(db, user_id)
    except Exception:
        return None


def _require_auth(request: Request):
    """Check authentication and return redirect if not authenticated.

    Preserves the current URL as ``?next=`` on the login redirect so
    deep-linked pages (e.g. an invoice URL tapped from WhatsApp) send
    the user back to the intended page after login instead of the
    generic dashboard.
    """
    user_id = get_current_user_id_or_none()
    if not user_id:
        from urllib.parse import quote
        next_url = request.url.path
        if request.url.query:
            next_url += "?" + request.url.query
        response = RedirectResponse(
            url=f"/login?next={quote(next_url, safe='/?&=')}",
            status_code=302,
        )
        response.delete_cookie("access_token")
        return response
    return None


async def _get_tenant(db: AsyncSession, request: Request | None = None):
    """The tenant, read-only (feature flags, currency, banking details).

    With ``request``, reuses the copy the middleware already loaded.
    """
    from app.utils.current_tenant import current_tenant
    return await current_tenant(request, db)


def _how_to_pay(tenant) -> dict:
    """What a parent needs to settle fees (P-BILL-01).

    Read straight from the tenant's billing settings — the same values
    the invoice email + PDF print. ClassUp never collects fees itself.
    """
    settings_ = (tenant.settings or {}) if tenant else {}
    return {
        "banking_details": (settings_.get("billing_banking_details") or "").strip() or None,
        "payment_instructions": (settings_.get("billing_payment_instructions") or "").strip() or None,
        "school_name": tenant.name if tenant else None,
        "school_phone": tenant.phone if tenant else None,
        "school_email": tenant.email if tenant else None,
    }


_PAYMENT_METHOD_LABELS = PAYMENT_METHOD_LABELS


def _plain_invoice_status(invoice, today: date) -> tuple[str, str]:
    """(css-modifier, plain words) for an invoice — no accounting terms."""
    status = (invoice.status or "").upper()
    balance = invoice.balance or 0
    if status == "PAID" or (balance <= 0 and status not in ("DRAFT", "CANCELLED")):
        return "paid", "Paid, thank you"
    if status == "CANCELLED":
        return "info", "Cancelled"
    if status == "OVERDUE" or (invoice.due_date and invoice.due_date < today):
        return "overdue", "Overdue"
    if status == "PARTIALLY_PAID":
        return "due", "Part-paid"
    return "due", "Due"


def fee_collection_rate(summary) -> int | None:
    """Fee collection rate: fees collected ÷ fees billed, as a whole
    percentage (terminology.md §1). None when nothing has been billed yet."""
    # Credit notes lower what was billed (they are not money collected).
    billed = (summary.total_invoiced or 0) - (getattr(summary, "total_credited", 0) or 0)
    if billed <= 0:
        return None
    return int(round((summary.total_collected or 0) * 100 / billed))


def next_payment_due(children_fees: list[dict], today: date) -> dict | None:
    """The family's next payment: the open invoice with the earliest due date
    from today on, and the amount still owed on it (summed when several
    invoices fall due that day). None when nothing is due today or later."""
    # (date, amount) candidates. An invoice on an active payment
    # arrangement is paid by its instalments instead (phase 6), so the
    # arrangement's next instalment counts and the invoice doesn't.
    upcoming = [
        (row["invoice"].due_date, row["invoice"].balance) for cf in children_fees for row in cf["to_pay"]
        if row["status_mod"] == "due" and not row.get("on_plan") and row["invoice"].due_date
        and row["invoice"].due_date >= today and (row["invoice"].balance or 0) > 0
    ]
    for cf in children_fees:
        plan = cf.get("plan")
        nxt = plan.next_instalment if plan is not None and plan.status == "ACTIVE" else None
        if nxt is not None and nxt.due_date >= today:
            upcoming.append((nxt.due_date, nxt.remaining))
    if not upcoming:
        return None
    first = min(d for d, _ in upcoming)
    return {
        "date": first,
        "amount": sum((amount for d, amount in upcoming if d == first), 0),
    }


# =========================================================================
# Admin Routes
# =========================================================================

@router.get("", response_class=HTMLResponse)
async def billing_dashboard(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Billing dashboard with summary stats."""
    redirect = _require_auth(request)
    if redirect:
        return redirect

    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    role = get_current_user_role()

    # Parents go to statement view
    if role == Role.PARENT.value:
        return RedirectResponse(url="/billing/statement", status_code=302)

    if role not in (Role.SCHOOL_ADMIN.value, Role.SUPER_ADMIN.value):
        raise ForbiddenException("You don't have permission to access billing")

    billing_service = get_billing_service()

    # Safety net for when the ``billing_overdue`` / ``billing_reminders``
    # jobs aren't running (e.g. no worker): at most once every 6 hours per
    # school, in its own session. Marking locks the rows it changes and
    # each reminder is guarded by its unique reminder-log row, so this
    # can't race the jobs into duplicates.
    from app.database import get_db_context
    from app.services import notification_rate_limit
    try:
        if not await notification_rate_limit.should_skip(
            "billing_overdue_safety_net", get_tenant_id(), ttl_seconds=6 * 3600,
        ):
            from app.services import notification_outbox_service as outbox
            from app.services.billing_reminder_service import run_due_reminders


            async with get_db_context() as side_db:
                await billing_service.check_overdue_invoices(side_db)
                await run_due_reminders(side_db, get_tenant_id())
                await side_db.commit()
                await outbox.kick_pending(side_db)
    except Exception:
        logger.exception("Billing overdue safety net failed")

    summary = await billing_service.get_billing_summary(db)

    # Recent invoices
    recent_invoices, _ = await billing_service.get_invoices(
        db, page=1, page_size=5, light=True,
    )

    # Recent payments
    recent_payments, _ = await billing_service.get_payments(
        db, page=1, page_size=5, light=True,
    )

    # Get tenant for currency
    tenant = await _get_tenant(db, request)
    currency = await billing_currency_code(db, tenant)

    context = {
        "request": request,
        "user": user,
        "summary": summary,
        "collection_rate": fee_collection_rate(summary),
        # Payment arrangements by status (phase 6), one query.
        "plan_counts": await billing_plan_service.counts_by_status(db),
        "recent_invoices": recent_invoices,
        "recent_payments": recent_payments,
        "currency": currency,
        "current_language": get_current_language(),
        "permissions": PermissionChecker(user.role),
    }
    return templates.TemplateResponse("billing/dashboard.html", context)


@router.get("/fee-items", response_class=HTMLResponse)
async def fee_items_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Fee items management page."""
    redirect = _require_auth(request)
    if redirect:
        return redirect

    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    if get_current_user_role() not in (Role.SCHOOL_ADMIN.value, Role.SUPER_ADMIN.value):
        raise ForbiddenException("Access denied")

    billing_service = get_billing_service()
    class_service = get_class_service()

    fee_items, total = await billing_service.get_fee_items(db, page_size=100)
    classes, _ = await class_service.get_classes(db, is_active=True, page_size=100, light=True)

    tenant = await _get_tenant(db, request)
    currency = await billing_currency_code(db, tenant)
    # Hide DAY_SCHOLARS / BOARDERS fee-item options on tenants that
    # aren't MIXED — they'd never match any student otherwise and the
    # confusing "Set the school type in Settings → School Operations"
    # help text just makes an admin wonder what they did wrong.
    school_type = tenant.get_setting("school_type") if tenant else None
    show_residence_scopes = school_type == "MIXED"

    from sqlalchemy import select as _select

    from app.models.grade_level import GradeLevel
    from app.services import fee_setup_service

    categories = await fee_setup_service.list_categories(db)
    grade_levels = list((await db.execute(
        _select(GradeLevel).where(
            GradeLevel.tenant_id == get_tenant_id(),
            GradeLevel.deleted_at.is_(None),
            GradeLevel.is_active.is_(True),
        ).order_by(GradeLevel.display_order, GradeLevel.name)
    )).scalars().all())
    adjustments = await fee_setup_service.list_adjustments(db)
    # Fees grouped under their category, in the category's order; a
    # grade/class version sits under the fee it replaces.
    by_category: dict = {}
    for item in fee_items:
        by_category.setdefault(item.category_id, []).append(item)
    fee_groups = [(c, by_category.pop(c.id)) for c in categories if c.id in by_category]
    leftovers = [i for items in by_category.values() for i in items]
    if leftovers:
        fee_groups.append((None, leftovers))
    names = {i.id: i.name for i in fee_items}

    # Income categories in the books a fee can post to (Phase 5); the
    # refunds account is money out, not a place to post fees.
    from sqlalchemy import select as _select

    from app.models.accounting import ChartAccount
    from app.services.accounting_service import SYSTEM_REFUNDS_CODE

    income_accounts = list((await db.execute(
        _select(ChartAccount).where(
            ChartAccount.tenant_id == get_tenant_id(), ChartAccount.deleted_at.is_(None),
            ChartAccount.is_active.is_(True), ChartAccount.type == "INCOME",
            ChartAccount.code != SYSTEM_REFUNDS_CODE,
        ).order_by(ChartAccount.code)
    )).scalars())

    context = {
        "request": request,
        "user": user,
        "income_accounts": income_accounts,
        "fee_items": fee_items,
        "fee_groups": fee_groups,
        "fee_names": names,
        "categories": categories,
        "grade_levels": grade_levels,
        "grade_names": {g.id: g.name for g in grade_levels},
        "adjustments": adjustments,
        "describe_adjustment": fee_setup_service.describe_adjustment,
        "classes": classes,
        "currency": currency,
        "show_residence_scopes": show_residence_scopes,
        "current_language": get_current_language(),
        "permissions": PermissionChecker(user.role),
    }
    return templates.TemplateResponse("billing/fee_items.html", context)


@router.get("/students/{student_id}/fees", response_class=HTMLResponse)
async def learner_fees_page(
    request: Request,
    student_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """What one learner pays: their own fee arrangements (own amount, not
    charged, takes an optional fee) and a preview of next month's charges."""
    redirect = _require_auth(request)
    if redirect:
        return redirect

    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    if get_current_user_role() not in (Role.SCHOOL_ADMIN.value, Role.SUPER_ADMIN.value):
        raise ForbiddenException("Access denied")

    from sqlalchemy import select as _select

    from app.exceptions import NotFoundException
    from app.models.student import Student
    from app.services import fee_setup_service

    student = (await db.execute(
        _select(Student).where(
            Student.id == student_id, Student.tenant_id == get_tenant_id(),
            Student.deleted_at.is_(None),
        )
    )).scalar_one_or_none()
    if student is None:
        raise NotFoundException("Student not found")

    billing_service = get_billing_service()
    fee_items, _ = await billing_service.get_fee_items(db, is_active=True, page_size=100)
    arrangements = await fee_setup_service.list_arrangements(db, student_id)
    today = date.today()
    next_month = date(today.year + (today.month == 12), today.month % 12 + 1, 1)
    preview = await billing_service.preview_charges(db, student_id, next_month)

    tenant = await _get_tenant(db, request)
    currency = await billing_currency_code(db, tenant)

    from app.services import billing_reminder_service as reminders

    school_today = await reminders.school_today(db)
    holds = await reminders.list_holds(db, student_id)

    from app.services import billing_credit_service as credit

    account = await billing_service.get_student_balance(db, student_id)
    # The account statement shown on the page (same lines as the PDF).
    ledger = await billing_service.get_student_statement(db, student_id)

    payment_plans = (await billing_plan_service.plans_for_students(
        db, [student_id], today=school_today, tenant=tenant)).get(student_id, [])
    open_plan = next((p for p in payment_plans if p.is_open), None)
    context = {
        "request": request,
        "user": user,
        "student": student,
        "account": account,
        "ledger": ledger,
        # Payment arrangements (phase 6): the open one (active or broken)
        # on a card, earlier ones in a list.
        "open_plan": open_plan,
        "active_plan": open_plan if open_plan and open_plan.status == "ACTIVE" else None,
        "past_plans": [p for p in payment_plans if p is not open_plan][:10],
        "account_credit": max(await credit.learner_credit(db, student_id), credit.ZERO),
        "owed_invoices": await credit.owed_invoices(db, student_id),
        "unmatched": await credit.unmatched_payments(db, student_id=student_id, with_relations=False),
        "credit_notes": await credit.list_credit_notes(db, student_id=student_id, limit=10),
        "refunds": await credit.list_refunds(db, student_id=student_id, limit=10),
        "payment_method_labels": _PAYMENT_METHOD_LABELS,
        "reminder_hold": next((h for h in holds if h.deleted_at is None and h.until_date >= school_today), None),
        "past_holds": [h for h in holds if h.deleted_at is not None or h.until_date < school_today][:5],
        "sibling_count": len(await reminders.sibling_ids(db, student_id)),
        "reminders_on": reminders.get_policy(tenant)["enabled"],
        "school_today": school_today,
        "fee_items": fee_items,
        "fee_names": {f.id: f.name for f in fee_items},
        "arrangements": arrangements,
        "preview": preview,
        "preview_month": next_month,
        "preview_total": sum((c.amount + sum(a.amount for a in c.adjustments) for c in preview), 0),
        "currency": currency,
        "current_language": get_current_language(),
        "permissions": PermissionChecker(user.role),
    }
    return templates.TemplateResponse("billing/learner_fees.html", context)


@router.get("/payment-arrangements", response_class=HTMLResponse)
async def payment_arrangements_page(
    request: Request,
    show: str = "open",
    db: AsyncSession = Depends(get_db),
):
    """Which families are paying in instalments, and whose arrangement
    broke? Open (active + broken) by default, or every arrangement."""
    redirect = _require_auth(request)
    if redirect:
        return redirect
    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    if get_current_user_role() not in (Role.SCHOOL_ADMIN.value, Role.SUPER_ADMIN.value):
        raise ForbiddenException("Access denied")

    from sqlalchemy import select as _select

    from app.models.student import Student

    tenant = await _get_tenant(db, request)
    show = "all" if show == "all" else "open"
    rows = await billing_plan_service.list_plans(
        db, statuses=None if show == "all" else ["ACTIVE", "BROKEN"])
    names = dict((await db.execute(
        _select(Student.id, Student.first_name + " " + Student.last_name).where(
            Student.tenant_id == get_tenant_id(),
            Student.id.in_({v.plan.student_id for v in rows}),
        )
    )).all()) if rows else {}
    order = {"BROKEN": 0, "ACTIVE": 1, "COMPLETED": 2, "CANCELLED": 3}
    rows.sort(key=lambda v: (order.get(v.status, 9),
                             v.next_instalment.due_date if v.next_instalment else date.max))
    context = {
        "request": request,
        "user": user,
        "rows": rows,
        "names": names,
        "show": show,
        "currency": await billing_currency_code(db, tenant),
        "current_language": get_current_language(),
        "permissions": PermissionChecker(user.role),
    }
    return templates.TemplateResponse("billing/payment_arrangements.html", context)


@router.get("/arrears", response_class=HTMLResponse)
async def arrears_report(
    request: Request,
    class_id: uuid.UUID | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Outstanding fees by age: which families owe, and for how long."""
    redirect = _require_auth(request)
    if redirect:
        return redirect

    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    if get_current_user_role() not in (Role.SCHOOL_ADMIN.value, Role.SUPER_ADMIN.value):
        raise ForbiddenException("Access denied")

    billing_service = get_billing_service()
    class_service = get_class_service()

    arrears_data = await billing_service.get_arrears_report(db, class_id=class_id)
    classes, _ = await class_service.get_classes(db, is_active=True, page_size=100, light=True)

    tenant = await _get_tenant(db, request)
    currency = await billing_currency_code(db, tenant)

    # Totals
    from decimal import Decimal
    totals = {
        "total_due": sum((d["total_due"] for d in arrears_data), Decimal("0")),
        "total_paid": sum((d["total_paid"] for d in arrears_data), Decimal("0")),
        "outstanding": sum((d["outstanding"] for d in arrears_data), Decimal("0")),
        "current": sum((d["current"] for d in arrears_data), Decimal("0")),
        "days_30": sum((d["days_30"] for d in arrears_data), Decimal("0")),
        "days_60": sum((d["days_60"] for d in arrears_data), Decimal("0")),
        "days_90": sum((d["days_90"] for d in arrears_data), Decimal("0")),
        "days_90_plus": sum((d["days_90_plus"] for d in arrears_data), Decimal("0")),
    }

    context = {
        "request": request,
        "user": user,
        "arrears_data": arrears_data,
        "classes": classes,
        "current_class_id": class_id,
        "currency": currency,
        "totals": totals,
        "current_language": get_current_language(),
        "permissions": PermissionChecker(user.role),
    }
    return templates.TemplateResponse("billing/arrears.html", context)


@router.get("/arrears/export/csv")
async def arrears_export_csv(
    request: Request,
    class_id: uuid.UUID | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Export "Outstanding fees by age" to CSV."""
    redirect = _require_auth(request)
    if redirect:
        return redirect

    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    if get_current_user_role() not in (Role.SCHOOL_ADMIN.value, Role.SUPER_ADMIN.value):
        raise ForbiddenException("Access denied")

    billing_service = get_billing_service()
    arrears_data = await billing_service.get_arrears_report(db, class_id=class_id)

    tenant = await _get_tenant(db, request)
    currency = await billing_currency_code(db, tenant)

    output = io.StringIO()
    writer = csv.writer(output)
    from app.services.terminology import term_for
    writer.writerow([
        term_for(tenant, "student", cap=True), term_for(tenant, "class", cap=True),
        "Fees billed", "Paid", "Outstanding", "Not yet due", "1-30 days overdue",
        "31-60 days overdue", "61-90 days overdue", "Over 90 days overdue",
    ])
    for d in arrears_data:
        s = d["student"]
        class_name = s.school_class.name if s and s.school_class else ""
        writer.writerow([
            f"{s.first_name} {s.last_name}" if s else "",
            class_name,
            f"{d['total_due']:.2f}",
            f"{d['total_paid']:.2f}",
            f"{d['outstanding']:.2f}",
            f"{d['current']:.2f}",
            f"{d['days_30']:.2f}",
            f"{d['days_60']:.2f}",
            f"{d['days_90']:.2f}",
            f"{d['days_90_plus']:.2f}",
        ])

    output.seek(0)
    today = date.today().isoformat()
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=outstanding_fees_by_age_{today}.csv"},
    )


@router.get("/invoices", response_class=HTMLResponse)
async def invoices_list(
    request: Request,
    class_id: str | None = None,
    status: str | None = None,
    page: int = Query(1, ge=1),
    db: AsyncSession = Depends(get_db),
):
    """Invoice list page.

    `class_id` is accepted as a string + parsed manually: the filter
    form submits "class_id=" (empty) when the admin has "All classes"
    selected, and FastAPI's UUID coercer used to 422 on that → scary
    error page. Parsing here keeps the page working with any value
    the filter form sends (empty, UUID, or junk → treated as no filter).
    """
    redirect = _require_auth(request)
    if redirect:
        return redirect

    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    if get_current_user_role() not in (Role.SCHOOL_ADMIN.value, Role.SUPER_ADMIN.value):
        raise ForbiddenException("Access denied")

    # Parse class_id defensively — empty or malformed → no filter.
    parsed_class_id: uuid.UUID | None = None
    if class_id:
        try:
            parsed_class_id = uuid.UUID(class_id)
        except (ValueError, TypeError):
            parsed_class_id = None

    # Likewise, status must be one of the known invoice statuses. An
    # unknown value drops to None (= all) rather than 422ing the page.
    ALLOWED_STATUSES = {"DRAFT", "SENT", "PARTIALLY_PAID", "PAID", "OVERDUE", "CANCELLED"}
    normalised_status = status if status in ALLOWED_STATUSES else None

    billing_service = get_billing_service()
    class_service = get_class_service()

    invoices, total = await billing_service.get_invoices(
        db, class_id=parsed_class_id, status=normalised_status, page=page, page_size=20,
        light=True,
    )
    classes, _ = await class_service.get_classes(db, is_active=True, page_size=100, light=True)
    total_pages = (total + 19) // 20

    tenant = await _get_tenant(db, request)
    currency = await billing_currency_code(db, tenant)

    context = {
        "request": request,
        "user": user,
        "invoices": invoices,
        "classes": classes,
        "current_class_id": parsed_class_id,
        "current_status": normalised_status,
        "page": page,
        "total_pages": total_pages,
        "total": total,
        "currency": currency,
        "current_language": get_current_language(),
        "permissions": PermissionChecker(user.role),
    }
    return templates.TemplateResponse("billing/invoices/list.html", context)


@router.get("/invoices/generate", response_class=HTMLResponse)
async def generate_invoices_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Batch invoice generation wizard."""
    redirect = _require_auth(request)
    if redirect:
        return redirect

    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    if get_current_user_role() not in (Role.SCHOOL_ADMIN.value, Role.SUPER_ADMIN.value):
        raise ForbiddenException("Access denied")

    billing_service = get_billing_service()
    class_service = get_class_service()

    fee_items, _ = await billing_service.get_fee_items(db, is_active=True, page_size=100)
    classes, _ = await class_service.get_classes(db, is_active=True, page_size=100, light=True)

    tenant = await _get_tenant(db, request)
    currency = await billing_currency_code(db, tenant)

    context = {
        "request": request,
        "user": user,
        "fee_items": fee_items,
        "classes": classes,
        "currency": currency,
        "whatsapp_on": bool(tenant and tenant.get_setting("features.whatsapp_enabled")),
        "current_language": get_current_language(),
        "permissions": PermissionChecker(user.role),
    }
    return templates.TemplateResponse("billing/invoices/generate.html", context)


@router.get("/invoices/{invoice_id}", response_class=HTMLResponse)
async def invoice_detail(
    request: Request,
    invoice_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Invoice detail page (admin: full view + record payment, parent: read-only)."""
    redirect = _require_auth(request)
    if redirect:
        return redirect

    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    role = get_current_user_role()
    billing_service = get_billing_service()

    # Parent access check
    if role == Role.PARENT.value:
        from app.utils.tenant_context import get_current_user_id
        parent_id = get_current_user_id()
        has_access = await billing_service.verify_parent_access(db, parent_id, invoice_id)
        if not has_access:
            raise ForbiddenException("Access denied")

    invoice = await billing_service.get_invoice(db, invoice_id, view=True, with_payments=False)

    tenant = await _get_tenant(db, request)
    currency = await billing_currency_code(db, tenant)

    from app.services import billing_credit_service as credit

    # What was matched to this invoice (a payment can be split over
    # several), and the credit notes that reduced it.
    matched = [r for r in await credit.allocations_for_invoice(db, invoice.id, with_relations=False)
               if r["payment"].reversed_at is None]

    context = {
        # The payment arrangement this invoice is on, if any (phase 6).
        "payment_plan": (await billing_plan_service.plan_for_invoice(db, invoice.id)
                         if invoice.status != "DRAFT" else None),
        "request": request,
        "user": user,
        "invoice": invoice,
        "matched": matched,
        "credit_notes": await credit.credit_notes_for_invoice(db, invoice.id),
        "currency": currency,
        "is_admin": role in (Role.SCHOOL_ADMIN.value, Role.SUPER_ADMIN.value),
        "current_language": get_current_language(),
        "permissions": PermissionChecker(user.role),
    }
    if role == Role.PARENT.value:
        today = date.today()
        status_mod, status_text = _plain_invoice_status(invoice, today)
        context.update({
            "how_to_pay": _how_to_pay(tenant),
            "plain_status": status_text,
            "plain_status_mod": status_mod,
            "days_overdue": (today - invoice.due_date).days
            if invoice.due_date and invoice.due_date < today and status_mod == "overdue" else 0,
            "payment_method_labels": _PAYMENT_METHOD_LABELS,
        })
        child_ctx = await get_parent_child_context(request, db, explicit=invoice.student_id)
        context.update(child_ctx)
        response = templates.TemplateResponse("billing/invoices/detail.html", context)
        remember_child(response, child_ctx)
        return response
    if context["is_admin"]:
        from app.services.billing_reminder_service import invoice_timeline

        context["messages_sent"] = await invoice_timeline(db, invoice)
        context["account_credit"] = max(await credit.learner_credit(db, invoice.student_id),
                                        credit.ZERO)
    return templates.TemplateResponse("billing/invoices/detail.html", context)


@router.get("/invoices/{invoice_id}/pdf")
async def invoice_pdf(
    request: Request,
    invoice_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Download an invoice as PDF (P-BILL-03).

    Same access path as the invoice detail page: parents go through
    ``verify_parent_access`` + the parent-scoped ``get_invoice`` (own
    children only, never drafts → 404). Teachers have no billing access.
    The PDF is the same one the invoice email attaches, built with the
    same parameters.
    """
    redirect = _require_auth(request)
    if redirect:
        return redirect

    role = get_current_user_role()
    if role not in (Role.PARENT.value, Role.SCHOOL_ADMIN.value, Role.SUPER_ADMIN.value):
        raise ForbiddenException("Access denied")

    billing_service = get_billing_service()
    if role == Role.PARENT.value:
        from app.utils.tenant_context import get_current_user_id
        if not await billing_service.verify_parent_access(db, get_current_user_id(), invoice_id):
            raise ForbiddenException("Access denied")
    invoice = await billing_service.get_invoice(db, invoice_id)

    filename, pdf_bytes = await invoice_document(db, invoice, await _get_tenant(db, request))
    await audit_pdf(
        db, request, document_type="invoice", document_id=invoice.id,
        filename=filename, student_id=invoice.student_id,
        extra={"invoice_number": invoice.invoice_number},
    )
    return pdf_response(pdf_bytes, filename)


@router.get("/students/{student_id}/statement/pdf")
async def student_statement_pdf(
    request: Request,
    student_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """A child's fees statement as a PDF.

    Access: SCHOOL_ADMIN / SUPER_ADMIN (any student on the tenant) and
    PARENT (own children only). Everything comes from the existing,
    viewer-scoped ``get_student_statement`` (parents: own child, drafts
    hidden; teachers: not found) and the scoped ``get_student`` — the
    same ledger and totals as "Show full statement" on the Fees page.
    """
    redirect = _require_auth(request)
    if redirect:
        return redirect
    role = get_current_user_role()
    if role not in (Role.PARENT.value, Role.SCHOOL_ADMIN.value, Role.SUPER_ADMIN.value):
        raise ForbiddenException("Access denied")

    filename, pdf_bytes, student, _data = await statement_pdf_document(db, student_id)
    await audit_pdf(
        db, request, document_type="fees_statement", document_id=student.id,
        filename=filename, student_id=student.id,
    )
    return pdf_response(pdf_bytes, filename)


async def statement_pdf_document(db: AsyncSession, student_id: uuid.UUID):
    """(filename, PDF bytes, student, the data drawn) for a child's fees
    statement: the viewer-scoped ``get_student_statement`` laid out by
    ``generate_statement_pdf``. The data is returned too so the financial
    scenario tests can compare it with WhatsApp and the portal."""
    billing_service = get_billing_service()
    statement = await billing_service.get_student_statement(db, student_id)
    student = await get_student_service().get_student(db, student_id)

    tenant = await _get_tenant(db)
    currency = await billing_currency_code(db, tenant)
    rows = []
    for e in statement.entries:
        if e.type == "INVOICE":
            what = f"Invoice {e.reference}"
        elif e.type == "PAYMENT":
            what = f"Payment ({payment_method_label((e.description or '').replace('Payment - ', ''))})"
        else:  # credit note, reversed payment, refund: already in school words
            what = e.description
        # Charged = invoices; Paid or credited = payments and credit notes,
        # with a reversed payment or a refund as a minus (the same lines as
        # billing/_statement_ledger.html).
        minus = e.type in ("REVERSAL", "REFUND")
        rows.append(StatementRow(
            date=e.date.strftime("%d %b %Y") if e.date else "",
            what=what,
            charged=money(e.debit, currency) if e.type == "INVOICE" and e.debit else "",
            paid=(f"-{money(e.debit, currency)}" if minus and e.debit
                  else money(e.credit, currency) if e.credit else ""),
            balance=balance_money(e.running_balance, currency),
        ))
    today = date.today()
    htp = _how_to_pay(tenant)
    # A payment arrangement in progress (phase 6) is mentioned in plain words.
    plans = (await billing_plan_service.plans_for_students(
        db, [student_id], statuses=["ACTIVE", "BROKEN"], tenant=tenant)).get(student_id, [])
    plan = next((v for v in plans if v.is_open), None)
    arrangement = None
    if plan is not None and plan.status == "ACTIVE":
        nxt = plan.next_instalment
        arrangement = (
            f"Agreed with the school: {money(plan.total, currency)} in {plan.count} "
            f"instalment{'s' if plan.count != 1 else ''}. Paid so far: {money(plan.paid, currency)}."
            + (f" Next instalment: {money(nxt.remaining, currency)} by "
               f"{nxt.due_date.strftime('%d %b %Y')}." if nxt else ""))
    elif plan is not None:
        arrangement = ("The payment arrangement ended because an instalment was not paid. "
                       "Please pay what is owed, or contact the school office.")
    data = dict(
        school=school_info(tenant),
        student_name=f"{student.first_name} {student.last_name}".strip(),
        class_name=student.school_class.name if student.school_class else None,
        as_at=today.strftime("%d %b %Y"),
        rows=rows,
        # Invoices, credit notes and what the family actually paid
        # (payments less reversals and refunds): charged - credited - paid
        # = balance.
        total_charged=money(statement.total_invoiced, currency),
        total_credited=money(statement.total_credited, currency) if statement.total_credited else None,
        total_paid=money(statement.total_paid, currency),
        balance=money(statement.balance, currency),
        balance_is_owed=statement.balance > 0,
        credit=money(-statement.balance, currency) if statement.balance < 0 else None,
        banking_details=htp["banking_details"],
        payment_instructions=htp["payment_instructions"],
        arrangement=arrangement,
    )
    pdf_bytes = await asyncio.to_thread(generate_statement_pdf, **data)
    filename = safe_pdf_filename(
        student.first_name, student.last_name, "Fees-Statement", today.isoformat(),
        default="fees-statement",
    )
    return filename, pdf_bytes, student, data


@router.get("/payments/{payment_id}/receipt/pdf")
async def payment_receipt_pdf(
    request: Request,
    payment_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """A receipt for one recorded payment, as a PDF.

    Access: SCHOOL_ADMIN / SUPER_ADMIN and PARENT. The payment row is
    looked up on this tenant only; authorisation is then the existing
    viewer-scoped ``get_invoice`` for the payment's invoice (parents: own
    children, never drafts → not found; teachers: not found). Figures
    are the stored payment + invoice values — nothing is recalculated.
    """
    redirect = _require_auth(request)
    if redirect:
        return redirect
    role = get_current_user_role()
    if role not in (Role.PARENT.value, Role.SCHOOL_ADMIN.value, Role.SUPER_ADMIN.value):
        raise ForbiddenException("Access denied")

    from sqlalchemy import select
    from app.exceptions import NotFoundException
    from app.models.billing import BillingPayment

    payment = (await db.execute(
        select(BillingPayment).where(
            BillingPayment.id == payment_id,
            BillingPayment.tenant_id == get_tenant_id(),
            BillingPayment.deleted_at.is_(None),
        )
    )).scalar_one_or_none()
    if payment is None:
        raise NotFoundException("Payment not found")
    from app.services.billing_service import _ensure_parent_owns_student

    # Parents: own children only (teachers: not found).
    await _ensure_parent_owns_student(db, payment.student_id)
    invoice = None
    if payment.invoice_id is not None:
        # Viewer-scoped: raises NotFound for another family's / a draft invoice.
        invoice = await get_billing_service().get_invoice(db, payment.invoice_id)
        if invoice.student_id != payment.student_id:
            raise NotFoundException("Payment not found")

    filename, pdf_bytes = await receipt_document(db, payment, invoice, await _get_tenant(db, request))
    await audit_pdf(
        db, request, document_type="payment_receipt", document_id=payment.id,
        filename=filename, student_id=payment.student_id,
        extra={"invoice_number": invoice.invoice_number if invoice else None},
    )
    return pdf_response(pdf_bytes, filename)


@router.get("/payments", response_class=HTMLResponse)
async def payments_list(
    request: Request,
    page: int = Query(1, ge=1),
    db: AsyncSession = Depends(get_db),
):
    """Payment list page."""
    redirect = _require_auth(request)
    if redirect:
        return redirect

    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    if get_current_user_role() not in (Role.SCHOOL_ADMIN.value, Role.SUPER_ADMIN.value):
        raise ForbiddenException("Access denied")

    from app.services import billing_credit_service as credit

    billing_service = get_billing_service()
    payments, total = await billing_service.get_payments(db, page=page, page_size=20)
    total_pages = (total + 19) // 20

    tenant = await _get_tenant(db, request)
    currency = await billing_currency_code(db, tenant)
    unmatched = await credit.unmatched_payments(db, with_relations=False) if page == 1 else []

    context = {
        "request": request,
        "user": user,
        "payments": payments,
        "unmatched": unmatched,
        "unmatched_total": sum((r["unmatched"] for r in unmatched), Decimal("0.00")),
        "page": page,
        "total_pages": total_pages,
        "total": total,
        "currency": currency,
        "current_language": get_current_language(),
        "permissions": PermissionChecker(user.role),
    }
    return templates.TemplateResponse("billing/payments/list.html", context)


@router.get("/payments/import", response_class=HTMLResponse)
async def payments_import_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Render the bulk payment upload page.

    Admins download the pre-populated template (every active student with
    their oldest open invoice + current balance), fill in the amounts for
    students being paid for, and upload it back here.
    """
    redirect = _require_auth(request)
    if redirect:
        return redirect

    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    if get_current_user_role() not in (Role.SCHOOL_ADMIN.value, Role.SUPER_ADMIN.value):
        raise ForbiddenException("Access denied")

    tenant = await _get_tenant(db, request)
    currency = await billing_currency_code(db, tenant)

    context = {
        "request": request,
        "user": user,
        "currency_code": currency,
        "current_language": get_current_language(),
        "permissions": PermissionChecker(user.role),
    }
    return templates.TemplateResponse("billing/payments/import.html", context)


# =========================================================================
# Parent Routes
# =========================================================================

@router.get("/statement", response_class=HTMLResponse)
async def statement_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Parent statement view with tabs per child."""
    redirect = _require_auth(request)
    if redirect:
        return redirect

    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    role = get_current_user_role()
    if role not in (Role.PARENT.value, Role.SCHOOL_ADMIN.value, Role.SUPER_ADMIN.value):
        raise ForbiddenException("Access denied")

    billing_service = get_billing_service()

    from app.utils.tenant_context import get_current_user_id
    user_id = get_current_user_id()

    tenant = await _get_tenant(db, request)
    currency = await billing_currency_code(db, tenant)

    context = {
        "request": request,
        "user": user,
        "currency": currency,
        "current_language": get_current_language(),
        "permissions": PermissionChecker(user.role),
        "children_fees": [],
        "family": None,
    }
    if role != Role.PARENT.value:
        # Staff use /billing; this page is the parent "Fees" view.
        return templates.TemplateResponse("billing/statement.html", context)

    # Parent "Fees" page (P-BILL-02) — presentation over existing data:
    # stored invoice balances/statuses, the existing statement entries
    # and the existing per-child balance figures. No new calculations.
    child_ctx = await get_parent_child_context(request, db)
    children = child_ctx.get("parent_children", [])
    # Per-child and family figures from the service's one balance
    # function (the same ones WhatsApp's fee_balance / family_balance use).
    family_balance = await billing_service.get_family_balance(
        db, user_id, student_ids=[c.id for c in children],
    )
    balances = {b.student_id: b for b in family_balance.children}
    today = date.today()

    child_ids = [c.id for c in children]
    invoices_by_child = await billing_service.get_parent_invoices_by_child(
        db, user_id, child_ids, per_child=200,
    )
    try:
        statements = await billing_service.get_student_statements(db, child_ids)
    except Exception:
        statements = {}
    # Payment arrangements in progress (phase 6): one query when there are none.
    plans_by_child = await billing_plan_service.plans_for_students(
        db, child_ids, statuses=["ACTIVE", "BROKEN"], tenant=tenant)

    children_fees = []
    for child in children:
        invoices = invoices_by_child.get(child.id, [])
        statement = statements.get(child.id)
        plan = next((v for v in plans_by_child.get(child.id, []) if v.is_open), None)
        # While the arrangement is active its invoices are paid by
        # instalment: shown as such, and only a missed instalment is overdue.
        on_plan = ({c.invoice_id for c in plan.covered}
                   if plan is not None and plan.status == "ACTIVE" else set())
        to_pay, paid = [], []
        overdue_amount = 0
        for inv in invoices:
            mod, text = _plain_invoice_status(inv, today)
            row = {"invoice": inv, "status_mod": mod, "status_text": text}
            if mod != "paid" and mod != "info" and inv.id in on_plan:
                row.update(status_mod="due", status_text="Paying in instalments", on_plan=True)
                mod = "due"
            if mod == "paid":
                paid.append(row)
            elif mod != "info":
                to_pay.append(row)
                if mod == "overdue":
                    overdue_amount += inv.balance or 0
        if on_plan:
            overdue_amount += sum((i.remaining for i in plan.overdue), 0)
        to_pay.sort(key=lambda r: (r["invoice"].due_date or today))
        payments = [
            e for e in (statement.entries if statement else []) if e.type == "PAYMENT"
        ]
        payments.sort(key=lambda e: e.date, reverse=True)
        # A reversed payment (bounced cheque) keeps its line and gets a
        # "reversed" line of its own; the history marks it.
        reversed_ids = {
            e.entity_id for e in (statement.entries if statement else []) if e.type == "REVERSAL"
        }
        bal = balances.get(child.id)
        children_fees.append({
            "child": child,
            "balance": bal.balance if bal else 0,
            "total_invoiced": bal.total_invoiced if bal else 0,
            "total_paid": bal.total_paid if bal else 0,
            "to_pay": to_pay,
            "paid": paid,
            "overdue_amount": overdue_amount,
            "payments": payments,
            "reversed_ids": reversed_ids,
            "total_credited": bal.total_credited if bal else 0,
            "statement": statement,
            "plan": plan,
        })

    # Which child to open: ?child_id → remembered child → the child with
    # the largest overdue amount → first child.
    selected = child_ctx.get("selected_child")
    requested = requested_child_id(request) or request.cookies.get(SELECTED_CHILD_COOKIE)
    if children_fees and not is_own_child(child_ctx, requested):
        worst = max(children_fees, key=lambda cf: cf["overdue_amount"])
        if worst["overdue_amount"] > 0:
            selected = worst["child"]
    child_ctx = {**child_ctx, "selected_child": selected,
                 "selected_child_id": selected.id if selected else None}

    context.update({
        **child_ctx,
        "children_fees": children_fees,
        "selected_fees": next((cf for cf in children_fees if selected and cf["child"].id == selected.id), None),
        "family": {
            "outstanding": family_balance.total_to_pay,
            "owing_children": family_balance.owing_children,
            "overdue": sum((cf["overdue_amount"] for cf in children_fees), 0),
        },
        "next_payment_due": next_payment_due(children_fees, today),
        "how_to_pay": _how_to_pay(tenant),
        "payment_method_labels": _PAYMENT_METHOD_LABELS,
    })
    # "Questions about fees?" → the WhatsApp assistant, when the school has it.
    from app.services.parent_assistant import whatsapp_assistant_invite
    context["wa_assistant"] = await whatsapp_assistant_invite(db, user)
    response = templates.TemplateResponse("billing/statement.html", context)
    remember_child(response, child_ctx)
    return response
