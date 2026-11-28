"""The jobs the worker runs. Add new ones here (see ``app.jobs``)."""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.jobs import for_each_tenant, scheduled


@scheduled("year_end", hour={2}, minute={0},
           description="Move up schools on automatic year end whose new year has started")
async def year_end(ctx) -> dict:
    # Daily, so a school whose first day passed while the worker was down
    # still runs. Has its own per-school loop (it emails after commit).
    from app.services.year_end_service import run_due_year_ends

    results = await run_due_year_ends()
    return {str(k): v for k, v in results.items()}


@scheduled("event_reminders", minute={0, 15, 30, 45},
           description="Send 24h and 1h event reminders")
async def event_reminders(ctx) -> dict:
    from app.services.event_service import send_due_reminders

    async def one(db: AsyncSession, tenant_id: uuid.UUID):
        stats = await send_due_reminders(db, tenant_id=tenant_id)
        return stats if any(stats.values()) else None

    return await for_each_tenant("event_reminders", one)


@scheduled("billing_overdue", hour={4}, minute={0},
           description="Mark overdue invoices and send overdue reminders")
async def billing_overdue(ctx) -> dict:
    from app.services.billing_service import get_billing_service

    svc = get_billing_service()

    async def one(db: AsyncSession, tenant_id: uuid.UUID):
        marked = await svc.check_overdue_invoices(db)
        reminded = await svc.send_overdue_reminders(db)
        return {"marked": marked, "reminded": reminded} if marked or reminded else None

    return await for_each_tenant("billing_overdue", one, feature="billing")


@scheduled("notifications_archive", hour={3}, minute={30},
           description="Archive in-app notifications older than 12 months")
async def notifications_archive(ctx) -> dict:
    # Owner ruling Q-C3: the inbox keeps 12 months. Older rows are
    # archived (archived_at set), never deleted. Idempotent: archived
    # rows are skipped, so a re-run or a missed day changes nothing.
    from app.services.notification_service import get_notification_service

    svc = get_notification_service()

    async def one(db: AsyncSession, tenant_id: uuid.UUID):
        archived = await svc.archive_old(db, tenant_id)
        return {"archived": archived} if archived else None

    return await for_each_tenant("notifications_archive", one)
