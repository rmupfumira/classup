"""Automatic invoicing: a school's billing schedule and the monthly run.

The schedule lives in ``tenant.settings.billing.schedule``::

    {enabled: bool, day_of_month: 1-28, send_hour: 0-23 (school time),
     action: "draft" | "send", due_in_days: 0-90, enabled_by: user id}

Off for every school until the school turns it on (Settings -> Billing).
The hourly ``billing_recurring`` job (``app/job_definitions.py``) calls
``run_for_school`` for each school with the billing feature. A run is due
once the school's local time has reached ``day_of_month`` at
``send_hour`` in the current month.

One run per school per month bills every active learner through the same
``billing_service.generate_invoices`` the invoice wizard uses (same fee
rules, pro rata, duplicate guard, parent messages via the outbox):

* monthly and yearly fees for the calendar month;
* termly fees for each school term running during the month (the
  country calendar), so a term is billed once, in its first month;
* weekly and once-off fees are left to the invoice wizard (a monthly run
  can't bill them correctly).

Idempotent three ways: the run record (``schedule_last_run``) stops a
second run for the same month, the per-school advisory lock serialises a
run with any other invoice run, and the period unique index refuses a
second charge for the same learner, fee and period.

After the month's run, later hourly ticks in the same month invoice
learners added since (a mid-month joiner pays pro rata when the school
has that on). Observable: every run is logged and stored in
``schedule_last_run`` (shown on Settings -> Billing).
"""

from __future__ import annotations

import calendar
import logging
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import lazyload

from app.exceptions import ValidationException
from app.models.billing import BillingFeeItem
from app.models.student import Student
from app.models.tenant import Tenant
from app.models.user import Role, User
from app.utils.tenant_context import get_tenant_id

logger = logging.getLogger(__name__)

ACTIONS = ("draft", "send")
DEFAULTS: dict = {
    "enabled": False,
    "day_of_month": 1,
    "send_hour": 7,
    "action": "draft",
    "due_in_days": 7,
}
# Frequencies the monthly run bills; the rest stay with the invoice wizard.
MONTH_FREQUENCIES = ("MONTHLY", "ANNUALLY")
TERM_FREQUENCY = "TERMLY"
# Learners added within this margin before the last check are looked at
# again (a transaction that committed late); the duplicate guard skips any
# already billed.
CATCH_UP_OVERLAP = timedelta(minutes=10)


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def get_schedule(tenant: Tenant | None) -> dict:
    """The school's schedule with defaults filled in."""
    billing = ((tenant.settings if tenant else None) or {}).get("billing") or {}
    saved = billing.get("schedule") or {}
    return {**DEFAULTS, **{k: v for k, v in saved.items() if v is not None}}


def get_last_run(tenant: Tenant | None) -> dict | None:
    billing = ((tenant.settings if tenant else None) or {}).get("billing") or {}
    return billing.get("schedule_last_run") or None


def clean_schedule(*, enabled: bool, day_of_month, send_hour, action, due_in_days) -> dict:
    """Validate the settings form. Raises ValidationException in plain words."""

    def whole(value, label: str, low: int, high: int) -> int:
        try:
            n = int(str(value).strip())
        except (TypeError, ValueError):
            raise ValidationException(f"{label} must be a whole number from {low} to {high}")
        if not low <= n <= high:
            raise ValidationException(f"{label} must be from {low} to {high}")
        return n

    action = str(action or "").strip().lower()
    if action not in ACTIONS:
        raise ValidationException("Choose whether to save invoices as drafts or send them")
    return {
        "enabled": bool(enabled),
        "day_of_month": whole(day_of_month, "The day of the month", 1, 28),
        "send_hour": whole(send_hour, "The time", 0, 23),
        "action": action,
        "due_in_days": whole(due_in_days, "Days to pay", 0, 90),
    }


def save_schedule(tenant: Tenant, schedule: dict, user_id: uuid.UUID | None) -> None:
    """Store the cleaned schedule on the school (caller commits). Keeps the
    last run record and remembers who switched it on (the automatic
    invoices are created in their name)."""
    settings = dict(tenant.settings or {})
    billing = dict(settings.get("billing") or {})
    stored = dict(schedule)
    stored["enabled_by"] = str(user_id) if user_id else (billing.get("schedule") or {}).get("enabled_by")
    billing["schedule"] = stored
    settings["billing"] = billing
    tenant.settings = settings


def _record_last_run(tenant: Tenant, record: dict) -> None:
    settings = dict(tenant.settings or {})
    billing = dict(settings.get("billing") or {})
    billing["schedule_last_run"] = record
    settings["billing"] = billing
    tenant.settings = settings


# ---------------------------------------------------------------------------
# When a run is due
# ---------------------------------------------------------------------------

def school_tz(tenant: Tenant | None):
    from app.services.billing_service import _statement_tz

    return _statement_tz(tenant)


def period_label(year: int, month: int) -> str:
    return f"{year}-{month:02d}"


def run_moment(schedule: dict, year: int, month: int, tz) -> datetime:
    """When this month's run is due, in the school's timezone."""
    return datetime(year, month, int(schedule["day_of_month"]), int(schedule["send_hour"]),
                    tzinfo=tz)


@dataclass(frozen=True)
class Due:
    mode: str              # "run" (the month's run) or "catch_up" (learners added since)
    year: int
    month: int
    local_now: datetime

    @property
    def period(self) -> str:
        return period_label(self.year, self.month)

    @property
    def month_start(self) -> date:
        return date(self.year, self.month, 1)

    @property
    def month_end(self) -> date:
        return date(self.year, self.month, calendar.monthrange(self.year, self.month)[1])


def what_is_due(schedule: dict, last_run: dict | None, now: datetime, tz) -> Due | None:
    """The work due at ``now`` (UTC-aware), or None."""
    if not schedule.get("enabled"):
        return None
    local = now.astimezone(tz)
    if local < run_moment(schedule, local.year, local.month, tz):
        return None
    period = period_label(local.year, local.month)
    if not last_run or last_run.get("period") != period or last_run.get("error"):
        return Due("run", local.year, local.month, local)
    # This month is done: pick up learners added since, in office hours only.
    if local.hour < int(schedule["send_hour"]):
        return None
    return Due("catch_up", local.year, local.month, local)


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------

async def run_for_school(db: AsyncSession, now: datetime | None = None) -> dict | None:
    """Run the current school's schedule if anything is due. Commits.

    Returns the stored run record (or None when nothing was due). A failure
    is recorded on the school (so the settings page shows it), then
    re-raised so the job logs it and the next hourly tick tries again.
    """
    now = now or datetime.now(timezone.utc)
    tenant_id = get_tenant_id()
    tenant = await db.get(Tenant, tenant_id)
    if tenant is None:
        return None
    due = what_is_due(get_schedule(tenant), get_last_run(tenant), now, school_tz(tenant))
    if due is None:
        return None
    try:
        record = await _run(db, tenant, due, now)
    except Exception as exc:
        await db.rollback()
        from app.services import notification_outbox_service as outbox

        outbox.forget_pending(db)
        if due.mode == "run":
            from app.jobs import describe_error

            tenant = await db.get(Tenant, tenant_id)
            _record_last_run(tenant, {
                "period": due.period, "ran_at": now.isoformat(), "action": None,
                "created": 0, "already_billed": 0, "without_parent": 0, "added_later": 0,
                "error": describe_error(exc),
            })
            await db.commit()
        logger.error("billing_recurring: school %s period %s %s failed",
                     tenant_id, due.period, due.mode)
        raise
    if record is None:
        await db.commit()
        return None
    await db.commit()
    from app.services import notification_outbox_service as outbox

    await outbox.kick_pending(db)
    return record


async def _run(db: AsyncSession, tenant: Tenant, due: Due, now: datetime) -> dict | None:
    from app.services.billing_service import get_billing_service

    tenant_id = tenant.id
    # The same per-school lock as the invoice wizard (re-entrant, so
    # generate_invoices taking it again is fine): two workers, or a
    # manual run, wait here; then re-read the run record.
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
        {"k": f"billing-generate:{tenant_id}"},
    )
    await db.refresh(tenant)
    schedule = get_schedule(tenant)
    last = get_last_run(tenant)
    again = what_is_due(schedule, last, now, school_tz(tenant))
    if again is None or again.mode != due.mode:
        return None  # another run got here first

    since = None
    if due.mode == "catch_up":
        cursor = last.get("checked_at") or last.get("ran_at")
        since = datetime.fromisoformat(cursor) - CATCH_UP_OVERLAP

    students = await _learners(db, tenant_id, due, since)
    if due.mode == "catch_up" and not students:
        last = dict(last)
        last["checked_at"] = now.isoformat()
        _record_last_run(tenant, last)
        return None

    send = schedule["action"] == "send"
    created_by = await _invoice_author(db, tenant_id, schedule.get("enabled_by"))
    today = due.local_now.date()
    due_date = today + timedelta(days=int(schedule["due_in_days"]))
    svc = get_billing_service()

    created = already = without_parent = 0
    if students and created_by is not None:
        for start, end, fee_ids, is_month in await _billing_runs(db, tenant, due):
            if not fee_ids:
                continue
            out = await svc.generate_invoices(db, _request(
                students, fee_ids, start, end, due_date, send), created_by=created_by)
            created += len(out)
            without_parent += out.students_without_parents
            # A term's fees are skipped in its later months by design; only
            # month charges billed by hand count as "already billed".
            if is_month:
                already += out.skipped_duplicates

    if due.mode == "catch_up":
        record = dict(last)
        record["added_later"] = int(record.get("added_later") or 0) + created
        record["checked_at"] = now.isoformat()
        if not created:  # learners in the overlap, already invoiced: nothing to report
            _record_last_run(tenant, record)
            return None
    else:
        record = {
            "period": due.period, "ran_at": now.isoformat(), "checked_at": now.isoformat(),
            "action": schedule["action"], "created": created, "already_billed": already,
            "without_parent": without_parent, "added_later": 0, "error": None,
        }
        if created_by is None:
            record["error"] = "No school administrator to create the invoices in the name of"
    _record_last_run(tenant, record)
    logger.info(
        "billing_recurring: school %s period %s %s: %d invoice(s) %s, %d already billed, "
        "%d without a parent",
        tenant_id, due.period, due.mode, created,
        "sent" if send else "saved as drafts", already, without_parent,
    )
    return record


def _request(students, fee_ids, start: date, end: date, due_date: date, send: bool):
    from app.schemas.billing import GenerateInvoicesRequest

    # class_id is required by the wizard's form but not used by generation.
    return GenerateInvoicesRequest.model_construct(
        class_id=None, student_ids=[s.id for s in students], fee_item_ids=list(fee_ids),
        billing_period_start=start, billing_period_end=end, due_date=due_date, send=send,
    )


async def _learners(db: AsyncSession, tenant_id: uuid.UUID, due: Due,
                    since: datetime | None) -> list:
    q = select(Student).where(
        Student.tenant_id == tenant_id,
        Student.is_active.is_(True),
        Student.deleted_at.is_(None),
        # Not yet started this month: billed from the month they start.
        (Student.enrollment_date.is_(None)) | (Student.enrollment_date <= due.month_end),
    ).options(lazyload("*")).order_by(Student.last_name, Student.first_name, Student.id)
    if since is not None:
        q = q.where(Student.created_at > since)
    return list((await db.execute(q)).scalars().all())


async def _billing_runs(db: AsyncSession, tenant: Tenant, due: Due) -> list:
    """(period start, period end, fee ids, is_month) for each generate_invoices call:
    the month (monthly + yearly fees), and the term in progress this month
    (termly fees)."""
    fees = list((await db.execute(
        select(BillingFeeItem.id, BillingFeeItem.frequency).where(
            BillingFeeItem.tenant_id == tenant.id,
            BillingFeeItem.deleted_at.is_(None),
            BillingFeeItem.is_active.is_(True),
        )
    )).all())
    month_fees = [f.id for f in fees if f.frequency in MONTH_FREQUENCIES]
    term_fees = [f.id for f in fees if f.frequency == TERM_FREQUENCY]
    runs = [(due.month_start, due.month_end, month_fees, True)]
    if term_fees:
        for term in await _terms_in_month(db, tenant, due):
            runs.append((term.start, term.end, term_fees, False))
    return runs


async def _terms_in_month(db: AsyncSession, tenant: Tenant, due: Due) -> list:
    """The school terms running during this month, from the country
    calendar (none in a holiday month, two when one ends and the next
    starts). Each term is billed once (period key), in its first month."""
    from app.services import calendar_service

    country = str((tenant.settings or {}).get("country") or "ZA").upper()
    try:
        cal = await calendar_service.get_calendar(db, country, due.year)
    except Exception:
        logger.exception("billing_recurring: no calendar for %s %s", country, due.year)
        return []
    if cal is None:
        return []
    return [t for t in sorted(cal.terms, key=lambda t: t.start)
            if t.start <= due.month_end and t.end >= due.month_start]


async def _invoice_author(db: AsyncSession, tenant_id: uuid.UUID,
                          enabled_by: str | None) -> uuid.UUID | None:
    """Who the automatic invoices are created by: the administrator who
    switched the schedule on, else any active school administrator."""
    admins = select(User.id).where(
        User.tenant_id == tenant_id,
        User.role == Role.SCHOOL_ADMIN.value,
        User.is_active.is_(True),
        User.deleted_at.is_(None),
    )
    if enabled_by:
        try:
            uid = uuid.UUID(str(enabled_by))
        except ValueError:
            uid = None
        if uid is not None:
            found = (await db.execute(admins.where(User.id == uid))).scalar_one_or_none()
            if found:
                return found
    return (await db.execute(admins.order_by(User.created_at).limit(1))).scalar_one_or_none()
