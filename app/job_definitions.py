"""The jobs the worker runs. Add new ones here (see ``app.jobs``)."""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.jobs import background, for_each_tenant, scheduled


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


@background("whatsapp_inbound", timeout=300,
            description="Answer one stored inbound WhatsApp message (bot / AI)")
async def whatsapp_inbound(ctx, inbound_id: str, lock_attempt: int = 0) -> None:
    # Queued by the webhook after the message row is committed (F-13).
    # Idempotent: a row already claimed (processed_at set) is skipped.
    from app.api.v1.whatsapp import process_stored_inbound

    await process_stored_inbound(inbound_id, lock_attempt=lock_attempt)


@scheduled("whatsapp_retention", hour={3}, minute={15},
           description="Delete WhatsApp message logs older than the retention period")
async def whatsapp_retention(ctx) -> dict:
    # Platform-wide (the logs aren't tenant-scoped). Idempotent: only
    # rows older than WHATSAPP_RETENTION_DAYS (default 180) are touched.
    from app.database import get_db_context
    from app.services.whatsapp_log import purge_old_messages, retention_days
    from app.utils.rls import rls_bypass

    with rls_bypass("jobs: WhatsApp log retention (platform-wide)"):
        async with get_db_context() as db:
            return await purge_old_messages(db, days=retention_days())
