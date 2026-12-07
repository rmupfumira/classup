"""Fee reports for the principal and the bursar (school-finance phase 7).

Read-only. Every figure is aggregated in SQL from the billing ledger
(invoices, payments, allocations, credit notes, refunds), never from a
per-invoice Python loop, and every query carries ``tenant_id``. The same
rules as the fees overview (``BillingService.get_billing_summary``):

* **Billed** = issued invoices: not drafts, not cancelled, not deleted.
* **Collected** = live matches (allocations) from payments that stood (not
  reversed, not removed) to those invoices, plus legacy payments that
  were written without allocation rows, by their invoice.
* **Outstanding / overdue** = the still-owed balance on open invoices.
* **Credit notes** count only on invoices that are still billed.
* **Account credit** = standing payments - their live matches - refunds.

Filters (``ReportFilters``): a date range (what the date means is per
report), the learner's *current* class or grade, a fee category, an
invoice status and a payment method. Reports ignore filters that don't
apply to them (the page only offers the ones that do).

Reports:

* ``overview``: billed, collected, collection rate, outstanding, overdue,
  credit notes, refunds, account credit held, billed per fee category.
  With no filters it equals the fees overview on ``/billing``.
* ``expected_income``: what the fee engine would bill for a month (the
  automatic monthly run: monthly and yearly fees, and termly fees for
  each term running that month), less what is already billed.
* ``outstanding_by_age``: per learner, by days past the due date, with
  class, grade and parent contact.
* ``invoice_register`` / ``payment_register`` / ``credit_register``.
* ``discounts``: discount and bursary lines on billed invoices, by type and
  by learner.
* ``arrangements``: payment arrangements agreed in the date range, with
  how far each family is (paid so far, next instalment, missed
  instalments) and today's status. Cancel reasons and notes are never
  part of it.
* ``monthly_summary``: per month billed, collected (payments received
  that stood), credit notes, refunds and the closing balance owed (less
  account credit), rolling forward from an opening balance.
"""

from __future__ import annotations

import calendar
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import (
    Date,
    and_,
    case,
    cast,
    distinct,
    func,
    literal,
    literal_column,
    or_,
    select,
    union_all,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, lazyload, selectinload

from app.models.billing import (
    BillingCreditNote,
    BillingFeeAdjustment,
    BillingFeeCategory,
    BillingFeeItem,
    BillingInvoice,
    BillingInvoiceItem,
    BillingPayment,
    BillingPaymentAllocation,
    BillingRefund,
    InvoiceStatus,
)
from app.models.grade_level import GradeLevel
from app.models.school_class import SchoolClass
from app.models.student import ParentStudent, Student
from app.models.tenant import Tenant
from app.models.user import Role, User
from app.utils.tenant_context import get_tenant_id

ZERO = Decimal("0.00")
CENT = Decimal("0.01")

# Rows shown on screen per register; totals always cover every row and the
# CSV export has them all.
SCREEN_ROWS = 500

ISSUED_EXCLUDED = (InvoiceStatus.DRAFT.value, InvoiceStatus.CANCELLED.value)
OPEN = (InvoiceStatus.SENT.value, InvoiceStatus.PARTIALLY_PAID.value, InvoiceStatus.OVERDUE.value)
STATUSES = tuple(s.value for s in InvoiceStatus)
METHODS = ("CASH", "BANK_TRANSFER", "EFT", "CARD", "CHEQUE", "OTHER")
# Payment-arrangement statuses (billing_plan.PlanStatus), in report order.
PLAN_STATUSES = ("BROKEN", "ACTIVE", "COMPLETED", "CANCELLED")

# Discount / bursary types in school words (fee_engine labels).
ADJUSTMENT_WORDS = {
    "BURSARY": "Bursary",
    "SCHOLARSHIP": "Scholarship",
    "EXEMPTION": "Fee exemption",
    "SIBLING": "Sibling discount",
    "STAFF": "Staff discount",
    "EARLY_PAYMENT": "Early-payment discount",
    "OTHER": "Other discount",
}

# Outstanding-by-age buckets (terminology.md §1).
AGE_BUCKETS = (
    ("current", "Not yet due"),
    ("d30", "1–30 days overdue"),
    ("d60", "31–60 days overdue"),
    ("d90", "61–90 days overdue"),
    ("d90_plus", "Over 90 days overdue"),
)


def money(value) -> Decimal:
    return Decimal(str(value or 0)).quantize(CENT)


@dataclass(frozen=True)
class ReportFilters:
    date_from: date | None = None
    date_to: date | None = None
    class_id: uuid.UUID | None = None
    grade_level_id: uuid.UUID | None = None
    category_id: uuid.UUID | None = None
    status: str | None = None
    method: str | None = None
    plan_status: str | None = None

    def __post_init__(self):
        if self.date_from and self.date_to and self.date_from > self.date_to:
            start, end = self.date_to, self.date_from
            object.__setattr__(self, "date_from", start)
            object.__setattr__(self, "date_to", end)
        if self.status is not None and self.status not in STATUSES:
            object.__setattr__(self, "status", None)
        if self.method is not None and self.method not in METHODS:
            object.__setattr__(self, "method", None)
        if self.plan_status is not None and self.plan_status not in PLAN_STATUSES:
            object.__setattr__(self, "plan_status", None)

    @property
    def any_set(self) -> bool:
        return any((self.date_from, self.date_to, self.class_id, self.grade_level_id,
                    self.category_id, self.status, self.method, self.plan_status))


# ---------------------------------------------------------------------------
# Shared conditions
# ---------------------------------------------------------------------------

async def _school(db: AsyncSession) -> tuple[uuid.UUID, Tenant, object]:
    from app.services.billing_service import _statement_tz

    tid = get_tenant_id()
    tenant = await db.get(Tenant, tid)
    return tid, tenant, _statement_tz(tenant)


def school_today(tz) -> date:
    return datetime.now(tz).date()


def _learner_conds(col, f: ReportFilters, tid: uuid.UUID) -> list:
    """Learner filters (current class / grade) on a student_id column."""
    out = []
    if f.class_id is not None:
        out.append(col.in_(select(Student.id).where(
            Student.tenant_id == tid, Student.class_id == f.class_id)))
    if f.grade_level_id is not None:
        out.append(col.in_(
            select(Student.id).join(SchoolClass, SchoolClass.id == Student.class_id).where(
                Student.tenant_id == tid, SchoolClass.tenant_id == tid,
                SchoolClass.grade_level_id == f.grade_level_id)))
    return out


def _issued_on(tz):
    """An invoice's issue date in the school's timezone (when it was sent;
    a draft: when it was made), as the statements date charges."""
    return cast(func.timezone(tz.key, func.coalesce(BillingInvoice.sent_at,
                                                    BillingInvoice.created_at)), Date)


def _has_category(category_id: uuid.UUID, tid: uuid.UUID):
    return (
        select(BillingInvoiceItem.id)
        .join(BillingFeeItem, BillingFeeItem.id == BillingInvoiceItem.fee_item_id)
        .where(BillingInvoiceItem.invoice_id == BillingInvoice.id,
               BillingFeeItem.tenant_id == tid, BillingFeeItem.category_id == category_id)
        .exists()
    )


def _invoice_conds(f: ReportFilters, tid: uuid.UUID, tz, *, issued: bool = True,
                   dated: bool = True, with_status: bool = False) -> list:
    conds = [BillingInvoice.tenant_id == tid, BillingInvoice.deleted_at.is_(None)]
    if issued:
        conds.append(BillingInvoice.status.notin_(ISSUED_EXCLUDED))
    if with_status and f.status:
        conds.append(BillingInvoice.status == f.status)
    if dated and f.date_from:
        conds.append(_issued_on(tz) >= f.date_from)
    if dated and f.date_to:
        conds.append(_issued_on(tz) <= f.date_to)
    if f.category_id is not None:
        conds.append(_has_category(f.category_id, tid))
    conds += _learner_conds(BillingInvoice.student_id, f, tid)
    return conds


def _standing_payment(tid):
    return and_(BillingPayment.tenant_id == tid, BillingPayment.deleted_at.is_(None),
                BillingPayment.reversed_at.is_(None))


def _never_matched(tid):
    """A payment written without any allocation row (legacy / direct
    imports): it counts against its own invoice, as on /billing."""
    return ~(
        select(BillingPaymentAllocation.id)
        .where(BillingPaymentAllocation.payment_id == BillingPayment.id,
               BillingPaymentAllocation.tenant_id == tid)
        .exists()
    )


def _collected_sum(tid, invoice_ids):
    """Money collected against ``invoice_ids`` (a select of invoice ids)."""
    matched = (
        select(func.coalesce(func.sum(BillingPaymentAllocation.amount), 0))
        .join(BillingPayment, BillingPayment.id == BillingPaymentAllocation.payment_id)
        .where(BillingPaymentAllocation.tenant_id == tid,
               BillingPaymentAllocation.deleted_at.is_(None),
               BillingPaymentAllocation.invoice_id.in_(invoice_ids),
               _standing_payment(tid))
        .scalar_subquery()
    )
    legacy = (
        select(func.coalesce(func.sum(BillingPayment.amount), 0))
        .where(_standing_payment(tid), _never_matched(tid),
               BillingPayment.invoice_id.in_(invoice_ids))
        .scalar_subquery()
    )
    return matched, legacy


# ---------------------------------------------------------------------------
# Fee overview
# ---------------------------------------------------------------------------

@dataclass
class Overview:
    billed: Decimal
    credited: Decimal
    collected: Decimal
    outstanding: Decimal
    overdue: Decimal
    refunds: Decimal
    account_credit: Decimal
    invoice_count: int
    overdue_count: int
    payment_count: int
    credit_note_count: int
    refund_count: int
    by_category: list[dict] = field(default_factory=list)

    @property
    def net_billed(self) -> Decimal:
        return self.billed - self.credited

    @property
    def collection_rate(self) -> int | None:
        """Collected ÷ (billed less credit notes), whole percent (the same
        rule as the /billing tile)."""
        if self.net_billed <= 0:
            return None
        return int(round(self.collected * 100 / self.net_billed))


async def overview(db: AsyncSession, f: ReportFilters = ReportFilters()) -> Overview:
    """Fee overview for invoices issued in the date range (all time when
    none); refunds by their date in the range; account credit held now."""
    tid, _tenant, tz = await _school(db)
    conds = _invoice_conds(f, tid, tz)
    ids = select(BillingInvoice.id).where(*conds)

    credited = (select(func.coalesce(func.sum(BillingCreditNote.amount), 0))
                .where(BillingCreditNote.tenant_id == tid, BillingCreditNote.deleted_at.is_(None),
                       BillingCreditNote.invoice_id.in_(ids)).scalar_subquery())
    credit_notes = (select(func.count(BillingCreditNote.id))
                    .where(BillingCreditNote.tenant_id == tid, BillingCreditNote.deleted_at.is_(None),
                           BillingCreditNote.invoice_id.in_(ids)).scalar_subquery())
    matched, legacy = _collected_sum(tid, ids)
    paid_ids = (
        select(BillingPaymentAllocation.payment_id.label("pid"))
        .join(BillingPayment, BillingPayment.id == BillingPaymentAllocation.payment_id)
        .where(BillingPaymentAllocation.tenant_id == tid,
               BillingPaymentAllocation.deleted_at.is_(None),
               BillingPaymentAllocation.invoice_id.in_(ids), _standing_payment(tid))
        .union(select(BillingPayment.id.label("pid"))
               .where(_standing_payment(tid), BillingPayment.invoice_id.in_(ids)))
        .subquery()
    )
    payment_count = select(func.count()).select_from(paid_ids).scalar_subquery()

    refund_conds = [BillingRefund.tenant_id == tid, BillingRefund.deleted_at.is_(None),
                    *_learner_conds(BillingRefund.student_id, f, tid)]
    if f.date_from:
        refund_conds.append(BillingRefund.refund_date >= f.date_from)
    if f.date_to:
        refund_conds.append(BillingRefund.refund_date <= f.date_to)
    refunds = (select(func.coalesce(func.sum(BillingRefund.amount), 0))
               .where(*refund_conds).scalar_subquery())
    refund_count = select(func.count(BillingRefund.id)).where(*refund_conds).scalar_subquery()

    # Account credit held now (not dated), for the filtered learners.
    paid_all = (select(func.coalesce(func.sum(BillingPayment.amount), 0))
                .where(_standing_payment(tid),
                       *_learner_conds(BillingPayment.student_id, f, tid)).scalar_subquery())
    matched_all = (select(func.coalesce(func.sum(BillingPaymentAllocation.amount), 0))
                   .join(BillingPayment, BillingPayment.id == BillingPaymentAllocation.payment_id)
                   .where(BillingPaymentAllocation.tenant_id == tid,
                          BillingPaymentAllocation.deleted_at.is_(None), _standing_payment(tid),
                          *_learner_conds(BillingPayment.student_id, f, tid)).scalar_subquery())
    refunded_all = (select(func.coalesce(func.sum(BillingRefund.amount), 0))
                    .where(BillingRefund.tenant_id == tid, BillingRefund.deleted_at.is_(None),
                           *_learner_conds(BillingRefund.student_id, f, tid)).scalar_subquery())

    is_open = BillingInvoice.status.in_(OPEN)
    is_overdue = BillingInvoice.status == InvoiceStatus.OVERDUE.value
    invoices = (
        select(
            func.count(BillingInvoice.id).label("n"),
            func.coalesce(func.sum(BillingInvoice.total_amount), 0).label("billed"),
            func.coalesce(func.sum(case((is_open, BillingInvoice.balance), else_=0)), 0).label("outstanding"),
            func.coalesce(func.sum(case((is_overdue, BillingInvoice.balance), else_=0)), 0).label("overdue"),
            func.count(case((is_overdue, BillingInvoice.id))).label("overdue_n"),
        ).where(*conds).subquery()
    )
    row = (await db.execute(select(
        invoices, credited.label("credited"), credit_notes.label("credit_notes"),
        matched.label("matched"), legacy.label("legacy"), payment_count.label("payments"),
        refunds.label("refunds"), refund_count.label("refund_n"),
        paid_all.label("paid_all"), matched_all.label("matched_all"),
        refunded_all.label("refunded_all"),
    ))).one()

    # Billed per fee category (lines: fees and their discount lines).
    cat = aliased(BillingFeeCategory)
    by_cat = (await db.execute(
        select(cat.id, cat.name, func.coalesce(func.sum(BillingInvoiceItem.total_amount), 0))
        .select_from(BillingInvoiceItem)
        .join(BillingInvoice, BillingInvoice.id == BillingInvoiceItem.invoice_id)
        .outerjoin(BillingFeeItem, and_(BillingFeeItem.id == BillingInvoiceItem.fee_item_id,
                                        BillingFeeItem.tenant_id == tid))
        .outerjoin(cat, and_(cat.id == BillingFeeItem.category_id, cat.tenant_id == tid))
        .where(*conds)
        .group_by(cat.id, cat.name)
        .order_by(func.sum(BillingInvoiceItem.total_amount).desc())
    )).all()

    return Overview(
        billed=money(row.billed),
        credited=money(row.credited),
        collected=money(row.matched) + money(row.legacy),
        outstanding=money(row.outstanding),
        overdue=money(row.overdue),
        refunds=money(row.refunds),
        account_credit=max(money(row.paid_all) - money(row.matched_all) - money(row.refunded_all), ZERO),
        invoice_count=int(row.n or 0),
        overdue_count=int(row.overdue_n or 0),
        payment_count=int(row.payments or 0),
        credit_note_count=int(row.credit_notes or 0),
        refund_count=int(row.refund_n or 0),
        by_category=[{"category_id": cid, "category": name or "Not in a fee category",
                      "billed": money(total)} for cid, name, total in by_cat],
    )


# ---------------------------------------------------------------------------
# Expected income
# ---------------------------------------------------------------------------

@dataclass
class ExpectedIncome:
    year: int
    month: int
    total: Decimal = ZERO          # what would be billed, after discounts
    fees: Decimal = ZERO           # before discounts
    discounts: Decimal = ZERO      # discounts and bursaries (positive)
    learners: int = 0              # learners with something to bill
    terms: list[str] = field(default_factory=list)
    by_category: list[dict] = field(default_factory=list)

    @property
    def label(self) -> str:
        return f"{calendar.month_name[self.month]} {self.year}"

    @property
    def month_key(self) -> str:
        return f"{self.year}-{self.month:02d}"


def next_month_of(d: date) -> tuple[int, int]:
    return (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)


async def expected_income(db: AsyncSession, year: int | None = None, month: int | None = None,
                          f: ReportFilters = ReportFilters()) -> ExpectedIncome:
    """What the fee engine says will be billed for a month (default: next
    month in the school's timezone), the way the automatic monthly run
    bills it: monthly and yearly fees for the month, termly fees for each
    school term running in it, the same learners (active, started by the
    month's end), pro rata, arrangements, discounts and bursaries — less
    any learner / fee / period already billed. Weekly and once-off fees
    are billed by hand, so they are not counted. Nothing is saved."""
    from app.services import calendar_service, fee_engine
    from app.services.billing_service import get_billing_service

    tid, tenant, tz = await _school(db)
    if year is None or month is None:
        year, month = next_month_of(school_today(tz))
    out = ExpectedIncome(year=year, month=month)
    start = date(year, month, 1)
    end = date(year, month, calendar.monthrange(year, month)[1])
    settings_ = (tenant.settings if tenant else None) or {}
    prorate = bool((settings_.get("billing") or {}).get("prorate_new_enrolments", False))
    school_type = tenant.school_type if tenant else None

    fees = list((await db.execute(
        select(BillingFeeItem).where(
            BillingFeeItem.tenant_id == tid, BillingFeeItem.deleted_at.is_(None),
            BillingFeeItem.is_active.is_(True),
        ).options(lazyload("*"))
    )).scalars())
    month_fees = [x for x in fees if x.frequency in ("MONTHLY", "ANNUALLY")]
    term_fees = [x for x in fees if x.frequency == "TERMLY"]
    if not month_fees and not term_fees:
        return out

    country = str(settings_.get("country") or "ZA").upper()
    runs: list[tuple[list, fee_engine.Period]] = []
    term_now = None
    try:
        term_now = await calendar_service.get_term_for_date(db, country, start)
    except Exception:
        term_now = None
    if month_fees:
        runs.append((month_fees, fee_engine.Period(
            start=start, end=end,
            term_number=term_now.number if term_now else None,
            term_label=f"{term_now.name} {term_now.start.year}" if term_now else None,
            term_year=term_now.start.year if term_now else None,
        )))
    if term_fees:
        try:
            cal = await calendar_service.get_calendar(db, country, year)
        except Exception:
            cal = None
        for term in sorted(cal.terms if cal else (), key=lambda t: t.start):
            if term.start <= end and term.end >= start:
                out.terms.append(f"{term.name} {term.start.year}")
                runs.append((term_fees, fee_engine.Period(
                    start=term.start, end=term.end, term_number=term.number,
                    term_label=f"{term.name} {term.start.year}", term_year=term.start.year,
                )))
    if not runs:
        return out

    q = select(Student).where(
        Student.tenant_id == tid, Student.is_active.is_(True), Student.deleted_at.is_(None),
        or_(Student.enrollment_date.is_(None), Student.enrollment_date <= end),
        *_learner_conds(Student.id, f, tid),
    ).options(lazyload("*"), selectinload(Student.school_class).lazyload("*"))
    students = list((await db.execute(q)).scalars())
    if not students:
        return out
    ids = [s.id for s in students]

    svc = get_billing_service()
    assignments = await svc._assignments_for(db, ids)
    adjustments = await svc._active_adjustments(db)
    positions = (await svc._sibling_positions(db, ids)
                 if any(a.kind == "SIBLING" for a in adjustments) else {})
    keys = {fee_engine.period_key(fee.frequency, period) for fees_, period in runs for fee in fees_}
    already = {
        (r.student_id, r.fee_item_id, r.period_key) for r in (await db.execute(
            select(BillingInvoiceItem.student_id, BillingInvoiceItem.fee_item_id,
                   BillingInvoiceItem.period_key)
            .where(BillingInvoiceItem.tenant_id == tid, BillingInvoiceItem.line_type == "FEE",
                   BillingInvoiceItem.period_key.in_(keys),
                   BillingInvoiceItem.student_id.in_(ids))
        )).all()
    }
    category_of = {x.id: x.category_id for x in fees}
    names = {c.id: c.name for c in (await db.execute(
        select(BillingFeeCategory).where(BillingFeeCategory.tenant_id == tid)
        .options(lazyload("*"))
    )).scalars()}

    per_cat: dict = {}
    for student in students:
        learner = fee_engine.Learner(
            id=student.id, class_id=student.class_id,
            grade_level_id=student.school_class.grade_level_id if student.school_class else None,
            residence=student.effective_residence(school_type),
            enrollment_date=student.enrollment_date,
            sibling_position=positions.get(student.id, 1),
        )
        billed_any = False
        for fees_, period in runs:
            for charge in fee_engine.charges_for(
                learner, fees_, period, assignments=assignments.get(student.id, {}),
                adjustments=adjustments, prorate=prorate,
            ):
                if (student.id, charge.fee_item_id, charge.period_key) in already:
                    continue
                cat_id = category_of.get(charge.fee_item_id)
                if f.category_id is not None and cat_id != f.category_id:
                    continue
                off = -sum((a.amount for a in charge.adjustments), ZERO)
                billed_any = True
                out.fees += charge.amount
                out.discounts += off
                per_cat[cat_id] = per_cat.get(cat_id, ZERO) + charge.amount - off
        if billed_any:
            out.learners += 1
    out.total = out.fees - out.discounts
    out.by_category = sorted(
        ({"category_id": cid, "category": names.get(cid) or "Not in a fee category",
          "amount": money(amt)} for cid, amt in per_cat.items()),
        key=lambda r: -r["amount"],
    )
    return out


# ---------------------------------------------------------------------------
# Outstanding by age
# ---------------------------------------------------------------------------

async def _parent_contacts(db: AsyncSession, tid, student_ids) -> dict[uuid.UUID, list[dict]]:
    """Parents of each learner (primary first): name, phone, email."""
    if not student_ids:
        return {}
    rows = (await db.execute(
        select(ParentStudent.student_id, ParentStudent.is_primary, User.first_name,
               User.last_name, User.phone, User.whatsapp_phone, User.email)
        .join(User, User.id == ParentStudent.parent_id)
        .where(ParentStudent.student_id.in_(list(student_ids)), User.tenant_id == tid,
               User.role == Role.PARENT.value, User.deleted_at.is_(None))
        .order_by(ParentStudent.student_id, ParentStudent.is_primary.desc(),
                  User.last_name, User.first_name)
    )).all()
    out: dict = {}
    for r in rows:
        out.setdefault(r.student_id, []).append({
            "name": f"{r.first_name} {r.last_name}".strip(),
            "phone": r.phone or r.whatsapp_phone or "",
            "email": r.email or "",
            "is_primary": bool(r.is_primary),
        })
    return out


async def outstanding_by_age(db: AsyncSession, f: ReportFilters = ReportFilters()) -> dict:
    """Still owed on open invoices, per learner, by days past the due date
    (school timezone): not yet due, 1–30, 31–60, 61–90, over 90. Learners
    owing most first."""
    tid, _tenant, tz = await _school(db)
    today = school_today(tz)
    bal = BillingInvoice.balance
    due = BillingInvoice.due_date

    def bucket(cond):
        return func.coalesce(func.sum(case((cond, bal), else_=0)), 0)

    total = func.coalesce(func.sum(bal), 0)
    conds = [*_invoice_conds(f, tid, tz, dated=False), BillingInvoice.status.in_(OPEN)]
    rows = (await db.execute(
        select(
            Student.id, Student.first_name, Student.last_name,
            SchoolClass.name.label("class_name"), GradeLevel.name.label("grade_name"),
            func.count(BillingInvoice.id).label("invoices"),
            func.min(due).label("oldest_due"),
            total.label("outstanding"),
            bucket(due >= today).label("current"),
            bucket(and_(due < today, due >= today - timedelta(days=30))).label("d30"),
            bucket(and_(due < today - timedelta(days=30), due >= today - timedelta(days=60))).label("d60"),
            bucket(and_(due < today - timedelta(days=60), due >= today - timedelta(days=90))).label("d90"),
            bucket(due < today - timedelta(days=90)).label("d90_plus"),
        )
        .select_from(BillingInvoice)
        .join(Student, and_(Student.id == BillingInvoice.student_id, Student.tenant_id == tid))
        .outerjoin(SchoolClass, and_(SchoolClass.id == Student.class_id, SchoolClass.tenant_id == tid))
        .outerjoin(GradeLevel, and_(GradeLevel.id == SchoolClass.grade_level_id,
                                    GradeLevel.tenant_id == tid))
        .where(*conds)
        .group_by(Student.id, Student.first_name, Student.last_name, SchoolClass.name, GradeLevel.name)
        .having(total > 0)
        .order_by(total.desc(), Student.last_name, Student.first_name)
    )).all()
    contacts = await _parent_contacts(db, tid, [r.id for r in rows])
    keys = ("outstanding",) + tuple(k for k, _ in AGE_BUCKETS)
    totals = {k: ZERO for k in keys}
    out_rows = []
    for r in rows:  # one row per learner (already summed in SQL)
        item = {
            "student_id": r.id, "student_name": f"{r.first_name} {r.last_name}",
            "class_name": r.class_name or "", "grade_name": r.grade_name or "",
            "invoices": int(r.invoices), "oldest_due": r.oldest_due,
            "parents": contacts.get(r.id, []),
        }
        for k in keys:
            item[k] = money(getattr(r, k))
            totals[k] += item[k]
        out_rows.append(item)
    return {"today": today, "rows": out_rows, "totals": totals, "learners": len(out_rows)}


# ---------------------------------------------------------------------------
# Registers
# ---------------------------------------------------------------------------

async def invoice_register(db: AsyncSession, f: ReportFilters = ReportFilters(),
                           limit: int | None = SCREEN_ROWS) -> dict:
    """Invoices issued in the date range (drafts: made in it), any status
    unless one is chosen. Totals per status cover every matching invoice;
    ``billed`` is the issued ones (not drafts, not cancelled).

    With a fee category chosen the register lists every invoice with at
    least one fee of that category on it (an invoice can mix categories),
    and ``category_amount`` says how much of each invoice is that category
    (its fee lines less their discount lines), so the bursar sees both the
    whole invoice and the part that is, say, transport."""
    tid, _tenant, tz = await _school(db)
    conds = _invoice_conds(f, tid, tz, issued=False, with_status=True)
    issued = _issued_on(tz)
    cat_name = None
    cat = None
    if f.category_id is not None:
        cat_name = (await db.execute(select(BillingFeeCategory.name).where(
            BillingFeeCategory.id == f.category_id, BillingFeeCategory.tenant_id == tid,
        ))).scalar_one_or_none()
        cat = (
            select(BillingInvoiceItem.invoice_id.label("iid"),
                   func.sum(BillingInvoiceItem.total_amount).label("amount"))
            .join(BillingFeeItem, BillingFeeItem.id == BillingInvoiceItem.fee_item_id)
            .where(BillingFeeItem.tenant_id == tid, BillingFeeItem.category_id == f.category_id)
            .group_by(BillingInvoiceItem.invoice_id)
            .subquery("cat")
        )
    cat_amount = (func.coalesce(cat.c.amount, 0) if cat is not None else literal(0)).label("category_amount")
    q = (
        select(
            cat_amount,
            BillingInvoice.id, BillingInvoice.invoice_number, issued.label("issued_on"),
            BillingInvoice.due_date, BillingInvoice.billing_period_start,
            BillingInvoice.billing_period_end, BillingInvoice.status,
            BillingInvoice.total_amount, BillingInvoice.amount_credited,
            BillingInvoice.amount_paid, BillingInvoice.balance,
            Student.id.label("student_id"), Student.first_name, Student.last_name,
            SchoolClass.name.label("class_name"),
        )
        .select_from(BillingInvoice)
        .join(Student, and_(Student.id == BillingInvoice.student_id, Student.tenant_id == tid))
        .outerjoin(SchoolClass, and_(SchoolClass.id == Student.class_id, SchoolClass.tenant_id == tid))
        .where(*conds)
        .order_by(issued.desc(), BillingInvoice.invoice_number.desc())
    )
    if cat is not None:
        q = q.outerjoin(cat, cat.c.iid == BillingInvoice.id)
    if limit:
        q = q.limit(limit + 1)
    rows = (await db.execute(q)).all()
    more = bool(limit) and len(rows) > limit
    rows = rows[:limit] if limit else rows

    agg = (
        select(BillingInvoice.status, func.count(BillingInvoice.id),
               func.coalesce(func.sum(BillingInvoice.total_amount), 0),
               func.coalesce(func.sum(BillingInvoice.amount_credited), 0),
               func.coalesce(func.sum(BillingInvoice.amount_paid), 0),
               func.coalesce(func.sum(BillingInvoice.balance), 0),
               func.coalesce(func.sum(cat.c.amount), 0) if cat is not None else literal(0))
        .select_from(BillingInvoice)
        .where(*conds).group_by(BillingInvoice.status)
    )
    if cat is not None:
        agg = agg.outerjoin(cat, cat.c.iid == BillingInvoice.id)
    by_status = (await db.execute(agg)).all()
    statuses = {s: {"count": int(n), "total": money(t), "credited": money(c), "paid": money(p),
                    "balance": money(b), "category_amount": money(ca)}
                for s, n, t, c, p, b, ca in by_status}
    issued_rows = [v for s, v in statuses.items() if s not in ISSUED_EXCLUDED]
    open_rows = [v for s, v in statuses.items() if s in OPEN]
    return {
        "rows": [{
            "id": r.id, "invoice_number": r.invoice_number, "issued_on": r.issued_on,
            "due_date": r.due_date, "period_start": r.billing_period_start,
            "period_end": r.billing_period_end, "status": r.status,
            "student_id": r.student_id, "student_name": f"{r.first_name} {r.last_name}",
            "class_name": r.class_name or "",
            "total": money(r.total_amount), "credited": money(r.amount_credited),
            "paid": money(r.amount_paid),
            "balance": money(r.balance) if r.status in OPEN else ZERO,
            "category_amount": money(r.category_amount),
        } for r in rows],
        "more": more,
        "by_status": statuses,
        "category_id": f.category_id,
        "category_name": (cat_name or "Chosen fee category") if f.category_id is not None else None,
        "totals": {
            "count": sum(v["count"] for v in statuses.values()),
            "billed": sum((v["total"] for v in issued_rows), ZERO),
            "billed_count": sum(v["count"] for v in issued_rows),
            "credited": sum((v["credited"] for v in issued_rows), ZERO),
            "paid": sum((v["paid"] for v in issued_rows), ZERO),
            "outstanding": sum((v["balance"] for v in open_rows), ZERO),
            "category_amount": sum((v["category_amount"] for v in issued_rows), ZERO),
        },
    }


def _payment_conds(f: ReportFilters, tid) -> list:
    conds = [BillingPayment.tenant_id == tid, BillingPayment.deleted_at.is_(None),
             *_learner_conds(BillingPayment.student_id, f, tid)]
    if f.date_from:
        conds.append(BillingPayment.payment_date >= f.date_from)
    if f.date_to:
        conds.append(BillingPayment.payment_date <= f.date_to)
    if f.method:
        conds.append(BillingPayment.payment_method == f.method)
    return conds


def _matched_per_payment(tid):
    """Per payment: live matched total, every allocation row ever (released
    too) and the invoice numbers it is matched to."""
    a = BillingPaymentAllocation
    return (
        select(
            a.payment_id.label("pid"),
            func.coalesce(func.sum(case((a.deleted_at.is_(None), a.amount), else_=0)), 0).label("matched"),
            func.count(a.id).label("ever"),
            func.string_agg(case((a.deleted_at.is_(None), BillingInvoice.invoice_number)),
                            literal_column("', '")).label("numbers"),
        )
        .join(BillingInvoice, and_(BillingInvoice.id == a.invoice_id, BillingInvoice.tenant_id == tid))
        .where(a.tenant_id == tid)
        .group_by(a.payment_id)
        .subquery("m")
    )


async def payment_register(db: AsyncSession, f: ReportFilters = ReportFilters(),
                           limit: int | None = SCREEN_ROWS) -> dict:
    """Payments received in the date range (by payment date), by method.
    Payments that stood are split into matched to invoices / not yet
    matched (account credit); reversed payments are listed and totalled
    separately (their matches were released)."""
    tid, _tenant, tz = await _school(db)
    conds = _payment_conds(f, tid)
    m = _matched_per_payment(tid)
    legacy_inv = aliased(BillingInvoice)
    reversed_ = BillingPayment.reversed_at.is_not(None)
    # Legacy rows with no allocation rows at all count against their invoice.
    matched = case(
        (reversed_, literal(0)),
        (and_(m.c.pid.is_(None), BillingPayment.invoice_id.is_not(None)), BillingPayment.amount),
        else_=func.coalesce(m.c.matched, 0),
    )
    q = (
        select(
            BillingPayment.id, BillingPayment.payment_date, BillingPayment.payment_method,
            BillingPayment.reference_number, BillingPayment.amount, BillingPayment.reversed_at,
            BillingPayment.reversal_reason,
            matched.label("matched"),
            func.coalesce(m.c.numbers, legacy_inv.invoice_number).label("numbers"),
            Student.id.label("student_id"), Student.first_name, Student.last_name,
            SchoolClass.name.label("class_name"),
        )
        .select_from(BillingPayment)
        .outerjoin(m, m.c.pid == BillingPayment.id)
        .outerjoin(legacy_inv, and_(legacy_inv.id == BillingPayment.invoice_id,
                                    legacy_inv.tenant_id == tid, m.c.pid.is_(None)))
        .join(Student, and_(Student.id == BillingPayment.student_id, Student.tenant_id == tid))
        .outerjoin(SchoolClass, and_(SchoolClass.id == Student.class_id, SchoolClass.tenant_id == tid))
        .where(*conds)
        .order_by(BillingPayment.payment_date.desc(), BillingPayment.created_at.desc())
    )
    if limit:
        q = q.limit(limit + 1)
    rows = (await db.execute(q)).all()
    more = bool(limit) and len(rows) > limit
    rows = rows[:limit] if limit else rows

    agg = (await db.execute(
        select(
            BillingPayment.payment_method, reversed_.label("rev"),
            func.count(BillingPayment.id), func.coalesce(func.sum(BillingPayment.amount), 0),
            func.coalesce(func.sum(matched), 0),
        )
        .select_from(BillingPayment)
        .outerjoin(m, m.c.pid == BillingPayment.id)
        .where(*conds)
        .group_by(BillingPayment.payment_method, reversed_)
    )).all()
    by_method: dict[str, dict] = {}
    totals = {"count": 0, "received": ZERO, "standing_count": 0, "standing": ZERO,
              "matched": ZERO, "unmatched": ZERO, "reversed_count": 0, "reversed": ZERO}
    for method, rev, n, amount, matched_amt in agg:
        amount, matched_amt = money(amount), money(matched_amt)
        totals["count"] += int(n)
        totals["received"] += amount
        if rev:
            totals["reversed_count"] += int(n)
            totals["reversed"] += amount
            continue
        row = by_method.setdefault(method, {"count": 0, "amount": ZERO, "matched": ZERO})
        row["count"] += int(n)
        row["amount"] += amount
        row["matched"] += matched_amt
        totals["standing_count"] += int(n)
        totals["standing"] += amount
        totals["matched"] += matched_amt
    totals["unmatched"] = totals["standing"] - totals["matched"]

    def item(r):
        amount = money(r.amount)
        matched_amt = money(r.matched)
        return {
            "id": r.id, "payment_date": r.payment_date, "method": r.payment_method,
            "reference": r.reference_number or "", "amount": amount,
            "matched": matched_amt,
            "unmatched": ZERO if r.reversed_at else amount - matched_amt,
            "invoices": r.numbers or "",
            "reversed_at": r.reversed_at,
            "reversed_on": r.reversed_at.astimezone(tz).date() if r.reversed_at else None,
            "reversal_reason": r.reversal_reason or "",
            "student_id": r.student_id, "student_name": f"{r.first_name} {r.last_name}",
            "class_name": r.class_name or "",
        }

    items = [item(r) for r in rows]
    return {
        "rows": [i for i in items if not i["reversed_at"]],
        "reversed": [i for i in items if i["reversed_at"]],
        "more": more,
        "by_method": [{"method": k, **v, "unmatched": v["amount"] - v["matched"]}
                      for k, v in sorted(by_method.items(), key=lambda kv: -kv[1]["amount"])],
        "totals": totals,
    }


async def credit_register(db: AsyncSession, f: ReportFilters = ReportFilters(),
                          limit: int | None = SCREEN_ROWS) -> dict:
    """Credit notes (by the date issued) and refunds (by the date paid
    back) in the date range. A credit note on an invoice since cancelled
    is listed but not counted (the invoice is no longer billed)."""
    tid, _tenant, _tz = await _school(db)
    issuer, refunder = aliased(User), aliased(User)
    counted = and_(BillingInvoice.deleted_at.is_(None),
                   BillingInvoice.status.notin_(ISSUED_EXCLUDED))
    cn_conds = [BillingCreditNote.tenant_id == tid, BillingCreditNote.deleted_at.is_(None),
                *_learner_conds(BillingCreditNote.student_id, f, tid)]
    if f.date_from:
        cn_conds.append(BillingCreditNote.issued_on >= f.date_from)
    if f.date_to:
        cn_conds.append(BillingCreditNote.issued_on <= f.date_to)
    cn_q = (
        select(
            BillingCreditNote.id, BillingCreditNote.credit_note_number, BillingCreditNote.issued_on,
            BillingCreditNote.amount, BillingCreditNote.reason,
            BillingInvoice.id.label("invoice_id"), BillingInvoice.invoice_number,
            BillingInvoice.status.label("invoice_status"), counted.label("counted"),
            Student.id.label("student_id"), Student.first_name, Student.last_name,
            SchoolClass.name.label("class_name"),
            issuer.first_name.label("by_first"), issuer.last_name.label("by_last"),
        )
        .select_from(BillingCreditNote)
        .join(BillingInvoice, and_(BillingInvoice.id == BillingCreditNote.invoice_id,
                                   BillingInvoice.tenant_id == tid))
        .join(Student, and_(Student.id == BillingCreditNote.student_id, Student.tenant_id == tid))
        .outerjoin(SchoolClass, and_(SchoolClass.id == Student.class_id, SchoolClass.tenant_id == tid))
        .outerjoin(issuer, issuer.id == BillingCreditNote.issued_by)
        .where(*cn_conds)
        .order_by(BillingCreditNote.issued_on.desc(), BillingCreditNote.created_at.desc())
    )
    rf_conds = [BillingRefund.tenant_id == tid, BillingRefund.deleted_at.is_(None),
                *_learner_conds(BillingRefund.student_id, f, tid)]
    if f.date_from:
        rf_conds.append(BillingRefund.refund_date >= f.date_from)
    if f.date_to:
        rf_conds.append(BillingRefund.refund_date <= f.date_to)
    rf_q = (
        select(
            BillingRefund.id, BillingRefund.refund_date, BillingRefund.amount,
            BillingRefund.payment_method, BillingRefund.reference_number, BillingRefund.reason,
            Student.id.label("student_id"), Student.first_name, Student.last_name,
            SchoolClass.name.label("class_name"),
            refunder.first_name.label("by_first"), refunder.last_name.label("by_last"),
        )
        .select_from(BillingRefund)
        .join(Student, and_(Student.id == BillingRefund.student_id, Student.tenant_id == tid))
        .outerjoin(SchoolClass, and_(SchoolClass.id == Student.class_id, SchoolClass.tenant_id == tid))
        .outerjoin(refunder, refunder.id == BillingRefund.refunded_by)
        .where(*rf_conds)
        .order_by(BillingRefund.refund_date.desc(), BillingRefund.created_at.desc())
    )
    if limit:
        cn_q, rf_q = cn_q.limit(limit + 1), rf_q.limit(limit + 1)
    notes = (await db.execute(cn_q)).all()
    refunds = (await db.execute(rf_q)).all()
    more = bool(limit) and (len(notes) > limit or len(refunds) > limit)
    if limit:
        notes, refunds = notes[:limit], refunds[:limit]

    cn_tot = (await db.execute(
        select(counted.label("c"), func.count(BillingCreditNote.id),
               func.coalesce(func.sum(BillingCreditNote.amount), 0))
        .select_from(BillingCreditNote)
        .join(BillingInvoice, and_(BillingInvoice.id == BillingCreditNote.invoice_id,
                                   BillingInvoice.tenant_id == tid))
        .where(*cn_conds).group_by(counted)
    )).all()
    rf_tot = (await db.execute(
        select(func.count(BillingRefund.id), func.coalesce(func.sum(BillingRefund.amount), 0))
        .where(*rf_conds)
    )).one()
    totals = {"credit_notes": ZERO, "credit_note_count": 0,
              "not_counted": ZERO, "not_counted_count": 0,
              "refunds": money(rf_tot[1]), "refund_count": int(rf_tot[0] or 0)}
    for c, n, amount in cn_tot:
        if c:
            totals["credit_notes"] += money(amount)
            totals["credit_note_count"] += int(n)
        else:
            totals["not_counted"] += money(amount)
            totals["not_counted_count"] += int(n)
    return {
        "credit_notes": [{
            "id": r.id, "number": r.credit_note_number, "issued_on": r.issued_on,
            "amount": money(r.amount), "reason": r.reason or "",
            "invoice_id": r.invoice_id, "invoice_number": r.invoice_number,
            "invoice_status": r.invoice_status, "counted": bool(r.counted),
            "student_id": r.student_id, "student_name": f"{r.first_name} {r.last_name}",
            "class_name": r.class_name or "",
            "issued_by": f"{r.by_first or ''} {r.by_last or ''}".strip(),
        } for r in notes],
        "refunds": [{
            "id": r.id, "refund_date": r.refund_date, "amount": money(r.amount),
            "method": r.payment_method, "reference": r.reference_number or "",
            "reason": r.reason or "",
            "student_id": r.student_id, "student_name": f"{r.first_name} {r.last_name}",
            "class_name": r.class_name or "",
            "refunded_by": f"{r.by_first or ''} {r.by_last or ''}".strip(),
        } for r in refunds],
        "more": more,
        "totals": totals,
    }


# ---------------------------------------------------------------------------
# Discounts and bursaries
# ---------------------------------------------------------------------------

async def discounts(db: AsyncSession, f: ReportFilters = ReportFilters()) -> dict:
    """Discount and bursary lines (ADJUSTMENT lines) on billed invoices
    issued in the date range, by type and by learner. Amounts are shown
    as positive figures (what the school gave up)."""
    tid, _tenant, tz = await _school(db)
    inv_conds = _invoice_conds(f.__class__(
        date_from=f.date_from, date_to=f.date_to, class_id=f.class_id,
        grade_level_id=f.grade_level_id), tid, tz)
    kind = func.coalesce(BillingFeeAdjustment.kind, literal_column("'OTHER'"))
    given = -BillingInvoiceItem.total_amount
    line_conds = [*inv_conds, BillingInvoiceItem.line_type == "ADJUSTMENT"]
    if f.category_id is not None:
        line_conds.append(BillingFeeItem.category_id == f.category_id)

    def base(*cols):
        return (
            select(*cols)
            .select_from(BillingInvoiceItem)
            .join(BillingInvoice, BillingInvoice.id == BillingInvoiceItem.invoice_id)
            .outerjoin(BillingFeeAdjustment, and_(
                BillingFeeAdjustment.id == BillingInvoiceItem.adjustment_id,
                BillingFeeAdjustment.tenant_id == tid))
            .outerjoin(BillingFeeItem, and_(BillingFeeItem.id == BillingInvoiceItem.fee_item_id,
                                            BillingFeeItem.tenant_id == tid))
            .where(*line_conds)
        )

    by_type = (await db.execute(
        base(kind.label("kind"), func.count(BillingInvoiceItem.id),
             func.count(distinct(BillingInvoice.student_id)),
             func.coalesce(func.sum(given), 0))
        .group_by(kind).order_by(func.sum(given).desc())
    )).all()
    by_learner = (await db.execute(
        base(Student.id, Student.first_name, Student.last_name,
             SchoolClass.name.label("class_name"),
             func.string_agg(distinct(kind), literal_column("','")).label("kinds"),
             func.count(BillingInvoiceItem.id).label("lines"),
             func.coalesce(func.sum(given), 0).label("amount"))
        .join(Student, and_(Student.id == BillingInvoice.student_id, Student.tenant_id == tid))
        .outerjoin(SchoolClass, and_(SchoolClass.id == Student.class_id, SchoolClass.tenant_id == tid))
        .group_by(Student.id, Student.first_name, Student.last_name, SchoolClass.name)
        .order_by(func.sum(given).desc(), Student.last_name, Student.first_name)
    )).all()
    types = [{"kind": k, "label": ADJUSTMENT_WORDS.get(k, "Other discount"), "lines": int(n),
              "learners": int(nl), "amount": money(a)} for k, n, nl, a in by_type]
    return {
        "by_type": types,
        "by_learner": [{
            "student_id": r.id, "student_name": f"{r.first_name} {r.last_name}",
            "class_name": r.class_name or "",
            "types": ", ".join(ADJUSTMENT_WORDS.get(k, "Other discount")
                               for k in sorted((r.kinds or "").split(",")) if k),
            "lines": int(r.lines), "amount": money(r.amount),
        } for r in by_learner],
        "totals": {"amount": sum((t["amount"] for t in types), ZERO),
                   "lines": sum(t["lines"] for t in types),
                   "learners": len(by_learner)},
    }


# ---------------------------------------------------------------------------
# Monthly summary
# ---------------------------------------------------------------------------

def _month_add(year: int, month: int, n: int) -> tuple[int, int]:
    i = year * 12 + (month - 1) + n
    return i // 12, i % 12 + 1


async def monthly_summary(db: AsyncSession, f: ReportFilters = ReportFilters()) -> dict:
    """Per month: billed (invoices issued that month), collected (payments
    received that month that stood: reversed and removed ones left out),
    credit notes, refunds, and the closing balance owed at the month's end
    (fees still owed less account credit). Default range: the last 12
    months up to this month. The opening balance is everything before the
    first month, so closing = opening + billed - collected - credit notes
    + refunds, month by month."""
    tid, _tenant, tz = await _school(db)
    today = school_today(tz)
    end = f.date_to or today
    start = f.date_from or date(*_month_add(end.year, end.month, -11), 1)
    first = date(start.year, start.month, 1)
    last = date(end.year, end.month, calendar.monthrange(end.year, end.month)[1])

    issued = _issued_on(tz)
    billed = (
        select(literal("billed").label("kind"), issued.label("d"),
               BillingInvoice.total_amount.label("amount"))
        .where(BillingInvoice.tenant_id == tid, BillingInvoice.deleted_at.is_(None),
               BillingInvoice.status.notin_(ISSUED_EXCLUDED),
               *_learner_conds(BillingInvoice.student_id, f, tid))
    )
    collected = (
        select(literal("collected").label("kind"), BillingPayment.payment_date.label("d"),
               BillingPayment.amount.label("amount"))
        .where(_standing_payment(tid), *_learner_conds(BillingPayment.student_id, f, tid))
    )
    credits = (
        select(literal("credits").label("kind"), BillingCreditNote.issued_on.label("d"),
               BillingCreditNote.amount.label("amount"))
        .join(BillingInvoice, and_(BillingInvoice.id == BillingCreditNote.invoice_id,
                                   BillingInvoice.tenant_id == tid))
        .where(BillingCreditNote.tenant_id == tid, BillingCreditNote.deleted_at.is_(None),
               BillingInvoice.deleted_at.is_(None),
               BillingInvoice.status.notin_(ISSUED_EXCLUDED),
               *_learner_conds(BillingCreditNote.student_id, f, tid))
    )
    refunds = (
        select(literal("refunds").label("kind"), BillingRefund.refund_date.label("d"),
               BillingRefund.amount.label("amount"))
        .where(BillingRefund.tenant_id == tid, BillingRefund.deleted_at.is_(None),
               *_learner_conds(BillingRefund.student_id, f, tid))
    )
    ledger = union_all(billed, collected, credits, refunds).subquery("ledger")
    # Tag each row with its month (NULL = before the range: the opening
    # balance) in a subquery, so the grouping is on a plain column.
    tagged = (
        select(ledger.c.kind,
               case((ledger.c.d < first, None),
                    else_=func.to_char(ledger.c.d, literal_column("'YYYY-MM'"))).label("m"),
               ledger.c.amount)
        .where(ledger.c.d <= last)
        .subquery("tagged")
    )
    rows = (await db.execute(
        select(tagged.c.kind, tagged.c.m, func.coalesce(func.sum(tagged.c.amount), 0))
        .group_by(tagged.c.kind, tagged.c.m)
    )).all()

    kinds = ("billed", "collected", "credits", "refunds")
    opening_parts = {k: ZERO for k in kinds}
    per_month: dict[str, dict] = {}
    for kind_, m, amount in rows:
        if m is None:
            opening_parts[kind_] += money(amount)
        else:
            per_month.setdefault(m, {k: ZERO for k in kinds})[kind_] += money(amount)

    def movement(d):
        return d["billed"] - d["collected"] - d["credits"] + d["refunds"]

    opening = movement(opening_parts)
    running = opening
    months = []
    y, mo = first.year, first.month
    while (y, mo) <= (last.year, last.month):
        key = f"{y}-{mo:02d}"
        d = per_month.get(key, {k: ZERO for k in kinds})
        running += movement(d)
        months.append({"month": key, "label": f"{calendar.month_abbr[mo]} {y}", **d,
                       "closing": running})
        y, mo = _month_add(y, mo, 1)
    totals = {k: sum((m_[k] for m_ in months), ZERO) for k in kinds}
    return {"date_from": first, "date_to": last, "as_of": min(last, today),
            "opening": opening, "months": months,
            "totals": totals, "closing": running}


# ---------------------------------------------------------------------------
# Payment arrangements
# ---------------------------------------------------------------------------

def _regular_amount(amounts: list[Decimal]) -> Decimal | None:
    """The instalment amount when the instalments are equal shares (the
    last may differ by the rounding remainder); None when they vary."""
    if not amounts:
        return None
    first = amounts[0]
    if all(a == first for a in amounts[:-1]) and abs(amounts[-1] - first) < Decimal("1.00"):
        return first
    return None


async def arrangements(db: AsyncSession, f: ReportFilters = ReportFilters(),
                       limit: int | None = SCREEN_ROWS) -> dict:
    """Payment arrangements agreed in the date range (the day the school
    agreed it, school timezone), for the learner's current class / grade,
    with today's status (the same rule as the arrangement pages: an
    arrangement reads Completed as soon as it is paid, Broken once an
    instalment is ``broken_after_days`` late). Broken first, then active,
    completed, cancelled; newest first within each.

    Per arrangement: amount it covers, instalments (count and amount),
    paid so far, still to pay, next instalment date, missed instalments
    (instalments whose date has passed and that are not fully paid; for a
    cancelled arrangement, those that had passed by the day it was
    cancelled). Cancel reasons and notes are never returned."""
    from app.models.billing_plan import BillingPaymentPlan, PlanStatus
    from app.services import billing_plan_service as plans

    tid, tenant, tz = await _school(db)
    today = school_today(tz)
    P = BillingPaymentPlan
    agreed = cast(func.timezone(tz.key, P.created_at), Date)
    conds = [*_learner_conds(P.student_id, f, tid)]
    if f.date_from:
        conds.append(agreed >= f.date_from)
    if f.date_to:
        conds.append(agreed <= f.date_to)
    # Today's status can only move ACTIVE -> BROKEN / COMPLETED and
    # BROKEN -> COMPLETED, so narrow by the stored status first.
    could_be = {
        PlanStatus.ACTIVE.value: (PlanStatus.ACTIVE.value,),
        PlanStatus.BROKEN.value: (PlanStatus.ACTIVE.value, PlanStatus.BROKEN.value),
        PlanStatus.COMPLETED.value: (PlanStatus.ACTIVE.value, PlanStatus.BROKEN.value,
                                     PlanStatus.COMPLETED.value),
        PlanStatus.CANCELLED.value: (PlanStatus.CANCELLED.value,),
    }
    if f.plan_status:
        conds.append(P.status.in_(could_be[f.plan_status]))
    loaded = await plans._load(db, *conds)
    views = await plans.views(db, loaded, today=today, tenant=tenant)
    if f.plan_status:
        views = [v for v in views if v.status == f.plan_status]

    student_ids = {v.plan.student_id for v in views}
    learners = {}
    if student_ids:
        learners = {r.id: r for r in (await db.execute(
            select(Student.id, Student.first_name, Student.last_name,
                   SchoolClass.name.label("class_name"))
            .outerjoin(SchoolClass, and_(SchoolClass.id == Student.class_id,
                                         SchoolClass.tenant_id == tid))
            .where(Student.tenant_id == tid, Student.id.in_(list(student_ids)))
        )).all()}

    order = {s: n for n, s in enumerate(PLAN_STATUSES)}
    rows = []
    for v in views:
        plan = v.plan
        who = learners.get(plan.student_id)
        is_open = v.status in (PlanStatus.ACTIVE.value, PlanStatus.BROKEN.value)
        if v.status == PlanStatus.CANCELLED.value:
            cut = plan.cancelled_at.astimezone(tz).date() if plan.cancelled_at else today
            missed = sum(1 for i in v.instalments if i.remaining > 0 and i.due_date < cut)
        elif is_open:
            missed = sum(1 for i in v.instalments if i.state == "OVERDUE")
        else:
            missed = 0
        nxt = v.next_instalment if is_open else None
        amounts = [i.amount for i in sorted(v.instalments, key=lambda i: i.sequence)]
        rows.append({
            "id": plan.id,
            "student_id": plan.student_id,
            "student_name": f"{who.first_name} {who.last_name}" if who else "",
            "class_name": (who.class_name or "") if who else "",
            "agreed_on": plan.created_at.astimezone(tz).date(),
            "total": v.total,
            "instalment_count": v.count,
            "instalment_amount": _regular_amount(amounts),
            "frequency": v.frequency_words,
            "paid": v.paid,
            "remaining": ZERO if v.status == PlanStatus.CANCELLED.value else v.remaining,
            "next_due": nxt.due_date if nxt else None,
            "next_amount": nxt.remaining if nxt else None,
            "missed": missed,
            "status": v.status,
            "status_words": plans.STATUS_WORDS.get(v.status, v.status),
        })
    rows.sort(key=lambda r: (order.get(r["status"], 9), -r["agreed_on"].toordinal(),
                             r["student_name"]))

    by_status: dict[str, dict] = {}
    totals = {"count": 0, "total": ZERO, "paid": ZERO, "remaining": ZERO, "missed": 0}
    for r in rows:
        s = by_status.setdefault(r["status"], {"count": 0, "total": ZERO, "paid": ZERO})
        s["count"] += 1
        s["total"] += r["total"]
        s["paid"] += r["paid"]
        totals["count"] += 1
        totals["total"] += r["total"]
        totals["paid"] += r["paid"]
        totals["remaining"] += r["remaining"]
        totals["missed"] += r["missed"]
    return {
        "today": today,
        "rows": rows[:limit] if limit else rows,
        "more": bool(limit) and len(rows) > limit,
        "by_status": by_status,
        "totals": totals,
        "broken_after_days": plans.broken_after_days(tenant),
    }
