"""Marking + assessment series pages (thin wrappers over the API services).

- ``/marking`` — "My marking": the (class, subject) pairs I mark, with status.
- ``/marking/{exam_id}/{subject_id}`` — the mark sheet (learners × papers,
  comments, autosave, submit / return / accept).
- ``/assessment/series`` (+ ``/{id}``) — school admins: series, papers per
  subject (subject structures), open / close.

docs/assessment-reporting-design.md §7. Not gated on the exam module (§4.1a).
"""

from __future__ import annotations

import uuid
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.exceptions import NotFoundException
from app.models.exam import Exam
from app.models.grade_level import GradeLevel
from app.services.assessment_series_service import get_assessment_series_service, series_dict
from app.services.auth_service import get_auth_service
from app.services.marking_service import get_marking_service
from app.templates_config import templates
from app.utils.tenant_context import (
    get_current_language,
    get_current_user_id_or_none,
    get_current_user_role,
    get_tenant_id,
)

router = APIRouter(tags=["Marking"])

STAFF = ("SUPER_ADMIN", "SCHOOL_ADMIN", "TEACHER")
ADMINS = ("SUPER_ADMIN", "SCHOOL_ADMIN")


def _require_auth(request: Request):
    if get_current_user_id_or_none():
        return None
    next_url = request.url.path + (("?" + request.url.query) if request.url.query else "")
    return RedirectResponse(url=f"/login?next={quote(next_url, safe='/?&=')}", status_code=302)


async def _guard(request: Request, db: AsyncSession, roles=STAFF):
    redirect = _require_auth(request)
    if redirect:
        return redirect, None
    if get_current_user_role() not in roles:
        return RedirectResponse(url="/dashboard", status_code=302), None
    user = await get_auth_service().get_current_user(db, get_current_user_id_or_none())
    return None, user


def _ctx(request, user, **kw):
    return {"request": request, "user": user, "current_language": get_current_language(), **kw}


@router.get("/marking", response_class=HTMLResponse)
async def my_marking(request: Request, academic_year: str | None = Query(None, max_length=10),
                     term: int | None = Query(None, ge=1, le=4), db: AsyncSession = Depends(get_db)):
    redirect, user = await _guard(request, db)
    if redirect:
        return redirect
    terms = (await db.execute(
        select(Exam.academic_year, Exam.term).where(Exam.tenant_id == get_tenant_id(), Exam.deleted_at.is_(None))
        .distinct().order_by(Exam.academic_year.desc(), Exam.term.desc())
    )).all()
    if (academic_year is None or term is None) and terms:
        academic_year, term = terms[0][0], terms[0][1]
    rows = await get_marking_service().my_assignments(
        db, user_id=user.id, role=user.role, academic_year=academic_year, term=term,
    ) if academic_year and term else []
    groups: dict[str, list[dict]] = {}
    for r in rows:
        groups.setdefault(r["exam_name"], []).append(r)
    return templates.TemplateResponse("marking/index.html", _ctx(
        request, user, groups=groups, terms=[(y, t) for y, t in terms],
        academic_year=academic_year, sel_term=term, total=len(rows),
        done=sum(1 for r in rows if r["status"]["state"] in ("SUBMITTED", "ACCEPTED")),
    ))


@router.get("/marking/{exam_id}/{subject_id}", response_class=HTMLResponse)
async def mark_sheet(request: Request, exam_id: uuid.UUID, subject_id: uuid.UUID,
                     db: AsyncSession = Depends(get_db)):
    redirect, user = await _guard(request, db)
    if redirect:
        return redirect
    try:
        sheet = await get_marking_service().sheet(db, exam_id=exam_id, subject_id=subject_id,
                                                  user_id=user.id, role=user.role)
    except NotFoundException:
        return RedirectResponse(url="/marking", status_code=302)
    return templates.TemplateResponse("marking/sheet.html", _ctx(request, user, sheet=sheet))


@router.get("/assessment/series", response_class=HTMLResponse)
async def series_list(request: Request, db: AsyncSession = Depends(get_db)):
    redirect, user = await _guard(request, db, ADMINS)
    if redirect:
        return redirect
    svc = get_assessment_series_service()
    grades = (await db.execute(select(GradeLevel).where(
        GradeLevel.tenant_id == get_tenant_id(), GradeLevel.deleted_at.is_(None), GradeLevel.is_active.is_(True),
    ).order_by(GradeLevel.display_order))).scalars().all()
    grade_names = {str(g.id): g.name for g in grades}
    series = [series_dict(s, grades=[grade_names.get(g, "?") for g in s.grade_level_ids or []])
              for s in await svc.list_series(db)]
    return templates.TemplateResponse("marking/series_list.html", _ctx(
        request, user, series=series, grades=grades))


@router.get("/assessment/series/{series_id}", response_class=HTMLResponse)
async def series_detail(request: Request, series_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    redirect, user = await _guard(request, db, ADMINS)
    if redirect:
        return redirect
    svc = get_assessment_series_service()
    try:
        s = await svc.get_series(db, series_id)
    except NotFoundException:
        return RedirectResponse(url="/assessment/series", status_code=302)
    structures = await svc.list_structures(db, s)
    by_grade: dict[str, list[dict]] = {}
    for st in structures:
        by_grade.setdefault(st["grade_name"], []).append(st)
    return templates.TemplateResponse("marking/series_detail.html", _ctx(
        request, user, series=series_dict(s), by_grade=by_grade))


@router.get("/assessment/settings", response_class=HTMLResponse)
async def assessment_settings(request: Request, db: AsyncSession = Depends(get_db)):
    from app.models.academic import Subject
    from app.services import assessment_policy

    redirect, user = await _guard(request, db, ADMINS)
    if redirect:
        return redirect
    subjects = (await db.execute(select(Subject).where(
        Subject.tenant_id == get_tenant_id(), Subject.deleted_at.is_(None), Subject.is_active.is_(True),
    ).order_by(Subject.display_order, Subject.name))).scalars().all()
    return templates.TemplateResponse("marking/settings.html", _ctx(
        request, user, p=await assessment_policy.load(db, get_tenant_id()), subjects=subjects))


@router.get("/assessment/series/{series_id}/positions", response_class=HTMLResponse)
async def series_positions(request: Request, series_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    from app.models.school_class import SchoolClass
    from app.models.student import Student
    from app.services import assessment_access, assessment_policy
    from app.services.ranking_service import get_ranking_service

    redirect, user = await _guard(request, db)
    if redirect:
        return redirect
    if user.role not in ADMINS and not await assessment_access.is_head(db, user_id=user.id, role=user.role):
        return RedirectResponse(url="/marking", status_code=302)
    try:
        s = await get_assessment_series_service().get_series(db, series_id)
    except NotFoundException:
        return RedirectResponse(url="/assessment/series", status_code=302)
    tid = get_tenant_id()
    pol = await assessment_policy.load(db, tid)
    runs = await get_ranking_service().latest(db, s)
    ids = {r["student_id"] for run in runs for r in run.results}
    names = {str(i): f"{ln}, {fn}" for i, fn, ln in (await db.execute(select(
        Student.id, Student.first_name, Student.last_name).where(
        Student.tenant_id == tid, Student.id.in_([uuid.UUID(i) for i in ids])))).all()} if ids else {}
    classes = {c.id: c.name for c in (await db.execute(select(SchoolClass).where(
        SchoolClass.tenant_id == tid))).scalars().all()}
    grades = {g.id: g.name for g in (await db.execute(select(GradeLevel).where(
        GradeLevel.tenant_id == tid))).scalars().all()}
    tables = []
    for run in sorted(runs, key=lambda r: (r.scope != "GRADE", grades.get(r.grade_level_id, ""),
                                           classes.get(r.class_id, ""))):
        title = (classes.get(run.class_id, "Class") if run.scope == "CLASS"
                 else f"{grades.get(run.grade_level_id, 'Grade')} (whole grade)")
        rows = sorted(({**r, "name": names.get(r["student_id"], "—")} for r in run.results),
                      key=lambda r: (r["position"] is None, r["position"] or 0, r["name"]))
        tables.append({"title": title, "kind": run.kind, "rows": rows,
                       "when": run.created_at.strftime("%d %b %Y %H:%M") if run.created_at else ""})
    basis_label = {"OVERALL_PCT": "Overall %", "GRAND_TOTAL": "Grand total", "UNITS": "Units"}.get(
        pol["ranking"]["basis"], "Score")
    return templates.TemplateResponse("marking/positions.html", _ctx(
        request, user, series=series_dict(s), ranking=pol["ranking"], tables=tables, basis_label=basis_label))
