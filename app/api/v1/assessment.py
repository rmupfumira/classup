"""Assessment series (admins) and subject marking (teachers + admins).

docs/assessment-reporting-design.md §4.1, §7, §8 — phase 4. Works with the
exam module switched off (§4.1a): no ``exam_management`` gate here.
"""

from __future__ import annotations

import uuid
from datetime import date

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.user import Role
from app.schemas.common import APIResponse
from app.services.assessment_series_service import (
    get_assessment_series_service,
    series_dict,
    structure_dict,
)
from app.services.marking_service import get_marking_service
from app.utils.permissions import require_role
from app.utils.tenant_context import get_current_user_id, get_current_user_role

router = APIRouter(tags=["Assessment"])


# ---------------------------------------------------------------------------
# Series (admins)
# ---------------------------------------------------------------------------

class SeriesIn(BaseModel):
    name: str = Field(..., max_length=200)
    academic_year: str = Field(..., max_length=10)
    term: int
    grade_level_ids: list[uuid.UUID]
    kind: str = "END_OF_TERM"
    counts_for_report: bool = True
    marks_open_on: date | None = None
    submission_deadline: date | None = None
    term_ends_on: date | None = None


class SeriesUpdate(BaseModel):
    name: str | None = Field(None, max_length=200)
    counts_for_report: bool | None = None
    marks_open_on: date | None = None
    submission_deadline: date | None = None
    term_ends_on: date | None = None


class StatusIn(BaseModel):
    status: str


class StructureIn(BaseModel):
    aggregation: str
    components: list[dict]


@router.get("/assessment-series", response_model=APIResponse[list[dict]])
@require_role(Role.SCHOOL_ADMIN)
async def list_series(request: Request, academic_year: str | None = Query(None, max_length=10),
                      db: AsyncSession = Depends(get_db)):
    rows = await get_assessment_series_service().list_series(db, academic_year)
    return APIResponse(data=[series_dict(s) for s in rows])


@router.post("/assessment-series", response_model=APIResponse[dict], status_code=201)
@require_role(Role.SCHOOL_ADMIN)
async def create_series(request: Request, body: SeriesIn, db: AsyncSession = Depends(get_db)):
    svc = get_assessment_series_service()
    s = await svc.create_series(db, **body.model_dump())
    structures = await svc.list_structures(db, s)
    await db.commit()
    return APIResponse(data=series_dict(s, structures=structures), message="Series created.")


@router.get("/assessment-series/{series_id}", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN)
async def get_series(request: Request, series_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    svc = get_assessment_series_service()
    s = await svc.get_series(db, series_id)
    return APIResponse(data=series_dict(s, structures=await svc.list_structures(db, s)))


@router.patch("/assessment-series/{series_id}", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN)
async def update_series(request: Request, series_id: uuid.UUID, body: SeriesUpdate,
                        db: AsyncSession = Depends(get_db)):
    s = await get_assessment_series_service().update_series(
        db, series_id, **body.model_dump(exclude_unset=True))
    await db.commit()
    return APIResponse(data=series_dict(s), message="Saved.")


@router.post("/assessment-series/{series_id}/status", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN)
async def set_series_status(request: Request, series_id: uuid.UUID, body: StatusIn,
                            db: AsyncSession = Depends(get_db)):
    s = await get_assessment_series_service().set_status(db, series_id, body.status.upper())
    await db.commit()
    return APIResponse(data=series_dict(s), message={"OPEN": "Marking is open.", "CLOSED": "Marking closed.",
                                                       "DRAFT": "Back to draft."}.get(s.status, "Saved."))


@router.put("/assessment-series/structures/{structure_id}", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN)
async def update_structure(request: Request, structure_id: uuid.UUID, body: StructureIn,
                           db: AsyncSession = Depends(get_db)):
    st = await get_assessment_series_service().update_structure(
        db, structure_id, components=body.components, aggregation=body.aggregation.upper())
    await db.commit()
    return APIResponse(data=structure_dict(st), message="Papers saved.")


# ---------------------------------------------------------------------------
# Marking (teachers + admins; every write checks assessment_access)
# ---------------------------------------------------------------------------

class SaveIn(BaseModel):
    cells: list[dict] = Field(default_factory=list, max_length=2000)
    comments: list[dict] = Field(default_factory=list, max_length=500)


class ReturnIn(BaseModel):
    reason: str = Field(..., max_length=1000)


def _who():
    return {"user_id": get_current_user_id(), "role": get_current_user_role()}


@router.get("/marking/my-assignments", response_model=APIResponse[list[dict]])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER)
async def my_assignments(request: Request, academic_year: str | None = Query(None, max_length=10),
                         term: int | None = Query(None, ge=1, le=4), db: AsyncSession = Depends(get_db)):
    rows = await get_marking_service().my_assignments(db, academic_year=academic_year, term=term, **_who())
    return APIResponse(data=rows)


@router.get("/marking/{exam_id}/{subject_id}", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER)
async def mark_sheet(request: Request, exam_id: uuid.UUID, subject_id: uuid.UUID,
                     db: AsyncSession = Depends(get_db)):
    return APIResponse(data=await get_marking_service().sheet(
        db, exam_id=exam_id, subject_id=subject_id, **_who()))


@router.put("/marking/{exam_id}/{subject_id}", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER)
async def save_marks(request: Request, exam_id: uuid.UUID, subject_id: uuid.UUID, body: SaveIn,
                     db: AsyncSession = Depends(get_db)):
    data = await get_marking_service().save(
        db, exam_id=exam_id, subject_id=subject_id, cells=body.cells, comments=body.comments, **_who())
    await db.commit()
    return APIResponse(data=data, message="Saved.")


@router.post("/marking/{exam_id}/{subject_id}/submit", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER)
async def submit_subject(request: Request, exam_id: uuid.UUID, subject_id: uuid.UUID,
                         db: AsyncSession = Depends(get_db)):
    data = await get_marking_service().submit(db, exam_id=exam_id, subject_id=subject_id, **_who())
    await db.commit()
    msg = "Submitted and accepted." if data.get("state") == "ACCEPTED" else "Submitted to the class teacher."
    return APIResponse(data=data, message=msg)


@router.post("/marking/{exam_id}/{subject_id}/return", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER)
async def return_subject(request: Request, exam_id: uuid.UUID, subject_id: uuid.UUID, body: ReturnIn,
                         db: AsyncSession = Depends(get_db)):
    data = await get_marking_service().decide(
        db, exam_id=exam_id, subject_id=subject_id, action="return", reason=body.reason, **_who())
    await db.commit()
    return APIResponse(data=data, message="Returned to the subject teacher.")


@router.post("/marking/{exam_id}/{subject_id}/accept", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER)
async def accept_subject(request: Request, exam_id: uuid.UUID, subject_id: uuid.UUID,
                         db: AsyncSession = Depends(get_db)):
    data = await get_marking_service().decide(
        db, exam_id=exam_id, subject_id=subject_id, action="accept", **_who())
    await db.commit()
    return APIResponse(data=data, message="Accepted.")


# ---------------------------------------------------------------------------
# Policy (Settings → Assessment) and positions (phase 5)
# ---------------------------------------------------------------------------

class RankIn(BaseModel):
    kind: str = "PROVISIONAL"


@router.get("/assessment-settings", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN)
async def get_assessment_settings(request: Request, db: AsyncSession = Depends(get_db)):
    from app.services import assessment_policy
    from app.utils.tenant_context import get_tenant_id

    return APIResponse(data=await assessment_policy.load(db, get_tenant_id()))


@router.put("/assessment-settings", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN)
async def put_assessment_settings(request: Request, body: dict, db: AsyncSession = Depends(get_db)):
    from app.services import assessment_policy
    from app.utils.tenant_context import get_tenant_id

    data = await assessment_policy.save(db, get_tenant_id(), body)
    await db.commit()
    return APIResponse(data=data, message="Assessment settings saved.")


@router.post("/assessment-series/{series_id}/rankings", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER)
async def run_rankings(request: Request, series_id: uuid.UUID, body: RankIn, db: AsyncSession = Depends(get_db)):
    from app.services.ranking_service import get_ranking_service

    s = await get_assessment_series_service().get_series(db, series_id)
    data = await get_ranking_service().run(db, s, kind=body.kind.upper(), **_who())
    await db.commit()
    return APIResponse(data=data, message="Positions calculated.")


@router.get("/assessment-series/{series_id}/rankings", response_model=APIResponse[list[dict]])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER)
async def list_rankings(request: Request, series_id: uuid.UUID, kind: str | None = Query(None, max_length=12),
                        db: AsyncSession = Depends(get_db)):
    from app.services.ranking_service import get_ranking_service

    svc = get_ranking_service()
    await svc._can_run(db, **_who())
    s = await get_assessment_series_service().get_series(db, series_id)
    return APIResponse(data=[svc.run_dict(r) for r in await svc.latest(db, s, kind=kind.upper() if kind else None)])
