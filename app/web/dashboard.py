"""Dashboard web routes."""

import logging
from datetime import date, timedelta

logger = logging.getLogger(__name__)

from fastapi import APIRouter, BackgroundTasks, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import lazyload

from app.database import get_db
from app.exceptions import ConflictException
from app.services.auth_service import get_auth_service
from app.services.attendance_service import get_attendance_service
from app.services.report_service import get_report_service
from app.services.academic_service import get_academic_service
from app.services.announcement_service import get_announcement_service
from app.services.notification_service import get_notification_service
from app.templates_config import templates
from app.utils.tenant_context import (
    get_current_language,
    get_current_user_id,
    get_current_user_id_or_none,
    get_current_user_role,
    get_tenant_id,
)
from app.utils.current_tenant import current_tenant
from app.web.helpers import get_teacher_class_context
from app.web._parent_context import (
    get_parent_child_context,
    load_parent_children,
    pick_child,
    remember_child,
    require_login,
    safe_next_path,
    SELECTED_CHILD_COOKIE,
)

router = APIRouter()


@router.get("/dashboard/select-child")
async def select_child(
    request: Request,
    child_id: str | None = None,
    next: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Persist the parent's child selection and go back to ``next``.

    Used by the shared child switcher + mobile drawer so switching a
    child keeps the parent on the same page (Fees stays Fees). The id is
    validated against the parent's own children; anything else falls
    back to the first own child. If ``next`` contains the previously
    selected child's id (e.g. /attendance/student/<id>) it is swapped
    for the new one.
    """
    redirect = require_login(request)
    if redirect:
        return redirect
    target = safe_next_path(next)
    if get_current_user_role() != "PARENT":
        return RedirectResponse(url=target, status_code=302)

    children = await load_parent_children(db, get_current_user_id())
    chosen = pick_child(children, child_id)
    if chosen is not None:
        for c in children:
            if c.id != chosen.id and str(c.id) in target:
                target = target.replace(str(c.id), str(chosen.id))
        # Point any ?child_id / ?student_id at the new child too.
        from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
        parts = urlsplit(target)
        query = [
            (k, str(chosen.id) if k in ("child_id", "student_id") else v)
            for k, v in parse_qsl(parts.query)
        ]
        target = urlunsplit(("", "", parts.path, urlencode(query), parts.fragment))
    response = RedirectResponse(url=target or "/dashboard", status_code=302)
    remember_child(response, {"selected_child": chosen})
    return response


async def _get_school_admin_dashboard_data(db: AsyncSession):
    """Fetch all data needed for school admin dashboard."""
    from app.models.student import Student
    from app.models.attendance import AttendanceRecord
    from app.models.school_class import SchoolClass

    tenant_id = get_tenant_id()
    today = date.today()

    # Get total students count
    student_count_query = select(func.count()).select_from(
        select(Student).where(
            Student.tenant_id == tenant_id,
            Student.deleted_at.is_(None),
            Student.is_active == True,
        ).subquery()
    )
    total_students = (await db.execute(student_count_query)).scalar() or 0

    # Get today's attendance stats
    present_today = 0
    absent_today = 0

    if total_students > 0:
        # Count present (PRESENT or LATE)
        present_query = select(func.count()).select_from(
            select(AttendanceRecord).where(
                AttendanceRecord.tenant_id == tenant_id,
                AttendanceRecord.date == today,
                AttendanceRecord.status.in_(["PRESENT", "LATE"]),
            ).subquery()
        )
        present_today = (await db.execute(present_query)).scalar() or 0

        # Count absent
        absent_query = select(func.count()).select_from(
            select(AttendanceRecord).where(
                AttendanceRecord.tenant_id == tenant_id,
                AttendanceRecord.date == today,
                AttendanceRecord.status == "ABSENT",
            ).subquery()
        )
        absent_today = (await db.execute(absent_query)).scalar() or 0

    # Get classes with student counts and attendance in batch (2 queries instead of 2N)
    from sqlalchemy import outerjoin, literal_column
    from app.models.school_class import SchoolClass as SC

    classes_q = (
        select(SC)
        .where(SC.tenant_id == tenant_id, SC.deleted_at.is_(None), SC.is_active == True)
        .order_by(SC.name)
        # Only class columns are read; skip teachers / grade level graphs.
        .options(lazyload("*"))
    )
    classes = list((await db.execute(classes_q)).scalars().all())
    class_ids = [c.id for c in classes]

    # Batch: student counts per class
    student_counts_map = {}
    if class_ids:
        sc_q = (
            select(Student.class_id, func.count(Student.id))
            .where(
                Student.tenant_id == tenant_id,
                Student.deleted_at.is_(None),
                Student.is_active == True,
                Student.class_id.in_(class_ids),
            )
            .group_by(Student.class_id)
        )
        for row in (await db.execute(sc_q)).all():
            student_counts_map[row[0]] = row[1]

    # Batch: present counts per class today
    present_counts_map = {}
    if class_ids:
        pc_q = (
            select(AttendanceRecord.class_id, func.count(AttendanceRecord.id))
            .where(
                AttendanceRecord.tenant_id == tenant_id,
                AttendanceRecord.date == today,
                AttendanceRecord.status.in_(["PRESENT", "LATE"]),
                AttendanceRecord.class_id.in_(class_ids),
            )
            .group_by(AttendanceRecord.class_id)
        )
        for row in (await db.execute(pc_q)).all():
            present_counts_map[row[0]] = row[1]

    class_attendance = []
    for school_class in classes:
        class_attendance.append({
            "name": school_class.name,
            "age_group": school_class.age_group or school_class.grade_level or "",
            "present": present_counts_map.get(school_class.id, 0),
            "total": student_counts_map.get(school_class.id, 0),
        })

    # Get active announcements for admin (all classes)
    active_announcements = []
    try:
        user_id = get_current_user_id()
        all_class_ids = [c.id for c in classes]
        announcement_service = get_announcement_service()
        active_announcements = await announcement_service.get_active_announcements(
            db, user_id, all_class_ids,
        )
    except Exception:
        pass

    return {
        "total_students": total_students,
        "present_today": present_today,
        "absent_today": absent_today,
        "pending_reports": 0,  # TODO: implement pending reports count
        "class_attendance": class_attendance,
        "active_announcements": active_announcements,
    }


async def _get_parent_dashboard_data(db: AsyncSession, user_id, request: Request):
    """Fetch parent dashboard data using the three-section aggregator.

    Replaces the per-child dump-everything view with ranked
    needs-attention / this-week / quick-action buckets. The parent
    picks a selected child via `?child_id=` on the URL; without one we
    default to the first child alphabetically (handled inside the
    aggregator).
    """
    from app.services.parent_dashboard_service import build_parent_dashboard

    tenant_id = get_tenant_id()

    # Which child is selected: ?child_id → selected_child_id cookie →
    # first child, each validated against the parent's own links.
    child_ctx = await get_parent_child_context(request, db)
    selected_child_id = child_ctx.get("selected_child_id")

    dashboard = await build_parent_dashboard(
        db, user_id, tenant_id, selected_child_id,
    )
    # The school's date (N-12) — the absence modal's Today / Tomorrow.
    # The tenant is already in the session, so this is no extra query.
    from app.models import Tenant
    from app.utils.tenant_dates import tenant_today
    tenant = await db.get(Tenant, tenant_id)
    today = tenant_today(tenant)

    return {
        "parent_dashboard": dashboard,
        "today": today,
        "school_year": await _school_year_card(db, tenant, dashboard),
        **child_ctx,
    }


RECENT_PLAN_CHANGE_DAYS = 7


async def _first_time_setup_complete(db: AsyncSession) -> bool:
    """True the first time only: records on the school that the "setup
    complete" banner has been shown."""
    from sqlalchemy.orm.attributes import flag_modified

    from app.models import Tenant

    tenant = await db.get(Tenant, get_tenant_id())
    if tenant is None:
        return False
    settings = dict(tenant.settings or {})
    if settings.get("setup_complete_shown_at"):
        return False
    settings["setup_complete_shown_at"] = date.today().isoformat()
    tenant.settings = settings
    flag_modified(tenant, "settings")
    await db.commit()
    return True


async def _school_year_card(db: AsyncSession, tenant, dashboard) -> dict | None:
    """Term or holidays, when school opens, and the selected child's next
    fee payment. Fails soft: the dashboard never breaks over it."""
    from app.services import school_year_view as syv

    try:
        view = await syv.load_view(db, tenant)
    except Exception:
        logger.exception("school year view failed")
        return None
    if view is None:
        return None
    card = {"view": view, "summary": syv.summarise(view), "fees": None}

    child = dashboard.selected_child
    features = ((tenant.settings if tenant else None) or {}).get("features") or {}
    if child is None or not features.get("billing"):
        return card
    try:
        from app.services import parent_fee_answers
        from app.web._parent_context import money

        nxt = await parent_fee_answers.next_payment(db, child.id)
    except Exception:
        logger.exception("school year card: fees lookup failed")
        return card
    if not nxt.has_activity:
        return card
    if nxt.due_date:
        text = (f"Next payment: {money(nxt.due_amount, nxt.currency)} "
                f"due {syv.fmt_date(nxt.due_date, view.today)}")
    elif nxt.balance > 0:
        text = f"Fees: {money(nxt.balance, nxt.currency)} outstanding"
    elif nxt.balance < 0:
        text = f"Fees: paid up ({money(-nxt.balance, nxt.currency)} in credit)"
    else:
        text = "Fees: all paid up"
    card["fees"] = {"text": text, "url": f"/billing/statement?child_id={child.id}",
                    "child": child.first_name}
    return card


async def _get_teacher_dashboard_data(db: AsyncSession, user_id, selected_class=None):
    """Fetch all data needed for teacher dashboard.

    If selected_class is provided, shows data for that class only.
    """
    attendance_service = get_attendance_service()
    report_service = get_report_service()
    notification_service = get_notification_service()

    today = date.today()

    # Build class info for the selected class
    class_info = None
    total_students = 0
    total_present = 0
    total_absent = 0
    attendance_taken = False

    if selected_class:
        class_info = {
            "id": str(selected_class.id),
            "name": selected_class.name,
            "grade_level": selected_class.grade_level or selected_class.age_group or "",
            "student_count": 0,
            "present": 0,
            "absent": 0,
            "late": 0,
            "excused": 0,
            "attendance_taken": False,
            "attendance_rate": 0,
        }

        try:
            att_data = await attendance_service.get_class_attendance_for_date(
                db, selected_class.id, today,
            )
            stats = att_data.get("stats", {})
            class_info["student_count"] = stats.get("total_students", 0)
            class_info["present"] = stats.get("present_count", 0)
            class_info["absent"] = stats.get("absent_count", 0)
            class_info["late"] = stats.get("late_count", 0)
            class_info["excused"] = stats.get("excused_count", 0)
            class_info["attendance_rate"] = stats.get("attendance_rate", 0)
            recorded = class_info["present"] + class_info["absent"] + class_info["late"] + class_info["excused"]
            class_info["attendance_taken"] = recorded > 0

            total_students = class_info["student_count"]
            total_present = class_info["present"]
            total_absent = class_info["absent"]
            attendance_taken = class_info["attendance_taken"]
        except Exception:
            pass

    # Get draft reports for the selected class only
    draft_reports = []
    total_drafts = 0
    if selected_class:
        try:
            reports, count = await report_service.get_reports(
                db, class_id=selected_class.id, status="DRAFT", page=1, page_size=5,
            )
            total_drafts = count
            draft_reports = list(reports)
        except Exception:
            pass

    # Get unread notification count
    unread_count = 0
    try:
        unread_count = await notification_service.get_unread_count(db, user_id)
    except Exception:
        pass

    # Time-of-day greeting
    from datetime import datetime
    hour = datetime.now().hour
    if hour < 12:
        greeting = "Good morning"
    elif hour < 17:
        greeting = "Good afternoon"
    else:
        greeting = "Good evening"

    # Get active announcements for teacher's classes
    active_announcements = []
    try:
        announcement_service = get_announcement_service()
        teacher_class_ids = await announcement_service._get_teacher_class_ids(db, user_id)
        active_announcements = await announcement_service.get_active_announcements(
            db, user_id, teacher_class_ids,
        )
    except Exception:
        pass

    return {
        "greeting": greeting,
        "today": today,
        "current_class": class_info,
        "total_students": total_students,
        "total_present": total_present,
        "total_absent": total_absent,
        "attendance_taken": attendance_taken,
        "draft_reports": draft_reports,
        "total_drafts": total_drafts,
        "unread_notifications": unread_count,
        "has_classes": selected_class is not None,
        "active_announcements": active_announcements,
    }


def _is_prefetch(request: Request) -> bool:
    """A speculative load (link prefetch / prerender), not a real visit."""
    purpose = (request.headers.get("sec-purpose", "") + " "
               + request.headers.get("purpose", "")).lower()
    return "prefetch" in purpose or "prerender" in purpose


@router.get("/dashboard", response_class=HTMLResponse)
async def dashboard(
    request: Request,
    background: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    """Render the role-based dashboard."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        # Clear any invalid cookie and redirect to login
        response = RedirectResponse(url="/login", status_code=302)
        response.delete_cookie("access_token")
        return response

    # Get current user
    auth_service = get_auth_service()
    user = await auth_service.get_current_user(db, user_id)

    role = get_current_user_role()

    # Redirect super admin to their dedicated dashboard
    if role == "SUPER_ADMIN":
        return RedirectResponse(url="/admin", status_code=302)

    # Attach the school record the middleware already loaded: the reads of
    # it below (year end, class picker, term dates, contact card) are then
    # answered from the session instead of the database.
    await current_tenant(request, db)

    # Select template based on role
    template_map = {
        "SCHOOL_ADMIN": "dashboard/school_admin.html",
        "TEACHER": "dashboard/teacher.html",
        "PARENT": "dashboard/parent.html",
    }

    template_name = template_map.get(role, "dashboard/teacher.html")

    # Build context
    context = {
        "request": request,
        "user": user,
        "current_language": get_current_language(),
        "timedelta": timedelta,  # Make timedelta available in templates
    }

    # Add school admin-specific data (setup status + stats)
    if role == "SCHOOL_ADMIN":
        from app.services import year_end_service

        # Safety net for the daily job: an "auto" school whose new year
        # has started moves up on its admin's first visit. Idempotent.
        # Never on a speculative (prefetch / prerender) load.
        # Cheap check first (the tenant row) so most dashboards pay one query.
        if not _is_prefetch(request) and await year_end_service.auto_is_on(db):
            try:
                # A savepoint, so a failure leaves the rest of the page usable.
                async with db.begin_nested():
                    emails = await year_end_service.run_if_due(db)
                if emails is not None:
                    await db.commit()
                    await db.refresh(user)  # the run expires the session
                    # Mailed after the response, not while the page waits.
                    background.add_task(year_end_service.send_admin_emails, emails)
            except ConflictException as exc:
                # Another request (or the worker) ran it first.
                logger.info("Automatic year end from the dashboard skipped: %s", exc)
                await db.refresh(user)
            except Exception:
                logger.exception("Automatic year end from the dashboard failed")
                await db.refresh(user)
        try:
            context["year_end_alert"] = await year_end_service.get_year_end_service(
            ).dashboard_alert(db)
        except Exception:
            logger.exception("Year-end problems could not be loaded for the dashboard")

        academic_service = get_academic_service()
        setup_status = await academic_service.get_setup_status(db)
        context["setup_status"] = setup_status
        # "School setup complete!" is shown once, the first time the
        # dashboard sees setup finished; after that it is never shown again.
        if setup_status and setup_status.get("is_complete") and not _is_prefetch(request):
            try:
                context["show_setup_complete"] = await _first_time_setup_complete(db)
                if context["show_setup_complete"]:
                    await db.refresh(user)  # the commit expires the session
            except Exception:
                logger.exception("Could not record the setup-complete banner")

        # Add dashboard stats (real data from database)
        stats = await _get_school_admin_dashboard_data(db)
        context["stats"] = stats
        context["active_announcements"] = stats.get("active_announcements", [])

        # Add subscription status for trial/billing banner
        try:
            from sqlalchemy import select
            from sqlalchemy.orm import lazyload, selectinload

            from app.models.subscription import TenantSubscription
            # The current (most recent) subscription and its plan only: its
            # default eager "tenant" would re-read the school record.
            subscription = (await db.execute(
                select(TenantSubscription)
                .options(lazyload("*"), selectinload(TenantSubscription.plan).lazyload("*"))
                .where(TenantSubscription.tenant_id == get_tenant_id())
                .order_by(TenantSubscription.created_at.desc())
                .limit(1)
            )).scalar_one_or_none()
            if subscription:
                sub_info = {
                    "status": subscription.status,
                    "trial_end": subscription.trial_end,
                    "current_period_end": subscription.current_period_end,
                    "plan_name": None,
                    # An active plan is only worth a banner for a week after
                    # it started, renewed, was upgraded or switched (every one
                    # of those sets current_period_start); warnings always show.
                    "recently_changed": bool(
                        subscription.current_period_start
                        and 0 <= (date.today() - subscription.current_period_start).days <= RECENT_PLAN_CHANGE_DAYS
                    ),
                }
                if subscription.plan_id:
                    plan = subscription.plan
                    if plan:
                        sub_info["plan_name"] = plan.name
                        sub_info["price_monthly"] = float(plan.price_monthly)
                # Calculate days remaining for trial
                if subscription.status == "TRIALING" and subscription.trial_end:
                    days_left = (subscription.trial_end - date.today()).days
                    sub_info["trial_days_remaining"] = max(0, days_left)
                context["subscription"] = sub_info
        except Exception as e:
            logger.exception(f"Failed to check subscription for dashboard banner: {e}")

    # Add teacher-specific data
    elif role == "TEACHER":
        class_ctx = await get_teacher_class_context(request, db)
        context.update(class_ctx)
        selected_class = class_ctx.get("selected_class")
        teacher_data = await _get_teacher_dashboard_data(db, user_id, selected_class)
        context.update(teacher_data)

    # Add parent-specific data
    elif role == "PARENT":
        parent_data = await _get_parent_dashboard_data(db, user_id, request)
        context.update(parent_data)

        # Tenant info for the school contact card
        context["tenant"] = await current_tenant(request, db)
        # WhatsApp assistant invite: "chat" for a connected parent, the
        # gentle "connect WhatsApp" prompt (F-02) for one who isn't yet.
        # None when the school has no WhatsApp (never raises).
        from app.services.parent_assistant import whatsapp_assistant_invite
        context["wa_assistant"] = await whatsapp_assistant_invite(db, user)
        response = templates.TemplateResponse(template_name, context)
        remember_child(response, parent_data)
        return response

    return templates.TemplateResponse(template_name, context)
