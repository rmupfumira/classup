"""Payment arrangements (school-finance phase 6).

The school agrees with a family to pay what is owed in instalments: a
**payment arrangement** for one learner, covering some of their invoices
(the bursar picks them) or an amount (then it covers every invoice still
owed at the time). The instalments are either worked out (start date,
number of instalments, monthly / fortnightly / weekly) or typed in (dates
and amounts). Either way they add up exactly to the arrangement's total;
equal shares are rounded down to the cent and the last instalment takes
the remainder.

**An arrangement never changes an invoice.** Invoices keep their amounts,
due dates and status; payments are recorded and matched to invoices as
always. How far the family is with the instalments is worked out each
time from the covered invoices:

    paid towards the arrangement =
        money matched to the covered invoices since the arrangement was
        agreed (live matches of payments that were not removed or
        reversed)
      + credit notes issued on the covered invoices since then
    (never more than the arrangement's total)

and that amount **fills the instalments oldest first** (by due date, then
number): the first instalment is paid before anything counts towards the
second. A reversed payment or a released match lowers the figure again.

Status:

* ACTIVE: agreed and on track (instalments not yet due, or not yet
  ``broken_after_days`` overdue);
* COMPLETED: the whole total is paid, or every covered invoice is settled
  (paid or cancelled). Final;
* BROKEN: an instalment is still unpaid ``broken_after_days`` (school
  setting ``settings.billing.payment_plans.broken_after_days``, default 7)
  after its date. A broken arrangement that is later paid in full becomes
  COMPLETED;
* CANCELLED: the bursar cancelled it (with a reason). Final.

Stored status moves are made by ``mark_plans`` (the ``billing_overdue``
job, the ``billing_reminders`` job and the fees-overview safety net; all
idempotent). Pages show the same rule applied to today's figures, so a
plan paid off this morning reads Completed before the nightly job runs.

Reminders: while an arrangement is ACTIVE the invoice reminders for its
invoices stop and the family gets reminders by instalment instead (same
policy steps relative to each instalment's date, same log and outbox; see
``billing_reminder_service``). BROKEN or CANCELLED: invoice reminders
come back.

Notices to the family (``payment_plan_notices``): agreed (with every
instalment's date and amount), cancelled and broken (ACTIVE -> BROKEN in
``mark_plans``), each once, written in the same transaction as the change.
Staff notes and cancel reasons are never in them.

One ACTIVE arrangement per learner at a time (unique index); an invoice
can be on a new arrangement once the old one is broken, cancelled or
completed.
"""

from __future__ import annotations

import calendar
import logging
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from typing import Any, Iterable

from sqlalchemy import and_, func, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import lazyload, selectinload

from app.exceptions import NotFoundException, ValidationException
from app.models.billing import (
    BillingCreditNote,
    BillingInvoice,
    BillingPayment,
    BillingPaymentAllocation,
    InvoiceStatus,
)
from app.models.billing_plan import (
    BillingPaymentPlan,
    BillingPlanInstalment,
    BillingPlanInvoice,
    PlanFrequency,
    PlanStatus,
)
from app.models.student import Student
from app.models.tenant import Tenant
from app.services import finance_audit
from app.utils.tenant_context import get_current_user_id_or_none, get_tenant_id

logger = logging.getLogger(__name__)

ZERO = Decimal("0.00")
CENT = Decimal("0.01")

MAX_INSTALMENTS = 36
MAX_DAYS_AHEAD = 3 * 366          # last instalment at most ~3 years away
DEFAULT_BROKEN_AFTER_DAYS = 7
MIN_BROKEN_AFTER_DAYS, MAX_BROKEN_AFTER_DAYS = 1, 60
FREQUENCIES = (PlanFrequency.MONTHLY.value, PlanFrequency.FORTNIGHTLY.value,
               PlanFrequency.WEEKLY.value)
SETTLED_STATUSES = (InvoiceStatus.PAID.value, InvoiceStatus.CANCELLED.value)

# Words for the bursar.
STATUS_WORDS = {
    PlanStatus.ACTIVE.value: "Active",
    PlanStatus.COMPLETED.value: "Completed",
    PlanStatus.CANCELLED.value: "Cancelled",
    PlanStatus.BROKEN.value: "Broken: an instalment was missed",
}
FREQUENCY_WORDS = {
    PlanFrequency.MONTHLY.value: "monthly",
    PlanFrequency.FORTNIGHTLY.value: "every two weeks",
    PlanFrequency.WEEKLY.value: "weekly",
    PlanFrequency.CUSTOM.value: "on agreed dates",
}


def money(value) -> Decimal:
    try:
        return Decimal(str(value if value is not None else 0)).quantize(CENT)
    except (InvalidOperation, ValueError):
        raise ValidationException("Enter amounts as numbers, e.g. 1500.00")


def fmt(d: date) -> str:
    return f"{d.day} {d.strftime('%b %Y')}"


# ---------------------------------------------------------------------------
# School setting
# ---------------------------------------------------------------------------

def broken_after_days(tenant: Any | None) -> int:
    """Days an instalment may be overdue before the arrangement is broken."""
    settings = (getattr(tenant, "settings", None) or {}) if tenant is not None else {}
    billing = settings.get("billing") if isinstance(settings, dict) else None
    raw = ((billing or {}).get("payment_plans") or {}).get("broken_after_days") \
        if isinstance(billing, dict) else None
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_BROKEN_AFTER_DAYS
    return n if MIN_BROKEN_AFTER_DAYS <= n <= MAX_BROKEN_AFTER_DAYS else DEFAULT_BROKEN_AFTER_DAYS


def validate_broken_after_days(value: Any) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ValidationException("Enter a number of days.")
    if not MIN_BROKEN_AFTER_DAYS <= n <= MAX_BROKEN_AFTER_DAYS:
        raise ValidationException(
            f"Choose between {MIN_BROKEN_AFTER_DAYS} and {MAX_BROKEN_AFTER_DAYS} days.")
    return n


async def save_settings(db: AsyncSession, days: Any) -> dict:
    n = validate_broken_after_days(days)
    tenant = await db.get(Tenant, get_tenant_id())
    if tenant is None:
        raise NotFoundException("School not found")
    before = broken_after_days(tenant)
    settings = dict(tenant.settings or {})
    billing = dict(settings.get("billing") or {})
    plans = dict(billing.get("payment_plans") or {})
    plans["broken_after_days"] = n
    billing["payment_plans"] = plans
    settings["billing"] = billing
    tenant.settings = settings
    await db.flush()
    await finance_audit.record(
        db, "billing.settings.payment_plans", resource_type="tenant_settings",
        resource_id=tenant.id,
        summary="Changed how many days late an instalment may be before an arrangement is broken",
        before={"broken_after_days": before}, after={"broken_after_days": n},
    )
    return {"broken_after_days": n}


# ---------------------------------------------------------------------------
# Pure rules
# ---------------------------------------------------------------------------

def add_months(start: date, months: int) -> date:
    """Same day ``months`` later, the month's last day when it is shorter
    (31 Jan -> 28 Feb -> 31 Mar)."""
    y, m = divmod(start.month - 1 + months, 12)
    year, month = start.year + y, m + 1
    return date(year, month, min(start.day, calendar.monthrange(year, month)[1]))


def schedule_dates(start: date, count: int, frequency: str) -> list[date]:
    if frequency == PlanFrequency.WEEKLY.value:
        return [start + timedelta(weeks=i) for i in range(count)]
    if frequency == PlanFrequency.FORTNIGHTLY.value:
        return [start + timedelta(weeks=2 * i) for i in range(count)]
    return [add_months(start, i) for i in range(count)]


def split_evenly(total: Decimal, count: int) -> list[Decimal]:
    """``count`` amounts adding up exactly to ``total``: equal shares
    rounded down to the cent, the remainder on the last one."""
    total = money(total)
    base = (total / count).quantize(CENT, rounding=ROUND_DOWN)
    return [base] * (count - 1) + [total - base * (count - 1)]


def build_instalments(total: Decimal, *, today: date, start_date: date | None = None,
                      count: int | None = None, frequency: str = PlanFrequency.MONTHLY.value,
                      explicit: list[tuple[date, Any]] | None = None) -> list[tuple[date, Decimal]]:
    """The (date, amount) list for an arrangement of ``total``, checked:
    dates from today on, in order, at most ~3 years ahead; every amount
    above zero; the sum exactly the total."""
    total = money(total)
    if explicit:
        rows = [(d, money(a)) for d, a in explicit]
    else:
        if start_date is None:
            raise ValidationException("Choose the date of the first instalment.")
        try:
            count = int(count or 0)
        except (TypeError, ValueError):
            raise ValidationException("Enter the number of instalments.")
        if frequency not in FREQUENCIES:
            raise ValidationException("Choose how often the family pays.")
        if count < 1:
            raise ValidationException("An arrangement needs at least one instalment.")
        if count > MAX_INSTALMENTS:
            raise ValidationException(f"Up to {MAX_INSTALMENTS} instalments.")
        if total < CENT * count:
            raise ValidationException("The amount is too small for that many instalments.")
        rows = list(zip(schedule_dates(start_date, count, frequency), split_evenly(total, count)))
    if not rows:
        raise ValidationException("An arrangement needs at least one instalment.")
    if len(rows) > MAX_INSTALMENTS:
        raise ValidationException(f"Up to {MAX_INSTALMENTS} instalments.")
    previous = None
    for d, amount in rows:
        if d < today:
            raise ValidationException(f"Instalment dates must be today or later ({fmt(d)} has passed).")
        if d > today + timedelta(days=MAX_DAYS_AHEAD):
            raise ValidationException("The last instalment can be at most three years away.")
        if previous is not None and d <= previous:
            raise ValidationException("Each instalment needs a later date than the one before.")
        if amount <= 0:
            raise ValidationException("Each instalment must be more than zero.")
        previous = d
    added = sum((a for _, a in rows), ZERO)
    if added != total:
        raise ValidationException(
            f"The instalments add up to {added:,.2f}; they must add up to exactly {total:,.2f}.")
    return rows


def fill_oldest_first(amounts: list[Decimal], paid: Decimal) -> list[Decimal]:
    """How much of each instalment (in order) ``paid`` covers."""
    left = max(money(paid), ZERO)
    out = []
    for amount in amounts:
        take = min(left, money(amount))
        out.append(take)
        left -= take
    return out


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------

@dataclass
class InstalmentView:
    id: uuid.UUID
    sequence: int
    due_date: date
    amount: Decimal
    paid: Decimal
    remaining: Decimal
    state: str           # PAID | PART_PAID | OVERDUE | DUE_TODAY | UPCOMING
    words: str           # for the bursar and the parent
    days_overdue: int = 0


@dataclass
class CoveredInvoice:
    invoice_id: uuid.UUID
    invoice_number: str
    status: str
    balance: Decimal
    owed_at_start: Decimal


@dataclass
class PlanView:
    plan: BillingPaymentPlan
    status: str                         # derived for today (see module doc)
    total: Decimal
    paid: Decimal
    remaining: Decimal
    instalments: list[InstalmentView]
    covered: list[CoveredInvoice] = field(default_factory=list)
    broken_after_days: int = DEFAULT_BROKEN_AFTER_DAYS

    @property
    def id(self) -> uuid.UUID:
        return self.plan.id

    @property
    def status_words(self) -> str:
        return STATUS_WORDS.get(self.status, self.status)

    @property
    def is_open(self) -> bool:
        return self.status in (PlanStatus.ACTIVE.value, PlanStatus.BROKEN.value)

    @property
    def next_instalment(self) -> InstalmentView | None:
        return next((i for i in self.instalments if i.remaining > 0), None)

    @property
    def overdue(self) -> list[InstalmentView]:
        return [i for i in self.instalments if i.state == "OVERDUE"]

    @property
    def count(self) -> int:
        return len(self.instalments)

    @property
    def frequency_words(self) -> str:
        return FREQUENCY_WORDS.get(self.plan.frequency, "")

    @property
    def still_owed_on_invoices(self) -> Decimal:
        return sum((c.balance for c in self.covered if c.status not in SETTLED_STATUSES), ZERO)


def _instalment_views(instalments: list[BillingPlanInstalment], paid: Decimal,
                      today: date) -> list[InstalmentView]:
    ordered = sorted(instalments, key=lambda i: (i.due_date, i.sequence))
    covered = fill_oldest_first([i.amount for i in ordered], paid)
    out = []
    for inst, got in zip(ordered, covered):
        amount = money(inst.amount)
        remaining = amount - got
        days_over = (today - inst.due_date).days if inst.due_date < today else 0
        if remaining <= 0:
            state, words = "PAID", "Paid"
        elif inst.due_date < today:
            state = "OVERDUE"
            words = (f"Overdue: {remaining:,.2f} still to pay" if got > 0 else "Overdue")
        elif got > 0:
            state, words = "PART_PAID", f"Part-paid: {remaining:,.2f} still to pay"
        elif inst.due_date == today:
            state, words = "DUE_TODAY", "Due today"
        else:
            state, words = "UPCOMING", f"Due {fmt(inst.due_date)}"
        out.append(InstalmentView(id=inst.id, sequence=inst.sequence, due_date=inst.due_date,
                                  amount=amount, paid=got, remaining=remaining, state=state,
                                  words=words, days_overdue=days_over if remaining > 0 else 0))
    return out


def derive_status(stored: str, total: Decimal, paid: Decimal, instalments: list[InstalmentView],
                  settled: bool, broken_after: int) -> str:
    """The status for today's figures (see the module doc)."""
    if stored in (PlanStatus.CANCELLED.value, PlanStatus.COMPLETED.value):
        return stored
    if paid >= total or settled:
        return PlanStatus.COMPLETED.value
    if stored == PlanStatus.BROKEN.value:
        return stored
    if any(i.remaining > 0 and i.days_overdue >= broken_after for i in instalments):
        return PlanStatus.BROKEN.value
    return PlanStatus.ACTIVE.value


def make_view(plan: BillingPaymentPlan, paid_raw: Decimal, covered: list[CoveredInvoice],
              today: date, broken_after: int) -> PlanView:
    total = money(plan.total_amount)
    paid = min(max(money(paid_raw), ZERO), total)
    instalments = _instalment_views(list(plan.instalments), paid, today)
    settled = bool(covered) and all(c.status in SETTLED_STATUSES or c.balance <= 0 for c in covered)
    status = derive_status(plan.status, total, paid, instalments, settled, broken_after)
    if status == PlanStatus.COMPLETED.value and paid < total:
        # Settled another way (invoices paid off before, or cancelled):
        # nothing left to pay on the arrangement.
        for i in instalments:
            if i.remaining > 0:
                i.state, i.words, i.days_overdue = "SETTLED", "Nothing more to pay", 0
    remaining = ZERO if status == PlanStatus.COMPLETED.value else total - paid
    return PlanView(plan=plan, status=status, total=total, paid=paid, remaining=remaining,
                    instalments=instalments, covered=covered, broken_after_days=broken_after)


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

async def _school(db: AsyncSession) -> Tenant | None:
    return await db.get(Tenant, get_tenant_id())


async def school_today(db: AsyncSession, tenant: Tenant | None = None) -> date:
    from app.services.billing_service import _statement_tz

    tenant = tenant if tenant is not None else await _school(db)
    return datetime.now(_statement_tz(tenant)).date()


async def paid_towards(db: AsyncSession, plan_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, Decimal]:
    """Per arrangement: money matched to its invoices since it was agreed,
    plus credit notes on them since then (one query)."""
    ids = list(plan_ids)
    if not ids:
        return {}
    tenant_id = get_tenant_id()
    P, PI = BillingPaymentPlan, BillingPlanInvoice
    A, Pay, CN = BillingPaymentAllocation, BillingPayment, BillingCreditNote
    matched = (
        select(PI.plan_id.label("plan_id"), A.amount.label("amount"))
        .join(P, and_(P.id == PI.plan_id, P.tenant_id == tenant_id))
        .join(A, and_(A.invoice_id == PI.invoice_id, A.tenant_id == tenant_id,
                      A.deleted_at.is_(None), A.created_at >= P.created_at))
        .join(Pay, and_(Pay.id == A.payment_id, Pay.tenant_id == tenant_id,
                        Pay.deleted_at.is_(None), Pay.reversed_at.is_(None)))
        .where(PI.tenant_id == tenant_id, PI.plan_id.in_(ids))
    )
    credited = (
        select(PI.plan_id.label("plan_id"), CN.amount.label("amount"))
        .join(P, and_(P.id == PI.plan_id, P.tenant_id == tenant_id))
        .join(CN, and_(CN.invoice_id == PI.invoice_id, CN.tenant_id == tenant_id,
                       CN.deleted_at.is_(None), CN.created_at >= P.created_at))
        .where(PI.tenant_id == tenant_id, PI.plan_id.in_(ids))
    )
    u = union_all(matched, credited).subquery()
    rows = (await db.execute(select(u.c.plan_id, func.sum(u.c.amount)).group_by(u.c.plan_id))).all()
    return {pid: money(total) for pid, total in rows}


async def _covered(db: AsyncSession, plan_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[CoveredInvoice]]:
    if not plan_ids:
        return {}
    tenant_id = get_tenant_id()
    rows = (await db.execute(
        select(BillingPlanInvoice.plan_id, BillingInvoice.id, BillingInvoice.invoice_number,
               BillingInvoice.status, BillingInvoice.balance, BillingInvoice.deleted_at,
               BillingPlanInvoice.owed_at_start)
        .join(BillingInvoice, and_(BillingInvoice.id == BillingPlanInvoice.invoice_id,
                                   BillingInvoice.tenant_id == tenant_id))
        .where(BillingPlanInvoice.tenant_id == tenant_id, BillingPlanInvoice.plan_id.in_(plan_ids))
        .order_by(BillingInvoice.due_date, BillingInvoice.invoice_number)
    )).all()
    out: dict[uuid.UUID, list[CoveredInvoice]] = {}
    for pid, iid, number, status, balance, deleted_at, owed in rows:
        out.setdefault(pid, []).append(CoveredInvoice(
            invoice_id=iid, invoice_number=number,
            status=InvoiceStatus.CANCELLED.value if deleted_at is not None else status,
            balance=money(balance), owed_at_start=money(owed)))
    return out


async def _load(db: AsyncSession, *conditions, lock: bool = False, limit: int | None = None,
                newest_first: bool = True) -> list[BillingPaymentPlan]:
    q = (select(BillingPaymentPlan)
         .where(BillingPaymentPlan.tenant_id == get_tenant_id(),
                BillingPaymentPlan.deleted_at.is_(None), *conditions)
         .options(selectinload(BillingPaymentPlan.instalments)))
    q = q.order_by(BillingPaymentPlan.created_at.desc() if newest_first
                   else BillingPaymentPlan.created_at)
    if limit:
        q = q.limit(limit)
    if lock:
        q = q.with_for_update(of=BillingPaymentPlan, skip_locked=True)
    return list((await db.execute(q.execution_options(populate_existing=True))).scalars().all())


async def views(db: AsyncSession, plans: list[BillingPaymentPlan], *, today: date | None = None,
                tenant: Tenant | None = None) -> list[PlanView]:
    if not plans:
        return []
    tenant = tenant if tenant is not None else await _school(db)
    today = today or await school_today(db, tenant)
    ids = [p.id for p in plans]
    paid = await paid_towards(db, ids)
    covered = await _covered(db, ids)
    after = broken_after_days(tenant)
    return [make_view(p, paid.get(p.id, ZERO), covered.get(p.id, []), today, after) for p in plans]


async def plans_for_students(db: AsyncSession, student_ids: Iterable[uuid.UUID], *,
                             statuses: Iterable[str] | None = None, today: date | None = None,
                             tenant: Tenant | None = None) -> dict[uuid.UUID, list[PlanView]]:
    """Arrangements per learner, newest first (one query when there are none)."""
    ids = list(student_ids)
    if not ids:
        return {}
    conds = [BillingPaymentPlan.student_id.in_(ids)]
    if statuses:
        conds.append(BillingPaymentPlan.status.in_(list(statuses)))
    out: dict[uuid.UUID, list[PlanView]] = {}
    for v in await views(db, await _load(db, *conds), today=today, tenant=tenant):
        out.setdefault(v.plan.student_id, []).append(v)
    return out


async def _student(db: AsyncSession, student_id: uuid.UUID) -> Student:
    student = (await db.execute(select(Student).where(
        Student.id == student_id, Student.tenant_id == get_tenant_id(),
        Student.deleted_at.is_(None),
    ).options(lazyload("*")))).scalar_one_or_none()
    if student is None:
        raise NotFoundException("Student not found")
    return student


async def list_for_student(db: AsyncSession, student_id: uuid.UUID) -> list[PlanView]:
    await _student(db, student_id)
    return (await plans_for_students(db, [student_id])).get(student_id, [])


async def get_view(db: AsyncSession, plan_id: uuid.UUID) -> PlanView:
    plans = await _load(db, BillingPaymentPlan.id == plan_id)
    if not plans:
        raise NotFoundException("Payment arrangement not found")
    return (await views(db, plans))[0]


async def list_plans(db: AsyncSession, statuses: Iterable[str] | None = None,
                     limit: int = 500) -> list[PlanView]:
    conds = [BillingPaymentPlan.status.in_(list(statuses))] if statuses else []
    return await views(db, await _load(db, *conds, limit=limit))


async def active_views(db: AsyncSession, *, today: date | None = None,
                       tenant: Tenant | None = None) -> list[PlanView]:
    """Every ACTIVE arrangement that is still active for today's figures
    (the reminder run)."""
    plans = await _load(db, BillingPaymentPlan.status == PlanStatus.ACTIVE.value,
                        newest_first=False)
    return [v for v in await views(db, plans, today=today, tenant=tenant)
            if v.status == PlanStatus.ACTIVE.value]


async def counts_by_status(db: AsyncSession) -> dict[str, int]:
    """Stored status -> number of arrangements (one query)."""
    rows = (await db.execute(
        select(BillingPaymentPlan.status, func.count())
        .where(BillingPaymentPlan.tenant_id == get_tenant_id(),
               BillingPaymentPlan.deleted_at.is_(None))
        .group_by(BillingPaymentPlan.status)
    )).all()
    return {status: n for status, n in rows}


async def plan_for_invoice(db: AsyncSession, invoice_id: uuid.UUID) -> PlanView | None:
    """The arrangement an invoice is on: the newest one that isn't
    cancelled (one query when there is none)."""
    tenant_id = get_tenant_id()
    plan_ids = select(BillingPlanInvoice.plan_id).where(
        BillingPlanInvoice.tenant_id == tenant_id, BillingPlanInvoice.invoice_id == invoice_id)
    plans = await _load(db, BillingPaymentPlan.id.in_(plan_ids),
                        BillingPaymentPlan.status != PlanStatus.CANCELLED.value, limit=1)
    return (await views(db, plans))[0] if plans else None


async def covered_invoice_ids(db: AsyncSession, invoice_ids: list[uuid.UUID]) -> set[uuid.UUID]:
    """Which of these invoices are on an ACTIVE arrangement."""
    if not invoice_ids:
        return set()
    tenant_id = get_tenant_id()
    return set((await db.execute(
        select(BillingPlanInvoice.invoice_id)
        .join(BillingPaymentPlan, and_(BillingPaymentPlan.id == BillingPlanInvoice.plan_id,
                                       BillingPaymentPlan.tenant_id == tenant_id))
        .where(BillingPlanInvoice.tenant_id == tenant_id,
               BillingPlanInvoice.invoice_id.in_(invoice_ids),
               BillingPaymentPlan.status == PlanStatus.ACTIVE.value,
               BillingPaymentPlan.deleted_at.is_(None))
    )).scalars())


# ---------------------------------------------------------------------------
# Changes
# ---------------------------------------------------------------------------

async def _owed_for_plan(db: AsyncSession, student_id: uuid.UUID) -> list[BillingInvoice]:
    """The learner's issued, still-owed invoices that are not on an active
    arrangement, oldest first, locked (after the learner lock)."""
    from app.services import billing_credit_service as credit

    invoices = await credit.open_invoices(db, student_id)
    on_plan = await covered_invoice_ids(db, [i.id for i in invoices])
    return [i for i in invoices if i.id not in on_plan]


def _parse_explicit(rows: Any) -> list[tuple[date, Decimal]] | None:
    if not rows:
        return None
    out = []
    for r in rows:
        d = r.get("due_date") if isinstance(r, dict) else getattr(r, "due_date", None)
        a = r.get("amount") if isinstance(r, dict) else getattr(r, "amount", None)
        if isinstance(d, str):
            try:
                d = date.fromisoformat(d)
            except ValueError:
                raise ValidationException("Each instalment needs a date.")
        if not isinstance(d, date):
            raise ValidationException("Each instalment needs a date.")
        out.append((d, money(a)))
    return out


async def plan_terms(db: AsyncSession, student_id: uuid.UUID, *,
                     invoice_ids: list[uuid.UUID] | None = None, amount: Any = None,
                     start_date: date | None = None, instalment_count: int | None = None,
                     frequency: str = PlanFrequency.MONTHLY.value,
                     instalments: Any = None, lock: bool = False) -> dict:
    """Work out (and check) an arrangement without saving it: covered
    invoices, total and instalments. Used by ``create_plan`` and the
    preview the bursar sees before saving."""
    from app.services import billing_credit_service as credit

    await _student(db, student_id)
    if lock:
        await credit.lock_learner(db, student_id)
    tenant = await _school(db)
    today = await school_today(db, tenant)
    active = await _load(db, BillingPaymentPlan.student_id == student_id,
                         BillingPaymentPlan.status == PlanStatus.ACTIVE.value)
    if active:
        raise ValidationException(
            "This learner already has an active payment arrangement. Cancel it before agreeing a new one.")
    if lock:
        owed = await _owed_for_plan(db, student_id)
    else:
        owed = await credit.owed_invoices(db, student_id)
        on_plan = await covered_invoice_ids(db, [i.id for i in owed])
        owed = [i for i in owed if i.id not in on_plan]
    by_id = {i.id: i for i in owed}
    if invoice_ids:
        wanted = list(dict.fromkeys(invoice_ids))
        missing = [i for i in wanted if i not in by_id]
        if missing:
            raise ValidationException(
                "Choose invoices that are sent and still owed for this learner.")
        chosen = [by_id[i] for i in wanted]
    else:
        chosen = owed
    if not chosen:
        raise ValidationException("Nothing is owed on this learner's invoices, so there is nothing to arrange.")
    owed_total = sum((credit.open_balance(i) for i in chosen), ZERO)
    if amount not in (None, ""):
        total = money(amount)
        if total <= 0:
            raise ValidationException("The amount must be more than zero.")
        if total > owed_total:
            raise ValidationException(
                f"The amount can't be more than is owed on the invoices ({owed_total:,.2f}).")
    else:
        total = owed_total
    explicit = _parse_explicit(instalments)
    rows = build_instalments(total, today=today, start_date=start_date, count=instalment_count,
                             frequency=frequency, explicit=explicit)
    return {
        "invoices": chosen, "owed_total": owed_total, "total": total,
        "frequency": PlanFrequency.CUSTOM.value if explicit else frequency,
        "start_date": rows[0][0], "instalments": rows, "today": today,
    }


async def create_plan(db: AsyncSession, student_id: uuid.UUID, *, notes: str | None = None,
                      **terms) -> BillingPaymentPlan:
    """Agree a payment arrangement. Invoices are not changed."""
    notes = (notes or "").strip() or None
    if notes and len(notes) > 2000:
        raise ValidationException("Keep the notes under 2,000 characters.")
    t = await plan_terms(db, student_id, lock=True, **terms)
    tenant_id = get_tenant_id()
    plan = BillingPaymentPlan(
        id=uuid.uuid4(), tenant_id=tenant_id, student_id=student_id,
        status=PlanStatus.ACTIVE.value, total_amount=t["total"], start_date=t["start_date"],
        frequency=t["frequency"], notes=notes, created_by=get_current_user_id_or_none(),
    )
    db.add(plan)
    await db.flush()
    db.add_all([BillingPlanInvoice(tenant_id=tenant_id, plan_id=plan.id, invoice_id=inv.id,
                                   owed_at_start=money(_open(inv))) for inv in t["invoices"]])
    db.add_all([BillingPlanInstalment(tenant_id=tenant_id, plan_id=plan.id, sequence=n,
                                      due_date=d, amount=a)
                for n, (d, a) in enumerate(t["instalments"], start=1)])
    await db.flush()
    currency = await finance_audit.currency(db)
    await finance_audit.record(
        db, "billing.payment_plans.create", resource_type="billing_payment_plan",
        resource_id=plan.id, student_id=student_id,
        summary=(f"Payment arrangement set up: {finance_audit.money_words(t['total'], currency)} "
                 f"in {len(t['instalments'])} instalment(s), {FREQUENCY_WORDS.get(t['frequency'], '')}"
                 ).rstrip(", "),
        after={"status": plan.status, "total_amount": t["total"], "start_date": t["start_date"],
               "frequency": t["frequency"],
               "instalments": [f"{d.isoformat()}: {money(a)}" for d, a in t["instalments"]],
               "invoice_number": ", ".join(inv.invoice_number for inv in t["invoices"])},
    )
    # Tell the family (in-app now; email / WhatsApp through the outbox
    # once the caller commits). Never the staff notes.
    from app.services import payment_plan_notices

    await payment_plan_notices.safely(db, payment_plan_notices.queue_agreed, plan, t["instalments"])
    return plan


def _open(inv: BillingInvoice) -> Decimal:
    from app.services import billing_credit_service as credit

    return credit.open_balance(inv)


async def cancel_plan(db: AsyncSession, plan_id: uuid.UUID, reason: str) -> BillingPaymentPlan:
    """Stop an arrangement. Invoices are not changed; their normal
    reminders come back."""
    reason = (reason or "").strip()
    if len(reason) < 3:
        raise ValidationException("Say why the arrangement is cancelled (for the school's records).")
    if len(reason) > 500:
        raise ValidationException("Keep the reason under 500 characters.")
    plan = (await db.execute(
        select(BillingPaymentPlan).where(
            BillingPaymentPlan.id == plan_id, BillingPaymentPlan.tenant_id == get_tenant_id(),
            BillingPaymentPlan.deleted_at.is_(None),
        ).with_for_update().execution_options(populate_existing=True)
        .options(lazyload("*"))
    )).scalar_one_or_none()
    if plan is None:
        raise NotFoundException("Payment arrangement not found")
    if plan.status == PlanStatus.CANCELLED.value:
        raise ValidationException("This arrangement is already cancelled.")
    if plan.status == PlanStatus.COMPLETED.value:
        raise ValidationException("This arrangement is completed; there is nothing to cancel.")
    before = plan.status
    plan.status = PlanStatus.CANCELLED.value
    plan.cancelled_at = datetime.now(timezone.utc)
    plan.cancelled_by = get_current_user_id_or_none()
    plan.cancel_reason = reason
    await db.flush()
    await finance_audit.record(
        db, "billing.payment_plans.cancel", resource_type="billing_payment_plan",
        resource_id=plan.id, student_id=plan.student_id,
        summary=f"Payment arrangement cancelled: {reason}",
        before={"status": before, "cancel_reason": None},
        after={"status": plan.status, "cancel_reason": reason},
    )
    # Tell the family it has ended (never the reason). A broken
    # arrangement's family was already told when it broke.
    if before == PlanStatus.ACTIVE.value:
        from app.services import payment_plan_notices

        [v] = await views(db, await _load(db, BillingPaymentPlan.id == plan.id))
        await payment_plan_notices.safely(
            db, payment_plan_notices.queue_ended, [(plan, v.still_owed_on_invoices)],
            payment_plan_notices.CANCELLED)
    return plan


async def mark_plans(db: AsyncSession, today: date | None = None) -> dict:
    """Store today's status on open arrangements (ACTIVE -> BROKEN /
    COMPLETED, BROKEN -> COMPLETED). Idempotent; rows another worker holds
    are skipped and done next time. Returns counts of changes."""
    plans = await _load(db, BillingPaymentPlan.status.in_(
        [PlanStatus.ACTIVE.value, PlanStatus.BROKEN.value]), lock=True, newest_first=False)
    if not plans:
        return {}
    now = datetime.now(timezone.utc)
    stats: dict[str, int] = {}
    changed: list[tuple[BillingPaymentPlan, str, PlanView]] = []
    for v in await views(db, plans, today=today):
        if v.status == v.plan.status:
            continue
        if v.status == PlanStatus.BROKEN.value:
            v.plan.broken_at = now
        elif v.status == PlanStatus.COMPLETED.value:
            v.plan.completed_at = now
        changed.append((v.plan, v.plan.status, v))
        v.plan.status = v.status
        key = v.status.lower()
        stats[key] = stats.get(key, 0) + 1
    if stats:
        await db.flush()
        logger.info("tenant %s: payment arrangements marked %s", get_tenant_id(), stats)
        # Made by the jobs (or the fees-overview safety net): the system.
        for plan, old, v in changed:
            words = {PlanStatus.BROKEN.value: "an instalment was missed",
                     PlanStatus.COMPLETED.value: "paid in full"}.get(plan.status, "")
            await finance_audit.record(
                db, "billing.payment_plans.status", resource_type="billing_payment_plan",
                resource_id=plan.id, student_id=plan.student_id, system=True,
                summary=(f"Payment arrangement is now {STATUS_WORDS.get(plan.status, plan.status).split(':')[0].lower()}"
                         + (f": {words}" if words else "")),
                before={"status": old, "paid": None},
                after={"status": plan.status, "paid": v.paid},
            )
        # ACTIVE -> BROKEN: tell the family, once. This transaction holds
        # the row lock and made the change; a parallel or later run skips
        # the row or finds it already BROKEN (and the outbox dedupe key is
        # one per arrangement and event anyway). Sent as the system.
        broken = [(plan, v.still_owed_on_invoices) for plan, old, v in changed
                  if old == PlanStatus.ACTIVE.value and plan.status == PlanStatus.BROKEN.value]
        if broken:
            from app.services import payment_plan_notices

            await payment_plan_notices.safely(
                db, payment_plan_notices.queue_ended, broken, payment_plan_notices.BROKEN,
                system=True)
    return stats


async def instalment_still_due(db: AsyncSession, plan_id: uuid.UUID,
                               instalment_id: uuid.UUID) -> Decimal | None:
    """What is still to pay on an instalment of an ACTIVE arrangement,
    or None (arrangement no longer active, or the instalment is paid).
    The outbox asks just before sending an instalment reminder."""
    plans = await _load(db, BillingPaymentPlan.id == plan_id)
    if not plans:
        return None
    [v] = await views(db, plans)
    if v.status != PlanStatus.ACTIVE.value:
        return None
    inst = next((i for i in v.instalments if i.id == instalment_id), None)
    return inst.remaining if inst is not None and inst.remaining > 0 else None
