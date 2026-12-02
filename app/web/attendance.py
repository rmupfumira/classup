"""Attendance web routes for HTML pages."""

import asyncio
import uuid
from datetime import date

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.exceptions import ForbiddenException
from app.models.user import Role, User
from app.services.attendance_service import get_attendance_service
from app.services.auth_service import get_auth_service
from app.services.class_service import get_class_service
from app.services.student_service import get_student_service
from app.templates_config import templates
from app.utils.permissions import PermissionChecker
from app.utils.tenant_context import (
    get_current_language,
    get_current_user_id_or_none,
)
from app.web.helpers import get_teacher_class_context
from app.web._parent_context import (
    get_parent_child_context,
    remember_child,
    require_login,
)

router = APIRouter(prefix="/attendance")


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
    """Check authentication; redirect to login keeping ``?next=``."""
    return require_login(request)


async def _period_range(db: AsyncSession, period: str, today: date) -> tuple[date, date, str]:
    """(date_from, date_to, label) for a preset period (P-ATT-02).

    "term" uses the school calendar's current (or most recent) term when
    the jurisdiction calendar has one, else the calendar quarter.
    """
    from datetime import timedelta
    if period == "week":
        return today - timedelta(days=today.weekday()), today, "This week"
    if period == "year":
        return date(today.year, 1, 1), today, f"This year ({today.year})"
    if period == "30d":
        return today - timedelta(days=30), today, "Last 30 days"
    # term (default) — same range as the parent dashboard's concern card.
    from app.models import Tenant
    from app.services.attendance_service import term_range
    from app.utils.tenant_context import get_tenant_id
    try:
        tenant = await db.get(Tenant, get_tenant_id())
    except Exception:
        tenant = None
    return await term_range(db, tenant, today)


async def _resolve_period(
    request: Request,
    db: AsyncSession,
    date_from: date | None,
    date_to: date | None,
    is_parent: bool,
) -> tuple[str | None, date | None, date | None, str | None]:
    """(period, date_from, date_to, label) for the student history page
    and its PDF — one place so the PDF always matches the page.

    Period presets (P-ATT-02). Parents default to "This term"; staff
    keep the previous default (last 30 days) unless they pick one.
    """
    period = request.query_params.get("period")
    if period not in ("week", "term", "year", "30d", "custom"):
        period = None
    if date_from or date_to:
        period = "custom"
    elif period is None and is_parent:
        period = "term"
    period_label = None
    if period and period != "custom":
        date_from, date_to, period_label = await _period_range(db, period, date.today())
    elif period == "custom":
        period_label = "Custom dates"
    return period, date_from, date_to, period_label


async def _load_student_for_attendance(db: AsyncSession, user: User, student_id: uuid.UUID):
    """The student, through the viewer-scoped ``get_student`` (teachers:
    own classes; parents: own children) plus the page's explicit checks."""
    student = await get_student_service().get_student(db, student_id)
    if user.role == Role.PARENT.value:
        parent_ids = [ps.parent_id for ps in student.parent_students]
        if user.id not in parent_ids:
            raise ForbiddenException("You can only view your own children's attendance")
    elif not PermissionChecker(user.role).can_view_attendance():
        raise ForbiddenException("You don't have permission to view attendance")
    return student


@router.get("/my-child")
async def my_child_attendance(request: Request, db: AsyncSession = Depends(get_db)):
    """Parent entry point (tab bar / sidebar): the selected child's history.

    The child comes from the validated selected_child_id cookie; staff are
    sent to the normal attendance page.
    """
    redirect = _require_auth(request)
    if redirect:
        return redirect
    ctx = await get_parent_child_context(request, db)
    child = ctx.get("selected_child")
    if child is None:
        return RedirectResponse(url="/attendance" if not ctx else "/dashboard", status_code=302)
    return RedirectResponse(url=f"/attendance/student/{child.id}", status_code=302)


@router.get("", response_class=HTMLResponse)
async def attendance_daily(
    request: Request,
    class_id: uuid.UUID | None = None,
    target_date: date | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Render the daily attendance page.

    This is the main attendance-taking view for teachers.
    Shows all students in a class with toggle buttons for each status.
    """
    redirect = _require_auth(request)
    if redirect:
        return redirect

    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    permissions = PermissionChecker(user.role)

    if not permissions.can_record_attendance():
        raise ForbiddenException("You don't have permission to record attendance")

    class_service = get_class_service()
    attendance_service = get_attendance_service()

    # Get teacher class context for navbar
    class_ctx = {}
    if user.role == Role.TEACHER.value:
        class_ctx = await get_teacher_class_context(request, db)

    # Get teacher's classes (the class context already loaded them)
    if user.role == Role.TEACHER.value:
        classes = (
            list(class_ctx["teacher_classes"]) if class_ctx
            else await class_service.get_my_classes(db)
        )
    else:
        classes, _ = await class_service.get_classes(
            db, is_active=True, page_size=100, light=True,
        )

    # Default to the school's today (tenant timezone, N-12).
    from app.models import Tenant
    from app.utils.tenant_context import get_tenant_id
    from app.utils.tenant_dates import tenant_today
    tenant = await db.get(Tenant, get_tenant_id())
    school_today = tenant_today(tenant)
    if not target_date:
        target_date = school_today

    # Attendance is taken by the class teacher, so a teacher only gets
    # classes they're class teacher of; subject-only classes get a friendly
    # state instead of a 404.
    not_class_teacher = False
    if user.role == Role.TEACHER.value:
        general_ids = class_ctx.get("general_class_ids") or set()
        subject_only = [c for c in classes if c.id not in general_ids]
        classes = [c for c in classes if c.id in general_ids]
        if class_id and class_id not in general_ids:
            not_class_teacher = True
        elif not class_id and not classes and subject_only:
            not_class_teacher = True
        if not_class_teacher:
            class_id = None

    # If no class selected, default to selected class from cookie (for teachers) or first class
    if not class_id and not not_class_teacher:
        selected = class_ctx.get("selected_class")
        if selected and any(c.id == selected.id for c in classes):
            class_id = selected.id
        elif classes:
            class_id = classes[0].id

    # Safety net (like /billing overdue, /events reminders): parent
    # notifications a lost kick or a restart left in the outbox go out.
    # Queued, throttled per school; adds no query to this page.
    from app.services.notification_outbox_service import page_load_safety_net

    await page_load_safety_net(get_tenant_id())

    # Get attendance data for the selected class and date
    attendance_data = None
    if class_id:
        attendance_data = await attendance_service.get_class_attendance_for_date(
            db, class_id, target_date
        )

    # Weekend attendance is driven by school_type — boarding / weekly-
    # boarding / mixed schools can mark Saturdays (and Sundays for full
    # boarders). Pure DAY schools block weekends. Previously the client
    # JS blocked weekends unconditionally regardless of this setting,
    # which was a hard bug for any boarding school. 2026-11-18 tuning.
    school_type = (
        (tenant.settings if tenant else {}).get("school_type", "DAY")
        if tenant else "DAY"
    )
    weekends_allowed = school_type in ("BOARDING", "WEEKLY_BOARDING", "MIXED")

    # On a weekend, can anyone in this class actually be marked? Uses the
    # same per-student residence rule the save applies, so a MIXED school's
    # all-day-scholar class gets the notice up front instead of every row
    # failing on Save.
    weekend_blocked = False
    if class_id and target_date.weekday() >= 5:
        from sqlalchemy import select as _select
        from sqlalchemy.orm import lazyload as _lazyload
        from app.models import Student
        # Own columns only (effective_residence reads no relationships):
        # the eager graph cost 5 extra queries on every weekend load.
        students = (await db.execute(
            _select(Student).options(_lazyload("*")).where(
                Student.tenant_id == get_tenant_id(),
                Student.class_id == class_id,
                Student.deleted_at.is_(None),
            )
        )).scalars().all()
        svc_school_type = tenant.school_type if tenant else None
        sunday = target_date.weekday() == 6

        def _markable(s) -> bool:
            res = (s.effective_residence(svc_school_type) or "DAY").upper()
            return res == "FULL_BOARDER" or (res == "WEEKLY_BOARDER" and sunday)

        weekend_blocked = bool(students) and not any(_markable(s) for s in students)

    context = {
        "weekend_blocked": weekend_blocked,
        "request": request,
        "user": user,
        "classes": classes,
        "current_class_id": class_id,
        "target_date": target_date,
        "today": school_today,
        "attendance_data": attendance_data,
        "not_class_teacher": not_class_teacher,
        "weekends_allowed": weekends_allowed,
        "current_language": get_current_language(),
        "permissions": permissions,
    }
    context.update(class_ctx)
    return templates.TemplateResponse("attendance/daily.html", context)


@router.get("/history", response_class=HTMLResponse)
async def attendance_history(
    request: Request,
    class_id: uuid.UUID | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    page: int = Query(1, ge=1),
    db: AsyncSession = Depends(get_db),
):
    """Render the attendance history page.

    Shows historical attendance records with filtering options.
    """
    redirect = _require_auth(request)
    if redirect:
        return redirect

    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    permissions = PermissionChecker(user.role)

    if not permissions.can_view_attendance():
        raise ForbiddenException("You don't have permission to view attendance")

    class_service = get_class_service()
    attendance_service = get_attendance_service()

    # Get classes for filter dropdown (teachers: classes they're class
    # teacher of). The filter reads only id / name, and the teacher's
    # class context is loaded once and reused for the navbar below.
    teacher_ctx: dict = {}
    if user.role == Role.TEACHER.value:
        teacher_ctx = await get_teacher_class_context(request, db)
        general_ids = teacher_ctx.get("general_class_ids") or set()
        classes = [c for c in (teacher_ctx.get("teacher_classes") or []) if c.id in general_ids]
    else:
        classes, _ = await class_service.get_classes(
            db, is_active=True, page_size=100, light=True,
        )

    # Get attendance records
    records, total = await attendance_service.get_attendance_records(
        db,
        class_id=class_id,
        date_from=date_from,
        date_to=date_to,
        page=page,
        page_size=20,
    )

    total_pages = (total + 19) // 20

    # Get stats for the period
    stats = await attendance_service.get_attendance_stats(
        db,
        class_id=class_id,
        date_from=date_from,
        date_to=date_to,
    )

    context = {
        "request": request,
        "user": user,
        "classes": classes,
        "records": records,
        "stats": stats,
        "current_class_id": class_id,
        "date_from": date_from,
        "date_to": date_to,
        "page": page,
        "total_pages": total_pages,
        "total": total,
        "current_language": get_current_language(),
        "permissions": permissions,
    }
    context.update(teacher_ctx)
    return templates.TemplateResponse("attendance/history.html", context)


@router.get("/student/{student_id}", response_class=HTMLResponse)
async def student_attendance_history(
    request: Request,
    student_id: uuid.UUID,
    date_from: date | None = None,
    date_to: date | None = None,
    page: int = Query(1, ge=1),
    db: AsyncSession = Depends(get_db),
):
    """Render attendance history for a specific student.

    Parents can view their own children's attendance.
    Teachers/admins can view any student in their scope.
    """
    redirect = _require_auth(request)
    if redirect:
        return redirect

    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    permissions = PermissionChecker(user.role)

    attendance_service = get_attendance_service()

    student = await _load_student_for_attendance(db, user, student_id)

    is_parent = user.role == Role.PARENT.value
    period, date_from, date_to, period_label = await _resolve_period(
        request, db, date_from, date_to, is_parent,
    )

    # Parents get every day in the period on one page so the
    # "Needs a look" list (exceptions first) is complete.
    page_size = 400 if is_parent else 30
    records, total, summary = await attendance_service.get_student_attendance_history(
        db,
        student_id=student_id,
        date_from=date_from,
        date_to=date_to,
        page=1 if is_parent else page,
        page_size=page_size,
    )

    total_pages = (total + page_size - 1) // page_size
    exceptions = [r for r in records if r.status != "PRESENT"] if is_parent else []

    context = {
        "request": request,
        "user": user,
        "student": student,
        "records": records,
        "summary": summary,
        "date_from": date_from,
        "date_to": date_to,
        "page": page,
        "total_pages": total_pages,
        "total": total,
        "period": period,
        "period_label": period_label,
        "exceptions": exceptions,
        "current_language": get_current_language(),
        "permissions": permissions,
    }
    if user.role == Role.TEACHER.value:
        context.update(await get_teacher_class_context(request, db))
    if is_parent:
        from datetime import timedelta
        child_ctx = await get_parent_child_context(request, db, explicit=student_id)
        context.update(child_ctx)
        # The shared absence modal (N-04) needs today + timedelta; "today"
        # is the school's date (N-12). P-ATT-03: the "Reported by you" card.
        from app.models import Tenant
        from app.services.absence_service import get_absence_service
        from app.utils.tenant_context import get_tenant_id
        from app.utils.tenant_dates import tenant_today
        tenant = await db.get(Tenant, get_tenant_id())
        school_today = tenant_today(tenant)
        absence_reports = await get_absence_service().parent_page_reports(
            db, tenant, student_id, user.id, school_today,
        )
        context.update(today=school_today, timedelta=timedelta,
                       absence_reports=absence_reports)
        response = templates.TemplateResponse("attendance/student_history.html", context)
        remember_child(response, child_ctx)
        return response
    return templates.TemplateResponse("attendance/student_history.html", context)


@router.get("/student/{student_id}/pdf")
async def student_attendance_pdf(
    request: Request,
    student_id: uuid.UUID,
    date_from: date | None = None,
    date_to: date | None = None,
    db: AsyncSession = Depends(get_db),
):
    """A child's attendance summary for a period, as a PDF.

    Same access as /attendance/student/{id}: the student loads through
    the viewer-scoped ``get_student`` (teacher outside the class → not
    found), parents must be linked to the child, and the summary + days
    come from ``get_student_attendance_history`` for the same period the
    page shows (``?period=`` or ``?date_from=&date_to=``).
    """
    redirect = _require_auth(request)
    if redirect:
        return redirect

    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    student = await _load_student_for_attendance(db, user, student_id)
    is_parent = user.role == Role.PARENT.value
    period, date_from, date_to, period_label = await _resolve_period(
        request, db, date_from, date_to, is_parent,
    )
    records, _total, summary = await get_attendance_service().get_student_attendance_history(
        db, student_id=student_id, date_from=date_from, date_to=date_to,
        page=1, page_size=5000,
    )
    # The service defaults an open range to the last 30 days — mirror
    # that in the label/date line so the PDF says what it contains.
    from datetime import timedelta
    shown_to = date_to or date.today()
    shown_from = date_from or (date.today() - timedelta(days=30))
    label = period_label or "Last 30 days"

    from app.models import Tenant
    from app.models.absence_report import reason_label
    from app.services.document_pdf import (
        AttendanceDay,
        AttendanceTotals,
        generate_attendance_pdf,
        school_info,
    )
    from app.services.pdf_share import audit_pdf, pdf_response, safe_pdf_filename
    from app.utils.tenant_context import get_tenant_id

    tenant = await db.get(Tenant, get_tenant_id())
    days = [
        AttendanceDay(
            date=r.date.strftime("%d %b %Y"),
            weekday=r.date.strftime("%A"),
            status=r.status,
            arrived=r.check_in_time.strftime("%H:%M") if r.check_in_time else "",
            # Register notes are staff-only (Q-N05); parents get their own
            # reported reason instead.
            note=(
                (f"Reported: {reason_label(r.parent_reason)}" if r.parent_reason else "")
                if is_parent else (r.notes or "")
            ),
        )
        for r in records
    ]
    pdf_bytes = await asyncio.to_thread(
        generate_attendance_pdf,
        school=school_info(tenant),
        student_name=f"{student.first_name} {student.last_name}".strip(),
        class_name=student.school_class.name if student.school_class else None,
        period_label=label,
        date_range=f"{shown_from.strftime('%d %b %Y')} - {shown_to.strftime('%d %b %Y')}",
        totals=AttendanceTotals(
            total_days=summary.total_days,
            present_days=summary.present_days,
            late_days=summary.late_days,
            absent_days=summary.absent_days,
            excused_days=summary.excused_days,
            attendance_rate=summary.attendance_rate,
        ),
        days=days,
    )
    # "Term 3 (this term)" → "Term-3-2026"; every other range uses dates.
    if period == "term" and period_label and period_label != "This term":
        when = f"{period_label.replace('(this term)', '').strip()} {shown_to.year}"
    else:
        when = f"{shown_from.isoformat()} to {shown_to.isoformat()}"
    filename = safe_pdf_filename(
        student.first_name, student.last_name, "Attendance", when, default="attendance",
    )
    await audit_pdf(
        db, request, document_type="attendance_summary", document_id=student.id,
        filename=filename, student_id=student.id,
        extra={"date_from": shown_from.isoformat(), "date_to": shown_to.isoformat()},
    )
    return pdf_response(pdf_bytes, filename)
