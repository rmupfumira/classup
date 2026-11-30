"""Connect WhatsApp (F-02): the signed-in user's own WhatsApp link.

GET  /api/v1/profile/whatsapp             status (polled by the profile page)
POST /api/v1/profile/whatsapp/code        issue a LINK CLASSUP code
POST /api/v1/profile/whatsapp/disconnect  opt out + clear verification

Only ever acts on the caller's own user row on the current tenant.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.exceptions import NotFoundException
from app.models import User
from app.models.user import Role
from app.schemas.common import APIResponse
from app.services import whatsapp_verification as wa_verify
from app.utils.permissions import require_role
from app.utils.tenant_context import get_current_user_id, get_tenant_id

router = APIRouter(prefix="/profile/whatsapp", tags=["WhatsApp link"])

_ROLES = (Role.SCHOOL_ADMIN, Role.TEACHER, Role.PARENT)


class LinkCodeRequest(BaseModel):
    phone: str = Field(..., min_length=1, max_length=50)

    @field_validator("phone")
    @classmethod
    def _e164(cls, v: str) -> str:
        from app.utils.phone import PhoneValidationError, normalise_phone
        try:
            n = normalise_phone(v)
        except PhoneValidationError as e:
            raise ValueError(str(e))
        if not n:
            raise ValueError("Enter your WhatsApp number.")
        return n


async def _me(db: AsyncSession) -> User:
    tenant_id = get_tenant_id()
    user = (await db.execute(
        select(User).where(
            User.id == get_current_user_id(),
            User.tenant_id == tenant_id,
            User.deleted_at.is_(None),
        )
    )).scalar_one_or_none()
    if user is None:
        raise NotFoundException("User")
    return user


async def status_payload(db: AsyncSession, user: User) -> dict:
    status = wa_verify.verification_status(user)
    return {
        "status": status.value,
        "connected": status is wa_verify.Status.CONNECTED,
        "whatsapp_phone": user.whatsapp_phone,
        "verified_at": user.whatsapp_verified_at.isoformat() if user.whatsapp_verified_at else None,
        "opted_in": bool(user.whatsapp_opted_in),
        "available": await wa_verify.whatsapp_available(db, user),
    }


@router.get("")
@require_role(*_ROLES)
async def get_status(db: AsyncSession = Depends(get_db)) -> APIResponse:
    user = await _me(db)
    return APIResponse(status="success", data=await status_payload(db, user))


@router.post("/code")
@require_role(*_ROLES)
async def create_code(body: LinkCodeRequest, db: AsyncSession = Depends(get_db)) -> APIResponse:
    user = await _me(db)
    if not await wa_verify.whatsapp_available(db, user):
        raise wa_verify.LinkCodeError("WhatsApp isn't turned on for your school yet.", 409)
    issued = await wa_verify.issue_code(db, user, body.phone)
    await db.commit()
    return APIResponse(
        status="success",
        data={
            "code": issued.code,
            "phone": issued.phone,
            "message": issued.message,
            "wa_link": issued.wa_link,
            "expires_at": issued.expires_at.isoformat(),
            "consent_wording": wa_verify.CONSENT_WORDING,
        },
    )


@router.post("/disconnect")
@require_role(*_ROLES)
async def disconnect(db: AsyncSession = Depends(get_db)) -> APIResponse:
    user = await _me(db)
    wa_verify.disconnect(user)
    await db.commit()
    return APIResponse(
        status="success",
        message="WhatsApp disconnected.",
        data=await status_payload(db, user),
    )
