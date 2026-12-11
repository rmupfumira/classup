"""Head / deputy head assignments (docs/assessment-reporting-design.md §3, D2).

School admins mark staff members as Head or Deputy head. The responsibility
is what lets a teacher review, comment on, approve and publish term reports
school-wide (``assessment_access.is_head``); school admins may always act
as head too. Several deputies are allowed; one live head row per person per
responsibility (unique index). Removing is a soft delete so the history of
who approved what keeps its meaning.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import ConflictException, NotFoundException, ValidationException
from app.models.staff_responsibility import RESPONSIBILITIES, StaffResponsibility
from app.models.user import Role, User
from app.utils.tenant_context import get_tenant_id

LABELS = {"HEAD": "Head", "DEPUTY_HEAD": "Deputy head"}
STAFF_ROLES = (Role.TEACHER.value, Role.SCHOOL_ADMIN.value)


def to_dict(row: StaffResponsibility) -> dict:
    u = row.user
    return {
        "id": str(row.id),
        "user_id": str(row.user_id),
        "name": f"{u.first_name} {u.last_name}".strip() if u else "",
        "role": u.role if u else None,
        "responsibility": row.responsibility,
        "label": LABELS.get(row.responsibility, row.responsibility),
        "assigned_at": row.created_at.isoformat() if row.created_at else None,
    }


async def list_live(db: AsyncSession) -> list[StaffResponsibility]:
    rows = (await db.execute(
        select(StaffResponsibility)
        .join(User, User.id == StaffResponsibility.user_id)
        .where(
            StaffResponsibility.tenant_id == get_tenant_id(),
            StaffResponsibility.deleted_at.is_(None),
            User.deleted_at.is_(None),
        )
        .order_by(StaffResponsibility.responsibility, User.last_name, User.first_name)
    )).scalars().all()
    return list(rows)


async def assign(
    db: AsyncSession, *, user_id: uuid.UUID, responsibility: str, assigned_by: uuid.UUID | None,
) -> StaffResponsibility:
    responsibility = (responsibility or "").upper()
    if responsibility not in RESPONSIBILITIES:
        raise ValidationException("Choose Head or Deputy head.")
    tenant_id = get_tenant_id()
    user = (await db.execute(
        select(User).where(
            User.id == user_id, User.tenant_id == tenant_id,
            User.deleted_at.is_(None), User.is_active.is_(True),
        )
    )).scalar_one_or_none()
    if user is None:
        raise NotFoundException("Staff member")
    if user.role not in STAFF_ROLES:
        raise ValidationException("Only a teacher or school admin can be head or deputy head.")
    existing = (await db.execute(
        select(StaffResponsibility).where(
            StaffResponsibility.tenant_id == tenant_id,
            StaffResponsibility.user_id == user_id,
            StaffResponsibility.responsibility == responsibility,
            StaffResponsibility.deleted_at.is_(None),
        )
    )).scalar_one_or_none()
    if existing is not None:
        raise ConflictException(f"{user.first_name} {user.last_name} is already {LABELS[responsibility].lower()}.")
    row = StaffResponsibility(
        tenant_id=tenant_id, user_id=user_id, responsibility=responsibility, assigned_by=assigned_by,
    )
    db.add(row)
    await db.flush()
    await db.refresh(row)
    return row


async def remove(db: AsyncSession, responsibility_id: uuid.UUID) -> None:
    row = (await db.execute(
        select(StaffResponsibility).where(
            StaffResponsibility.id == responsibility_id,
            StaffResponsibility.tenant_id == get_tenant_id(),
            StaffResponsibility.deleted_at.is_(None),
        )
    )).scalar_one_or_none()
    if row is None:
        raise NotFoundException("Responsibility")
    row.deleted_at = datetime.now(timezone.utc)
    await db.flush()
