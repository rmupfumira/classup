"""Year-end rollover API.

Admin only, except a student's own history and class teachers' suggestions.
"""

import uuid
from datetime import date

from fastapi import APIRouter, BackgroundTasks, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.user import Role
from app.schemas.common import APIResponse
from app.services.year_end_service import get_year_end_service, send_parent_emails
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


class Recommendation(BaseModel):
    student_id: uuid.UUID
    outcome: str | None = None
    note: str | None = Field(None, max_length=500)


class CopySubjects(BaseModel):
    from_class_id: uuid.UUID
    to_class_id: uuid.UUID


class ReEnrol(BaseModel):
    class_id: uuid.UUID | None = None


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


@router.get("/recommendations", response_model=APIResponse)
@require_role(Role.TEACHER)
async def my_recommendations(db: AsyncSession = Depends(get_db)):
    return APIResponse(data=await get_year_end_service().recommendations(db))


@router.put("/recommendations", response_model=APIResponse)
@require_role(Role.TEACHER)
async def recommend(body: Recommendation, db: AsyncSession = Depends(get_db)):
    await get_year_end_service().recommend(db, body.student_id, body.outcome, body.note)
    return APIResponse(message="Suggestion saved")


@router.get("/leavers", response_model=APIResponse)
@require_role(Role.SCHOOL_ADMIN)
async def leavers(db: AsyncSession = Depends(get_db)):
    return APIResponse(data=await get_year_end_service().leavers(db))


@router.post("/students/{student_id}/re-enrol", response_model=APIResponse)
@require_role(Role.SCHOOL_ADMIN)
async def re_enrol(student_id: uuid.UUID, body: ReEnrol, db: AsyncSession = Depends(get_db)):
    await get_year_end_service().re_enrol(db, student_id, body.class_id)
    return APIResponse(message="Student re-enrolled")


@router.get("/setup", response_model=APIResponse)
@require_role(Role.SCHOOL_ADMIN)
async def setup(db: AsyncSession = Depends(get_db)):
    return APIResponse(data=await get_year_end_service().setup(db))


@router.post("/setup/copy-subjects", response_model=APIResponse)
@require_role(Role.SCHOOL_ADMIN)
async def copy_subjects(body: CopySubjects, db: AsyncSession = Depends(get_db)):
    copied = await get_year_end_service().copy_subjects(db, body.from_class_id, body.to_class_id)
    return APIResponse(data={"copied": copied})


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


@router.post("/{plan_id}/accept-recommendations", response_model=APIResponse)
@require_role(Role.SCHOOL_ADMIN)
async def accept_recommendations(
    plan_id: uuid.UUID, student_id: uuid.UUID | None = None, db: AsyncSession = Depends(get_db),
):
    used = await get_year_end_service().accept_recommendations(db, plan_id, student_id)
    return APIResponse(data={"used": used})


@router.post("/{plan_id}/move-teachers", response_model=APIResponse)
@require_role(Role.SCHOOL_ADMIN)
async def move_teachers(plan_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    return APIResponse(data=await get_year_end_service().move_teachers(db, plan_id))


@router.post("/{plan_id}/notify-parents", response_model=APIResponse)
@require_role(Role.SCHOOL_ADMIN)
async def notify_parents(
    plan_id: uuid.UUID, background: BackgroundTasks, db: AsyncSession = Depends(get_db),
):
    emails = await get_year_end_service().notify_parents(db, plan_id)
    # Commit before emailing: never tell parents about a notice that rolled back.
    await db.commit()
    background.add_task(send_parent_emails, emails)
    return APIResponse(data={"parents": len(emails)})
