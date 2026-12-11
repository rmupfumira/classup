"""What a calendar automation can do (docs/school-calendar-automation-design.md §2.4).

Each action is registered with ``@action``: its key, the words the admin
sees, the plan feature it needs, whether it moves money (finance: school
admins only, audited through ``finance_audit``), how late it may still run
after its planned time, which events it makes sense for, a parameter
check, a preview (what *would* happen, nothing written) and the run itself.

Runs happen inside the run's own transaction (``automation_engine``):
whatever an action writes commits together with the run's SUCCEEDED row,
or not at all. That is what makes a retry safe for database effects;
emails / WhatsApp go through the notification outbox (deduped), and
announcements carry the run id (unique).
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Awaitable, Callable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Tenant, User
from app.models.school_calendar import Automation, AutomationRun
from app.models.user import Role

logger = logging.getLogger(__name__)


class ActionError(Exception):
    """A run that cannot succeed by retrying (bad params, nobody to act as).
    The engine marks it FAILED at once."""


class ParamsError(ValueError):
    """Bad parameters, with a message for the admin."""

    def __init__(self, field: str, message: str):
        super().__init__(message)
        self.field = field
        self.message = message


@dataclass
class ActionContext:
    db: AsyncSession
    tenant: Tenant
    automation: Automation
    run: AutomationRun | None          # None in a preview
    milestone: dict                    # Milestone.snapshot()
    today: date
    params: dict

    @property
    def dry_run(self) -> bool:
        return self.run is None


@dataclass
class ActionResult:
    status: str = "SUCCEEDED"          # SUCCEEDED | PARTIAL | SKIPPED
    summary: str = ""                  # school words: "Announcement sent to 214 families"
    details: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ActionSpec:
    key: str
    label: str
    description: str
    run: Callable[[ActionContext], Awaitable[ActionResult]]
    preview: Callable[[ActionContext], Awaitable[ActionResult]]
    check_params: Callable[[dict], dict]
    feature: str | None = None
    financial: bool = False
    late_limit_hours: int = 24
    events: tuple[str, ...] = ()       # () = any event


ACTIONS: dict[str, ActionSpec] = {}


def action(key: str, *, label: str, description: str, preview, check_params,
           feature: str | None = None, financial: bool = False, late_limit_hours: int = 24,
           events: tuple[str, ...] = ()):
    def register(fn):
        ACTIONS[key] = ActionSpec(key=key, label=label, description=description, run=fn,
                                  preview=preview, check_params=check_params, feature=feature,
                                  financial=financial, late_limit_hours=late_limit_hours,
                                  events=events)
        return fn
    return register


def feature_on(tenant: Tenant, feature: str | None) -> bool:
    if not feature:
        return True
    return bool(((tenant.settings or {}).get("features") or {}).get(feature))


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

_TOKEN = re.compile(r"\{(title|start|end|on|school)\}")


def _fmt(d: str | None) -> str:
    if not d:
        return ""
    v = date.fromisoformat(d)
    return f"{v:%a} {v.day} {v:%B %Y}"


def render(text: str, ctx: ActionContext) -> str:
    """Fill {title} {start} {end} {on} {school}; other braces stay as typed."""
    m = ctx.milestone
    values = {
        "title": m.get("title", ""), "start": _fmt(m.get("start")), "end": _fmt(m.get("end")),
        "on": _fmt(m.get("on")), "school": ctx.tenant.name or "",
    }
    return _TOKEN.sub(lambda x: values[x.group(1)], text or "")


def _text(params: dict, key: str, label: str, limit: int, *, required: bool = True) -> str:
    value = str(params.get(key) or "").strip()
    if required and not value:
        raise ParamsError(key, f"{label} is needed.")
    if len(value) > limit:
        raise ParamsError(key, f"Keep the {label.lower()} under {limit} characters.")
    return value


async def acting_admin(db: AsyncSession, tenant_id: uuid.UUID, automation: Automation) -> uuid.UUID:
    """Who an automation acts as: the admin who last changed it, else who
    made it, else any active school admin of that school."""
    for uid in (automation.updated_by, automation.created_by):
        if uid is None:
            continue
        ok = (await db.execute(select(User.id).where(
            User.id == uid, User.tenant_id == tenant_id, User.role == Role.SCHOOL_ADMIN.value,
            User.is_active.is_(True), User.deleted_at.is_(None),
        ))).scalar_one_or_none()
        if ok:
            return ok
    uid = (await db.execute(select(User.id).where(
        User.tenant_id == tenant_id, User.role == Role.SCHOOL_ADMIN.value,
        User.is_active.is_(True), User.deleted_at.is_(None),
    ).order_by(User.created_at).limit(1))).scalar_one_or_none()
    if uid is None:
        raise ActionError("The school has no active administrator to act as.")
    return uid


# ---------------------------------------------------------------------------
# comms.announce — a school-wide announcement (in-app + email / WhatsApp
# by the announcement rules)
# ---------------------------------------------------------------------------

_SEVERITIES = ("INFO", "WARNING", "URGENT")


def _announce_params(params: dict) -> dict:
    severity = str(params.get("severity") or "INFO").upper()
    if severity not in _SEVERITIES:
        raise ParamsError("severity", "Choose how important the announcement is.")
    return {
        "title": _text(params, "title", "Title", 255),
        "body": _text(params, "body", "Message", 4000),
        "severity": severity,
    }


async def _announce_preview(ctx: ActionContext) -> ActionResult:
    p = ctx.params
    return ActionResult(summary="A school announcement to every family",
                        details={"title": render(p["title"], ctx), "body": render(p["body"], ctx),
                                 "severity": p["severity"]})


@action("comms.announce", label="Send a school announcement",
        description="Publish an announcement to all families (in the app; email and WhatsApp "
                    "for urgent ones, by the school's announcement rules).",
        preview=_announce_preview, check_params=_announce_params)
async def announce(ctx: ActionContext) -> ActionResult:
    from app.models.announcement import Announcement
    from app.services.announcement_service import AnnouncementService

    existing = (await ctx.db.execute(select(Announcement.id).where(
        Announcement.automation_run_id == ctx.run.id,
        Announcement.tenant_id == ctx.tenant.id,
    ))).scalar_one_or_none()
    if existing:  # already published by an earlier attempt of this run
        return ActionResult(summary="Announcement already published",
                            details={"announcement_id": str(existing)})
    p = ctx.params
    author = await acting_admin(ctx.db, ctx.tenant.id, ctx.automation)
    ann = await AnnouncementService().insert_announcement(ctx.db, {
        "title": render(p["title"], ctx), "body": render(p["body"], ctx),
        "level": "SCHOOL", "severity": p["severity"],
    }, created_by=author, automation_run_id=ctx.run.id)
    return ActionResult(summary=f"Announcement published: {ann.title}",
                        details={"announcement_id": str(ann.id)})


# ---------------------------------------------------------------------------
# staff.notify — an in-app (and push) reminder to staff
# ---------------------------------------------------------------------------

_STAFF_ROLES = (Role.SCHOOL_ADMIN.value, Role.TEACHER.value)


def _notify_params(params: dict) -> dict:
    roles = [str(r).upper() for r in (params.get("roles") or [Role.SCHOOL_ADMIN.value])]
    if not roles or any(r not in _STAFF_ROLES for r in roles):
        raise ParamsError("roles", "Choose administrators, teachers or both.")
    return {
        "title": _text(params, "title", "Title", 200),
        "body": _text(params, "body", "Message", 1000),
        "roles": sorted(set(roles)),
    }


async def _staff(ctx: ActionContext) -> list[uuid.UUID]:
    return list((await ctx.db.execute(select(User.id).where(
        User.tenant_id == ctx.tenant.id, User.role.in_(ctx.params["roles"]),
        User.is_active.is_(True), User.deleted_at.is_(None),
    ))).scalars())


def _roles_words(roles: list[str]) -> str:
    words = {"SCHOOL_ADMIN": "administrators", "TEACHER": "teachers"}
    return " and ".join(words[r] for r in roles)


async def _notify_preview(ctx: ActionContext) -> ActionResult:
    n = len(await _staff(ctx))
    return ActionResult(summary=f"A reminder to {n} staff ({_roles_words(ctx.params['roles'])})",
                        details={"title": render(ctx.params["title"], ctx),
                                 "body": render(ctx.params["body"], ctx), "recipients": n})


@action("staff.notify", label="Remind staff",
        description="Send administrators and/or teachers a reminder in ClassUp (and on their phone).",
        preview=_notify_preview, check_params=_notify_params)
async def notify_staff(ctx: ActionContext) -> ActionResult:
    from app.models.notification import NotificationType
    from app.services.notification_service import NotificationService

    users = await _staff(ctx)
    if not users:
        return ActionResult(status="SKIPPED", summary="No staff to remind")
    title, body = render(ctx.params["title"], ctx), render(ctx.params["body"], ctx)
    svc = NotificationService()
    for uid in users:
        await svc.create_notification(
            ctx.db, user_id=uid, title=title, body=body,
            notification_type=NotificationType.STAFF_REMINDER.value,
            reference_type="automation_run", reference_id=ctx.run.id,
            tenant_id=ctx.tenant.id, commit=False,
        )
    return ActionResult(summary=f"Reminder sent to {len(users)} staff", details={"recipients": len(users)})


# ---------------------------------------------------------------------------
# billing.invoice_term — invoice a term's termly fees (school admins only;
# drafts to check by default). Same fee engine, period keys and duplicate
# guard as the monthly schedule: a term is never billed twice, whoever
# billed it first.
# ---------------------------------------------------------------------------

_TERM_EVENTS = ("term.started", "term.ended", "holiday.started", "holiday.ended")


def _invoice_params(params: dict) -> dict:
    which = str(params.get("which") or "next")
    if which not in ("this", "next"):
        raise ParamsError("which", "Choose this term or the next term.")
    try:
        due_days = int(params.get("due_days") or 0)
    except (TypeError, ValueError):
        raise ParamsError("due_days", "Days must be a whole number.") from None
    if not -90 <= due_days <= 90:
        raise ParamsError("due_days", "Choose a due date at most 90 days from the term start.")
    fee_ids = []
    for raw in params.get("fee_item_ids") or []:
        try:
            fee_ids.append(str(uuid.UUID(str(raw))))
        except ValueError:
            raise ParamsError("fee_item_ids", "Unknown fee.") from None
    return {"which": which, "send": bool(params.get("send", False)), "due_days": due_days,
            "fee_item_ids": sorted(set(fee_ids))}


async def _target_term(ctx: ActionContext):
    """The term to invoice: the milestone's term (a holiday counts as the
    term before it) or the one after it. None when it isn't on the
    calendar yet."""
    from app.services import academic_calendar

    key = str(ctx.milestone.get("key") or "")
    base = key.removeprefix("break:")
    if not base.startswith("term:"):
        return None
    year = int(base.split(":")[1])
    cals = await academic_calendar.year_calendars(ctx.db, ctx.tenant, [year - 1, year, year + 1])
    terms = academic_calendar.all_terms(cals)
    current = next((t for t in terms if academic_calendar.term_identity(t) == base), None)
    if current is None:
        return None
    if ctx.params["which"] == "this":
        return current
    return next((t for t in terms if t.start > current.end), None)


async def _term_fees(ctx: ActionContext) -> list:
    from app.models.billing import BillingFeeItem

    q = select(BillingFeeItem).where(
        BillingFeeItem.tenant_id == ctx.tenant.id, BillingFeeItem.deleted_at.is_(None),
        BillingFeeItem.is_active.is_(True), BillingFeeItem.frequency == "TERMLY",
    )
    if ctx.params["fee_item_ids"]:
        q = q.where(BillingFeeItem.id.in_([uuid.UUID(i) for i in ctx.params["fee_item_ids"]]))
    return list((await ctx.db.execute(q.order_by(BillingFeeItem.name))).scalars())


async def _term_learners(ctx: ActionContext, term) -> list:
    from sqlalchemy.orm import lazyload

    from app.models import Student

    return list((await ctx.db.execute(select(Student).where(
        Student.tenant_id == ctx.tenant.id, Student.is_active.is_(True), Student.deleted_at.is_(None),
        (Student.enrollment_date.is_(None)) | (Student.enrollment_date <= term.end),
    ).options(lazyload("*")).order_by(Student.last_name, Student.first_name, Student.id))).scalars())


def _term_name(term) -> str:
    return f"{term.name} {term.start.year}"


async def _invoice_preview(ctx: ActionContext) -> ActionResult:
    from app.models.billing import BillingInvoiceItem
    from app.services import fee_engine

    term = await _target_term(ctx)
    if term is None:
        return ActionResult(status="SKIPPED", summary="The term to invoice isn't on the calendar yet")
    fees = await _term_fees(ctx)
    learners = await _term_learners(ctx, term)
    key = fee_engine.period_key("TERMLY", fee_engine.Period(
        start=term.start, end=term.end, term_number=term.number, term_year=term.start.year))
    billed = 0
    if fees and learners:
        billed = len(set((await ctx.db.execute(select(BillingInvoiceItem.student_id).where(
            BillingInvoiceItem.tenant_id == ctx.tenant.id, BillingInvoiceItem.period_key == key,
            BillingInvoiceItem.fee_item_id.in_([f.id for f in fees]),
            BillingInvoiceItem.line_type == "FEE",
        ))).scalars()))
    how = "sent to families" if ctx.params["send"] else "kept as drafts for you to check"
    return ActionResult(
        summary=f"Invoices for {_term_name(term)}, {how}",
        details={"term": _term_name(term), "term_start": term.start.isoformat(),
                 "due_date": (term.start + timedelta(days=ctx.params["due_days"])).isoformat(),
                 "fees": [f.name for f in fees], "learners": len(learners),
                 "already_invoiced": billed, "send": ctx.params["send"]},
    )


@action("billing.invoice_term", label="Create the term's invoices",
        description="Invoice every learner for a term's termly fees: as drafts to check, or sent "
                    "to families. A learner already invoiced for that term is skipped.",
        preview=_invoice_preview, check_params=_invoice_params, feature="billing", financial=True,
        late_limit_hours=72, events=_TERM_EVENTS)
async def invoice_term(ctx: ActionContext) -> ActionResult:
    from app.services.billing_schedule import _request
    from app.services.billing_service import get_billing_service

    term = await _target_term(ctx)
    if term is None:
        return ActionResult(status="SKIPPED", summary="The term to invoice isn't on the calendar yet")
    fees = await _term_fees(ctx)
    if not fees:
        return ActionResult(status="SKIPPED", summary="The school has no termly fees")
    learners = await _term_learners(ctx, term)
    if not learners:
        return ActionResult(status="SKIPPED", summary="No learners to invoice")
    author = await acting_admin(ctx.db, ctx.tenant.id, ctx.automation)
    due = term.start + timedelta(days=ctx.params["due_days"])
    out = await get_billing_service().generate_invoices(
        ctx.db, _request(learners, [f.id for f in fees], term.start, term.end, due, ctx.params["send"]),
        created_by=author,
    )
    created = len(out)
    how = "sent to families" if ctx.params["send"] else "as drafts to check"
    if created:
        summary = f"{created} invoice(s) for {_term_name(term)} created, {how}"
    else:
        summary = f"Everyone was already invoiced for {_term_name(term)}"
    return ActionResult(summary=summary, details={
        "term": _term_name(term), "created": created, "already_invoiced": out.skipped_duplicates,
        "invoice_ids": [str(i.id) for i in out][:500], "send": ctx.params["send"],
    })


# ---------------------------------------------------------------------------
# billing.balance_notice — tell families who owe (in-app, email, WhatsApp;
# their own children's amounts only; dropped at send time if paid since)
# ---------------------------------------------------------------------------

def _notice_params(params: dict) -> dict:
    from decimal import Decimal, InvalidOperation

    try:
        minimum = Decimal(str(params.get("min_amount") or "0.01")).quantize(Decimal("0.01"))
    except InvalidOperation:
        raise ParamsError("min_amount", "Enter an amount like 100.00.") from None
    if minimum <= 0:
        raise ParamsError("min_amount", "The amount must be more than zero.")
    return {
        "title": _text(params, "title", "Title", 200),
        "body": _text(params, "body", "Message", 1000),
        "min_amount": str(minimum),
    }


async def _owing_families(ctx: ActionContext) -> dict:
    """{parent_id: [(student, balance)]} for learners owing at least the minimum."""
    from decimal import Decimal

    from app.models import ParentStudent, Student
    from app.services.billing_service import get_billing_service

    students = {s.id: s for s in (await ctx.db.execute(select(Student).where(
        Student.tenant_id == ctx.tenant.id, Student.is_active.is_(True), Student.deleted_at.is_(None),
    ))).scalars()}
    if not students:
        return {}
    minimum = Decimal(ctx.params["min_amount"])
    balances = await get_billing_service()._balances_for(
        ctx.db, list(students), hide_drafts=True, tenant_id=ctx.tenant.id)
    owing = {sid: b.balance for sid, b in balances.items() if b.balance >= minimum}
    if not owing:
        return {}
    links = (await ctx.db.execute(select(ParentStudent.parent_id, ParentStudent.student_id)
                                  .join(User, User.id == ParentStudent.parent_id).where(
        ParentStudent.student_id.in_(list(owing)), User.tenant_id == ctx.tenant.id,
        User.is_active.is_(True), User.deleted_at.is_(None), User.role == Role.PARENT.value,
    ))).all()
    families: dict = {}
    for parent_id, sid in links:
        families.setdefault(parent_id, []).append((students[sid], owing[sid]))
    return families


def _family_text(ctx: ActionContext, kids: list, text: str) -> str:
    from app.services.invoice_pdf import money

    currency = (ctx.tenant.settings or {}).get("billing_currency") or "ZAR"
    total = sum((b for _, b in kids), start=type(kids[0][1])("0"))
    lines = ", ".join(f"{s.first_name} {money(currency, b)}" for s, b in kids)
    return render(text, ctx).replace("{amount}", money(currency, total)).replace("{children}", lines)


async def _notice_preview(ctx: ActionContext) -> ActionResult:
    families = await _owing_families(ctx)
    learners = {s.id for kids in families.values() for s, _ in kids}
    sample = next(iter(families.values()), None)
    return ActionResult(
        summary=f"A balance notice to {len(families)} families ({len(learners)} learners owing)",
        details={"families": len(families), "learners": len(learners),
                 "title": render(ctx.params["title"], ctx),
                 "example": _family_text(ctx, sample, ctx.params["body"]) if sample else None},
    )


@action("billing.balance_notice", label="Tell families what they owe",
        description="Send each family that owes at least an amount a notice with their own "
                    "children's balances (in the app, email and WhatsApp by their preferences).",
        preview=_notice_preview, check_params=_notice_params, feature="billing", financial=True,
        late_limit_hours=48)
async def balance_notice(ctx: ActionContext) -> ActionResult:
    from app.models.notification import NotificationType
    from app.services import notification_outbox_service as outbox
    from app.services import parent_notifier
    from app.services.notification_service import NotificationService

    families = await _owing_families(ctx)
    if not families:
        return ActionResult(status="SKIPPED", summary="No family owes that much")
    parents = {u.id: u for u in (await ctx.db.execute(
        select(User).where(User.id.in_(list(families))))).scalars()}
    svc = NotificationService()
    rows = []
    title = render(ctx.params["title"], ctx)
    for parent_id, kids in families.items():
        body = _family_text(ctx, kids, ctx.params["body"])
        await svc.create_notification(
            ctx.db, user_id=parent_id, title=title, body=body,
            notification_type=NotificationType.INVOICE_REMINDER.value,
            reference_type="fee_statement", reference_id=kids[0][0].id,
            tenant_id=ctx.tenant.id, student_id=kids[0][0].id, commit=False,
        )
        parent = parents.get(parent_id)
        common = dict(tenant_id=ctx.tenant.id, kind="fee_notice", recipient_user_id=parent_id,
                      source_type="automation_run", source_id=ctx.run.id)
        sids = [str(s.id) for s, _ in kids]
        if parent and parent_notifier.can_notify_email(parent, event="invoices"):
            rows.append(outbox.outbox_row(channel="EMAIL", payload={
                "subject": title, "tenant_name": ctx.tenant.name, "student_ids": sids,
                "context": {"severity": "INFO", "title": title, "body": body,
                            "creator_name": None, "class_name": None, "tenant_name": ctx.tenant.name},
            }, **common))
        if parent and parent.whatsapp_phone and parent.whatsapp_opted_in:
            rows.append(outbox.outbox_row(channel="WHATSAPP", payload={
                "tenant_name": ctx.tenant.name, "subject": title[:120], "student_ids": sids,
            }, **common))
    await outbox.queue(ctx.db, rows)
    learners = sum(len(k) for k in families.values())
    return ActionResult(summary=f"Balance notice sent to {len(families)} families ({learners} learners)",
                        details={"families": len(families), "learners": learners,
                                 "messages_queued": len(rows)})


# ---------------------------------------------------------------------------
# academics.outstanding_marks — remind class teachers of report cards for
# the term that aren't finalised yet (and give admins the summary)
# ---------------------------------------------------------------------------

def _marks_params(params: dict) -> dict:
    return {"tell_admins": bool(params.get("tell_admins", True))}


async def _milestone_term(ctx: ActionContext):
    """The milestone's term (a holiday counts as the term before it)."""
    from app.services import academic_calendar

    base = str(ctx.milestone.get("key") or "").removeprefix("break:")
    if not base.startswith("term:"):
        return None
    year = int(base.split(":")[1])
    cals = await academic_calendar.year_calendars(ctx.db, ctx.tenant, [year - 1, year, year + 1])
    return next((t for t in academic_calendar.all_terms(cals)
                 if academic_calendar.term_identity(t) == base), None)


async def _outstanding(ctx: ActionContext, term) -> list[dict]:
    """Per class with unfinished report cards: {class, teachers, drafts,
    not_started}. A card belongs to the term when its date is inside it
    or within the report-terms grace after it (report_terms rule)."""
    from sqlalchemy import func

    from app.models import SchoolClass, Student
    from app.models.report import DailyReport, ReportTemplate
    from app.models.school_class import TeacherClass
    from app.services.report_terms import END_OF_TERM_GRACE

    has_cards = (await ctx.db.execute(select(func.count()).select_from(ReportTemplate).where(
        ReportTemplate.tenant_id == ctx.tenant.id, ReportTemplate.deleted_at.is_(None),
        ReportTemplate.is_active.is_(True), ReportTemplate.report_type == "REPORT_CARD",
    ))).scalar_one()
    if not has_cards:
        return []
    learners = (await ctx.db.execute(select(Student.id, Student.class_id).where(
        Student.tenant_id == ctx.tenant.id, Student.is_active.is_(True),
        Student.deleted_at.is_(None), Student.class_id.is_not(None),
    ))).all()
    status: dict = {}
    for sid, st in (await ctx.db.execute(
        select(DailyReport.student_id, DailyReport.status)
        .join(ReportTemplate, ReportTemplate.id == DailyReport.template_id)
        .where(DailyReport.tenant_id == ctx.tenant.id, DailyReport.deleted_at.is_(None),
               ReportTemplate.report_type == "REPORT_CARD",
               DailyReport.report_date >= term.start,
               DailyReport.report_date <= term.end + END_OF_TERM_GRACE)
    )).all():
        if status.get(sid) != "FINALIZED":
            status[sid] = st
    by_class: dict = {}
    for sid, cid in learners:
        st = status.get(sid)
        if st == "FINALIZED":
            continue
        c = by_class.setdefault(cid, {"drafts": 0, "not_started": 0})
        c["drafts" if st else "not_started"] += 1
    if not by_class:
        return []
    names = dict((await ctx.db.execute(select(SchoolClass.id, SchoolClass.name).where(
        SchoolClass.tenant_id == ctx.tenant.id, SchoolClass.id.in_(list(by_class)),
        SchoolClass.deleted_at.is_(None), SchoolClass.is_active.is_(True),
    ))).all())
    teachers: dict = {}
    for cid, uid in (await ctx.db.execute(
        select(TeacherClass.class_id, TeacherClass.teacher_id)
        .join(User, User.id == TeacherClass.teacher_id)
        .where(TeacherClass.class_id.in_(list(names)), User.tenant_id == ctx.tenant.id,
               User.is_active.is_(True), User.deleted_at.is_(None))
    )).all():
        teachers.setdefault(cid, []).append(uid)
    return sorted(({"class_id": cid, "class": names[cid], "teachers": teachers.get(cid, []), **n}
                   for cid, n in by_class.items() if cid in names), key=lambda c: c["class"])


def _class_line(c: dict) -> str:
    parts = []
    if c["drafts"]:
        parts.append(f"{c['drafts']} drafted, not finalised")
    if c["not_started"]:
        parts.append(f"{c['not_started']} not started")
    return f"{c['class']}: {', '.join(parts)}"


async def _admin_ids(ctx: ActionContext) -> list[uuid.UUID]:
    return list((await ctx.db.execute(select(User.id).where(
        User.tenant_id == ctx.tenant.id, User.role == Role.SCHOOL_ADMIN.value,
        User.is_active.is_(True), User.deleted_at.is_(None),
    ))).scalars())


async def _marks_preview(ctx: ActionContext) -> ActionResult:
    term = await _milestone_term(ctx)
    if term is None:
        return ActionResult(status="SKIPPED", summary="The term isn't on the calendar yet")
    classes = await _outstanding(ctx, term)
    left = sum(c["drafts"] + c["not_started"] for c in classes)
    return ActionResult(
        summary=(f"Today: {left} report card(s) for {_term_name(term)} still to finish in "
                 f"{len(classes)} class(es)" if classes else
                 f"Today every report card for {_term_name(term)} is finalised"),
        details={"term": _term_name(term), "classes": [_class_line(c) for c in classes][:20]},
    )


@action("academics.outstanding_marks", label="Remind teachers of unfinished report cards",
        description="Each class teacher gets a reminder with how many of their class's report cards "
                    "for the term are not finalised yet; administrators get the whole list.",
        preview=_marks_preview, check_params=_marks_params, late_limit_hours=48,
        events=("term.started", "term.ended", "holiday.started", "holiday.ended",
                "exam_period.ended", "assessment_period.ended"))
async def outstanding_marks(ctx: ActionContext) -> ActionResult:
    from app.models.notification import NotificationType
    from app.services.notification_service import NotificationService

    term = await _milestone_term(ctx)
    if term is None:
        return ActionResult(status="SKIPPED", summary="The term isn't on the calendar yet")
    classes = await _outstanding(ctx, term)
    if not classes:
        return ActionResult(status="SKIPPED",
                            summary=f"Every report card for {_term_name(term)} is finalised")
    svc = NotificationService()
    title = f"Report cards for {_term_name(term)}"
    per_teacher: dict = {}
    for c in classes:
        for uid in c["teachers"]:
            per_teacher.setdefault(uid, []).append(_class_line(c))
    for uid, lines in per_teacher.items():
        await svc.create_notification(
            ctx.db, user_id=uid, title=title,
            body="Still to finalise: " + "; ".join(lines) + ".",
            notification_type=NotificationType.STAFF_REMINDER.value,
            reference_type="reports_list", reference_id=ctx.run.id,
            tenant_id=ctx.tenant.id, commit=False,
        )
    admins = await _admin_ids(ctx) if ctx.params["tell_admins"] else []
    lines = [_class_line(c) + ("" if c["teachers"] else " (no class teacher)") for c in classes]
    for uid in admins:
        if uid in per_teacher:
            continue
        await svc.create_notification(
            ctx.db, user_id=uid, title=title,
            body="Still to finalise: " + "; ".join(lines[:15])
                 + (f"; and {len(lines) - 15} more classes" if len(lines) > 15 else "") + ".",
            notification_type=NotificationType.STAFF_REMINDER.value,
            reference_type="reports_list", reference_id=ctx.run.id,
            tenant_id=ctx.tenant.id, commit=False,
        )
    left = sum(c["drafts"] + c["not_started"] for c in classes)
    return ActionResult(
        summary=f"{left} report card(s) still to finish in {len(classes)} class(es); "
                f"{len(per_teacher)} teacher(s) reminded",
        details={"term": _term_name(term), "classes": lines[:50], "teachers": len(per_teacher),
                 "admins": len([a for a in admins if a not in per_teacher])},
    )


# ---------------------------------------------------------------------------
# billing.send_statements — email families their children's fees
# statements (PDF drawn at send time, parent-scoped: no drafts)
# ---------------------------------------------------------------------------

def _statement_params(params: dict) -> dict:
    who = str(params.get("who") or "owing")
    if who not in ("owing", "all"):
        raise ParamsError("who", "Choose families who owe, or every family with fees.")
    return {"who": who, "title": _text(params, "title", "Title", 200),
            "body": _text(params, "body", "Message", 1000)}


async def _statement_families(ctx: ActionContext) -> dict:
    """{parent_id: [(student, balance)]}: owing learners, or every learner
    with something on their statement."""
    from decimal import Decimal

    from app.models import ParentStudent, Student
    from app.services.billing_service import get_billing_service

    students = {s.id: s for s in (await ctx.db.execute(select(Student).where(
        Student.tenant_id == ctx.tenant.id, Student.is_active.is_(True), Student.deleted_at.is_(None),
    ))).scalars()}
    if not students:
        return {}
    balances = await get_billing_service()._balances_for(
        ctx.db, list(students), hide_drafts=True, tenant_id=ctx.tenant.id)
    if ctx.params["who"] == "owing":
        chosen = {sid: b.balance for sid, b in balances.items() if b.balance > Decimal("0")}
    else:
        chosen = {sid: b.balance for sid, b in balances.items() if b.has_activity}
    if not chosen:
        return {}
    families: dict = {}
    for parent_id, sid in (await ctx.db.execute(
        select(ParentStudent.parent_id, ParentStudent.student_id)
        .join(User, User.id == ParentStudent.parent_id).where(
            ParentStudent.student_id.in_(list(chosen)), User.tenant_id == ctx.tenant.id,
            User.is_active.is_(True), User.deleted_at.is_(None), User.role == Role.PARENT.value,
        ))).all():
        families.setdefault(parent_id, []).append((students[sid], chosen[sid]))
    return families


async def _statements_preview(ctx: ActionContext) -> ActionResult:
    families = await _statement_families(ctx)
    learners = {s.id for kids in families.values() for s, _ in kids}
    return ActionResult(
        summary=f"Statements to {len(families)} families ({len(learners)} learners)",
        details={"families": len(families), "learners": len(learners),
                 "title": render(ctx.params["title"], ctx)},
    )


@action("billing.send_statements", label="Email fees statements",
        description="Email each family a fees statement (PDF) for each of their children: families "
                    "who owe, or every family with fees. Also a note in the app and on WhatsApp.",
        preview=_statements_preview, check_params=_statement_params, feature="billing",
        financial=True, late_limit_hours=48)
async def send_statements(ctx: ActionContext) -> ActionResult:
    from app.models.notification import NotificationType
    from app.services import notification_outbox_service as outbox
    from app.services import parent_notifier
    from app.services.notification_service import NotificationService

    families = await _statement_families(ctx)
    if not families:
        return ActionResult(status="SKIPPED", summary="No family to send a statement to")
    parents = {u.id: u for u in (await ctx.db.execute(
        select(User).where(User.id.in_(list(families))))).scalars()}
    title = render(ctx.params["title"], ctx)
    body = render(ctx.params["body"], ctx)
    svc = NotificationService()
    rows = []
    for parent_id, kids in families.items():
        names = ", ".join(s.first_name for s, _ in kids)
        await svc.create_notification(
            ctx.db, user_id=parent_id, title=title, body=f"{body} ({names})",
            notification_type=NotificationType.INVOICE_REMINDER.value,
            reference_type="fee_statement", reference_id=kids[0][0].id,
            tenant_id=ctx.tenant.id, student_id=kids[0][0].id, commit=False,
        )
        parent = parents.get(parent_id)
        common = dict(tenant_id=ctx.tenant.id, kind="fee_statement", recipient_user_id=parent_id,
                      source_type="automation_run", source_id=ctx.run.id)
        sids = [str(s.id) for s, _ in kids]
        if parent and parent_notifier.can_notify_email(parent, event="invoices"):
            rows.append(outbox.outbox_row(channel="EMAIL", payload={
                "subject": title, "tenant_name": ctx.tenant.name, "student_ids": sids,
                "context": {"severity": "INFO", "title": title,
                            "body": f"{body}\n\nYour statement is attached ({names}).",
                            "creator_name": None, "class_name": None, "tenant_name": ctx.tenant.name},
            }, **common))
        if parent and parent.whatsapp_phone and parent.whatsapp_opted_in:
            rows.append(outbox.outbox_row(channel="WHATSAPP", payload={
                "tenant_name": ctx.tenant.name, "student_ids": sids,
                "subject": f"{title}: see your email or the ClassUp app."[:120],
            }, **common))
    await outbox.queue(ctx.db, rows)
    learners = sum(len(k) for k in families.values())
    return ActionResult(summary=f"Statements sent to {len(families)} families ({learners} learners)",
                        details={"families": len(families), "learners": learners,
                                 "messages_queued": len(rows)})


# ---------------------------------------------------------------------------
# comms.school_opens — "School opens tomorrow" to every parent (built in:
# every school has one; replaces the term_opening_reminders job)
# ---------------------------------------------------------------------------

def _opens_params(params: dict) -> dict:
    return {
        "title": str(params.get("title") or "School opens tomorrow").strip()[:200],
        "body": str(params.get("body") or "{title} starts tomorrow, {start}. "
                                         "We look forward to seeing everyone back.").strip()[:1000],
    }


async def _follows_a_holiday(ctx: ActionContext, term) -> bool:
    from app.services import academic_calendar

    before = term.start - timedelta(days=1)
    return await academic_calendar.term_for_date(ctx.db, ctx.tenant, before) is None


async def _opens_preview(ctx: ActionContext) -> ActionResult:
    from app.services.school_opening_reminders import _parents

    term = await _milestone_term(ctx)
    n = len(await _parents(ctx.db, ctx.tenant.id))
    return ActionResult(summary=f"\"{render(ctx.params['title'], ctx)}\" to {n} parents",
                        details={"families": n, "title": render(ctx.params["title"], ctx),
                                 "term": _term_name(term) if term else None,
                                 "example": render(ctx.params["body"], ctx)})


@action("comms.school_opens", label="Tell parents school opens",
        description="A short note to every parent (in the app, email and WhatsApp by their "
                    "preferences) before a term starts after the holidays. Once per term.",
        preview=_opens_preview, check_params=_opens_params, late_limit_hours=12,
        events=("term.started",))
async def school_opens(ctx: ActionContext) -> ActionResult:
    from app.services import school_opening_reminders as sor

    term = await _milestone_term(ctx)
    if term is None:
        return ActionResult(status="SKIPPED", summary="The term isn't on the calendar any more")
    if not await _follows_a_holiday(ctx, term):
        return ActionResult(status="SKIPPED", summary="No holiday before this term")
    stats = await sor.send_for_term(
        ctx.db, ctx.tenant, term_name=_term_name(term), term_start=term.start,
        title=render(ctx.params["title"], ctx), body=render(ctx.params["body"], ctx))
    if stats is None:
        return ActionResult(status="SKIPPED", summary="Parents were already told about this term")
    return ActionResult(summary=f"Sent to {stats['parents']} parents", details=stats)


def get(key: str) -> ActionSpec | None:
    return ACTIONS.get(key)


def catalogue() -> list[dict[str, Any]]:
    return [{"key": a.key, "label": a.label, "description": a.description, "feature": a.feature,
             "financial": a.financial, "events": list(a.events)} for a in ACTIONS.values()]
