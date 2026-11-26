"""Year-end API: settings, run now, past runs, undo, telling parents.

Admin only, except a student's own history.
"""

import uuid
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.enrollment import RolloverTrigger
from app.models.user import Role
from app.schemas.common import APIResponse
from app.services.year_end_service import (
    get_year_end_service,
    send_admin_emails,
    send_parent_emails,
)
from app.utils.permissions import require_role

router = APIRouter()


class YearEndSettings(BaseModel):
    students: Literal["auto", "manual"] | None = None
    # "manual" is the old name for "stay"; still accepted.
    class_teachers: Literal["stay", "move_with_class", "manual"] | None = None
    subject_teachers: Literal["stay", "move_with_class", "manual"] | None = None
    stage_transition: Literal["auto_enrol", "enrol_fresh"] | None = None


class CopySubjects(BaseModel):
    from_class_id: uuid.UUID
    to_class_id: uuid.UUID


class ReEnrol(BaseModel):
    class_id: uuid.UUID | None = None


@router.get("", response_model=APIResponse)
@require_role(Role.SCHOOL_ADMIN)
async def overview(db: AsyncSession = Depends(get_db)):
    return APIResponse(data=await get_year_end_service().overview(db))


@router.get("/settings", response_model=APIResponse)
@require_role(Role.SCHOOL_ADMIN)
async def get_settings(db: AsyncSession = Depends(get_db)):
    svc = get_year_end_service()
    nxt = await svc.next_run(db)
    return APIResponse(data={
        **await svc.get_settings(db), "next_run": {**nxt, "date": nxt["date"].isoformat()}})


@router.put("/settings", response_model=APIResponse)
@require_role(Role.SCHOOL_ADMIN)
async def save_settings(body: YearEndSettings, db: AsyncSession = Depends(get_db)):
    svc = get_year_end_service()
    saved = await svc.save_settings(db, body.model_dump())
    nxt = await svc.next_run(db)
    await db.commit()
    return APIResponse(
        data={**saved, "next_run": {**nxt, "date": nxt["date"].isoformat()}},
        message="Year-end settings saved")


@router.post("/run", response_model=APIResponse)
@require_role(Role.SCHOOL_ADMIN)
async def run_now(background: BackgroundTasks, db: AsyncSession = Depends(get_db)):
    svc = get_year_end_service()
    rollover = await svc.run(db, RolloverTrigger.MANUAL)
    emails = await svc.notify_admins(db, rollover)
    data = svc.summary(rollover)
    # Commit before emailing: never report a run that rolled back.
    await db.commit()
    background.add_task(send_admin_emails, emails)
    return APIResponse(data=data, message="Everyone has moved up a year")


@router.get("/students/{student_id}/history", response_model=APIResponse)
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER, Role.PARENT)
async def student_history(student_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    return APIResponse(data=await get_year_end_service().history(db, student_id))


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


@router.post("/{run_id}/undo", response_model=APIResponse)
@require_role(Role.SCHOOL_ADMIN)
async def undo_run(run_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    return APIResponse(data=await get_year_end_service().undo(db, run_id))


@router.post("/{run_id}/dismiss-problems", response_model=APIResponse)
@require_role(Role.SCHOOL_ADMIN)
async def dismiss_problems(run_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    await get_year_end_service().dismiss_problems(db, run_id)
    return APIResponse(message="Dismissed")


@router.post("/{run_id}/notify-parents", response_model=APIResponse)
@require_role(Role.SCHOOL_ADMIN)
async def notify_parents(
    run_id: uuid.UUID, background: BackgroundTasks, db: AsyncSession = Depends(get_db),
):
    emails = await get_year_end_service().notify_parents(db, run_id)
    # Commit before emailing: never tell parents about a notice that rolled back.
    await db.commit()
    background.add_task(send_parent_emails, emails)
    return APIResponse(data={"parents": len(emails)})
