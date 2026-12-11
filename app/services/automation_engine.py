"""Calendar automation engine: plan, claim, run, record.

docs/school-calendar-automation-design.md §2.3, §2.5.

* **Plan** (hourly, per school): every ACTIVE automation × every
  milestone of its event that passes its filter → one ``automation_runs``
  row per occurrence, due at (milestone date + offset) at the school's
  local run time, within the next ``PLAN_HORIZON_DAYS``. Insert-if-absent
  on ``UNIQUE(automation_id, occurrence_key)``: planning twice changes
  nothing. A moved date moves the open run; a removed date cancels it.
  Occurrences due before the automation was switched on are never planned.
* **Claim** (every 5 minutes): due runs (and RUNNING ones whose lease ran
  out) are claimed with ``FOR UPDATE SKIP LOCKED``: RUNNING, attempt + 1,
  15-minute lease. Past its late limit a run is MISSED instead (the worker
  was down too long; an admin can still run it by hand).
* **Run**: in one transaction per run — re-check the automation is
  ACTIVE, the feature on, the conditions true; run the action; write the
  result, an audit row and SUCCEEDED / PARTIAL / SKIPPED. Anything the
  action wrote commits with it or not at all. An error rolls everything
  back; the run waits 5 then 30 minutes (RETRY_WAIT) and is FAILED after
  ``MAX_ATTEMPTS`` — then school admins get an in-app notice and a
  dead-letter row is kept for the platform.
"""

from __future__ import annotations

import logging
import uuid
from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Tenant, User
from app.models.school_calendar import Automation, AutomationRun
from app.models.user import Role
from app.services import automation_actions as actions_mod
from app.services import calendar_events

logger = logging.getLogger(__name__)

PLAN_HORIZON_DAYS = 60
LEASE = timedelta(minutes=15)
MAX_ATTEMPTS = 3
RETRY_DELAYS = (timedelta(minutes=5), timedelta(minutes=30))
CLAIM_BATCH = 10
DEAD_LETTER_JOB = "automation_run_retry"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def parse_hhmm(value: str | None) -> time:
    try:
        hh, mm = str(value or "07:00").split(":")
        return time(int(hh), int(mm))
    except (TypeError, ValueError):
        return time(7, 0)


def due_at_for(day: date, run_at_local: str | None, tz) -> datetime:
    """The UTC moment a run is due: ``day`` at the school's local time."""
    return datetime.combine(day, parse_hhmm(run_at_local), tzinfo=tz).astimezone(timezone.utc)


def late_limit_for(spec, due_at: datetime) -> datetime:
    hours = spec.late_limit_hours if spec else 24
    return due_at + timedelta(hours=hours)


# ---------------------------------------------------------------------------
# Milestones for one school
# ---------------------------------------------------------------------------

async def school_milestones(db: AsyncSession, tenant: Tenant, today: date) -> list:
    from app.services import academic_calendar

    years = [today.year - 1, today.year, today.year + 1]
    items = await academic_calendar.load_items(db, tenant.id, date(years[0], 1, 1), date(years[-1], 12, 31))
    calendars = await academic_calendar.year_calendars(db, tenant, years, items=items)
    return calendar_events.milestones(calendars, items)


def occurrences(automation: Automation, milestones: list) -> list:
    """(milestone, due date) pairs for one automation, all loaded years."""
    out = []
    for m in milestones:
        if m.event == automation.trigger_event and calendar_events.matches(m, automation.milestone_filter):
            out.append((m, m.on + timedelta(days=int(automation.offset_days or 0))))
    return out


# ---------------------------------------------------------------------------
# Planner
# ---------------------------------------------------------------------------

async def ensure_builtins(db: AsyncSession, tenant: Tenant, now: datetime) -> int:
    """Create the school's built-in automations (``automation_service.BUILTINS``)
    that it has never had. Any row with that template key, whatever its
    status, counts: an archived built-in stays archived. Activated as of
    the action's late limit ago, so a date due just before this first
    run (e.g. right after a deploy) still catches up."""
    from app.services.automation_service import BUILTINS, TEMPLATES

    have = set((await db.execute(select(Automation.template_key).where(
        Automation.tenant_id == tenant.id, Automation.template_key.in_(BUILTINS),
    ))).scalars())
    made = 0
    for key in BUILTINS:
        if key in have:
            continue
        t = TEMPLATES[key]
        spec = actions_mod.get(t["action"])
        db.add(Automation(
            id=uuid.uuid4(), tenant_id=tenant.id, name=t["name"], trigger_event=t["trigger_event"],
            offset_days=t["offset_days"], run_at_local=t["run_at_local"], action=t["action"],
            params=spec.check_params(dict(t["params"])), milestone_filter={}, conditions=[],
            status="ACTIVE", template_key=key,
            activated_at=now - timedelta(hours=spec.late_limit_hours),
        ))
        made += 1
    if made:
        await db.flush()
        logger.info("automations: school %s got %d built-in automation(s)", tenant.id, made)
    return made


async def plan_school(db: AsyncSession, tenant_id: uuid.UUID, now: datetime | None = None) -> dict:
    """Plan / re-plan one school's runs (caller commits). Returns counts."""
    from app.utils.tenant_dates import tenant_today, tenant_tz

    now = now or _now()
    tenant = await db.get(Tenant, tenant_id)
    if tenant is None:
        return {}
    await ensure_builtins(db, tenant, now)
    autos = list((await db.execute(select(Automation).where(
        Automation.tenant_id == tenant_id, Automation.deleted_at.is_(None),
        Automation.status == "ACTIVE",
    ))).scalars())
    if not autos:
        return {}
    tz = tenant_tz(tenant)
    today = tenant_today(tenant, now)
    horizon = today + timedelta(days=PLAN_HORIZON_DAYS)
    ms = await school_milestones(db, tenant, today)
    counts = {"planned": 0, "moved": 0, "cancelled": 0}

    for auto in autos:
        spec = actions_mod.get(auto.action)
        occ = occurrences(auto, ms)
        wanted = {m.occurrence_key: (m, d) for m, d in occ}
        open_runs = {r.occurrence_key: r for r in (await db.execute(select(AutomationRun).where(
            AutomationRun.tenant_id == tenant_id, AutomationRun.automation_id == auto.id,
            AutomationRun.status.in_(("PLANNED", "RETRY_WAIT")),
        ))).scalars()}

        # Open runs whose date moved or disappeared.
        for key, run in open_runs.items():
            if key not in wanted:
                run.status, run.finished_at = "CANCELLED", now
                run.note = "The date is no longer on the calendar."
                counts["cancelled"] += 1
                continue
            m, day = wanted[key]
            due = due_at_for(day, auto.run_at_local, tz)
            if run.status == "PLANNED" and run.triggered_by is None and run.due_at != due:
                run.due_at, run.late_limit_at = due, late_limit_for(spec, due)
                run.milestone_snapshot = m.snapshot()
                counts["moved"] += 1

        # New occurrences inside the planning window.
        floor = max(now - timedelta(hours=spec.late_limit_hours if spec else 24),
                    auto.activated_at or now)
        for key, (m, day) in wanted.items():
            if key in open_runs or day > horizon:
                continue
            due = due_at_for(day, auto.run_at_local, tz)
            if due < floor:
                continue
            res = await db.execute(pg_insert(AutomationRun).values(
                id=uuid.uuid4(), tenant_id=tenant_id, automation_id=auto.id,
                occurrence_key=key, milestone_key=m.key, milestone_snapshot=m.snapshot(),
                due_at=due, late_limit_at=late_limit_for(spec, due), status="PLANNED",
            ).on_conflict_do_nothing(constraint="uq_automation_runs_occurrence"))
            counts["planned"] += res.rowcount or 0
    await db.flush()
    return {k: v for k, v in counts.items() if v}


# ---------------------------------------------------------------------------
# Claim + execute
# ---------------------------------------------------------------------------

def _claimable(tenant_id: uuid.UUID, now: datetime):
    return select(AutomationRun).where(
        AutomationRun.tenant_id == tenant_id,
        or_(
            (AutomationRun.status.in_(("PLANNED", "RETRY_WAIT"))) & (AutomationRun.due_at <= now),
            (AutomationRun.status == "RUNNING") & (AutomationRun.lease_until < now),
        ),
    ).order_by(AutomationRun.due_at).limit(CLAIM_BATCH).with_for_update(skip_locked=True)


async def claim_school(db: AsyncSession, tenant_id: uuid.UUID, now: datetime | None = None) -> list:
    """Claim due runs of one school (caller commits). Returns
    [(run_id, attempt)] to execute; MISSED / exhausted runs are settled."""
    now = now or _now()
    claimed, settled = [], []
    for run in (await db.execute(_claimable(tenant_id, now))).scalars():
        if run.status != "RUNNING" and run.late_limit_at and now > run.late_limit_at \
                and run.triggered_by is None:
            run.status, run.finished_at = "MISSED", now
            run.note = "Not run in time (the scheduler was unavailable). You can run it by hand."
            settled.append(run)
            continue
        if run.status == "RUNNING" and run.attempts >= MAX_ATTEMPTS:
            run.status, run.finished_at, run.lease_until = "FAILED", now, None
            run.error = run.error or "The run stopped part-way too many times."
            settled.append(run)
            continue
        run.status, run.attempts = "RUNNING", run.attempts + 1
        run.lease_until, run.started_at = now + LEASE, now
        claimed.append((run.id, run.attempts))
    for run in settled:
        await _tell_admins_failed(db, run)
    await db.flush()
    return claimed


async def _condition_failed(ctx) -> str | None:
    """The first unmet condition, in school words (None = all met)."""
    for cond in ctx.automation.conditions or []:
        kind = (cond or {}).get("type") if isinstance(cond, dict) else None
        if kind == "school_day":
            from app.services import academic_calendar

            day = ctx.today
            cal = await academic_calendar.year_calendar(ctx.db, ctx.tenant, day.year)
            off = day.weekday() >= 5 or cal is None or cal.term_for(day) is None or any(
                h.start <= day <= h.end for h in cal.holidays)
            if off:
                return "Not a school day."
    return None


async def execute_run(run_id: uuid.UUID, attempt: int, *, session_factory=None,
                      now: datetime | None = None) -> str:
    """Run one claimed run in its own transaction. Returns the final status."""
    from app.database import async_session_factory
    from app.services import notification_outbox_service as outbox
    from app.utils.tenant_dates import tenant_today

    factory = session_factory or async_session_factory
    now = now or _now()
    async with factory() as db:
        run = (await db.execute(select(AutomationRun).where(AutomationRun.id == run_id)
                                .with_for_update())).scalar_one_or_none()
        # Fencing: someone else re-claimed it after our lease ran out.
        if run is None or run.status != "RUNNING" or run.attempts != attempt:
            await db.rollback()
            return "LOST"
        auto = await db.get(Automation, run.automation_id)
        tenant = await db.get(Tenant, run.tenant_id)
        spec = actions_mod.get(auto.action) if auto else None
        status, summary, details, error = None, "", {}, None

        if auto is None or auto.deleted_at is not None or auto.status != "ACTIVE":
            status, summary = "CANCELLED", "The automation is no longer active."
        elif spec is None:
            status, error = "FAILED", f"Unknown action {auto.action}."
        elif not actions_mod.feature_on(tenant, spec.feature):
            status, summary = "SKIPPED", "This feature is switched off for the school."
        else:
            try:
                params = spec.check_params(auto.params or {})
            except actions_mod.ParamsError as exc:
                status, error = "FAILED", exc.message
            else:
                ctx = actions_mod.ActionContext(
                    db=db, tenant=tenant, automation=auto, run=run,
                    milestone=run.milestone_snapshot or {}, today=tenant_today(tenant, now),
                    params=params,
                )
                unmet = await _condition_failed(ctx)
                if unmet:
                    status, summary = "SKIPPED", unmet
                else:
                    try:
                        result = await _run_action(spec, ctx)
                    except actions_mod.ActionError as exc:
                        await db.rollback()
                        return await _settle_error(factory, run_id, attempt, str(exc), permanent=True)
                    except Exception as exc:  # noqa: BLE001 — any error: roll back, retry
                        logger.exception("automation run %s failed (attempt %s)", run_id, attempt)
                        await db.rollback()
                        return await _settle_error(factory, run_id, attempt,
                                                   f"{type(exc).__name__}: {exc}"[:1000])
                    status, summary, details = result.status, result.summary, result.details

        run.status, run.finished_at, run.lease_until = status, now, None
        run.result = {"summary": summary, **({"details": details} if details else {})}
        run.error = error
        await _audit(db, run, auto, status, summary or error or "")
        if status == "FAILED":
            await _tell_admins_failed(db, run)
        await db.commit()
        await outbox.kick_pending(db)
        if status == "FAILED":
            await _dead_letter(run, error or "")
        return status


async def _run_action(spec, ctx):
    if spec.financial:
        from app.services import finance_audit

        with finance_audit.as_system():
            return await spec.run(ctx)
    return await spec.run(ctx)


async def _settle_error(factory, run_id: uuid.UUID, attempt: int, error: str, *,
                        permanent: bool = False) -> str:
    """After a rolled-back attempt: wait and retry, or give up."""
    now = _now()
    async with factory() as db:
        run = (await db.execute(select(AutomationRun).where(AutomationRun.id == run_id)
                                .with_for_update())).scalar_one_or_none()
        if run is None or run.status != "RUNNING" or run.attempts != attempt:
            return "LOST"
        run.error, run.lease_until = error, None
        if permanent or run.attempts >= MAX_ATTEMPTS:
            run.status, run.finished_at = "FAILED", now
            auto = await db.get(Automation, run.automation_id)
            await _audit(db, run, auto, "FAILED", error)
            await _tell_admins_failed(db, run)
        else:
            run.status = "RETRY_WAIT"
            run.due_at = now + RETRY_DELAYS[min(run.attempts - 1, len(RETRY_DELAYS) - 1)]
        status = run.status
        await db.commit()
    if status == "FAILED":
        await _dead_letter(run, error)
    return status


async def _audit(db: AsyncSession, run: AutomationRun, auto: Automation | None, status: str,
                 summary: str) -> None:
    """One audit row per finished run (a state change, never a read)."""
    from app.services.audit_service import AuditService

    try:
        async with db.begin_nested():
            await AuditService().log_event(
                db, action=f"automation.run.{status.lower()}",
                tenant_id=run.tenant_id, user_id=run.triggered_by,
                user_role=None if run.triggered_by else "SYSTEM",
                user_name=None if run.triggered_by else "System (automatic)",
                resource_type="automation_run", resource_id=str(run.id),
                details={"automation": auto.name if auto else None,
                         "automation_id": str(run.automation_id),
                         "occurrence": run.occurrence_key, "status": status,
                         "summary": summary[:500], "attempts": run.attempts},
            )
    except Exception:
        logger.exception("automation run %s: audit row not written", run.id)


async def _tell_admins_failed(db: AsyncSession, run: AutomationRun) -> None:
    """In-app notice to the school's admins: an automation did not run."""
    from app.models.notification import NotificationType
    from app.services.notification_service import NotificationService

    auto = await db.get(Automation, run.automation_id)
    name = auto.name if auto else "An automation"
    what = "was missed" if run.status == "MISSED" else "could not run"
    title = (run.milestone_snapshot or {}).get("title") or ""
    admins = (await db.execute(select(User.id).where(
        User.tenant_id == run.tenant_id, User.role == Role.SCHOOL_ADMIN.value,
        User.is_active.is_(True), User.deleted_at.is_(None),
    ))).scalars().all()
    try:
        async with db.begin_nested():
            for uid in admins:
                await NotificationService().create_notification(
                    db, user_id=uid, title=f"Automation {what}: {name}",
                    body=(f"For {title}. " if title else "") + "Open Settings → Automations → Activity to retry it.",
                    notification_type=NotificationType.AUTOMATION_FAILED.value,
                    reference_type="automation_run", reference_id=run.id,
                    tenant_id=run.tenant_id, commit=False,
                )
    except Exception:
        logger.exception("automation run %s: admin notice not written", run.id)


async def _dead_letter(run: AutomationRun, error: str) -> None:
    from app.jobs import record_dead_letter

    await record_dead_letter(DEAD_LETTER_JOB, kwargs={"run_id": str(run.id)},
                             tenant_id=run.tenant_id, error=error, attempts=run.attempts)


async def execute_due(now: datetime | None = None, *, session_factory=None) -> dict:
    """Every school with due runs: claim (one short transaction), then run
    each claimed run in its own transaction."""
    from app.database import async_session_factory
    from app.utils.rls import rls_bypass
    from app.utils.tenant_context import _current_user_id, _current_user_role, _tenant_id

    factory = session_factory or async_session_factory
    now = now or _now()
    with rls_bypass("automations: schools with due runs"):
        async with factory() as db:
            tenant_ids = list((await db.execute(select(AutomationRun.tenant_id).where(or_(
                (AutomationRun.status.in_(("PLANNED", "RETRY_WAIT"))) & (AutomationRun.due_at <= now),
                (AutomationRun.status == "RUNNING") & (AutomationRun.lease_until < now),
            )).distinct())).scalars())

    results: dict[str, list] = {}
    for tid in tenant_ids:
        tokens = (_tenant_id.set(tid), _current_user_id.set(None), _current_user_role.set(None))
        try:
            async with factory() as db:
                claimed = await claim_school(db, tid, now)
                await db.commit()
            for run_id, attempt in claimed:
                status = await execute_run(run_id, attempt, session_factory=factory, now=now)
                results.setdefault(str(tid), []).append(status)
        except Exception:
            logger.exception("automations: school %s failed", tid)
            results[str(tid)] = ["failed"]
        finally:
            _tenant_id.reset(tokens[0])
            _current_user_id.reset(tokens[1])
            _current_user_role.reset(tokens[2])
    return results


# ---------------------------------------------------------------------------
# By hand: run now, retry, skip (school admins, via the API)
# ---------------------------------------------------------------------------

async def run_by_hand(db: AsyncSession, run: AutomationRun, user_id: uuid.UUID,
                      *, session_factory=None) -> str:
    """Run a planned / failed / missed / skipped / partial run now, as
    this admin. The caller has checked the tenant. A run that succeeded is
    never run twice (that is the point of the occurrence key); a PARTIAL
    one can be retried — actions skip the targets already done."""
    from app.exceptions import ConflictException

    if run.status == "SUCCEEDED":
        raise ConflictException("This already ran for that date.")
    if run.status == "RUNNING":
        raise ConflictException("This is running now.")
    now = _now()
    run.status, run.attempts = "RUNNING", run.attempts + 1
    run.triggered_by, run.lease_until, run.started_at, run.error = user_id, now + LEASE, now, None
    run.finished_at = None
    attempt = run.attempts
    run_id = run.id
    await db.commit()
    status = await execute_run(run_id, attempt, session_factory=session_factory)
    db.expire_all()   # the run finished in its own transaction: re-read it
    return status


async def skip(db: AsyncSession, run: AutomationRun, user: User) -> None:
    from app.exceptions import ConflictException

    if run.status not in ("PLANNED", "RETRY_WAIT"):
        raise ConflictException("Only a run that hasn't happened yet can be skipped.")
    run.status, run.finished_at = "CANCELLED", _now()
    run.note = f"Skipped by {user.first_name} {user.last_name}".strip()
    run.triggered_by = user.id
    await _audit(db, run, await db.get(Automation, run.automation_id), "CANCELLED", run.note)


async def ensure_run(db: AsyncSession, auto: Automation, occurrence_key: str,
                     now: datetime | None = None) -> AutomationRun:
    """The run for one occurrence, created (due now) if it isn't planned
    yet — for "Run now" on a date beyond the planning window."""
    from app.exceptions import NotFoundException
    from app.utils.tenant_dates import tenant_today

    run = (await db.execute(select(AutomationRun).where(
        AutomationRun.tenant_id == auto.tenant_id, AutomationRun.automation_id == auto.id,
        AutomationRun.occurrence_key == occurrence_key,
    ))).scalar_one_or_none()
    if run is not None:
        return run
    tenant = await db.get(Tenant, auto.tenant_id)
    now = now or _now()
    ms = await school_milestones(db, tenant, tenant_today(tenant, now))
    match = next((m for m, _ in occurrences(auto, ms) if m.occurrence_key == occurrence_key), None)
    if match is None:
        raise NotFoundException("That date")
    run = AutomationRun(tenant_id=auto.tenant_id, automation_id=auto.id, occurrence_key=occurrence_key,
                        milestone_key=match.key, milestone_snapshot=match.snapshot(),
                        due_at=now, late_limit_at=None, status="PLANNED")
    db.add(run)
    await db.flush()
    return run


async def cancel_open_runs(db: AsyncSession, auto: Automation, note: str) -> int:
    """When an automation is paused / archived / its trigger changed."""
    res = await db.execute(update(AutomationRun).where(
        AutomationRun.tenant_id == auto.tenant_id, AutomationRun.automation_id == auto.id,
        AutomationRun.status.in_(("PLANNED", "RETRY_WAIT")),
    ).values(status="CANCELLED", finished_at=_now(), note=note))
    return res.rowcount or 0


async def requeue(run_id: uuid.UUID, *, session_factory=None) -> bool:
    """Platform re-run of a FAILED / MISSED run: due now, attempts reset."""
    from app.database import async_session_factory
    from app.utils.rls import rls_bypass

    factory = session_factory or async_session_factory
    with rls_bypass("automations: requeue a dead-lettered run"):
        async with factory() as db:
            run = (await db.execute(select(AutomationRun).where(AutomationRun.id == run_id)
                                    .with_for_update())).scalar_one_or_none()
            if run is None or run.status not in ("FAILED", "MISSED"):
                return False
            run.status, run.attempts, run.due_at = "PLANNED", 0, _now()
            run.late_limit_at, run.error, run.finished_at = None, None, None
            run.note = "Queued again from the platform job page."
            await db.commit()
    return True
