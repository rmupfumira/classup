"""Year-end rollover API (school admins only, except a student's history)."""

import uuid
from datetime import date

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.user import Role
from app.schemas.common import APIResponse
from app.services.year_end_service import get_year_end_service
from app.utils.permissions import require_role

router = APIRouter()


class CreatePlan(BaseModel):
    to_year: int = Field(..., ge=2020, le=2100)
    effective_date: date


class PlanDate(BaseModel):
    effective_date: date


class ClassDecision(BaseModel):
    from_class_id: uuid.UUID | None = None
    outcome: str
    to_class_id: uuid.UUID | None = None


class StudentDecision(BaseModel):
    student_id: uuid.UUID
    outcome: str
    to_class_id: uuid.UUID | None = None
    note: str | None = Field(None, max_length=500)


@router.get("", response_model=APIResponse)
@require_role(Role.SCHOOL_ADMIN)
async def list_plans(db: AsyncSession = Depends(get_db)):
    svc = get_year_end_service()
    return APIResponse(data={
        "defaults": await svc.defaults(db),
        "plans": [svc.summary(r) for r in await svc.list_rollovers(db)],
    })


@router.post("", response_model=APIResponse, status_code=201)
@require_role(Role.SCHOOL_ADMIN)
async def create_plan(body: CreatePlan, db: AsyncSession = Depends(get_db)):
    svc = get_year_end_service()
    return APIResponse(data=svc.summary(await svc.create(db, body.to_year, body.effective_date)))


@router.get("/students/{student_id}/history", response_model=APIResponse)
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER, Role.PARENT)
async def student_history(student_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    return APIResponse(data=await get_year_end_service().history(db, student_id))


@router.get("/{plan_id}", response_model=APIResponse)
@require_role(Role.SCHOOL_ADMIN)
async def get_plan(plan_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    return APIResponse(data=await get_year_end_service().detail(db, plan_id))


@router.put("/{plan_id}", response_model=APIResponse)
@require_role(Role.SCHOOL_ADMIN)
async def set_plan_date(plan_id: uuid.UUID, body: PlanDate, db: AsyncSession = Depends(get_db)):
    await get_year_end_service().set_date(db, plan_id, body.effective_date)
    return APIResponse(message="Start date saved")


@router.delete("/{plan_id}", response_model=APIResponse)
@require_role(Role.SCHOOL_ADMIN)
async def discard_plan(plan_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    await get_year_end_service().discard(db, plan_id)
    return APIResponse(message="Plan discarded")


@router.put("/{plan_id}/class", response_model=APIResponse)
@require_role(Role.SCHOOL_ADMIN)
async def set_class(plan_id: uuid.UUID, body: ClassDecision, db: AsyncSession = Depends(get_db)):
    changed = await get_year_end_service().set_class(
        db, plan_id, body.from_class_id, body.outcome, body.to_class_id)
    return APIResponse(data={"changed": changed})


@router.put("/{plan_id}/student", response_model=APIResponse)
@require_role(Role.SCHOOL_ADMIN)
async def set_student(plan_id: uuid.UUID, body: StudentDecision, db: AsyncSession = Depends(get_db)):
    await get_year_end_service().set_student(
        db, plan_id, body.student_id, body.outcome, body.to_class_id, body.note)
    return APIResponse(message="Saved")


@router.post("/{plan_id}/apply", response_model=APIResponse)
@require_role(Role.SCHOOL_ADMIN)
async def apply_plan(plan_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    return APIResponse(data=await get_year_end_service().apply(db, plan_id))


@router.post("/{plan_id}/undo", response_model=APIResponse)
@require_role(Role.SCHOOL_ADMIN)
async def undo_plan(plan_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    return APIResponse(data=await get_year_end_service().undo(db, plan_id))
