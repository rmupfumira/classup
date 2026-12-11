"""Term report cards: class teacher board, head approval, publication,
card view (docs/assessment-reporting-design.md §6–§8, phase 6).

Who may act is checked in ``report_card_service`` (class teacher of the
class, head / deputy head, admin). Parents read published cards only.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.user import Role
from app.schemas.common import APIResponse
from app.services.report_card_service import get_report_card_service
from app.utils.permissions import require_role
from app.utils.tenant_context import get_current_user_id, get_current_user_role

router = APIRouter(tags=["Report cards"])


def _who():
    return {"user_id": get_current_user_id(), "role": get_current_user_role()}


async def _series(db, series_id):
    return await get_report_card_service().series(db, series_id)


class RemarkIn(BaseModel):
    class_remark: str | None = Field(None, max_length=1000)
    extras: dict[str, str] | None = None


class CardIdsIn(BaseModel):
    card_ids: list[uuid.UUID] | None = None


class ReturnIn(BaseModel):
    reason: str = Field(..., min_length=1, max_length=1000)


class HeadCommentIn(BaseModel):
    card_ids: list[uuid.UUID]
    comment: str = Field("", max_length=1000)


class ExceptionIn(BaseModel):
    reason: str = Field(..., min_length=1, max_length=500)
    subject_id: uuid.UUID | None = None


class PublishIn(BaseModel):
    class_id: uuid.UUID | None = None
    card_ids: list[uuid.UUID] | None = None


# -- class teacher ----------------------------------------------------------

@router.get("/assessment-series/{series_id}/classes/{class_id}/report-cards", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER)
async def class_board(request: Request, series_id: uuid.UUID, class_id: uuid.UUID,
                      db: AsyncSession = Depends(get_db)):
    data = await get_report_card_service().board(db, await _series(db, series_id), class_id, **_who())
    await db.commit()
    return APIResponse(data=data)


@router.put("/report-cards/{card_id}/remark", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER)
async def save_remark(request: Request, card_id: uuid.UUID, body: RemarkIn, db: AsyncSession = Depends(get_db)):
    card = await get_report_card_service().save_remark(db, card_id, remark=body.class_remark,
                                                       extras=body.extras, **_who())
    await db.commit()
    return APIResponse(data={"card_id": str(card.id), "status": card.status}, message="Saved.")


@router.post("/assessment-series/{series_id}/classes/{class_id}/report-cards/submit",
             response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER)
async def submit_to_head(request: Request, series_id: uuid.UUID, class_id: uuid.UUID, body: CardIdsIn,
                         db: AsyncSession = Depends(get_db)):
    data = await get_report_card_service().submit_to_head(db, await _series(db, series_id), class_id,
                                                          card_ids=body.card_ids, **_who())
    await db.commit()
    return APIResponse(data=data, message=f"{data['submitted']} report(s) sent to the head.")


# -- head -------------------------------------------------------------------

@router.get("/assessment-series/{series_id}/report-progress", response_model=APIResponse[list[dict]])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER)
async def report_progress(request: Request, series_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    data = await get_report_card_service().progress(db, await _series(db, series_id), **_who())
    await db.commit()
    return APIResponse(data=data)


@router.get("/assessment-series/{series_id}/classes/{class_id}/approval", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER)
async def head_cards(request: Request, series_id: uuid.UUID, class_id: uuid.UUID,
                     db: AsyncSession = Depends(get_db)):
    data = await get_report_card_service().head_cards(db, await _series(db, series_id), class_id, **_who())
    await db.commit()
    return APIResponse(data=data)


@router.post("/report-cards/approve", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER)
async def approve(request: Request, body: CardIdsIn, db: AsyncSession = Depends(get_db)):
    n = await get_report_card_service().approve(db, body.card_ids or [], **_who())
    await db.commit()
    return APIResponse(data={"approved": n}, message=f"{n} report(s) approved.")


@router.post("/report-cards/{card_id}/return", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER)
async def return_card(request: Request, card_id: uuid.UUID, body: ReturnIn, db: AsyncSession = Depends(get_db)):
    card = await get_report_card_service().return_card(db, card_id, reason=body.reason, **_who())
    await db.commit()
    return APIResponse(data={"card_id": str(card.id), "status": card.status},
                       message="Returned to the class teacher.")


@router.put("/report-cards/head-comment", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER)
async def head_comment(request: Request, body: HeadCommentIn, db: AsyncSession = Depends(get_db)):
    n = await get_report_card_service().set_head_comment(db, body.card_ids, comment=body.comment, **_who())
    await db.commit()
    return APIResponse(data={"updated": n}, message="Comment saved.")


@router.post("/report-cards/{card_id}/exception", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER)
async def add_exception(request: Request, card_id: uuid.UUID, body: ExceptionIn,
                        db: AsyncSession = Depends(get_db)):
    card = await get_report_card_service().add_exception(db, card_id, reason=body.reason,
                                                         subject_id=body.subject_id, **_who())
    await db.commit()
    return APIResponse(data={"card_id": str(card.id), "exceptions": card.exceptions},
                       message="Exception recorded.")


@router.post("/assessment-series/{series_id}/publish", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER)
async def publish(request: Request, series_id: uuid.UUID, body: PublishIn, db: AsyncSession = Depends(get_db)):
    from app.jobs import enqueue
    from app.utils.tenant_context import get_tenant_id

    svc = get_report_card_service()
    data = await svc.publish(db, await _series(db, series_id), class_id=body.class_id,
                             card_ids=body.card_ids, **_who())
    await db.commit()
    for card_id, version in data.pop("cards", []):
        await enqueue("report_card_published", card_id=card_id, tenant_id=str(get_tenant_id()), version=version)
    msg = f"{data['published']} report(s) published."
    if data.get("repositioned"):
        msg += f" {data['repositioned']} other report(s) updated for new positions."
    return APIResponse(data=data, message=msg)


class AmendIn(BaseModel):
    card_ids: list[uuid.UUID]
    reason: str = Field(..., min_length=1, max_length=1000)
    subject_id: uuid.UUID | None = None


@router.post("/report-cards/amend", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER)
async def amend(request: Request, body: AmendIn, db: AsyncSession = Depends(get_db)):
    data = await get_report_card_service().amend(db, body.card_ids, reason=body.reason,
                                                 subject_id=body.subject_id, **_who())
    await db.commit()
    return APIResponse(data=data, message=f"{data['amended']} report(s) reopened for an amendment.")


@router.get("/report-cards/{card_id}/versions", response_model=APIResponse[list[dict]])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER)
async def versions(request: Request, card_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    return APIResponse(data=await get_report_card_service().versions(db, card_id, **_who()))


# -- reading ----------------------------------------------------------------

@router.get("/report-cards/{card_id}", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER, Role.PARENT)
async def view_card(request: Request, card_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    data = await get_report_card_service().view(db, card_id, **_who())
    await db.commit()
    return APIResponse(data=data)
