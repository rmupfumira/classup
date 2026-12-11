"""The jobs the worker runs. Add new ones here (see ``app.jobs``)."""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.jobs import background, for_each_tenant, scheduled
from app.services import push_dispatch  # noqa: F401,E402  (push-on-notification ORM hooks in the worker)


@scheduled("year_end", hour={2}, minute={0},
           description="Move up schools on automatic year end whose new year has started")
async def year_end(ctx) -> dict:
    # Daily, so a school whose first day passed while the worker was down
    # still runs. Has its own per-school loop (it emails after commit).
    from app.services.year_end_service import run_due_year_ends

    from app.jobs import record_scheduled_outcomes

    results = await run_due_year_ends()
    await record_scheduled_outcomes(
        "year_end",
        {k: "Year end failed (see the worker logs)" for k, v in results.items() if v == "failed"},
        [k for k, v in results.items() if v != "failed"],
    )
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
           description="Mark overdue invoices and broken / completed payment arrangements "
                       "(reminders are billing_reminders)")
async def billing_overdue(ctx) -> dict:
    from app.services import billing_plan_service
    from app.services import notification_outbox_service as outbox
    from app.services.billing_service import get_billing_service

    svc = get_billing_service()

    async def one(db: AsyncSession, tenant_id: uuid.UUID):
        marked = await svc.check_overdue_invoices(db)
        # Payment arrangements: an instalment missed by the school's
        # setting -> BROKEN; paid off -> COMPLETED. Idempotent. A broken
        # one queues the family's "arrangement ended" notice: send it
        # once this school commits.
        plans = await billing_plan_service.mark_plans(db)
        if plans:
            await db.commit()
            await outbox.kick_pending(db)
        out = {"marked": marked} if marked else {}
        out.update({f"plans_{k}": v for k, v in plans.items()})
        return out or None

    return await for_each_tenant("billing_overdue", one, feature="billing")


@scheduled("billing_recurring", minute={5},
           description="Create each school's monthly invoices on its chosen day and hour")
async def billing_recurring(ctx) -> dict:
    # Hourly, so each school runs at its own local hour (settings.timezone).
    # Idempotent: a run record per month, the per-school invoice lock and
    # the one-charge-per-period index (see app/services/billing_schedule.py).
    from app.services.billing_schedule import run_for_school

    async def one(db: AsyncSession, tenant_id: uuid.UUID):
        return await run_for_school(db)

    return await for_each_tenant("billing_recurring", one, feature="billing")


@scheduled("billing_reminders", minute={5},
           description="Send payment reminders on each school's schedule, at its local send hour")
async def billing_reminders(ctx) -> dict:
    # Hourly; each school acts once its own clock reaches its send hour.
    # Idempotent: one billing_reminder_log row per invoice, step and
    # channel, so a re-run or retry sends nothing twice. Email / WhatsApp
    # are outbox rows, sent by the outbox after this school commits.
    from app.services import notification_outbox_service as outbox
    from app.services.billing_reminder_service import run_due_reminders

    async def one(db: AsyncSession, tenant_id: uuid.UUID):
        stats = await run_due_reminders(db, tenant_id)
        # Commit + send whenever outbox rows were written: reminders, or
        # an arrangement broken by the marking at the start of the run.
        if stats or outbox.has_pending_kick(db):
            await db.commit()
            await outbox.kick_pending(db)
        return stats

    return await for_each_tenant("billing_reminders", one, feature="billing")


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


@scheduled("knowledge_lifecycle", hour={1}, minute={45},
           description="Publish knowledge versions on their start date; stop serving "
                       "overdue or source-deleted ones")
async def knowledge_lifecycle(ctx) -> dict:
    # Daily (was knowledge_staleness). Publishes APPROVED versions whose
    # effective_from has come (pointer swap + supersede), marks published
    # versions REVIEW_OVERDUE / SOURCE_DELETED (so the WhatsApp assistant
    # stops quoting them) and tells the admins. Idempotent: already
    # published / marked versions are skipped.
    from app.services.knowledge_service import get_knowledge_service

    svc = get_knowledge_service()

    async def one(db: AsyncSession, tenant_id: uuid.UUID):
        return await svc.run_lifecycle(db, tenant_id)

    # Only schools with the AI assistant: the documents and the review page
    # (behind require_feature) are part of it, so no nagging without it.
    return await for_each_tenant("knowledge_lifecycle", one, feature="whatsapp_ai_enabled")


@scheduled("knowledge_ingest_sweep", minute={0, 10, 20, 30, 40, 50},
           description="Re-queue stuck knowledge uploads, index unindexed versions, "
                       "delete old chunk generations")
async def knowledge_ingest_sweep(ctx) -> dict:
    # Idempotent: a stuck upload is re-queued at most 3 times, then
    # EXTRACTION_FAILED (STUCK); old generations are only ever deleted.
    from app.services.knowledge_ingest import sweep

    return await sweep()


@background("knowledge_ingest", timeout=180, max_attempts=2, retry_delays=(30.0,),
            description="Extract, structure, chunk and index one uploaded knowledge version")
async def knowledge_ingest(ctx, version_id: str, tenant_id: str) -> str:
    # Queued by the upload (and the sweep / retry). Idempotent: a version
    # that is no longer UPLOADED / EXTRACTING is skipped.
    from app.services.knowledge_ingest import ingest_version

    return await ingest_version(version_id, tenant_id)


@background("knowledge_reindex", timeout=180, max_attempts=2, retry_delays=(30.0,),
            description="Rebuild one knowledge version's chunks as a new generation")
async def knowledge_reindex(ctx, version_id: str, tenant_id: str) -> int | None:
    from app.services.knowledge_ingest import reindex_version

    return await reindex_version(version_id, tenant_id)


@background("whatsapp_inbound", timeout=300,
            description="Answer one stored inbound WhatsApp message (bot / AI)")
async def whatsapp_inbound(ctx, inbound_id: str, lock_attempt: int = 0) -> None:
    # Queued by the webhook after the message row is committed (F-13).
    # Idempotent: a row already claimed (processed_at set) is skipped.
    from app.api.v1.whatsapp import process_stored_inbound

    await process_stored_inbound(inbound_id, lock_attempt=lock_attempt)


@background("whatsapp_inbound_requeue", timeout=60, max_attempts=1,
            description="Put a DEAD inbound WhatsApp message back in the queue (WA_PIPELINE_V2)")
async def whatsapp_inbound_requeue(ctx, inbound_id: str) -> bool:
    # The dead-letter row of a DEAD inbound names this job; "Re-run" on
    # /admin/jobs queues it. Idempotent: only a DEAD row is touched.
    from app.services.wa_bot.claims import requeue_dead

    return await requeue_dead(inbound_id)


@scheduled("wa_health_check", minute=set(range(0, 60, 5)), timeout=120,
           description="Check WhatsApp orchestrator health and email platform admins on alerts")
async def wa_health_check(ctx) -> dict:
    # Every 5 minutes, only with WA_PIPELINE_V2 on (otherwise the queues
    # are unused). Platform-wide. Idempotent: each alert is emailed at most
    # once an hour while it persists (state in system_settings, row-locked).
    from app.config import settings

    if not settings.wa_pipeline_v2:
        return {"skipped": "WA_PIPELINE_V2 off"}
    from app.database import get_db_context
    from app.services.wa_bot import health
    from app.utils.rls import rls_bypass

    with rls_bypass("jobs: WhatsApp health check (platform-wide)"):
        async with get_db_context() as db:
            return await health.check_and_notify(db)


@background("scheduled_rerun", timeout=600, max_attempts=1,
            description="Re-run a scheduled job from the dead-letter list (one school or all)")
async def scheduled_rerun(ctx, job_name: str, tenant_id: str | None = None):
    # Queued by /admin/jobs. No retries here: the scheduled job records
    # its own per-school failures as new dead letters. Scheduled jobs are
    # idempotent, so a re-run only does work that is still due.
    from app.jobs import _only_tenant, get_job

    job = get_job(job_name)
    if not job.scheduled:
        raise ValueError(f"{job_name} is not a scheduled job")
    token = _only_tenant.set(uuid.UUID(tenant_id) if tenant_id else None)
    try:
        return await job.func(ctx)
    finally:
        _only_tenant.reset(token)


@scheduled("whatsapp_retention", hour={3}, minute={15},
           description="Delete WhatsApp message logs older than the retention period")
async def whatsapp_retention(ctx) -> dict:
    # Platform-wide (the logs aren't tenant-scoped). Idempotent: only
    # rows older than WHATSAPP_RETENTION_DAYS (default 180) are touched.
    from app.database import get_db_context
    from app.services.whatsapp_log import (
        purge_delivery_records,
        purge_old_messages,
        retention_days,
    )
    from app.utils.rls import rls_bypass

    with rls_bypass("jobs: WhatsApp log retention (platform-wide)"):
        async with get_db_context() as db:
            stats = await purge_old_messages(db, days=retention_days())
            stats.update(await purge_delivery_records(db, days=retention_days()))
            # Conversation state untouched for 30 days (design §11.3).
            from app.services.wa_bot.conversation import purge_idle

            stats.update(await purge_idle(db))
            return stats


# Follow-ups already waiting in this process (inline mode only), so many
# kicks for one school don't stack up parallel retry chains.
_outbox_followups: set[tuple[str, str]] = set()


@background("notification_outbox", timeout=600, max_attempts=1,
            description="Send due parent notifications (email / WhatsApp) for one school")
async def notification_outbox(ctx, tenant_id: str, channel: str) -> dict:
    # Queued right after an attendance save commits. Idempotent: rows are
    # claimed with SKIP LOCKED, so overlapping runs never double-send.
    # No job-level retries: the outbox row carries its own retry schedule.
    from app.jobs import enqueue
    from app.services.notification_outbox_service import dispatch_until_idle, next_due_in

    tid = uuid.UUID(tenant_id)
    counts = await dispatch_until_idle(tid, channel)
    # Without a worker there is no per-minute sweep: schedule this school's
    # next retry here (in-process, deferred).
    if ctx.get("redis") is None:
        key = (tenant_id, channel)
        wait = await next_due_in(tid, channel)
        if wait is not None and key not in _outbox_followups:
            _outbox_followups.add(key)
            try:
                await enqueue("notification_outbox_followup", _defer_seconds=wait + 1,
                              tenant_id=tenant_id, channel=channel)
            except Exception:
                _outbox_followups.discard(key)
                raise
    return counts


@background("notification_outbox_followup", timeout=600, max_attempts=1,
            description="Retry a school's waiting notifications (used when no worker runs)")
async def notification_outbox_followup(ctx, tenant_id: str, channel: str) -> dict:
    _outbox_followups.discard((tenant_id, channel))
    return await notification_outbox(ctx, tenant_id=tenant_id, channel=channel)


@scheduled("notification_outbox_sweep", minute=set(range(60)),
           description="Send any parent notifications that are due (safety net + retries)")
async def notification_outbox_sweep(ctx) -> dict:
    # Every minute. Postgres is the record of what is owed, so anything a
    # lost kick, crashed worker or provider outage left behind goes out here.
    import logging

    from app.services.notification_outbox_service import dispatch_until_idle, schools_with_due

    results: dict = {}
    for tenant_id, channel in await schools_with_due():
        try:
            counts = await dispatch_until_idle(tenant_id, channel)
            results[f"{tenant_id}:{channel}"] = counts
        except Exception:
            logging.getLogger(__name__).exception(
                "outbox sweep failed for tenant %s %s", tenant_id, channel)
            results[f"{tenant_id}:{channel}"] = "failed"
    return results


@background("notification_outbox_school", timeout=600, max_attempts=1,
            description="Send whatever is due for one school (register page-load safety net)")
async def notification_outbox_school(ctx, tenant_id: str) -> dict:
    from app.database import async_session_factory
    from app.services.notification_outbox_service import dispatch_until_idle, has_due
    from app.utils.rls import tenant_scope

    tid = uuid.UUID(tenant_id)
    with tenant_scope(tid):
        async with async_session_factory() as db:
            channels = await has_due(db, tid)
    return {ch: await dispatch_until_idle(tid, ch) for ch in channels}


@background("push_notifications", timeout=120, max_attempts=1,
            description="Push new in-app notifications to the recipients' phones and browsers")
async def push_notifications(ctx, notification_ids: list[str]) -> dict:
    # Queued by push_dispatch's after-commit hook. One attempt: a retry
    # could push the same thing twice, which is worse than missing one.
    from app.services.push_dispatch import deliver

    return await deliver(notification_ids)


# ---------------------------------------------------------------------------
# Calendar automations (docs/school-calendar-automation-design.md)
# ---------------------------------------------------------------------------

@scheduled("automations_plan", minute={10},
           description="Plan each school's calendar automations for the next 60 days")
async def automations_plan(ctx) -> dict:
    # Hourly. Idempotent: one run row per automation × date occurrence
    # (unique); moved dates move open runs, removed dates cancel them.
    from app.services.automation_engine import plan_school

    return await for_each_tenant("automations_plan", plan_school)


@scheduled("automations_run", minute=set(range(0, 60, 5)),
           description="Run calendar automations that are due (leases, retries, late limits)")
async def automations_run(ctx) -> dict:
    # Every 5 minutes. Runs are claimed with SKIP LOCKED and a 15-minute
    # lease, so two workers (or a restarted one) never run a run twice.
    from app.services.automation_engine import execute_due

    return await execute_due()


@background("automation_run_retry", timeout=120, max_attempts=1,
            description="Put a failed calendar automation run back in the queue (due now)")
async def automation_run_retry(ctx, run_id: str) -> bool:
    # A FAILED run's dead-letter row names this job; "Re-run" on /admin/jobs
    # queues it. Idempotent: only a FAILED / MISSED run is touched.
    from app.services.automation_engine import requeue

    return await requeue(uuid.UUID(run_id))


@background("report_card_published", timeout=300, max_attempts=3, retry_delays=(30.0, 120.0),
            description="Email (with the PDF) + WhatsApp the parents of one published report card")
async def report_card_published(ctx, card_id: str, tenant_id: str, version: int) -> dict:
    # Queued after the publication commits (in-app notices are already in
    # that transaction). Idempotent per version: skipped once the card has
    # moved on; a retry after a partial send may repeat an email.
    from app.services.report_card_sources import send_published_notices

    return await send_published_notices(card_id, tenant_id, version)
