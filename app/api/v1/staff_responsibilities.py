"""Head / deputy head assignments (school admins).

docs/assessment-reporting-design.md §3 (owner decision D2, 2026-12-11).
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.user import Role
from app.schemas.common import APIResponse
from app.services import staff_responsibility_service as svc
from app.utils.permissions import require_role
from app.utils.tenant_context import get_current_user_id

router = APIRouter(prefix="/staff-responsibilities", tags=["Staff responsibilities"])


class AssignIn(BaseModel):
    user_id: uuid.UUID
    responsibility: str


@router.get("", response_model=APIResponse[list[dict]])
@require_role(Role.SCHOOL_ADMIN)
async def list_responsibilities(request: Request, db: AsyncSession = Depends(get_db)):
    return APIResponse(data=[svc.to_dict(r) for r in await svc.list_live(db)])


@router.post("", response_model=APIResponse[dict], status_code=201)
@require_role(Role.SCHOOL_ADMIN)
async def assign_responsibility(request: Request, body: AssignIn, db: AsyncSession = Depends(get_db)):
    row = await svc.assign(db, user_id=body.user_id, responsibility=body.responsibility,
                           assigned_by=get_current_user_id())
    await db.commit()
    return APIResponse(data=svc.to_dict(row), message=f"{svc.LABELS[row.responsibility]} assigned.")


@router.delete("/{responsibility_id}", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN)
async def remove_responsibility(request: Request, responsibility_id: uuid.UUID,
                                db: AsyncSession = Depends(get_db)):
    await svc.remove(db, responsibility_id)
    await db.commit()
    return APIResponse(data={"id": str(responsibility_id)}, message="Removed.")
