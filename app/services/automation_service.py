"""School automations: create, change, switch on / off, preview.

School admins only (owner decision 2026-12-11). Every query filters by the
caller's tenant. The engine (``automation_engine``) plans and runs them.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import ConflictException, NotFoundException, ValidationException
from app.models import Tenant
from app.models.school_calendar import ITEM_KINDS, Automation, AutomationRun
from app.services import automation_actions as actions_mod
from app.services import automation_engine as engine
from app.services import calendar_events
from app.utils.tenant_context import get_tenant_id

NAME_MAX = 160
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
CONDITION_TYPES = {"school_day": "Only on a school day"}


# ---------------------------------------------------------------------------
# Ready-made automations (the admin picks one, checks the words, switches on)
# ---------------------------------------------------------------------------

TEMPLATES: dict[str, dict] = {
    "school_opens_tomorrow": {
        "name": "School opens tomorrow",
        "trigger_event": "term.started", "offset_days": -1, "run_at_local": "16:00",
        "action": "comms.school_opens",
        "params": {"title": "School opens tomorrow",
                   "body": "{title} starts tomorrow, {start}. We look forward to seeing everyone back."},
    },
    "report_cards_reminder": {
        "name": "Remind teachers to finish report cards",
        "trigger_event": "term.ended", "offset_days": -7, "run_at_local": "07:00",
        "action": "academics.outstanding_marks", "params": {"tell_admins": True},
    },
    "statements_end_of_term": {
        "name": "Email fees statements at the end of term",
        "trigger_event": "term.ended", "offset_days": 0, "run_at_local": "10:00",
        "action": "billing.send_statements",
        "params": {"who": "owing", "title": "Fees statement for {title}",
                   "body": "Here is your fees statement as {title} ends."},
    },
    "invoice_next_term": {
        "name": "Prepare next term's invoices",
        "trigger_event": "term.ended", "offset_days": -14, "run_at_local": "06:00",
        "action": "billing.invoice_term",
        "params": {"which": "next", "send": False, "due_days": 0, "fee_item_ids": []},
    },
    "balance_notice_before_term": {
        "name": "Tell families what they owe before the term starts",
        "trigger_event": "term.started", "offset_days": -7, "run_at_local": "09:00",
        "action": "billing.balance_notice",
        "params": {"title": "School fees before {title}",
                   "body": "{title} starts on {start}. Still to pay: {children} (total {amount}). "
                           "Thank you if you have already paid.",
                   "min_amount": "0.01"},
    },
    "exam_week_notice": {
        "name": "Tell families exams are coming",
        "trigger_event": "exam_period.started", "offset_days": -7, "run_at_local": "08:00",
        "action": "comms.announce",
        "params": {"title": "{title} starts on {start}",
                   "body": "Exams start on {start} and end on {end}. Please make sure your child "
                           "is rested and on time every day.",
                   "severity": "INFO"},
    },
    "marks_reminder": {
        "name": "Remind teachers to finish their marks",
        "trigger_event": "term.ended", "offset_days": -10, "run_at_local": "07:30",
        "action": "staff.notify",
        "params": {"title": "{title} ends on {end}",
                   "body": "Please have every mark captured and reports ready before {end}.",
                   "roles": ["TEACHER"]},
    },
    "holiday_notice": {
        "name": "Tell families when the holidays start",
        "trigger_event": "holiday.started", "offset_days": -3, "run_at_local": "08:00",
        "action": "comms.announce",
        "params": {"title": "School closes for the holidays",
                   "body": "The holidays start on {start}. School opens again on the day after {end}.",
                   "severity": "INFO"},
    },
    "registration_reminder": {
        "name": "Remind families that registration is closing",
        "trigger_event": "registration.closed", "offset_days": -5, "run_at_local": "08:00",
        "action": "comms.announce",
        "params": {"title": "Registration closes on {end}",
                   "body": "{title} closes on {end}. Please complete it before then.",
                   "severity": "WARNING"},
    },
    "staff_term_start": {
        "name": "Remind staff the term is about to start",
        "trigger_event": "term.started", "offset_days": -3, "run_at_local": "07:30",
        "action": "staff.notify",
        "params": {"title": "{title} starts on {start}",
                   "body": "Classes, registers and timetables should be ready for {start}.",
                   "roles": ["SCHOOL_ADMIN", "TEACHER"]},
    },
}


# Every school has these (created by the planner, ACTIVE; an admin may
# change, pause or archive them, and an archived one is not re-created).
BUILTINS = ("school_opens_tomorrow",)


def template_list() -> list[dict]:
    out = []
    for key, t in TEMPLATES.items():
        if key in BUILTINS:
            continue
        spec = actions_mod.get(t["action"])
        if spec is None:
            continue
        out.append({"key": key, **t, "action_label": spec.label, "financial": spec.financial,
                    "feature": spec.feature,
                    "event_label": calendar_events.EVENTS[t["trigger_event"]].label})
    return out


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def _invalid(field: str, message: str) -> ValidationException:
    return ValidationException([{"field": field, "message": message}])


def clean(values: dict) -> dict:
    """Validated automation fields (raises ValidationException)."""
    name = str(values.get("name") or "").strip()
    if not name:
        raise _invalid("name", "Give the automation a name.")
    if len(name) > NAME_MAX:
        raise _invalid("name", f"Keep the name under {NAME_MAX} characters.")
    event = str(values.get("trigger_event") or "")
    if event not in calendar_events.EVENTS:
        raise _invalid("trigger_event", "Choose when it should happen.")
    try:
        offset = int(values.get("offset_days") or 0)
    except (TypeError, ValueError):
        raise _invalid("offset_days", "Days before or after must be a whole number.") from None
    if not -180 <= offset <= 180:
        raise _invalid("offset_days", "Choose at most 180 days before or after.")
    run_at = str(values.get("run_at_local") or "07:00")
    if not _HHMM.match(run_at):
        raise _invalid("run_at_local", "Choose a time like 07:30.")
    spec = actions_mod.get(str(values.get("action") or ""))
    if spec is None:
        raise _invalid("action", "Choose what should happen.")
    if spec.events and event not in spec.events:
        raise _invalid("trigger_event", f"\"{spec.label}\" can't be used for that date.")
    try:
        params = spec.check_params(values.get("params") or {})
    except actions_mod.ParamsError as exc:
        raise _invalid(f"params.{exc.field}", exc.message) from None

    raw_filter = values.get("milestone_filter") or {}
    if not isinstance(raw_filter, dict):
        raise _invalid("milestone_filter", "Unknown filter.")
    mfilter: dict = {}
    if raw_filter.get("term_numbers"):
        try:
            nums = sorted({int(n) for n in raw_filter["term_numbers"]})
        except (TypeError, ValueError):
            raise _invalid("milestone_filter", "Terms are numbered 1 to 6.") from None
        if any(n < 1 or n > 6 for n in nums):
            raise _invalid("milestone_filter", "Terms are numbered 1 to 6.")
        mfilter["term_numbers"] = nums
    if raw_filter.get("item_kinds"):
        kinds = sorted({str(k).upper() for k in raw_filter["item_kinds"]})
        if any(k not in ITEM_KINDS for k in kinds):
            raise _invalid("milestone_filter", "Unknown kind of date.")
        mfilter["item_kinds"] = kinds

    conditions = []
    for c in values.get("conditions") or []:
        kind = c.get("type") if isinstance(c, dict) else None
        if kind not in CONDITION_TYPES:
            raise _invalid("conditions", "Unknown condition.")
        conditions.append({"type": kind})

    return {"name": name, "trigger_event": event, "offset_days": offset, "run_at_local": run_at,
            "action": spec.key, "params": params, "milestone_filter": mfilter,
            "conditions": conditions}


# ---------------------------------------------------------------------------
# CRUD + lifecycle
# ---------------------------------------------------------------------------

async def get(db: AsyncSession, automation_id: uuid.UUID) -> Automation:
    auto = (await db.execute(select(Automation).where(
        Automation.id == automation_id, Automation.tenant_id == get_tenant_id(),
        Automation.deleted_at.is_(None),
    ))).scalar_one_or_none()
    if auto is None:
        raise NotFoundException("Automation")
    return auto


async def list_all(db: AsyncSession, *, include_archived: bool = False) -> list[Automation]:
    q = select(Automation).where(Automation.tenant_id == get_tenant_id(), Automation.deleted_at.is_(None))
    if not include_archived:
        q = q.where(Automation.status != "ARCHIVED")
    return list((await db.execute(q.order_by(Automation.created_at))).scalars())


async def create(db: AsyncSession, values: dict, *, user_id: uuid.UUID) -> Automation:
    template_key = values.get("template_key")
    if template_key:
        if template_key not in TEMPLATES:
            raise _invalid("template_key", "Unknown template.")
        values = {**TEMPLATES[template_key], **{k: v for k, v in values.items() if v not in (None, "")}}
    auto = Automation(tenant_id=get_tenant_id(), status="DRAFT", template_key=template_key,
                      created_by=user_id, updated_by=user_id, **clean(values))
    db.add(auto)
    await db.flush()
    return auto


async def update(db: AsyncSession, automation_id: uuid.UUID, values: dict, *, user_id: uuid.UUID) -> Automation:
    auto = await get(db, automation_id)
    if auto.status == "ARCHIVED":
        raise ConflictException("An archived automation can't be changed.")
    current = {k: getattr(auto, k) for k in ("name", "trigger_event", "offset_days", "run_at_local",
                                             "action", "params", "milestone_filter", "conditions")}
    for k, v in clean({**current, **values}).items():
        setattr(auto, k, v)
    auto.updated_by = user_id
    await db.flush()
    if current["trigger_event"] != auto.trigger_event or current["action"] != auto.action:
        await engine.cancel_open_runs(db, auto, "The automation was changed.")
    if auto.status == "ACTIVE":
        await engine.plan_school(db, auto.tenant_id)
    return auto


async def activate(db: AsyncSession, automation_id: uuid.UUID, *, user_id: uuid.UUID) -> Automation:
    auto = await get(db, automation_id)
    if auto.status == "ARCHIVED":
        raise ConflictException("An archived automation can't be switched on.")
    spec = actions_mod.get(auto.action)
    tenant = await db.get(Tenant, auto.tenant_id)
    if spec is None:
        raise _invalid("action", "This action is no longer available.")
    if not actions_mod.feature_on(tenant, spec.feature):
        raise _invalid("action", "Switch the school's feature on first (Settings).")
    clean({"name": auto.name, "trigger_event": auto.trigger_event, "offset_days": auto.offset_days,
           "run_at_local": auto.run_at_local, "action": auto.action, "params": auto.params,
           "milestone_filter": auto.milestone_filter, "conditions": auto.conditions})
    if auto.status != "ACTIVE":
        auto.status, auto.activated_at = "ACTIVE", datetime.now(timezone.utc)
    auto.updated_by = user_id
    await db.flush()
    await engine.plan_school(db, auto.tenant_id)
    return auto


async def pause(db: AsyncSession, automation_id: uuid.UUID, *, user_id: uuid.UUID) -> Automation:
    """Paused: planned runs stay but are cancelled if they come due while
    it is paused; switching on again plans dates from then on."""
    auto = await get(db, automation_id)
    if auto.status != "ACTIVE":
        raise ConflictException("Only an automation that is on can be paused.")
    auto.status, auto.updated_by = "PAUSED", user_id
    await db.flush()
    return auto


async def archive(db: AsyncSession, automation_id: uuid.UUID, *, user_id: uuid.UUID) -> Automation:
    auto = await get(db, automation_id)
    auto.status, auto.updated_by = "ARCHIVED", user_id
    await engine.cancel_open_runs(db, auto, "The automation was archived.")
    await db.flush()
    return auto


# ---------------------------------------------------------------------------
# Preview: the next dates and what the first one would do (nothing written)
# ---------------------------------------------------------------------------

async def preview(db: AsyncSession, values: dict, *, limit: int = 5) -> dict:
    from app.utils.tenant_dates import tenant_today, tenant_tz

    tenant = await db.get(Tenant, get_tenant_id())
    data = clean(values)
    auto = Automation(tenant_id=tenant.id, **data)   # never added to the session
    spec = actions_mod.get(data["action"])
    today = tenant_today(tenant)
    tz = tenant_tz(tenant)
    ms = await engine.school_milestones(db, tenant, today)
    upcoming = [(m, d) for m, d in engine.occurrences(auto, ms) if d >= today][:limit]
    dates = [{"occurrence_key": m.occurrence_key, "title": m.title, "milestone_date": m.on.isoformat(),
              "runs_on": d.isoformat(),
              "runs_at": engine.due_at_for(d, data["run_at_local"], tz).isoformat()} for m, d in upcoming]
    effect = None
    if upcoming:
        ctx = actions_mod.ActionContext(db=db, tenant=tenant, automation=auto, run=None,
                                        milestone=upcoming[0][0].snapshot(), today=upcoming[0][1],
                                        params=data["params"])
        r = await spec.preview(ctx)
        effect = {"summary": r.summary, "details": r.details}
    return {"dates": dates, "effect": effect,
            "feature_on": actions_mod.feature_on(tenant, spec.feature),
            "financial": spec.financial,
            "note": None if upcoming else "No matching dates on the calendar yet."}


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------

async def get_run(db: AsyncSession, run_id: uuid.UUID) -> AutomationRun:
    run = (await db.execute(select(AutomationRun).where(
        AutomationRun.id == run_id, AutomationRun.tenant_id == get_tenant_id(),
    ))).scalar_one_or_none()
    if run is None:
        raise NotFoundException("Automation run")
    return run


async def list_runs(db: AsyncSession, *, automation_id: uuid.UUID | None = None,
                    status: str | None = None, page: int = 1, page_size: int = 20):
    tid = get_tenant_id()
    q = select(AutomationRun).where(AutomationRun.tenant_id == tid)
    if automation_id:
        q = q.where(AutomationRun.automation_id == automation_id)
    if status:
        q = q.where(AutomationRun.status == status.upper())
    total = (await db.execute(select(func.count()).select_from(q.subquery()))).scalar_one()
    rows = list((await db.execute(
        q.order_by(AutomationRun.due_at.desc()).offset((page - 1) * page_size).limit(page_size)
    )).scalars())
    return rows, total


async def next_and_last(db: AsyncSession, ids: list[uuid.UUID]) -> dict:
    """{automation_id: {"next": run | None, "last": run | None}} in two queries."""
    if not ids:
        return {}
    tid = get_tenant_id()
    out: dict = {i: {"next": None, "last": None} for i in ids}
    nxt = select(AutomationRun).where(
        AutomationRun.tenant_id == tid, AutomationRun.automation_id.in_(ids),
        AutomationRun.status.in_(("PLANNED", "RETRY_WAIT", "RUNNING")),
    ).order_by(AutomationRun.automation_id, AutomationRun.due_at).distinct(AutomationRun.automation_id)
    for r in (await db.execute(nxt)).scalars():
        out[r.automation_id]["next"] = r
    last = select(AutomationRun).where(
        AutomationRun.tenant_id == tid, AutomationRun.automation_id.in_(ids),
        AutomationRun.finished_at.is_not(None),
    ).order_by(AutomationRun.automation_id, AutomationRun.finished_at.desc()).distinct(AutomationRun.automation_id)
    for r in (await db.execute(last)).scalars():
        out[r.automation_id]["last"] = r
    return out

