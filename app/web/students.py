"""Student web routes for HTML pages."""

import asyncio
import logging
import csv
import io
import uuid
from datetime import date

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.exceptions import ForbiddenException, NotFoundException
from app.models.user import Role, User
from app.services.auth_service import get_auth_service
from app.services.class_service import get_class_service
from app.services.invitation_service import get_invitation_service
from app.services.jurisdiction_service import billing_currency_code
from app.services.student_service import get_student_service
from app.templates_config import templates
from app.utils.permissions import PermissionChecker
from app.utils.tenant_context import (
    get_current_language,
    get_current_user_id,
    get_current_user_id_or_none,
    get_current_user_role,
    get_tenant_id,
)
from app.web.helpers import get_teacher_class_context
from app.utils.current_tenant import current_tenant

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/students")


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
    from app.web._parent_context import require_login
    return require_login(request)


async def _parent_profile_extras(request: Request, db: AsyncSession, student, tenant) -> dict:
    """Server-rendered parent summaries for the child profile tabs.

    P-ATT-01: the Attendance tab shows the SAME summary as
    /attendance/student/{id} (same service call, same "This term"
    period, same rate definition). P-MULTI-01: the Fees tab shows the
    child's own balance from the existing parent-scoped billing service
    call and links to the Fees page. P-ACAD-04: latest published report.
    All read-only, all through existing services.
    """
    from datetime import date as _date
    from app.services.attendance_service import get_attendance_service
    from app.services.report_service import get_report_service
    from app.web.attendance import _period_range
    from app.web._parent_context import get_parent_child_context

    extras: dict = {}
    extras.update(await get_parent_child_context(request, db, explicit=student.id))

    try:
        date_from, date_to, label = await _period_range(db, "term", _date.today())
        _records, _total, summary = await get_attendance_service().get_student_attendance_history(
            db, student_id=student.id, date_from=date_from, date_to=date_to, page=1, page_size=1,
        )
        extras["att_summary"] = summary
        extras["att_period_label"] = label
    except Exception:
        extras["att_summary"] = None

    features = (tenant.features if tenant else {}) or {}
    extras["billing_on"] = bool(features.get("billing", False))
    if extras["billing_on"]:
        try:
            from app.services.billing_service import get_billing_service
            extras["fee_balance"] = await get_billing_service().get_student_balance(db, student.id)
            extras["billing_currency"] = await billing_currency_code(db, tenant)
        except Exception:
            extras["fee_balance"] = None

    try:
        reports, _ = await get_report_service().get_reports(
            db, student_id=student.id, page=1, page_size=5,
        )
        extras["recent_reports"] = reports
    except Exception:
        extras["recent_reports"] = []
    return extras


@router.get("", response_class=HTMLResponse)
async def students_list(
    request: Request,
    class_id: str | None = None,
    grade_level_id: str | None = None,
    search: str | None = None,
    page: int = Query(1, ge=1),
    db: AsyncSession = Depends(get_db),
):
    """Render the students list page."""
    redirect = _require_auth(request)
    if redirect:
        return redirect

    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    permissions = PermissionChecker(user.role)

    if not permissions.can_manage_students() and user.role != Role.PARENT.value:
        raise ForbiddenException("You don't have permission to view students")

    # Sanitize class_id and grade_level_id: empty string → None, valid UUID → UUID
    parsed_class_id = None
    if class_id and class_id.strip():
        try:
            parsed_class_id = uuid.UUID(class_id)
        except ValueError:
            pass

    parsed_grade_level_id = None
    if grade_level_id and grade_level_id.strip():
        try:
            parsed_grade_level_id = uuid.UUID(grade_level_id)
        except ValueError:
            pass

    student_service = get_student_service()
    class_service = get_class_service()

    # For teachers, default to selected class when no class_id provided
    teacher_ctx = {}
    if user.role == Role.TEACHER.value:
        teacher_ctx = await get_teacher_class_context(request, db)
        if parsed_class_id is None and teacher_ctx.get("selected_class_id"):
            parsed_class_id = teacher_ctx["selected_class_id"]

    # Parents see their own children (canonical parent-portal order)
    parent_ctx: dict = {}
    if user.role == Role.PARENT.value:
        from app.web._parent_context import get_parent_child_context
        students = await student_service.get_my_children(db, user.id, light=True)
        students = sorted(students, key=lambda s: (
            (s.first_name or "").lower(), (s.last_name or "").lower(), str(s.id),
        ))
        total = len(students)
        classes = []
        parent_ctx = await get_parent_child_context(request, db)
    else:
        students, total = await student_service.get_students(
            db,
            class_id=parsed_class_id,
            grade_level_id=parsed_grade_level_id,
            search=search,
            page=page,
            page_size=20,
            light=True,
        )
        # Get classes for filter dropdown
        classes, _ = await class_service.get_classes(
            db, is_active=True, page_size=100, light=True,
        )

    total_pages = (total + 19) // 20

    # Build export query string from current filters
    export_parts = []
    if parsed_class_id:
        export_parts.append(f"class_id={parsed_class_id}")
    if parsed_grade_level_id:
        export_parts.append(f"grade_level_id={parsed_grade_level_id}")
    if search:
        export_parts.append(f"search={search}")
    export_query = "&".join(export_parts)

    context = {
        "request": request,
        "user": user,
        "students": students,
        "classes": classes,
        "current_class_id": parsed_class_id,
        "current_grade_level_id": str(parsed_grade_level_id) if parsed_grade_level_id else None,
        "search": search,
        "page": page,
        "total_pages": total_pages,
        "total": total,
        "export_query": export_query,
        "current_language": get_current_language(),
        "permissions": permissions,
    }
    # Inject teacher class context for navbar class selector
    if teacher_ctx:
        context.update(teacher_ctx)
    if parent_ctx:
        context.update(parent_ctx)
    return templates.TemplateResponse("students/list.html", context)


@router.get("/new", response_class=HTMLResponse)
async def student_create_form(
    request: Request,
    class_id: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Render the student creation form."""
    redirect = _require_auth(request)
    if redirect:
        return redirect

    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    permissions = PermissionChecker(user.role)

    if not permissions.can_manage_students():
        raise ForbiddenException("You don't have permission to create students")

    class_service = get_class_service()
    classes, _ = await class_service.get_classes(
        db, is_active=True, page_size=100, light=True, with_grade_level=True,
    )

    # Expose the tenant so the create form can conditionally render
    # the residence picker on MIXED schools. Pure DAY/BOARDING tenants
    # hide it (residence is derived from tenant.school_type instead).
    tenant = await current_tenant(request, db)

    # "+ Add student" on a class page passes ?class_id= so the form opens
    # with that class chosen. Only honoured if it's a class this user may
    # pick (the list above is already scoped); anything else is ignored.
    preselected_class_id = None
    if class_id and any(str(c.id) == class_id.strip() for c in classes):
        preselected_class_id = class_id.strip()

    context = {
        "request": request,
        "user": user,
        "classes": classes,
        "preselected_class_id": preselected_class_id,
        "tenant": tenant,
        "current_language": get_current_language(),
        "permissions": permissions,
    }
    if user.role == Role.TEACHER.value:
        context.update(await get_teacher_class_context(request, db))
    return templates.TemplateResponse("students/create.html", context)


@router.get("/export/csv")
async def students_export_csv(
    request: Request,
    class_id: str | None = None,
    grade_level_id: str | None = None,
    search: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Export student list to CSV."""
    redirect = _require_auth(request)
    if redirect:
        return redirect

    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    permissions = PermissionChecker(user.role)
    if not permissions.can_manage_students():
        raise ForbiddenException("You don't have permission to export students")

    parsed_class_id = None
    if class_id and class_id.strip():
        try:
            parsed_class_id = uuid.UUID(class_id)
        except ValueError:
            pass

    parsed_grade_level_id = None
    if grade_level_id and grade_level_id.strip():
        try:
            parsed_grade_level_id = uuid.UUID(grade_level_id)
        except ValueError:
            pass

    student_service = get_student_service()
    students, _ = await student_service.get_students(
        db, class_id=parsed_class_id, grade_level_id=parsed_grade_level_id,
        search=search, page=1, page_size=5000,
    )

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["First Name", "Last Name", "Class", "Grade Level", "Date of Birth", "Gender", "Status", "Enrollment Date"])
    for s in students:
        writer.writerow([
            s.first_name,
            s.last_name,
            s.school_class.name if s.school_class else "",
            (s.school_class.grade_level_rel.name if s.school_class and hasattr(s.school_class, 'grade_level_rel') and s.school_class.grade_level_rel else s.age_group or ""),
            str(s.date_of_birth) if s.date_of_birth else "",
            s.gender or "",
            "Active" if s.is_active else "Inactive",
            str(s.enrollment_date) if s.enrollment_date else "",
        ])

    output.seek(0)
    today = date.today().isoformat()
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=students_{today}.csv"},
    )


def _student_list_pdf(rows: list[list[str]], total: int) -> bytes:
    from fpdf import FPDF
    from app.services.pdf_brand import safe

    pdf = FPDF(orientation="L", unit="mm", format="A4")
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()

    # Title
    pdf.set_font("Helvetica", "B", 16)
    pdf.cell(0, 10, "Student List", ln=True, align="C")
    pdf.set_font("Helvetica", "", 9)
    pdf.cell(0, 6, f"Generated: {date.today().strftime('%d %B %Y')}  |  Total: {total} students", ln=True, align="C")
    pdf.ln(4)

    # Table header
    col_widths = [50, 50, 50, 45, 30, 25, 27]
    headers = ["First Name", "Last Name", "Class", "Grade Level", "DOB", "Gender", "Status"]
    pdf.set_font("Helvetica", "B", 9)
    pdf.set_fill_color(240, 240, 240)
    for i, h in enumerate(headers):
        pdf.cell(col_widths[i], 8, h, border=1, fill=True)
    pdf.ln()

    # Table rows
    pdf.set_font("Helvetica", "", 8)
    for row in rows:
        for i, val in enumerate(row):
            pdf.cell(col_widths[i], 7, safe(str(val)[:30]), border=1)
        pdf.ln()
    return bytes(pdf.output())


@router.get("/export/pdf")
async def students_export_pdf(
    request: Request,
    class_id: str | None = None,
    grade_level_id: str | None = None,
    search: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Export student list to PDF."""
    redirect = _require_auth(request)
    if redirect:
        return redirect

    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    permissions = PermissionChecker(user.role)
    if not permissions.can_manage_students():
        raise ForbiddenException("You don't have permission to export students")

    parsed_class_id = None
    if class_id and class_id.strip():
        try:
            parsed_class_id = uuid.UUID(class_id)
        except ValueError:
            pass

    parsed_grade_level_id = None
    if grade_level_id and grade_level_id.strip():
        try:
            parsed_grade_level_id = uuid.UUID(grade_level_id)
        except ValueError:
            pass

    student_service = get_student_service()
    students, total = await student_service.get_students(
        db, class_id=parsed_class_id, grade_level_id=parsed_grade_level_id,
        search=search, page=1, page_size=5000,
    )

    rows = []
    for s in students:
        grade = ""
        if s.school_class and hasattr(s.school_class, 'grade_level_rel') and s.school_class.grade_level_rel:
            grade = s.school_class.grade_level_rel.name
        elif s.age_group:
            grade = s.age_group

        rows.append([
            s.first_name,
            s.last_name,
            s.school_class.name if s.school_class else "",
            grade,
            str(s.date_of_birth) if s.date_of_birth else "",
            s.gender or "",
            "Active" if s.is_active else "Inactive",
        ])
    pdf_bytes = await asyncio.to_thread(_student_list_pdf, rows, total)
    from app.services.pdf_share import audit_pdf, pdf_response, safe_pdf_filename
    filename = safe_pdf_filename("Students", date.today().isoformat())
    await audit_pdf(
        db, request, document_type="student_list",
        document_id=parsed_class_id or parsed_grade_level_id or get_tenant_id(),
        filename=filename, extra={"students": total},
    )
    return pdf_response(pdf_bytes, filename)


# Teacher fee status (docs/school-finance/terminology.md §2): three phrases,
# never an amount. Off by default; Settings → Billing switches it on.
TEACHER_FEE_UP_TO_DATE = "Account up to date"
TEACHER_FEE_OUTSTANDING = "Outstanding fees"
TEACHER_FEE_REFER = "Refer to school administration"


def teacher_fee_status_enabled(tenant) -> bool:
    """``tenant.settings.billing.teacher_fee_status`` (default False)."""
    settings_ = (getattr(tenant, "settings", None) or {}) if tenant else {}
    return bool((settings_.get("billing") or {}).get("teacher_fee_status", False))


def teacher_fee_status_label(balance, overdue_count: int) -> str:
    """The phrase for a learner's fee account: overdue → refer to the
    office; anything owed → outstanding; otherwise up to date."""
    if overdue_count and overdue_count > 0:
        return TEACHER_FEE_REFER
    if balance is not None and balance > 0:
        return TEACHER_FEE_OUTSTANDING
    return TEACHER_FEE_UP_TO_DATE


async def teacher_fee_status_for(db: AsyncSession, student_id: uuid.UUID) -> str | None:
    """The teacher-facing phrase for one learner, from the shared balance
    query (drafts not counted: only what the family has been sent). The
    caller has already checked the teacher may open this learner's page;
    only the phrase leaves this function, never the figures."""
    from app.services.billing_service import get_billing_service
    try:
        bal = (await get_billing_service()._balances_for(
            db, [student_id], hide_drafts=True,
        ))[student_id]
    except Exception:
        logger.exception("Teacher fee status lookup failed")
        return None
    return teacher_fee_status_label(bal.balance, bal.overdue_count)


@router.get("/{student_id}", response_class=HTMLResponse)
async def student_detail(
    request: Request,
    student_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Render the student detail page."""
    redirect = _require_auth(request)
    if redirect:
        return redirect

    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    permissions = PermissionChecker(user.role)

    student_service = get_student_service()
    # Light: the page reads the student's columns, class -> grade level
    # and parent links -> parent (name / email / phone) only.
    student = await student_service.get_student(db, student_id, light=True)

    # Parents can only view their own children
    if user.role == Role.PARENT.value:
        parent_ids = [ps.parent_id for ps in student.parent_students]
        if user.id not in parent_ids:
            raise ForbiddenException("You can only view your own children")

    # Fetch pending invitations for this student (for staff)
    pending_invitations = []
    if permissions.can_invite_parents():
        invitation_service = get_invitation_service()
        invitations, _ = await invitation_service.list_invitations(
            db, status="PENDING", student_id=student_id, page_size=50,
        )
        pending_invitations = invitations

    # Effective subject list (with any per-student overrides applied)
    # — only loaded for staff since parents don't manage overrides
    # from this page. Combined-curriculum tenants show the override UI;
    # single-pack tenants just see the subject list for context.
    from app.services.academic_service import get_academic_service
    tenant = await current_tenant(request, db)

    # subject_rows is a list of (class_subject_id, effective_subject)
    # pairs — the template needs the class_subject_id to call the
    # override API, and effective_subject.name / curriculum_pack_code
    # for display. effective_subjects comes back in the same order as
    # class_subjects (the service builds it that way), so zip is safe.
    subject_rows: list = []
    all_subjects: list = []
    if permissions.is_staff and student.class_id:
        academic = get_academic_service()
        effective_subjects = await academic.get_effective_subjects_for_student(
            db, student_id,
        )
        class_subjects_list = await academic.get_class_subjects(
            db, student.class_id, light=True,
        )
        for cs, eff in zip(class_subjects_list, effective_subjects):
            subject_rows.append({
                "class_subject_id": str(cs.id),
                "default_subject_id": str(cs.subject_id),
                "effective_subject": eff,
                "is_overridden": cs.subject_id != eff.id,
            })
        # Available alternates for the override picker. Exposes every
        # subject on the tenant — admin picks the equivalent (e.g.
        # Cambridge Math as the alternate for ZIMSEC Math).
        from sqlalchemy import select as _select
        from app.models.academic import Subject as _Subject
        all_subjects = (await db.execute(
            _select(_Subject).where(
                _Subject.tenant_id == get_tenant_id(),
                _Subject.deleted_at.is_(None),
                _Subject.is_active.is_(True),
            ).order_by(_Subject.name)
        )).scalars().all()

    # School fees on this page: admins get the Financials tab (when the
    # school uses billing); teachers never do. A teacher sees at most a
    # three-word fee status, only if the school switched it on.
    staff_billing_on = bool(((tenant.features if tenant else {}) or {}).get("billing", False))
    teacher_fee_status = None
    if (
        user.role == Role.TEACHER.value
        and staff_billing_on
        and teacher_fee_status_enabled(tenant)
    ):
        teacher_fee_status = await teacher_fee_status_for(db, student.id)

    context = {
        "request": request,
        "user": user,
        "student": student,
        "pending_invitations": pending_invitations,
        "show_financials": staff_billing_on and permissions.can_view_billing()
        and user.role != Role.TEACHER.value,
        "teacher_fee_status": teacher_fee_status,
        "tenant": tenant,
        "subject_rows": subject_rows,
        "all_subjects": all_subjects,
        "billing_currency": await billing_currency_code(db, tenant),
        "current_language": get_current_language(),
        "permissions": permissions,
    }
    if user.role == Role.TEACHER.value:
        context.update(await get_teacher_class_context(request, db))
    if user.role == Role.PARENT.value:
        from app.web._parent_context import remember_child
        context.update(await _parent_profile_extras(request, db, student, tenant))
        response = templates.TemplateResponse("students/detail.html", context)
        remember_child(response, context)
        return response
    return templates.TemplateResponse("students/detail.html", context)


@router.get("/{student_id}/edit-medical", response_class=HTMLResponse)
async def student_edit_medical_form(
    request: Request,
    student_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Narrow edit form for a PARENT to update their own child's
    medical info, allergies, and emergency contacts.

    Guarded three ways: route only renders for linked parents (the
    service layer re-checks on save), admins can also open it for
    testing, and the form never shows class / name / DOB / anything
    structural. 2026-11-18 feature.
    """
    redirect = _require_auth(request)
    if redirect:
        return redirect

    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    permissions = PermissionChecker(user.role)

    student_service = get_student_service()
    student = await student_service.get_student(db, student_id)

    # Parents can only open the form for a linked child. Admins can
    # open any child's form (useful when phone-helping a parent).
    if user.role == Role.PARENT.value:
        from app.models.student import ParentStudent
        from sqlalchemy import select as _select
        link = (await db.execute(
            _select(ParentStudent).where(
                ParentStudent.parent_id == user.id,
                ParentStudent.student_id == student_id,
            )
        )).scalar_one_or_none()
        if link is None:
            raise ForbiddenException(
                "You can only update medical info for your own children."
            )
    elif user.role not in (Role.SCHOOL_ADMIN.value, Role.SUPER_ADMIN.value):
        raise ForbiddenException("You don't have permission to edit this.")

    context = {
        "request": request,
        "user": user,
        "student": student,
        "current_language": get_current_language(),
        "permissions": permissions,
    }
    return templates.TemplateResponse("students/edit_medical.html", context)


@router.get("/{student_id}/edit", response_class=HTMLResponse)
async def student_edit_form(
    request: Request,
    student_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Render the student edit form."""
    redirect = _require_auth(request)
    if redirect:
        return redirect

    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    permissions = PermissionChecker(user.role)

    if not permissions.can_manage_students():
        raise ForbiddenException("You don't have permission to edit students")

    student_service = get_student_service()
    class_service = get_class_service()

    # The form reads only the student's own columns and each class's
    # id / name / grade level.
    student = await student_service.get_student(
        db, student_id, light=True, with_class=False, with_parents=False,
    )
    classes, _ = await class_service.get_classes(
        db, is_active=True, page_size=100, light=True, with_grade_level=True,
    )

    context = {
        "request": request,
        "user": user,
        "student": student,
        "classes": classes,
        "current_language": get_current_language(),
        "permissions": permissions,
    }
    if user.role == Role.TEACHER.value:
        context.update(await get_teacher_class_context(request, db))
    return templates.TemplateResponse("students/edit.html", context)
