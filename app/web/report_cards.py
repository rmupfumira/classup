"""Term report card pages (thin wrappers over ``report_card_service``).

- ``/class-reports`` — my classes' report cards per series (class teachers;
  heads and admins see every class).
- ``/class-reports/{series_id}/{class_id}`` — the class teacher board.
- ``/report-approval/{series_id}`` (+ ``/{class_id}``) — head progress,
  approval, comments, publication.
- ``/report-cards/{card_id}`` (+ ``/pdf``) — one card (staff preview or
  the published copy; parents published only).

docs/assessment-reporting-design.md §7, phase 6.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.exceptions import ForbiddenException, NotFoundException
from app.models.assessment import AssessmentSeries
from app.models.exam import Exam
from app.models.school_class import SchoolClass, TeacherClass
from app.services import assessment_access
from app.services.report_card_service import get_report_card_service
from app.templates_config import templates
from app.utils.tenant_context import get_tenant_id
from app.web.marking import ADMINS, STAFF, _ctx, _guard

router = APIRouter(tags=["Report cards"])


@router.get("/class-reports", response_class=HTMLResponse)
async def class_reports(request: Request, db: AsyncSession = Depends(get_db)):
    redirect, user = await _guard(request, db)
    if redirect:
        return redirect
    tid = get_tenant_id()
    head = await assessment_access.is_head(db, user_id=user.id, role=user.role)
    stmt = (select(AssessmentSeries, SchoolClass)
            .join(Exam, Exam.series_id == AssessmentSeries.id)
            .join(SchoolClass, SchoolClass.id == Exam.class_id)
            .where(AssessmentSeries.tenant_id == tid, Exam.deleted_at.is_(None))
            .order_by(AssessmentSeries.academic_year.desc(), AssessmentSeries.term.desc(), SchoolClass.name))
    if not head:
        stmt = stmt.join(TeacherClass, TeacherClass.class_id == SchoolClass.id).where(
            TeacherClass.teacher_id == user.id)
    groups: dict = {}
    for s, c in (await db.execute(stmt)).all():
        g = groups.setdefault(s.id, {"series": s, "classes": []})
        if all(x.id != c.id for x in g["classes"]):
            g["classes"].append(c)
    return templates.TemplateResponse("report_cards/index.html", _ctx(
        request, user, groups=list(groups.values()), is_head=head))


@router.get("/class-reports/{series_id}/{class_id}", response_class=HTMLResponse)
async def class_board(request: Request, series_id: uuid.UUID, class_id: uuid.UUID,
                      db: AsyncSession = Depends(get_db)):
    redirect, user = await _guard(request, db)
    if redirect:
        return redirect
    svc = get_report_card_service()
    try:
        series = await svc.series(db, series_id)
        board = await svc.board(db, series, class_id, user_id=user.id, role=user.role)
    except (NotFoundException, ForbiddenException):
        return RedirectResponse(url="/class-reports", status_code=302)
    await db.commit()
    return templates.TemplateResponse("report_cards/board.html", _ctx(request, user, b=board))


@router.get("/report-approval/{series_id}", response_class=HTMLResponse)
async def approval_progress(request: Request, series_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    redirect, user = await _guard(request, db)
    if redirect:
        return redirect
    svc = get_report_card_service()
    try:
        series = await svc.series(db, series_id)
        rows = await svc.progress(db, series, user_id=user.id, role=user.role)
    except (NotFoundException, ForbiddenException):
        return RedirectResponse(url="/class-reports", status_code=302)
    await db.commit()
    return templates.TemplateResponse("report_cards/approval.html", _ctx(
        request, user, series=series, rows=rows))


@router.get("/report-approval/{series_id}/{class_id}", response_class=HTMLResponse)
async def approval_class(request: Request, series_id: uuid.UUID, class_id: uuid.UUID,
                         db: AsyncSession = Depends(get_db)):
    redirect, user = await _guard(request, db)
    if redirect:
        return redirect
    svc = get_report_card_service()
    try:
        series = await svc.series(db, series_id)
        data = await svc.head_cards(db, series, class_id, user_id=user.id, role=user.role)
    except (NotFoundException, ForbiddenException):
        return RedirectResponse(url="/class-reports", status_code=302)
    await db.commit()
    return templates.TemplateResponse("report_cards/approval_class.html", _ctx(request, user, d=data))


async def _card(request, db, card_id, version):
    redirect, user = await _guard(request, db, roles=STAFF + ("PARENT",))
    if redirect:
        return redirect, None, None
    try:
        data = await get_report_card_service().view(db, card_id, user_id=user.id, role=user.role,
                                                    version=version)
    except NotFoundException:
        return RedirectResponse(url="/reports" if user.role == "PARENT" else "/class-reports",
                                status_code=302), None, None
    return None, user, data


@router.get("/report-cards/{card_id}", response_class=HTMLResponse)
async def view_card(request: Request, card_id: uuid.UUID, version: int | None = Query(None, ge=1),
                    db: AsyncSession = Depends(get_db)):
    redirect, user, data = await _card(request, db, card_id, version)
    if redirect:
        return redirect
    is_staff = user.role in ADMINS or user.role == "TEACHER"
    versions = (await get_report_card_service().versions(db, card_id, user_id=user.id, role=user.role)
                if is_staff else [])
    await db.commit()
    from app.services.report_card_pdf import _fmt, filename
    return templates.TemplateResponse("report_cards/view.html", _ctx(
        request, user, c=data, fmt=_fmt, pdf_name=filename(data), is_parent=user.role == "PARENT",
        is_staff=is_staff, versions=versions))


@router.get("/report-cards/{card_id}/pdf")
async def card_pdf(request: Request, card_id: uuid.UUID, version: int | None = Query(None, ge=1),
                   db: AsyncSession = Depends(get_db)):
    from app.services import report_card_pdf
    from app.services.pdf_share import audit_pdf, pdf_response

    redirect, user, data = await _card(request, db, card_id, version)
    if redirect:
        return redirect
    name = report_card_pdf.filename(data)
    content = await report_card_pdf.render(data, include_fees=user.role == "PARENT")
    await audit_pdf(db, request, document_type="report_card", document_id=card_id, filename=name,
                    student_id=uuid.UUID(data["learner"]["id"]))
    await db.commit()
    return pdf_response(content, name)
