"""Payment reminders (school-finance phase 4).

The school sets a reminder schedule in Settings -> Payment reminders,
stored in ``tenant.settings["billing"]["reminders"]``::

    {"enabled": bool, "send_hour": 8,
     "steps": [{"offset_days": -3, "channels": ["IN_APP", "EMAIL"]}, ...]}

``offset_days`` is relative to the invoice's due date (-3 = three days
before, 0 = on the day, 7 = a week after). The ``billing_reminders`` job
runs hourly and, once the school's local clock reaches ``send_hour``, acts
on each invoice that still owes money:

* it picks the latest step whose day has come (only one per run, so a
  school that switches reminders on doesn't send a backlog);
* a before-due or on-the-day step goes out only up to the due date and at
  most ``CATCH_UP_DAYS`` late (a "due on Friday" note is never sent on
  Monday); an after-due step goes out whenever it is the latest due step;
* per channel it first inserts a ``billing_reminder_log`` row (unique per
  invoice, step and channel), and only if that insert wins does it write
  the in-app notification or queue the email / WhatsApp in the
  notification outbox. A second run, a retried job or a parallel worker
  finds the row and does nothing;
* paid, cancelled and draft invoices are never reminded; learners with an
  active hold ("pause reminders until ...") are skipped until the day
  after the hold ends;
* invoices on an ACTIVE payment arrangement (phase 6) are not reminded:
  the arrangement's unpaid instalments are, by the same steps counted from
  each instalment's date, logged per instalment x step x channel and sent
  as outbox kind ``instalment_reminder``. A broken or cancelled
  arrangement hands its invoices back to the normal invoice reminders.

Email and WhatsApp opt-outs are checked when the outbox sends (the same
gates every parent message uses): an opted-out parent's row ends SKIPPED
and shows as "Not sent" on the invoice's message timeline. The outbox also
re-checks the invoice just before sending and drops the reminder if it was
paid in the meantime.

Before 2026-12 schools had one switch, "overdue reminders every N days".
``policy_from_legacy`` turns that into an equivalent schedule (migration
20261205_000401 saved it for every school that had it on).
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import lazyload

from app.exceptions import NotFoundException, ValidationException
from app.models.billing import BillingInvoice, BillingPayment, InvoiceStatus
from app.models.billing_reminder import BillingReminderHold, BillingReminderLog, ReminderChannel
from app.models.notification import Notification
from app.models.notification_outbox import NotificationOutbox
from app.models.parent_access import link_is_live
from app.models.student import ParentStudent, Student
from app.models.tenant import Tenant
from app.models.user import User
from app.utils.tenant_context import get_current_user_id, get_current_user_id_or_none, get_tenant_id

logger = logging.getLogger(__name__)

MIN_OFFSET, MAX_OFFSET = -30, 120
MAX_STEPS = 12
SEND_HOURS = tuple(range(6, 19))        # 06:00 .. 18:00 school time
QUIET_FROM_HOUR = 21                    # never start sending from 21:00
CATCH_UP_DAYS = 2                       # before-due steps: at most this late
MAX_INVOICES_PER_RUN = 2000             # the rest go out next hour
MAX_HOLD_DAYS = 366
CHANNELS = ReminderChannel.ALL
CHANNEL_LABELS = {"IN_APP": "In the app", "EMAIL": "Email", "WHATSAPP": "WhatsApp"}

OWING = (InvoiceStatus.SENT.value, InvoiceStatus.PARTIALLY_PAID.value, InvoiceStatus.OVERDUE.value)

DEFAULT_STEPS: tuple[tuple[int, tuple[str, ...]], ...] = (
    (-3, ("IN_APP", "EMAIL")),
    (0, ("IN_APP", "EMAIL")),
    (3, CHANNELS),
    (7, CHANNELS),
    (14, CHANNELS),
    (30, CHANNELS),
)


# ---------------------------------------------------------------------------
# Policy
# ---------------------------------------------------------------------------


def with_in_app(channels) -> list:
    """A step that emails or WhatsApps also writes the in-app notification
    (and so a push): owner rule, everything external is also a push."""
    chans = list(channels)
    if ReminderChannel.IN_APP not in chans and any(
        c in (ReminderChannel.EMAIL, ReminderChannel.WHATSAPP) for c in chans
    ):
        chans.insert(0, ReminderChannel.IN_APP)
    return chans

def step_key(offset: int) -> str:
    """"d-3", "d0", "d+7": stable name of a step in the reminder log."""
    return "d0" if offset == 0 else f"d{offset:+d}"


def describe_step(offset: int) -> str:
    """Plain words for a step: "3 days before the due date"."""
    if offset == 0:
        return "On the due date"
    n = abs(offset)
    days = "1 day" if n == 1 else f"{n} days"
    return f"{days} {'before' if offset < 0 else 'after'} the due date"


def default_policy() -> dict:
    return {
        "enabled": False,
        "send_hour": 8,
        "steps": [{"offset_days": o, "channels": list(ch)} for o, ch in DEFAULT_STEPS],
    }


def policy_from_legacy(interval_days: Any) -> dict:
    """The old "overdue reminders every N days" as a schedule: the first
    reminder the day after the due date (the old job marked the invoice
    overdue and reminded at once), then every N days, up to about three
    months, on every channel it used (in-app, email, WhatsApp)."""
    try:
        n = int(interval_days)
    except (TypeError, ValueError):
        n = 7
    n = max(1, min(90, n))
    offsets, d = [], 1
    while d <= 91 and len(offsets) < MAX_STEPS:
        offsets.append(d)
        d += n
    return {
        "enabled": True,
        "send_hour": 8,
        "steps": [{"offset_days": o, "channels": list(CHANNELS)} for o in offsets],
        "migrated_from_overdue_reminders": True,
    }


def normalise_policy(raw: Any) -> dict:
    """A clean policy from what was saved or posted. Raises
    ValidationException with a plain message when it can't be used."""
    if not isinstance(raw, dict):
        raise ValidationException("The reminder schedule could not be read.")
    try:
        send_hour = int(raw.get("send_hour", 8))
    except (TypeError, ValueError):
        raise ValidationException("Choose the time reminders go out.")
    if send_hour not in SEND_HOURS:
        raise ValidationException("Reminders go out between 06:00 and 18:00.")
    steps: dict[int, list[str]] = {}
    for item in raw.get("steps") or []:
        if not isinstance(item, dict):
            raise ValidationException("A reminder step could not be read.")
        try:
            offset = int(item.get("offset_days"))
        except (TypeError, ValueError):
            raise ValidationException("Each reminder needs a number of days.")
        if not MIN_OFFSET <= offset <= MAX_OFFSET:
            raise ValidationException(
                f"Reminders can be from {-MIN_OFFSET} days before to {MAX_OFFSET} days after the due date.")
        channels = [c for c in CHANNELS if c in (item.get("channels") or [])]
        if not channels:
            continue  # a step with no way to send is simply left out
        if offset in steps:
            raise ValidationException(f"There are two reminders for \"{describe_step(offset).lower()}\".")
        steps[offset] = channels
    if len(steps) > MAX_STEPS:
        raise ValidationException(f"Up to {MAX_STEPS} reminders.")
    enabled = bool(raw.get("enabled"))
    if enabled and not steps:
        raise ValidationException("Add at least one reminder, or switch reminders off.")
    out = {
        "enabled": enabled,
        "send_hour": send_hour,
        "steps": [{"offset_days": o, "channels": steps[o]} for o in sorted(steps)],
    }
    if raw.get("migrated_from_overdue_reminders"):
        out["migrated_from_overdue_reminders"] = True
    return out


def get_policy(tenant: Any | None) -> dict:
    """The school's reminder policy: what it saved, else the old overdue
    reminder setting turned into a schedule, else the default (off)."""
    settings = (getattr(tenant, "settings", None) or {}) if tenant is not None else {}
    saved = (settings.get("billing") or {}).get("reminders") if isinstance(settings.get("billing"), dict) else None
    if isinstance(saved, dict):
        try:
            return normalise_policy(saved)
        except ValidationException:
            logger.warning("tenant %s: saved reminder policy unreadable; using the default (off)",
                           getattr(tenant, "id", None))
            return default_policy()
    if settings.get("billing_overdue_reminders_enabled"):
        return policy_from_legacy(settings.get("billing_overdue_reminder_interval_days", 7))
    return default_policy()


async def save_policy(db: AsyncSession, raw: Any) -> dict:
    """Validate and store the school's policy. Returns what was saved."""
    tenant = await db.get(Tenant, get_tenant_id())
    if tenant is None:
        raise NotFoundException("School not found")
    policy = normalise_policy(raw)
    policy.pop("migrated_from_overdue_reminders", None)  # the school has now chosen
    before = get_policy(tenant)
    settings = dict(tenant.settings or {})
    billing = dict(settings.get("billing") or {})
    billing["reminders"] = policy
    settings["billing"] = billing
    # The old switch now lives in the policy; keep it in step so older
    # code (a rollback) reads the same on/off.
    settings["billing_overdue_reminders_enabled"] = policy["enabled"]
    tenant.settings = settings
    await db.flush()
    from app.services import finance_audit

    await finance_audit.record(
        db, "billing.settings.reminders", resource_type="tenant_settings", resource_id=tenant.id,
        summary="Payment reminders " + ("changed" if policy["enabled"] else "switched off"),
        before=_policy_words(before), after=_policy_words(policy),
    )
    return policy


def _policy_words(policy: dict) -> dict:
    """The reminder policy as the audit log shows it."""
    steps = [f"{describe_step(int(s.get('offset_days', 0)))} ({', '.join(s.get('channels') or [])})"
             for s in (policy or {}).get("steps") or []]
    return {"enabled": bool((policy or {}).get("enabled")),
            "send_hour": (policy or {}).get("send_hour"), "steps": steps}


def _school_tz(tenant):
    from app.services.billing_service import _statement_tz

    return _statement_tz(tenant)


async def school_today(db: AsyncSession) -> date:
    tenant = await db.get(Tenant, get_tenant_id())
    return datetime.now(_school_tz(tenant)).date()


# ---------------------------------------------------------------------------
# Holds ("pause reminders until ...")
# ---------------------------------------------------------------------------

async def _student(db: AsyncSession, student_id: uuid.UUID) -> Student:
    student = (await db.execute(select(Student).where(
        Student.id == student_id, Student.tenant_id == get_tenant_id(), Student.deleted_at.is_(None),
    ).options(lazyload("*")))).scalar_one_or_none()
    if student is None:
        raise NotFoundException("Student not found")
    return student


async def active_hold(db: AsyncSession, student_id: uuid.UUID, today: date | None = None):
    today = today or await school_today(db)
    return (await db.execute(select(BillingReminderHold).where(
        BillingReminderHold.tenant_id == get_tenant_id(),
        BillingReminderHold.student_id == student_id,
        BillingReminderHold.deleted_at.is_(None),
        BillingReminderHold.until_date >= today,
    ).order_by(BillingReminderHold.until_date.desc()).limit(1))).scalar_one_or_none()


async def list_holds(db: AsyncSession, student_id: uuid.UUID) -> list[BillingReminderHold]:
    """Every hold for a learner, newest first (ended ones included, for the record)."""
    await _student(db, student_id)
    return list((await db.execute(select(BillingReminderHold).where(
        BillingReminderHold.tenant_id == get_tenant_id(),
        BillingReminderHold.student_id == student_id,
    ).order_by(BillingReminderHold.created_at.desc()).limit(20))).scalars())


async def sibling_ids(db: AsyncSession, student_id: uuid.UUID) -> list[uuid.UUID]:
    """Active learners at this school who share a parent with this one."""
    parents = select(ParentStudent.parent_id).where(
        ParentStudent.student_id == student_id, link_is_live())
    return list((await db.execute(select(Student.id).join(
        ParentStudent, ParentStudent.student_id == Student.id,
    ).where(
        ParentStudent.parent_id.in_(parents),
        Student.id != student_id,
        Student.tenant_id == get_tenant_id(),
        Student.deleted_at.is_(None),
        Student.is_active.is_(True),
    ).distinct())).scalars())


async def create_hold(db: AsyncSession, student_id: uuid.UUID, until_date: date, reason: str,
                      include_siblings: bool = False) -> list[BillingReminderHold]:
    """Pause reminders for a learner (and, if asked, their brothers and
    sisters) until and including ``until_date``. Replaces any hold the
    learner already has."""
    await _student(db, student_id)
    reason = (reason or "").strip()
    if not reason:
        raise ValidationException("Say why reminders are paused (for the school's records).")
    if len(reason) > 500:
        raise ValidationException("Keep the reason under 500 characters.")
    today = await school_today(db)
    if until_date < today:
        raise ValidationException("Choose today or a later date.")
    if until_date > today + timedelta(days=MAX_HOLD_DAYS):
        raise ValidationException("Reminders can be paused for up to a year.")
    ids = [student_id] + (await sibling_ids(db, student_id) if include_siblings else [])
    now = datetime.now(timezone.utc)
    for old in (await db.execute(select(BillingReminderHold).where(
        BillingReminderHold.tenant_id == get_tenant_id(),
        BillingReminderHold.student_id.in_(ids),
        BillingReminderHold.deleted_at.is_(None),
    ))).scalars():
        old.deleted_at = now
    holds = [BillingReminderHold(tenant_id=get_tenant_id(), student_id=sid, until_date=until_date,
                                 reason=reason, created_by=get_current_user_id()) for sid in ids]
    db.add_all(holds)
    await db.flush()
    return holds


async def end_hold(db: AsyncSession, hold_id: uuid.UUID) -> None:
    """Resume reminders now (the hold is kept, marked ended)."""
    hold = (await db.execute(select(BillingReminderHold).where(
        BillingReminderHold.id == hold_id, BillingReminderHold.tenant_id == get_tenant_id(),
        BillingReminderHold.deleted_at.is_(None),
    ))).scalar_one_or_none()
    if hold is None:
        raise NotFoundException("That pause has already ended")
    hold.deleted_at = datetime.now(timezone.utc)
    await db.flush()


async def _held_students(db: AsyncSession, tenant_id: uuid.UUID, today: date) -> set[uuid.UUID]:
    return set((await db.execute(select(BillingReminderHold.student_id).where(
        BillingReminderHold.tenant_id == tenant_id,
        BillingReminderHold.deleted_at.is_(None),
        BillingReminderHold.until_date >= today,
    ))).scalars())


async def _on_payment_plan(db: AsyncSession, invoice_ids: list[uuid.UUID]) -> set[uuid.UUID]:
    """Invoices covered by an ACTIVE payment arrangement: they get
    reminders by instalment instead of these (phase 6). A broken,
    cancelled or completed arrangement no longer covers them."""
    from app.services import billing_plan_service as plans

    return await plans.covered_invoice_ids(db, invoice_ids)


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------

def due_step(steps: list[dict], due: date, today: date) -> dict | None:
    """The step to act on today for an invoice due on ``due``, or None."""
    reached = [s for s in steps if due + timedelta(days=s["offset_days"]) <= today]
    if not reached:
        return None
    step = max(reached, key=lambda s: s["offset_days"])
    if step["offset_days"] <= 0:
        step_day = due + timedelta(days=step["offset_days"])
        if today > due or (today - step_day).days > CATCH_UP_DAYS:
            return None
    return step


def _student_name(student) -> str:
    return f"{student.first_name} {student.last_name}" if student else "your child"


async def run_due_reminders(db: AsyncSession, tenant_id: uuid.UUID,
                            now: datetime | None = None) -> dict | None:
    """One pass for one school (tenant context set by the caller). Returns
    counts, or None when there was nothing to do. Idempotent.

    Invoices on an ACTIVE payment arrangement get no invoice reminders;
    the arrangement's instalments are reminded instead, with the same
    steps counted from each instalment's date (``instalments`` in the
    counts). Arrangements are marked broken / completed first, so an
    arrangement broken today hands its invoices back to the invoice
    reminders in this same run."""
    from app.config import get_settings
    from app.services import billing_plan_service as plan_service
    from app.services import fee_messages
    from app.services import notification_outbox_service as outbox
    from app.services.invoice_pdf import money
    from app.services.jurisdiction_service import billing_currency_symbol

    tenant = await db.get(Tenant, tenant_id)
    if tenant is None:
        return None
    policy = get_policy(tenant)
    if not policy["enabled"] or not policy["steps"]:
        return None
    local = (now or datetime.now(timezone.utc)).astimezone(_school_tz(tenant))
    if not policy["send_hour"] <= local.hour < QUIET_FROM_HOUR:
        return None
    today = local.date()
    steps = policy["steps"]
    earliest = min(s["offset_days"] for s in steps)

    await plan_service.mark_plans(db, today=today)

    invoices = list((await db.execute(
        select(BillingInvoice).where(
            BillingInvoice.tenant_id == tenant_id,
            BillingInvoice.deleted_at.is_(None),
            BillingInvoice.status.in_(OWING),
            BillingInvoice.balance > 0,
            BillingInvoice.due_date <= today - timedelta(days=earliest),
        ).order_by(BillingInvoice.due_date, BillingInvoice.id).limit(MAX_INVOICES_PER_RUN)
        .options(lazyload("*"))
    )).scalars())
    active_plans = await plan_service.active_views(db, today=today, tenant=tenant)
    if not invoices and not active_plans:
        return None

    held = await _held_students(db, tenant_id, today)
    planned = await _on_payment_plan(db, [i.id for i in invoices])
    todo: list[tuple[BillingInvoice, dict]] = []
    skipped_held = 0
    for inv in invoices:
        step = due_step(steps, inv.due_date, today)
        if step is None or inv.id in planned:
            continue
        if inv.student_id in held:
            skipped_held += 1
            continue
        todo.append((inv, step))

    # Instalments still to pay on active arrangements, by the same steps.
    inst_todo: list[tuple[Any, Any, dict]] = []   # (plan view, instalment view, step)
    for pv in active_plans:
        for inst in pv.instalments:
            if inst.remaining <= 0:
                continue
            step = due_step(steps, inst.due_date, today)
            if step is None:
                continue
            if pv.plan.student_id in held:
                skipped_held += 1
                continue
            inst_todo.append((pv, inst, step))

    logged: set = set()
    if todo:
        logged = set((await db.execute(select(
            BillingReminderLog.invoice_id, BillingReminderLog.step_key, BillingReminderLog.channel,
        ).where(
            BillingReminderLog.tenant_id == tenant_id,
            BillingReminderLog.invoice_id.in_([inv.id for inv, _ in todo]),
        ))).all())
        todo = [(inv, step) for inv, step in todo
                if any((inv.id, step_key(step["offset_days"]), ch) not in logged for ch in step["channels"])]
    inst_logged: set = set()
    if inst_todo:
        inst_logged = set((await db.execute(select(
            BillingReminderLog.instalment_id, BillingReminderLog.step_key, BillingReminderLog.channel,
        ).where(
            BillingReminderLog.tenant_id == tenant_id,
            BillingReminderLog.instalment_id.in_([i.id for _, i, _ in inst_todo]),
        ))).all())
        inst_todo = [(pv, i, step) for pv, i, step in inst_todo
                     if any((i.id, step_key(step["offset_days"]), ch) not in inst_logged
                            for ch in step["channels"])]
    if not todo and not inst_todo:
        return {"held": skipped_held} if skipped_held else None

    student_ids = {inv.student_id for inv, _ in todo} | {pv.plan.student_id for pv, _, _ in inst_todo}
    students = {s.id: s for s in (await db.execute(
        select(Student).where(Student.id.in_(student_ids), Student.tenant_id == tenant_id)
        .options(lazyload("*")))).scalars()}
    parents_by_student: dict[uuid.UUID, list[User]] = {}
    for sid, parent in (await db.execute(
        select(ParentStudent.student_id, User).join(User, User.id == ParentStudent.parent_id).where(
            ParentStudent.student_id.in_(student_ids), link_is_live(),
            User.is_active.is_(True), User.deleted_at.is_(None),
        ).options(lazyload("*"))
    )).all():
        parents_by_student.setdefault(sid, []).append(parent)

    settings = tenant.settings or {}
    currency = await billing_currency_symbol(db, tenant)
    view_base = get_settings().app_base_url.rstrip("/")
    stats = {"invoices": 0, "instalments": 0, "in_app": 0, "email": 0, "whatsapp": 0,
             "held": skipped_held, "no_parent": 0}
    notifications: list[Notification] = []
    outbox_rows: list[dict] = []

    def targets_for(parents: list[User], channel: str) -> list[User]:
        if channel == ReminderChannel.EMAIL:
            return [p for p in parents if p.email]
        if channel == ReminderChannel.WHATSAPP:
            return [p for p in parents if p.whatsapp_phone]
        return parents

    for inv, step in todo:
        parents = parents_by_student.get(inv.student_id) or []
        if not parents:
            stats["no_parent"] += 1
            continue
        offset = step["offset_days"]
        key = step_key(offset)
        overdue = offset > 0
        template_key = "overdue_reminder" if overdue else "payment_reminder"
        student_name = _student_name(students.get(inv.student_id))
        due_str = inv.due_date.strftime("%d %b %Y")
        balance_str = money(currency, inv.balance)
        acted = False
        for channel in with_in_app(step["channels"]):
            if (inv.id, key, channel) in logged:
                continue
            targets = targets_for(parents, channel)
            log_id = uuid.uuid4()
            # The unique (invoice, step, channel) row is the "sent once"
            # guarantee: a parallel or repeated run loses this insert.
            won = (await db.execute(
                pg_insert(BillingReminderLog).values(
                    id=log_id, tenant_id=tenant_id, invoice_id=inv.id, student_id=inv.student_id,
                    step_key=key, offset_days=offset, channel=channel, recipients=len(targets),
                ).on_conflict_do_nothing(constraint="uq_billing_reminder_log_invoice_step_channel")
                .returning(BillingReminderLog.id)
            )).scalar_one_or_none()
            if won is None or not targets:
                continue
            acted = True
            if channel == ReminderChannel.IN_APP:
                subject, _ = fee_messages.render(tenant, template_key, {
                    **fee_messages.school_variables(tenant), "guardian_name": "",
                    "student_name": student_name, "invoice_number": inv.invoice_number,
                    "outstanding_amount": balance_str, "due_date": due_str,
                })
                body = (f"{balance_str} is still due for {student_name} "
                        f"(invoice {inv.invoice_number}, due {due_str}).")
                for p in targets:
                    notifications.append(Notification(
                        tenant_id=tenant_id, user_id=p.id, student_id=inv.student_id,
                        title=subject[:255], body=body,
                        notification_type="INVOICE_OVERDUE" if overdue else "INVOICE_REMINDER",
                        reference_type="invoice", reference_id=inv.id,
                    ))
                stats["in_app"] += len(targets)
                continue
            payload = {
                "invoice_id": str(inv.id), "student_id": str(inv.student_id),
                "student_name": student_name, "invoice_number": inv.invoice_number,
                "template_key": template_key, "step_key": key, "offset_days": offset,
                "overdue": overdue, "due_date": due_str,
                "outstanding_amount": balance_str,
                "invoice_amount": money(currency, inv.total_amount),
                "billing_period": fee_messages.billing_period_text(inv),
                "currency": currency, "tenant_name": tenant.name,
                "view_url": f"{view_base}/billing/invoices/{inv.id}",
                "banking_details": settings.get("billing_banking_details") or None,
                "payment_instructions": settings.get("billing_payment_instructions") or None,
            }
            first = None
            for p in targets:
                row = outbox.outbox_row(
                    tenant_id=tenant_id, channel=channel, kind="fee_reminder",
                    recipient_user_id=p.id, source_type="billing_invoice", source_id=inv.id,
                    version=f"reminder:{key}", payload=payload,
                )
                first = first or row["id"]
                outbox_rows.append(row)
            stats["email" if channel == ReminderChannel.EMAIL else "whatsapp"] += len(targets)
            await db.execute(BillingReminderLog.__table__.update().where(
                BillingReminderLog.id == log_id).values(outbox_id=first))
        if acted:
            stats["invoices"] += 1

    for pv, inst, step in inst_todo:
        sid = pv.plan.student_id
        parents = parents_by_student.get(sid) or []
        if not parents:
            stats["no_parent"] += 1
            continue
        offset = step["offset_days"]
        key = step_key(offset)
        overdue = offset > 0
        template_key = "instalment_overdue" if overdue else "instalment_reminder"
        student_name = _student_name(students.get(sid))
        due_str = inst.due_date.strftime("%d %b %Y")
        variables = {
            **fee_messages.school_variables(tenant), "guardian_name": "",
            "student_name": student_name,
            "instalment_amount": money(currency, inst.amount),
            "instalment_number": f"{inst.sequence} of {pv.count}",
            "outstanding_amount": money(currency, inst.remaining),
            "due_date": due_str,
            "invoice_number": ", ".join(c.invoice_number for c in pv.covered),
        }
        acted = False
        for channel in with_in_app(step["channels"]):
            if (inst.id, key, channel) in inst_logged:
                continue
            targets = targets_for(parents, channel)
            log_id = uuid.uuid4()
            # Same "sent once" guarantee, keyed on the instalment.
            won = (await db.execute(
                pg_insert(BillingReminderLog).values(
                    id=log_id, tenant_id=tenant_id, instalment_id=inst.id, student_id=sid,
                    step_key=key, offset_days=offset, channel=channel, recipients=len(targets),
                ).on_conflict_do_nothing(constraint="uq_billing_reminder_log_instalment_step_channel")
                .returning(BillingReminderLog.id)
            )).scalar_one_or_none()
            if won is None or not targets:
                continue
            acted = True
            if channel == ReminderChannel.IN_APP:
                subject, _ = fee_messages.render(tenant, template_key, variables)
                when = "was due" if overdue else "is due"
                body = (f"Instalment {inst.sequence} of {pv.count} of the payment arrangement for "
                        f"{student_name} {when} on {due_str}: {variables['outstanding_amount']} "
                        f"still to pay.")
                first_invoice = pv.covered[0].invoice_id if pv.covered else None
                for p in targets:
                    notifications.append(Notification(
                        tenant_id=tenant_id, user_id=p.id, student_id=sid,
                        title=subject[:255], body=body,
                        notification_type="PAYMENT_PLAN_REMINDER",
                        reference_type="invoice" if first_invoice else None,
                        reference_id=first_invoice,
                    ))
                stats["in_app"] += len(targets)
                continue
            payload = {
                "plan_id": str(pv.plan.id), "instalment_id": str(inst.id),
                "student_id": str(sid), "student_name": student_name,
                "template_key": template_key, "step_key": key, "offset_days": offset,
                "overdue": overdue, "due_date": due_str,
                "instalment_number": variables["instalment_number"],
                "instalment_amount": variables["instalment_amount"],
                "outstanding_amount": variables["outstanding_amount"],
                "invoice_number": variables["invoice_number"],
                "invoice_ids": [str(c.invoice_id) for c in pv.covered],
                "currency": currency, "tenant_name": tenant.name,
                "view_url": f"{view_base}/billing/statement?child_id={sid}",
                "banking_details": settings.get("billing_banking_details") or None,
                "payment_instructions": settings.get("billing_payment_instructions") or None,
            }
            first = None
            for p in targets:
                row = outbox.outbox_row(
                    tenant_id=tenant_id, channel=channel, kind="instalment_reminder",
                    recipient_user_id=p.id, source_type="billing_plan_instalment",
                    source_id=inst.id, version=f"reminder:{key}", payload=payload,
                )
                first = first or row["id"]
                outbox_rows.append(row)
            stats["email" if channel == ReminderChannel.EMAIL else "whatsapp"] += len(targets)
            await db.execute(BillingReminderLog.__table__.update().where(
                BillingReminderLog.id == log_id).values(outbox_id=first))
        if acted:
            stats["instalments"] += 1

    if notifications:
        db.add_all(notifications)
        await db.flush()
    await outbox.queue(db, outbox_rows)
    return {k: v for k, v in stats.items() if v} or None


# ---------------------------------------------------------------------------
# Single sends through the outbox: invoice issued, payment received
# ---------------------------------------------------------------------------

async def queue_payment_received(db: AsyncSession, payment: BillingPayment,
                                 invoice: BillingInvoice | None,
                                 parent_ids: list[uuid.UUID], tenant: Tenant | None) -> int:
    """Email (with the receipt, drawn by the worker) and WhatsApp for a
    recorded payment, as outbox rows in the caller's transaction (one
    receipt per payment, deduped on the payment). ``invoice`` is the first
    invoice the payment paid; None when all of it is account credit.
    A payment spread over several invoices names them all and gives the
    learner's total still owed."""
    from app.config import get_settings
    from app.models.student import Student
    from app.services import billing_credit_service as credit
    from app.services import notification_outbox_service as outbox
    from app.services.invoice_pdf import money
    from app.services.jurisdiction_service import billing_currency_symbol
    from app.utils.tenant_context import get_current_user_role

    if not parent_ids or tenant is None:
        return 0
    parents = list((await db.execute(select(User).where(
        User.id.in_(parent_ids), User.is_active.is_(True), User.deleted_at.is_(None),
    ).options(lazyload("*")))).scalars())
    currency = await billing_currency_symbol(db, tenant)
    actor = get_current_user_id_or_none()
    base_url = get_settings().app_base_url.rstrip("/")
    matches = await credit.allocations_for_payment(db, payment.id)
    numbers = list(dict.fromkeys(m["invoice_number"] for m in matches))
    student = invoice.student if invoice is not None else await db.get(Student, payment.student_id)
    if invoice is not None and len(numbers) <= 1:
        remaining = invoice.balance
    else:
        owed = (await db.execute(select(func.coalesce(func.sum(BillingInvoice.balance), 0)).where(
            BillingInvoice.tenant_id == payment.tenant_id,
            BillingInvoice.student_id == payment.student_id,
            BillingInvoice.deleted_at.is_(None),
            BillingInvoice.status.in_(credit.OPEN_STATUSES),
        ))).scalar()
        remaining = owed or 0
    payload = {
        "invoice_id": str(invoice.id) if invoice is not None else None,
        "payment_id": str(payment.id),
        "student_id": str(payment.student_id),
        "student_name": _student_name(student),
        "invoice_number": ", ".join(numbers) if numbers else "(to be confirmed)",
        "payment_amount": money(currency, payment.amount),
        "remaining_balance": money(currency, remaining),
        "payment_method": (payment.payment_method or "").replace("_", " ").title(),
        "payment_date": payment.payment_date.strftime("%d %b %Y") if payment.payment_date else "today",
        "currency": currency, "tenant_name": tenant.name,
        "view_url": (f"{base_url}/billing/invoices/{invoice.id}" if invoice is not None
                     else f"{base_url}/billing/statement"),
        "actor_user_id": str(actor) if actor else None, "actor_role": get_current_user_role(),
    }
    rows = []
    for p in parents:
        common = dict(tenant_id=payment.tenant_id, kind="payment_received", recipient_user_id=p.id,
                      source_type="billing_payment", source_id=payment.id, version="received",
                      payload=payload)
        if p.email:
            rows.append(outbox.outbox_row(channel="EMAIL", **common))
        if p.whatsapp_phone:
            rows.append(outbox.outbox_row(channel="WHATSAPP", **common))
    return await outbox.queue(db, rows)


# ---------------------------------------------------------------------------
# Per-invoice message timeline
# ---------------------------------------------------------------------------

@dataclass
class TimelineEntry:
    when: datetime
    what: str
    channel: str
    recipient: str
    status: str
    tone: str          # ok | wait | skip | fail
    detail: str = ""
    sort_key: tuple = field(default=(), repr=False)


_KIND_LABELS = {"invoice_sent": "Invoice sent", "payment_received": "Payment received"}
_NOTIFICATION_LABELS = {
    "INVOICE_SENT": "Invoice sent",
    "INVOICE_REMINDER": "Friendly reminder",
    "INVOICE_OVERDUE": "Overdue reminder",
    "PAYMENT_RECEIVED": "Payment received",
}


def _outbox_what(row: NotificationOutbox) -> str:
    p = row.payload or {}
    if row.kind == "fee_reminder":
        base = "Overdue reminder" if p.get("overdue") else "Friendly reminder"
        offset = p.get("offset_days")
        return f"{base} ({describe_step(int(offset)).lower()})" if offset is not None else base
    if row.kind == "payment_received" and p.get("payment_amount"):
        return f"Payment received ({p['payment_amount']})"
    return _KIND_LABELS.get(row.kind, "Message")


def _outbox_status(row: NotificationOutbox) -> tuple[str, str, str]:
    """(status words, tone, detail) for the bursar."""
    s = row.status
    if s == "SENT":
        return ("Delivered" if row.delivered_at else "Sent"), "ok", ""
    if s == "PENDING":
        return ("Trying again" if row.attempts else "Waiting to send"), "wait", ""
    if s == "SENDING":
        return "Sending", "wait", ""
    if s == "SKIPPED":
        return "Not sent", "skip", (row.last_error or "")
    return "Could not be sent", "fail", "The message service refused it or was unavailable."


async def invoice_timeline(db: AsyncSession, invoice: BillingInvoice, limit: int = 200) -> list[TimelineEntry]:
    """What the school has sent the family about this invoice, newest first."""
    from app.services.billing_service import _statement_tz

    tenant_id = get_tenant_id()
    tz = _statement_tz(await db.get(Tenant, tenant_id))
    from app.models.billing import BillingPaymentAllocation

    # Receipts for payments recorded against this invoice or matched to it.
    payment_ids = list((await db.execute(
        select(BillingPayment.id).where(
            BillingPayment.tenant_id == tenant_id, BillingPayment.invoice_id == invoice.id,
        ).union(select(BillingPaymentAllocation.payment_id).where(
            BillingPaymentAllocation.tenant_id == tenant_id,
            BillingPaymentAllocation.invoice_id == invoice.id,
        ))
    )).scalars())
    sources = [and_(NotificationOutbox.source_type == "billing_invoice",
                    NotificationOutbox.source_id == invoice.id)]
    if payment_ids:
        sources.append(and_(NotificationOutbox.source_type == "billing_payment",
                            NotificationOutbox.source_id.in_(payment_ids)))
    out_rows = list((await db.execute(select(NotificationOutbox).where(
        NotificationOutbox.tenant_id == tenant_id, or_(*sources),
    ).order_by(NotificationOutbox.created_at.desc()).limit(limit))).scalars())
    in_app = list((await db.execute(select(Notification).where(
        Notification.tenant_id == tenant_id,
        Notification.reference_type == "invoice",
        Notification.reference_id == invoice.id,
        Notification.notification_type.in_(list(_NOTIFICATION_LABELS)),
    ).order_by(Notification.created_at.desc()).limit(limit).options(lazyload("*")))).scalars())
    user_ids = {r.recipient_user_id for r in out_rows if r.recipient_user_id} | {n.user_id for n in in_app}
    names = {u.id: f"{u.first_name} {u.last_name}".strip() for u in (await db.execute(
        select(User).where(User.id.in_(user_ids)).options(lazyload("*")))).scalars()} if user_ids else {}

    def local(ts: datetime) -> datetime:
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return ts.astimezone(tz)

    entries: list[TimelineEntry] = []
    for r in out_rows:
        status, tone, detail = _outbox_status(r)
        when = r.sent_at or r.created_at
        entries.append(TimelineEntry(
            when=local(when), what=_outbox_what(r), channel=CHANNEL_LABELS.get(r.channel, r.channel),
            recipient=names.get(r.recipient_user_id, "A parent who has left"),
            status=status, tone=tone, detail=detail))
    for n in in_app:
        entries.append(TimelineEntry(
            when=local(n.created_at), what=_NOTIFICATION_LABELS.get(n.notification_type, "Notice"),
            channel=CHANNEL_LABELS["IN_APP"], recipient=names.get(n.user_id, "A parent who has left"),
            status="Read" if n.is_read else "Shown in the app", tone="ok"))
    entries.sort(key=lambda e: e.when, reverse=True)
    return entries[:limit]
