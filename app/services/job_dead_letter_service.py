"""Super admin view of the job dead-letter store (F-21).

Rows are written by ``app.jobs`` (``record_dead_letter``). Here: list
them, re-run one (queued for the worker through ``enqueue``, so the
in-process fallback applies when Redis is down) or dismiss one.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import NotFoundException, ValidationException
from app.models import JobDeadLetter, Tenant


def serialise(row: JobDeadLetter, tenant_name: str | None = None) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "job_name": row.job_name,
        "kind": row.kind,
        "kwargs": row.kwargs or {},
        "tenant_id": str(row.tenant_id) if row.tenant_id else None,
        "tenant_name": tenant_name,
        "error": row.error,
        "attempts": row.attempts,
        "failure_count": row.failure_count,
        "first_failed_at": row.first_failed_at.isoformat() if row.first_failed_at else None,
        "last_failed_at": row.last_failed_at.isoformat() if row.last_failed_at else None,
        "resolved_at": row.resolved_at.isoformat() if row.resolved_at else None,
        "resolution": row.resolution,
        "rerun_count": row.rerun_count,
    }


async def list_dead_letters(
    db: AsyncSession, *, include_resolved: bool = False, limit: int = 100,
) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit), 500))
    query = (
        select(JobDeadLetter, Tenant.name)
        .outerjoin(Tenant, Tenant.id == JobDeadLetter.tenant_id)
        .order_by(JobDeadLetter.last_failed_at.desc())
        .limit(limit)
    )
    if not include_resolved:
        query = query.where(JobDeadLetter.resolved_at.is_(None))
    rows = (await db.execute(query)).all()
    return [serialise(row, name) for row, name in rows]


async def count_open(db: AsyncSession) -> int:
    return int((await db.execute(
        select(func.count()).select_from(JobDeadLetter).where(JobDeadLetter.resolved_at.is_(None))
    )).scalar_one())


async def _get(db: AsyncSession, dead_letter_id: uuid.UUID) -> JobDeadLetter:
    row = await db.get(JobDeadLetter, dead_letter_id)
    if row is None:
        raise NotFoundException("Dead letter")
    return row


async def rerun(db: AsyncSession, dead_letter_id: uuid.UUID, *, user_id: uuid.UUID | None) -> dict:
    """Queue the job again and close the row. If it fails again, a new
    row is recorded. Returns the serialised row plus how it was queued."""
    from app.jobs import enqueue, get_job

    row = await _get(db, dead_letter_id)
    if row.resolved_at is not None:
        raise ValidationException("This dead letter is already closed")
    try:
        job = get_job(row.job_name)
    except KeyError:
        raise ValidationException(f"Job {row.job_name!r} no longer exists") from None

    # Close first: a re-run that fails again must open a new row, not
    # bump this one.
    row.resolved_at = datetime.now(timezone.utc)
    row.resolution = "RERUN"
    row.resolved_by = user_id
    row.rerun_count += 1
    await db.flush()

    if job.scheduled:
        how = await enqueue(
            "scheduled_rerun", job_name=row.job_name,
            tenant_id=str(row.tenant_id) if row.tenant_id else None,
        )
    else:
        how = await enqueue(row.job_name, **(row.kwargs or {}))
    return {**serialise(row), "queued": how}


async def dismiss(db: AsyncSession, dead_letter_id: uuid.UUID, *, user_id: uuid.UUID | None) -> dict:
    row = await _get(db, dead_letter_id)
    if row.resolved_at is None:
        row.resolved_at = datetime.now(timezone.utc)
        row.resolution = "DISMISSED"
        row.resolved_by = user_id
        await db.flush()
    return serialise(row)
