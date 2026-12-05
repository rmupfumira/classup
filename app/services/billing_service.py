"""Billing service for fee management, invoicing, and payments."""

import logging
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import (
    Date,
    DateTime,
    String,
    and_,
    case,
    cast,
    func,
    literal_column,
    null,
    select,
    text,
    union_all,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import lazyload, selectinload
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import (
    ConflictException,
    ForbiddenException,
    NotFoundException,
    ValidationException,
)
from app.models.billing import (
    BillingFeeItem,
    BillingInvoice,
    BillingInvoiceItem,
    BillingPayment,
    InvoiceStatus,
)
from app.models.parent_access import link_is_live, live_parent_ids
from app.models.student import ParentStudent, Student
from app.models.tenant import Tenant
from app.models.user import Role, User
from app.schemas.billing import (
    BillingSummary,
    ChildBalance,
    FamilyBalance,
    FeeItemCreate,
    FeeItemUpdate,
    GenerateInvoicesRequest,
    InvoiceCreate,
    InvoiceUpdate,
    PaymentCreate,
    StatementEntry,
    StudentStatement,
)
from app.services.invoice_pdf import money
from app.services.fee_messages import billing_period_text
from app.services.jurisdiction_service import billing_currency_symbol
from app.services.pdf_share import audit_emailed_pdf
from app.utils.access_scope import parent_student_ids
from app.utils.tenant_context import (
    get_current_user_id,
    get_current_user_id_or_none,
    get_current_user_role,
    get_tenant_id,
)

logger = logging.getLogger(__name__)


def _parent_viewer_id() -> uuid.UUID | None:
    """Return the parent's user id when a PARENT is the viewer; raise
    not-found for teachers (billing is admin + own-children only)."""
    role = get_current_user_role()
    if role == Role.TEACHER.value:
        raise NotFoundException("Not found")
    return get_current_user_id() if role == Role.PARENT.value else None


async def _ensure_parent_owns_student(db: AsyncSession, student_id: uuid.UUID) -> bool:
    """For a PARENT viewer, 404 unless the student is their child.
    Returns True when the viewer is a parent (so drafts must be hidden)."""
    parent_id = _parent_viewer_id()
    if parent_id is None:
        return False
    linked = (await db.execute(
        parent_student_ids(parent_id).where(ParentStudent.student_id == student_id)
    )).first()
    if linked is None:
        raise NotFoundException("Student not found")
    return True


def _student_with_class(rel):
    """Load ``rel`` (a Student relationship) plus its class row only."""
    return selectinload(rel).options(
        lazyload("*"), selectinload(Student.school_class).lazyload("*"),
    )


def _payment_view_options():
    """What payment rows render: payer, invoice (+ its student) and the
    recorder's name — nothing else of their eager graphs."""
    return (
        lazyload("*"),
        selectinload(BillingPayment.student).lazyload("*"),
        selectinload(BillingPayment.invoice).options(
            lazyload("*"), selectinload(BillingInvoice.student).lazyload("*"),
        ),
        selectinload(BillingPayment.recorded_by_user).lazyload("*"),
    )


def _invoice_view_options():
    """Everything the invoice serializer / detail page reads: student and
    class, creator, line items and payments (with their names)."""
    return (
        lazyload("*"),
        _student_with_class(BillingInvoice.student),
        selectinload(BillingInvoice.created_by_user).lazyload("*"),
        selectinload(BillingInvoice.items).lazyload("*"),
        selectinload(BillingInvoice.payments).options(
            lazyload("*"),
            selectinload(BillingPayment.student).lazyload("*"),
            selectinload(BillingPayment.invoice).lazyload("*"),
            selectinload(BillingPayment.recorded_by_user).lazyload("*"),
        ),
    )


DEFAULT_STATEMENT_TZ = "Africa/Johannesburg"


def _statement_tz(tenant) -> ZoneInfo:
    """The tenant's IANA zone (``settings.timezone``), falling back to
    Africa/Johannesburg, then UTC for an unrecognised name."""
    name = DEFAULT_STATEMENT_TZ
    if tenant is not None:
        name = (tenant.settings or {}).get("timezone") or name
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def _local_date(ts: datetime, tz: ZoneInfo) -> date:
    if ts.tzinfo is None:  # stored as UTC
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(tz).date()


def statement_charge_date(inv, tz: ZoneInfo) -> date:
    """The date a fee charge carries on a statement: the invoice's issue
    date (``sent_at``) in the tenant's timezone, else when it was
    created (also tenant-local), else its due date."""
    ts = inv.sent_at or inv.created_at
    return _local_date(ts, tz) if ts else inv.due_date


def _visible_to_parent(invoice_status_col):
    """Invoices a parent may see: not drafts, not cancelled."""
    return invoice_status_col.notin_(
        (InvoiceStatus.DRAFT.value, InvoiceStatus.CANCELLED.value)
    )


def _parent_visible_payments(q):
    """Restrict a payments query to payments on invoices the parent can
    see (live, not draft, not cancelled) — so the parent's ledger and
    balances never carry a credit with no matching charge."""
    return q.join(BillingInvoice, BillingInvoice.id == BillingPayment.invoice_id).where(
        BillingInvoice.tenant_id == BillingPayment.tenant_id,
        BillingInvoice.deleted_at.is_(None),
        _visible_to_parent(BillingInvoice.status),
    )


def _statement_rows(invoices, payments, tz: ZoneInfo | None = None) -> list[StatementEntry]:
    """Statement entries with a running balance. Charges are dated by
    issue date (tenant-local), payments by ``payment_date``; on the same
    day a charge comes before a payment."""
    tz = tz or ZoneInfo(DEFAULT_STATEMENT_TZ)
    entries: list[StatementEntry] = []
    numbers = {inv.id: inv.invoice_number for inv in invoices}
    for inv in invoices:
        entries.append(
            StatementEntry(
                date=statement_charge_date(inv, tz),
                type="INVOICE",
                description=f"Invoice {inv.invoice_number}",
                reference=inv.invoice_number,
                debit=inv.total_amount,
                credit=Decimal("0.00"),
                entity_id=inv.id,
            )
        )
    for pmt in payments:
        entries.append(
            StatementEntry(
                date=pmt.payment_date,
                type="PAYMENT",
                description=f"Payment - {pmt.payment_method}",
                reference=pmt.reference_number or numbers.get(pmt.invoice_id, ""),
                debit=Decimal("0.00"),
                credit=pmt.amount,
                entity_id=pmt.id,
            )
        )
    entries.sort(key=lambda e: (e.date, 0 if e.type == "INVOICE" else 1))
    running = Decimal("0.00")
    for entry in entries:
        running += entry.debit - entry.credit
        entry.running_balance = running
    return entries


_CHARGE = "INVOICE"
_PAYMENT = "PAYMENT"


def _ledger_source(tenant_id: uuid.UUID, student_ids, hide_drafts: bool):
    """The ledger rows for ``student_ids``: the ONE rule set behind
    statements and balances (design 10.8).

    - charges: live invoices that are not cancelled (a cancelled invoice
      is not owed); for a parent (``hide_drafts``) not drafts either;
    - payments: live payments; for a parent only those on invoices they
      can see (``_parent_visible_payments``).

    A UNION ALL subquery, so a caller reads every row in one statement
    (one snapshot).
    """
    charges = select(
        literal_column(f"'{_CHARGE}'").label("kind"),
        BillingInvoice.id.label("entry_id"),
        BillingInvoice.student_id.label("student_id"),
        BillingInvoice.id.label("invoice_id"),
        BillingInvoice.total_amount.label("amount"),
        cast(BillingInvoice.status, String).label("status"),
        cast(BillingInvoice.invoice_number, String).label("number"),
        func.coalesce(BillingInvoice.sent_at, BillingInvoice.created_at).label("issued_at"),
        BillingInvoice.due_date.label("due_date"),
        cast(null(), Date).label("payment_date"),
        cast(null(), String).label("method"),
        cast(null(), String).label("reference"),
    ).where(
        BillingInvoice.tenant_id == tenant_id,
        BillingInvoice.student_id.in_(student_ids),
        BillingInvoice.deleted_at.is_(None),
        BillingInvoice.status != InvoiceStatus.CANCELLED.value,
    )
    if hide_drafts:
        charges = charges.where(BillingInvoice.status != InvoiceStatus.DRAFT.value)
    payments = select(
        literal_column(f"'{_PAYMENT}'").label("kind"),
        BillingPayment.id.label("entry_id"),
        BillingPayment.student_id.label("student_id"),
        BillingPayment.invoice_id.label("invoice_id"),
        BillingPayment.amount.label("amount"),
        cast(null(), String).label("status"),
        cast(null(), String).label("number"),
        cast(null(), DateTime(timezone=True)).label("issued_at"),
        cast(null(), Date).label("due_date"),
        BillingPayment.payment_date.label("payment_date"),
        cast(BillingPayment.payment_method, String).label("method"),
        cast(BillingPayment.reference_number, String).label("reference"),
    ).where(
        BillingPayment.tenant_id == tenant_id,
        BillingPayment.student_id.in_(student_ids),
        BillingPayment.deleted_at.is_(None),
    )
    if hide_drafts:
        # A parent never sees a draft/cancelled invoice, so its payments
        # would be a credit with no matching charge.
        payments = _parent_visible_payments(payments)
    return union_all(charges, payments).subquery("ledger")


@dataclass(frozen=True, slots=True)
class StudentBalance:
    """One child's figures from ``BillingService._balances_for``."""

    student_id: uuid.UUID
    total_invoiced: Decimal
    total_paid: Decimal
    balance: Decimal            # > 0 owed, < 0 in credit
    overdue_count: int
    invoice_count: int
    payment_count: int

    @property
    def has_activity(self) -> bool:
        return bool(self.invoice_count or self.payment_count)

    @classmethod
    def empty(cls, student_id: uuid.UUID) -> "StudentBalance":
        zero = Decimal("0.00")
        return cls(student_id, zero, zero, zero, 0, 0, 0)


class GeneratedInvoices(list):
    """The invoices a generation run created, plus what it skipped."""

    skipped_duplicates: int = 0
    students_without_parents: int = 0

    def __init__(self, *args):
        super().__init__(*args)
        self.skipped_duplicates = 0
        self.students_without_parents = 0


class _SkipEmail(Exception):
    """The parent turned invoice emails off."""


class BillingService:
    """Service for all billing operations."""

    async def _school_today(self, db: AsyncSession) -> date:
        """Today's date in the school's own timezone (not the server's)."""
        tenant = await db.get(Tenant, get_tenant_id())
        return datetime.now(_statement_tz(tenant)).date()

    # =========================================================================
    # Fee Items
    # =========================================================================

    async def get_fee_items(
        self,
        db: AsyncSession,
        is_active: bool | None = None,
        class_id: uuid.UUID | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> tuple[list[BillingFeeItem], int]:
        """List fee items for the current tenant."""
        tenant_id = get_tenant_id()

        query = select(BillingFeeItem).where(
            BillingFeeItem.tenant_id == tenant_id,
            BillingFeeItem.deleted_at.is_(None),
        )

        if is_active is not None:
            query = query.where(BillingFeeItem.is_active == is_active)
        if class_id is not None:
            query = query.where(BillingFeeItem.class_id == class_id)

        count_query = select(func.count()).select_from(query.subquery())
        total = (await db.execute(count_query)).scalar() or 0

        query = query.order_by(
            BillingFeeItem.display_order, BillingFeeItem.name
        )
        query = query.offset((page - 1) * page_size).limit(page_size)

        result = await db.execute(query)
        return list(result.scalars().all()), total

    async def get_fee_item(
        self, db: AsyncSession, fee_item_id: uuid.UUID
    ) -> BillingFeeItem:
        """Get a single fee item."""
        tenant_id = get_tenant_id()
        query = select(BillingFeeItem).where(
            BillingFeeItem.id == fee_item_id,
            BillingFeeItem.tenant_id == tenant_id,
            BillingFeeItem.deleted_at.is_(None),
        )
        result = await db.execute(query)
        item = result.scalar_one_or_none()
        if not item:
            raise NotFoundException("Fee item not found")
        return item

    async def _check_fee_fields(self, db: AsyncSession, values: dict,
                                fee_id: uuid.UUID | None = None) -> None:
        """Scope needs its target; references must be this school's; dates
        in order; a fee can't override itself or a fee that overrides it."""
        from app.models.billing import BillingFeeCategory
        from app.models.grade_level import GradeLevel
        from app.models.school_class import SchoolClass

        tenant_id = get_tenant_id()
        scope = values.get("applies_to")
        if scope == "CLASS" and not values.get("class_id"):
            raise ValidationException("Choose the class this fee is for")
        if scope == "GRADE" and not values.get("grade_level_id"):
            raise ValidationException("Choose the grade this fee is for")
        start, end = values.get("effective_from"), values.get("effective_to")
        if start and end and end < start:
            raise ValidationException("The end date must be after the start date")
        for model, key, label in (
            (SchoolClass, "class_id", "Class"),
            (GradeLevel, "grade_level_id", "Grade"),
            (BillingFeeCategory, "category_id", "Fee category"),
            (BillingFeeItem, "overrides_fee_item_id", "Fee"),
        ):
            ref = values.get(key)
            if ref is None:
                continue
            found = (await db.execute(
                select(model.id).where(
                    model.id == ref, model.tenant_id == tenant_id,
                    model.deleted_at.is_(None),
                )
            )).first()
            if found is None:
                raise ValidationException(f"{label} not found")
        over = values.get("overrides_fee_item_id")
        if over is not None and fee_id is not None:
            # Walk up from the overridden fee: we must not meet ourselves.
            seen, current = set(), over
            while current is not None and current not in seen:
                if current == fee_id:
                    raise ValidationException("A fee can't replace itself")
                seen.add(current)
                current = (await db.execute(
                    select(BillingFeeItem.overrides_fee_item_id).where(
                        BillingFeeItem.id == current, BillingFeeItem.tenant_id == tenant_id,
                    )
                )).scalar()

    async def create_fee_item(
        self, db: AsyncSession, data: FeeItemCreate
    ) -> BillingFeeItem:
        """Create a new fee."""
        tenant_id = get_tenant_id()
        values = data.model_dump()
        values["frequency"] = data.frequency.value
        values["applies_to"] = data.applies_to.value
        values["is_optional"] = bool(values.get("is_optional"))
        await self._check_fee_fields(db, values)

        item = BillingFeeItem(tenant_id=tenant_id, **values)
        db.add(item)
        await db.flush()
        await db.refresh(item)
        return item

    async def update_fee_item(
        self, db: AsyncSession, fee_item_id: uuid.UUID, data: FeeItemUpdate
    ) -> BillingFeeItem:
        """Update a fee. Invoices already issued keep the amount they were
        issued with; to change a fee from a date, end this fee
        (effective_to) and add the new amount with effective_from."""
        item = await self.get_fee_item(db, fee_item_id)

        update_data = data.model_dump(exclude_unset=True)
        if "frequency" in update_data and update_data["frequency"] is not None:
            update_data["frequency"] = update_data["frequency"].value
        if "applies_to" in update_data and update_data["applies_to"] is not None:
            update_data["applies_to"] = update_data["applies_to"].value
        if update_data.get("is_optional") is None:
            update_data.pop("is_optional", None)

        merged = {c: getattr(item, c) for c in (
            "applies_to", "class_id", "grade_level_id", "category_id",
            "effective_from", "effective_to", "overrides_fee_item_id",
        )}
        merged.update(update_data)
        await self._check_fee_fields(db, merged, fee_id=item.id)

        for key, value in update_data.items():
            setattr(item, key, value)

        await db.flush()
        await db.refresh(item)
        return item

    async def delete_fee_item(
        self, db: AsyncSession, fee_item_id: uuid.UUID
    ) -> None:
        """Soft-delete a fee item."""
        item = await self.get_fee_item(db, fee_item_id)
        item.deleted_at = datetime.now(timezone.utc)
        await db.flush()

    # =========================================================================
    # Invoice Number Generation
    # =========================================================================

    async def _allocate_invoice_numbers(self, db: AsyncSession, n: int) -> list[str]:
        """Reserve ``n`` consecutive INV-YYYY-NNNN numbers for the tenant.

        One atomic upsert on ``billing_invoice_counters``: the row lock it
        takes is held until the caller's transaction ends, so concurrent
        single creates and bulk runs queue behind each other and never get
        the same number. A missing counter row (new tenant / new year) is
        seeded from the highest existing number in the same statement, and
        GREATEST() keeps the counter ahead of any number already in the
        table (e.g. one imported by hand).
        """
        if n <= 0:
            return []
        tenant_id = get_tenant_id()
        year = date.today().year
        prefix = f"INV-{year}-"
        stmt = text(
            """
            INSERT INTO billing_invoice_counters (tenant_id, year, last_number, updated_at)
            SELECT :tenant_id, :year,
                   COALESCE(MAX(substring(invoice_number from '^INV-[0-9]{4}-([0-9]{1,9})$')::int), 0) + :n,
                   now()
            FROM billing_invoices
            WHERE tenant_id = :tenant_id AND invoice_number LIKE :prefix
            ON CONFLICT (tenant_id, year) DO UPDATE
            SET last_number = GREATEST(
                    billing_invoice_counters.last_number + :n,
                    EXCLUDED.last_number
                ),
                updated_at = now()
            RETURNING last_number
            """
        )
        last = (await db.execute(stmt, {
            "tenant_id": tenant_id, "year": year, "n": n, "prefix": f"{prefix}%",
        })).scalar_one()
        first = last - n + 1
        return [f"{prefix}{num:04d}" for num in range(first, last + 1)]

    async def _generate_invoice_number(self, db: AsyncSession) -> str:
        """Next invoice number for the tenant: INV-YYYY-NNNN."""
        return (await self._allocate_invoice_numbers(db, 1))[0]

    # =========================================================================
    # Invoices
    # =========================================================================

    async def get_invoices(
        self,
        db: AsyncSession,
        student_id: uuid.UUID | None = None,
        class_id: uuid.UUID | None = None,
        status: str | None = None,
        page: int = 1,
        page_size: int = 20,
        light: bool = False,
    ) -> tuple[list[BillingInvoice], int]:
        """List invoices with optional filters.

        ``light=True`` loads only each invoice's student (for the name),
        not items, payments or the student's own eager graph.
        """
        tenant_id = get_tenant_id()

        query = select(BillingInvoice).where(
            BillingInvoice.tenant_id == tenant_id,
            BillingInvoice.deleted_at.is_(None),
        )

        if student_id:
            query = query.where(BillingInvoice.student_id == student_id)
        if class_id:
            query = query.join(Student, BillingInvoice.student_id == Student.id).where(
                Student.class_id == class_id
            )
        if status:
            query = query.where(BillingInvoice.status == status)

        count_query = select(func.count()).select_from(query.subquery())
        total = (await db.execute(count_query)).scalar() or 0

        query = query.order_by(BillingInvoice.created_at.desc())
        query = query.offset((page - 1) * page_size).limit(page_size)
        if light:
            query = query.options(
                lazyload("*"), selectinload(BillingInvoice.student).lazyload("*"),
            )
        else:
            query = query.options(*_invoice_view_options())

        result = await db.execute(query)
        return list(result.scalars().unique().all()), total

    async def get_invoice(
        self, db: AsyncSession, invoice_id: uuid.UUID, view: bool = False,
        lock: bool = False,
    ) -> BillingInvoice:
        """Get a single invoice with items and payments.

        ``view=True`` loads only what the detail page and the API
        serializer read; other callers (PDF, email, edits) keep the
        model's default eager graph. ``lock=True`` takes the invoice row
        FOR UPDATE (held until commit) and reloads it from the database.
        """
        tenant_id = get_tenant_id()
        query = select(BillingInvoice).where(
            BillingInvoice.id == invoice_id,
            BillingInvoice.tenant_id == tenant_id,
            BillingInvoice.deleted_at.is_(None),
        )
        parent_id = _parent_viewer_id()
        if parent_id is not None:
            query = query.where(
                BillingInvoice.student_id.in_(parent_student_ids(parent_id)),
                BillingInvoice.status != InvoiceStatus.DRAFT.value,
            )
        if view:
            query = query.options(*_invoice_view_options())
        if lock:
            query = query.with_for_update(of=BillingInvoice).execution_options(
                populate_existing=True
            )
        result = await db.execute(query)
        invoice = result.scalar_one_or_none()
        if not invoice:
            raise NotFoundException("Invoice not found")
        return invoice

    async def create_invoice(
        self, db: AsyncSession, data: InvoiceCreate
    ) -> BillingInvoice:
        """Create a single invoice with line items."""
        tenant_id = get_tenant_id()
        user_id = get_current_user_id()
        # The learner and every referenced fee must belong to this school
        # (foreign keys alone don't check the tenant).
        student_ok = (await db.execute(
            select(Student.id).where(
                Student.id == data.student_id,
                Student.tenant_id == tenant_id,
                Student.deleted_at.is_(None),
            )
        )).first()
        if student_ok is None:
            raise NotFoundException("Student not found")
        fee_ids = {i.fee_item_id for i in data.items if i.fee_item_id is not None}
        if fee_ids:
            found = set((await db.execute(
                select(BillingFeeItem.id).where(
                    BillingFeeItem.id.in_(fee_ids),
                    BillingFeeItem.tenant_id == tenant_id,
                    BillingFeeItem.deleted_at.is_(None),
                )
            )).scalars().all())
            if found != fee_ids:
                raise ValidationException("One or more fees were not found")
        invoice_number = await self._generate_invoice_number(db)

        subtotal = Decimal("0.00")
        invoice_items = []
        for item_data in data.items:
            line_total = item_data.unit_amount * item_data.quantity
            subtotal += line_total
            invoice_items.append(
                BillingInvoiceItem(
                    fee_item_id=item_data.fee_item_id,
                    description=item_data.description,
                    quantity=item_data.quantity,
                    unit_amount=item_data.unit_amount,
                    total_amount=line_total,
                )
            )

        invoice = BillingInvoice(
            tenant_id=tenant_id,
            student_id=data.student_id,
            invoice_number=invoice_number,
            billing_period_start=data.billing_period_start,
            billing_period_end=data.billing_period_end,
            due_date=data.due_date,
            subtotal=subtotal,
            total_amount=subtotal,
            amount_paid=Decimal("0.00"),
            balance=subtotal,
            status=InvoiceStatus.DRAFT.value,
            notes=data.notes,
            created_by=user_id,
            items=invoice_items,
        )
        db.add(invoice)
        await db.flush()
        await db.refresh(invoice)
        return invoice

    async def update_invoice(
        self, db: AsyncSession, invoice_id: uuid.UUID, data: InvoiceUpdate
    ) -> BillingInvoice:
        """Update an invoice. Drafts can change freely; an issued invoice
        that is still open can only have its due date and note changed
        (amounts on an issued invoice change through payments and credits,
        never by editing)."""
        invoice = await self.get_invoice(db, invoice_id)
        update_data = data.model_dump(exclude_unset=True)
        if invoice.status != InvoiceStatus.DRAFT.value:
            open_statuses = (
                InvoiceStatus.SENT.value,
                InvoiceStatus.PARTIALLY_PAID.value,
                InvoiceStatus.OVERDUE.value,
            )
            if invoice.status not in open_statuses:
                raise ValidationException("A paid or cancelled invoice can't be changed")
            if set(update_data) - {"due_date", "notes"}:
                raise ValidationException(
                    "Only the due date and note can be changed once an invoice is issued"
                )

        for key, value in update_data.items():
            setattr(invoice, key, value)

        # A new due date in the future lifts the overdue status.
        if (
            invoice.status == InvoiceStatus.OVERDUE.value
            and "due_date" in update_data
            and invoice.due_date >= await self._school_today(db)
        ):
            invoice.status = (
                InvoiceStatus.PARTIALLY_PAID.value
                if invoice.amount_paid > Decimal("0.00")
                else InvoiceStatus.SENT.value
            )

        await db.flush()
        await db.refresh(invoice)
        return invoice

    async def delete_invoice(
        self, db: AsyncSession, invoice_id: uuid.UUID
    ) -> None:
        """Soft-delete a draft invoice."""
        invoice = await self.get_invoice(db, invoice_id)
        if invoice.status != InvoiceStatus.DRAFT.value:
            raise ValidationException("Only draft invoices can be deleted")
        invoice.deleted_at = datetime.now(timezone.utc)
        await db.flush()

    async def send_invoice(
        self, db: AsyncSession, invoice_id: uuid.UUID
    ) -> BillingInvoice:
        """Mark invoice as sent and notify parents."""
        invoice = await self.get_invoice(db, invoice_id)
        if invoice.status not in (InvoiceStatus.DRAFT.value, InvoiceStatus.SENT.value):
            raise ValidationException("Invoice cannot be sent in its current status")

        invoice.status = InvoiceStatus.SENT.value
        # The issue date is the first send; a resend must not move the
        # charge's date on the parent's statement.
        if invoice.sent_at is None:
            invoice.sent_at = datetime.now(timezone.utc)
        # A draft can already carry payments (they kept it a draft):
        # sending settles it as PARTIALLY_PAID / PAID from those payments.
        await self._recompute_invoice_totals(db, invoice)
        await db.flush()

        # Email and notify parents
        try:
            await self._email_parents_invoice(db, invoice)
        except Exception:
            logger.exception("Failed to email parents for invoice %s", invoice_id)
        try:
            await self._notify_parents_invoice(db, invoice)
        except Exception:
            logger.exception("Failed to notify parents for invoice %s", invoice_id)

        await db.refresh(invoice)
        return invoice

    async def cancel_invoice(
        self, db: AsyncSession, invoice_id: uuid.UUID
    ) -> BillingInvoice:
        """Cancel an invoice."""
        invoice = await self.get_invoice(db, invoice_id)
        if invoice.status == InvoiceStatus.PAID.value:
            raise ValidationException("Cannot cancel a fully paid invoice")
        if invoice.status == InvoiceStatus.CANCELLED.value:
            raise ValidationException("Invoice is already cancelled")

        invoice.status = InvoiceStatus.CANCELLED.value
        # A cancelled invoice no longer holds its billing periods: the
        # learner can be invoiced for them again.
        await db.execute(
            update(BillingInvoiceItem)
            .where(
                BillingInvoiceItem.invoice_id == invoice.id,
                BillingInvoiceItem.tenant_id == invoice.tenant_id,
            )
            .values(period_key=None)
        )
        await db.flush()
        await db.refresh(invoice)
        return invoice

    # =========================================================================
    # Batch Generation
    # =========================================================================

    async def generate_invoices(
        self, db: AsyncSession, data: GenerateInvoicesRequest,
        *, created_by: uuid.UUID | None = None,
    ) -> "GeneratedInvoices":
        """Invoice the chosen learners for the chosen fees and period.

        The fee rules (scope, grade/class versions of a fee, learner
        arrangements, optional fees, effective dates, discounts and
        bursaries, pro rata for new learners) live in ``fee_engine``. A
        learner already charged a fee for the same period is skipped, so a
        repeated run never bills twice. ``data.send`` = False keeps the
        invoices as drafts (no parent messages). ``created_by`` is for the
        automatic run (``billing_schedule``), which has no signed-in user.
        """
        from app.services import fee_engine

        tenant_id = get_tenant_id()
        user_id = created_by or get_current_user_id()
        # One invoice run per school at a time (held until commit): a second
        # run started meanwhile then sees the first run's invoices and skips
        # those learners instead of hitting the period unique index.
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
            {"k": f"billing-generate:{tenant_id}"},
        )
        tenant = await db.get(Tenant, tenant_id)
        school_type = tenant.school_type if tenant else None
        billing_settings = ((tenant.settings if tenant else None) or {}).get("billing") or {}
        prorate = bool(billing_settings.get("prorate_new_enrolments", False))

        selected_ids = set(data.fee_item_ids)
        all_fees = list((await db.execute(
            select(BillingFeeItem).where(
                BillingFeeItem.tenant_id == tenant_id,
                BillingFeeItem.deleted_at.is_(None),
                BillingFeeItem.is_active.is_(True),
            ).options(lazyload("*"))
        )).scalars().all())
        by_id = {f.id: f for f in all_fees}
        # The chosen fees plus their grade/class versions (which replace
        # them for the learners they match).
        selected_roots = {fee_engine._root(by_id[i], by_id) for i in selected_ids if i in by_id}
        fees = [f for f in all_fees if fee_engine._root(f, by_id) in selected_roots]
        if not fees:
            raise ValidationException("No valid fee items selected")

        period = await self._billing_period(db, tenant, data)

        students = list((await db.execute(
            select(Student).where(
                Student.id.in_(data.student_ids),
                Student.tenant_id == tenant_id,
                # Leavers keep old balances but get no new invoices.
                Student.is_active.is_(True),
                Student.deleted_at.is_(None),
            ).options(lazyload("*"), selectinload(Student.school_class).lazyload("*"))
        )).scalars().all())
        students_by_id = {s.id: s for s in students}
        ordered = [students_by_id[i] for i in data.student_ids if i in students_by_id]

        assignments = await self._assignments_for(db, [s.id for s in ordered])
        adjustments = await self._active_adjustments(db)
        positions = await self._sibling_positions(db, [s.id for s in ordered]) \
            if any(a.kind == "SIBLING" for a in adjustments) else {}
        already = await self._billed_periods(db, [s.id for s in ordered])

        status = InvoiceStatus.SENT.value if data.send else InvoiceStatus.DRAFT.value
        now = datetime.now(timezone.utc)
        invoices = GeneratedInvoices()
        for student in ordered:
            learner = fee_engine.Learner(
                id=student.id,
                class_id=student.class_id,
                grade_level_id=student.school_class.grade_level_id if student.school_class else None,
                residence=student.effective_residence(school_type),
                enrollment_date=student.enrollment_date,
                sibling_position=positions.get(student.id, 1),
            )
            charges = fee_engine.charges_for(
                learner, fees, period,
                assignments=assignments.get(student.id, {}),
                adjustments=adjustments, prorate=prorate,
            )
            lines: list[BillingInvoiceItem] = []
            for charge in charges:
                if (student.id, charge.fee_item_id, charge.period_key) in already:
                    invoices.skipped_duplicates += 1
                    continue
                for c in (charge, *charge.adjustments):
                    lines.append(BillingInvoiceItem(
                        tenant_id=tenant_id, student_id=student.id,
                        fee_item_id=c.fee_item_id, description=c.description,
                        quantity=1, unit_amount=c.amount, total_amount=c.amount,
                        line_type=c.line_type,
                        period_key=c.period_key if c.line_type == "FEE" else None,
                        adjustment_id=c.adjustment_id,
                    ))
            if not any(line.line_type == "FEE" for line in lines):
                continue  # nothing new to charge this learner
            total = sum((line.total_amount for line in lines), Decimal("0.00"))
            invoices.append(BillingInvoice(
                tenant_id=tenant_id,
                student_id=student.id,
                invoice_number="",  # assigned from the counter below
                billing_period_start=data.billing_period_start,
                billing_period_end=data.billing_period_end,
                due_date=data.due_date,
                subtotal=total,
                total_amount=total,
                amount_paid=Decimal("0.00"),
                balance=total,
                status=status,
                sent_at=now if data.send else None,
                created_by=user_id,
                items=lines,
                # Already loaded: lets callers read invoice.student without
                # a per-invoice reload after the flush.
                student=student,
            ))

        # Reserve the numbers before the invoices join the session, so the
        # counter query's autoflush can't flush blank-numbered rows.
        numbers = await self._allocate_invoice_numbers(db, len(invoices))
        for inv, number in zip(invoices, numbers):
            inv.invoice_number = number
        db.add_all(invoices)
        await db.flush()

        if not data.send:
            return invoices

        # Tell parents: in-app rows in one insert, email + WhatsApp as
        # notification outbox rows sent after commit (the caller commits,
        # then calls notification_outbox_service.kick_pending). Students
        # with no parent registered get the invoice but no notification;
        # counted so the admin can invite their parents.
        try:
            async with db.begin_nested():
                students_without_parents = await self._queue_generated_invoice_notices(
                    db, list(invoices), tenant,
                )
        except Exception:
            logger.exception("Invoices generated but parent notifications were not queued")
            from app.services import notification_outbox_service as outbox

            outbox.forget_pending(db)
            students_without_parents = 0

        invoices.students_without_parents = students_without_parents
        # Older callers read the count off the first invoice.
        if invoices and students_without_parents:
            invoices[0]._students_without_parents = students_without_parents  # type: ignore[attr-defined]
        return invoices

    async def preview_charges(self, db: AsyncSession, student_id: uuid.UUID, on: date) -> list:
        """What this learner would be charged for a period starting ``on``,
        from every fee in use, with the same rules as invoice generation.
        Read-only: nothing is saved."""
        from types import SimpleNamespace

        from app.services import fee_engine

        tenant_id = get_tenant_id()
        tenant = await db.get(Tenant, tenant_id)
        student = (await db.execute(
            select(Student).where(
                Student.id == student_id, Student.tenant_id == tenant_id,
                Student.deleted_at.is_(None),
            ).options(lazyload("*"), selectinload(Student.school_class).lazyload("*"))
        )).scalar_one_or_none()
        if student is None:
            raise NotFoundException("Student not found")
        fees = list((await db.execute(
            select(BillingFeeItem).where(
                BillingFeeItem.tenant_id == tenant_id,
                BillingFeeItem.deleted_at.is_(None),
                BillingFeeItem.is_active.is_(True),
            ).options(lazyload("*"))
        )).scalars().all())
        adjustments = await self._active_adjustments(db)
        positions = await self._sibling_positions(db, [student.id])             if any(a.kind == "SIBLING" for a in adjustments) else {}
        period = await self._billing_period(
            db, tenant, SimpleNamespace(billing_period_start=on, billing_period_end=None, due_date=on),
        )
        learner = fee_engine.Learner(
            id=student.id,
            class_id=student.class_id,
            grade_level_id=student.school_class.grade_level_id if student.school_class else None,
            residence=student.effective_residence(tenant.school_type if tenant else None),
            enrollment_date=student.enrollment_date,
            sibling_position=positions.get(student.id, 1),
        )
        assignments = await self._assignments_for(db, [student.id])
        return fee_engine.charges_for(
            learner, fees, period, assignments=assignments.get(student.id, {}),
            adjustments=adjustments,
        )

    async def _billing_period(self, db: AsyncSession, tenant, data) -> "fee_engine.Period":
        """The period being billed, with its school term (country calendar)
        for term-pinned fees and "Term N YYYY" labels."""
        from app.services import calendar_service, fee_engine

        start = data.billing_period_start or data.billing_period_end or data.due_date
        country_code = str(
            ((tenant.settings if tenant else None) or {}).get("country") or "ZA"
        ).upper()
        term = None
        try:
            term = await calendar_service.get_term_for_date(db, country_code, start)
        except Exception:
            logger.exception("Could not resolve term for %s on %s", country_code, start)
        return fee_engine.Period(
            start=start,
            end=data.billing_period_end,
            term_number=term.number if term else None,
            term_label=f"{term.name} {term.start.year}" if term else None,
            term_year=term.start.year if term else None,
        )

    async def _assignments_for(self, db: AsyncSession, student_ids) -> dict:
        """{student_id: {fee_item_id: assignment}} for live assignments."""
        from app.models.billing import BillingFeeAssignment

        if not student_ids:
            return {}
        rows = (await db.execute(
            select(BillingFeeAssignment).where(
                BillingFeeAssignment.tenant_id == get_tenant_id(),
                BillingFeeAssignment.student_id.in_(student_ids),
                BillingFeeAssignment.deleted_at.is_(None),
            )
        )).scalars().all()
        out: dict = {}
        for a in rows:
            out.setdefault(a.student_id, {})[a.fee_item_id] = a
        return out

    async def _active_adjustments(self, db: AsyncSession) -> list:
        from app.models.billing import BillingFeeAdjustment

        return list((await db.execute(
            select(BillingFeeAdjustment).where(
                BillingFeeAdjustment.tenant_id == get_tenant_id(),
                BillingFeeAdjustment.deleted_at.is_(None),
                BillingFeeAdjustment.is_active.is_(True),
            )
        )).scalars().all())

    async def _billed_periods(self, db: AsyncSession, student_ids) -> set:
        """(student, fee, period) already charged on a live invoice."""
        if not student_ids:
            return set()
        rows = (await db.execute(
            select(
                BillingInvoiceItem.student_id,
                BillingInvoiceItem.fee_item_id,
                BillingInvoiceItem.period_key,
            ).where(
                BillingInvoiceItem.tenant_id == get_tenant_id(),
                BillingInvoiceItem.student_id.in_(student_ids),
                BillingInvoiceItem.period_key.is_not(None),
                BillingInvoiceItem.line_type == "FEE",
            )
        )).all()
        return {(r.student_id, r.fee_item_id, r.period_key) for r in rows}

    async def _sibling_positions(self, db: AsyncSession, student_ids) -> dict:
        """Birth order of each learner among the active children who share a
        parent with them at this school (oldest = 1)."""
        from app.services import fee_engine

        tenant_id = get_tenant_id()
        links = (await db.execute(
            select(ParentStudent.parent_id, ParentStudent.student_id)
            .join(Student, Student.id == ParentStudent.student_id)
            .where(
                Student.tenant_id == tenant_id,
                Student.is_active.is_(True),
                Student.deleted_at.is_(None),
            )
        )).all()
        # Families = connected groups of children through shared parents.
        parent_children: dict = {}
        for parent_id, sid in links:
            parent_children.setdefault(parent_id, set()).add(sid)
        group: dict = {}
        for kids in parent_children.values():
            merged = set(kids)
            for k in kids:
                merged |= group.get(k, set())
            for k in merged:
                group[k] = merged
        wanted = set()
        for sid in student_ids:
            wanted |= group.get(sid, {sid})
        rows = (await db.execute(
            select(Student).where(Student.id.in_(wanted), Student.tenant_id == tenant_id)
            .options(lazyload("*"))
        )).scalars().all()
        by_id = {s.id: s for s in rows}
        families = []
        seen = set()
        for sid in student_ids:
            fam = group.get(sid, {sid})
            key = frozenset(fam)
            if key in seen:
                continue
            seen.add(key)
            families.append([by_id[i] for i in fam if i in by_id])
        return fee_engine.sibling_positions(families)

    # =========================================================================
    # Payments
    # =========================================================================

    async def get_payments(
        self,
        db: AsyncSession,
        student_id: uuid.UUID | None = None,
        invoice_id: uuid.UUID | None = None,
        page: int = 1,
        page_size: int = 20,
        light: bool = False,
    ) -> tuple[list[BillingPayment], int]:
        """List payments.

        ``light=True`` loads only each payment's student and invoice row.
        """
        tenant_id = get_tenant_id()

        query = select(BillingPayment).where(
            BillingPayment.tenant_id == tenant_id,
            BillingPayment.deleted_at.is_(None),
        )

        if student_id:
            query = query.where(BillingPayment.student_id == student_id)
        if invoice_id:
            query = query.where(BillingPayment.invoice_id == invoice_id)

        count_query = select(func.count()).select_from(query.subquery())
        total = (await db.execute(count_query)).scalar() or 0

        query = query.order_by(BillingPayment.created_at.desc())
        query = query.offset((page - 1) * page_size).limit(page_size)
        if light:
            query = query.options(
                lazyload("*"),
                selectinload(BillingPayment.student).lazyload("*"),
                selectinload(BillingPayment.invoice).lazyload("*"),
            )
        else:
            query = query.options(*_payment_view_options())

        result = await db.execute(query)
        return list(result.scalars().all()), total

    async def record_payment(
        self, db: AsyncSession, data: PaymentCreate
    ) -> BillingPayment:
        """Record a payment and update invoice balances.

        Concurrency-safe: the invoice row is locked (FOR UPDATE) before the
        balance check, so two payments on one invoice run one after the
        other, and amount_paid / balance are recomputed from the live
        payment rows. ``data.idempotency_key`` (client-generated) makes a
        retry or double-click return the original payment; a reference
        number already booked on a live payment is a 409.
        """
        tenant_id = get_tenant_id()
        user_id = get_current_user_id()
        reference = (data.reference_number or "").strip() or None

        invoice = await self.get_invoice(db, data.invoice_id, lock=True)

        # Checked after taking the lock, so a concurrent twin with the same
        # key has committed (or rolled back) by the time we look.
        if data.idempotency_key is not None:
            original = await self._payment_by_idempotency_key(db, data.idempotency_key)
            if original is not None:
                return await self._replayed_payment(db, original, data)

        if invoice.status in (
            InvoiceStatus.PAID.value,
            InvoiceStatus.CANCELLED.value,
        ):
            raise ValidationException(
                f"Cannot record payment on a {invoice.status} invoice"
            )

        paid_so_far = await self._live_payments_total(db, invoice.id)
        balance = invoice.total_amount - paid_so_far
        if data.amount > balance:
            raise ValidationException(
                f"Payment amount ({data.amount}) exceeds invoice balance ({balance})"
            )

        if reference is not None:
            await self._ensure_reference_free(db, reference)

        # Decided before the payment lands: clearing the last balance can
        # end a leaver's parent's access, and they still get this receipt.
        recipients = await self._get_parent_ids_for_student(db, invoice.student_id)

        payment = BillingPayment(
            tenant_id=tenant_id,
            invoice_id=invoice.id,
            student_id=invoice.student_id,
            amount=data.amount,
            payment_method=data.payment_method.value,
            reference_number=reference,
            payment_date=data.payment_date,
            notes=data.notes,
            idempotency_key=data.idempotency_key,
            recorded_by=user_id,
        )
        try:
            async with db.begin_nested():
                db.add(payment)
                await db.flush()
        except IntegrityError as exc:
            # Lost a race with a payment on another invoice (the invoice
            # lock only serialises payments on the same invoice).
            constraint = str(getattr(exc, "orig", exc))
            if data.idempotency_key is not None and "idempotency_key" in constraint:
                original = await self._payment_by_idempotency_key(db, data.idempotency_key)
                if original is not None:
                    return await self._replayed_payment(db, original, data)
            if reference is not None and "reference" in constraint:
                raise ConflictException(
                    f"A payment with reference '{reference}' is already recorded."
                )
            raise

        await self._recompute_invoice_totals(db, invoice)
        await db.flush()

        # Notify parents
        try:
            await self._notify_parents_payment(db, payment, invoice, recipients)
        except Exception:
            logger.exception("Failed to notify parents for payment on invoice %s", invoice.id)

        # Auto-link to the accounting module (single-entry INCOME transaction)
        # so the P&L picks it up. Best-effort — never block the payment.
        # The result is stashed on the payment as a transient attribute so
        # the API layer can surface it in the success message ("Payment
        # recorded. Income posted to Accounting.") — the school admin gets
        # explicit confirmation rather than wondering if the post happened.
        accounting_tx_created = False
        try:
            from app.services.accounting_service import get_accounting_service
            # Savepoint: a database error in the posting must not poison the
            # payment's own transaction.
            async with db.begin_nested():
                tx = await get_accounting_service().link_billing_payment(db, payment)
            accounting_tx_created = tx is not None
        except Exception:
            logger.exception("Failed to auto-link payment %s to accounting", payment.id)

        await db.refresh(payment)
        # Stash the flag AFTER refresh — refresh wipes non-ORM attributes
        payment.accounting_linked = accounting_tx_created  # type: ignore[attr-defined]
        return payment

    async def bulk_import_payments(
        self, db: AsyncSession, rows: list[dict],
    ) -> dict:
        """Apply a parsed bulk-payment template row-by-row.

        Each row is applied as its own payment (BillingPayment +
        accounting auto-link). Failures are captured per-row so the
        admin sees exactly which rows succeeded, which failed, and why
        — instead of a half-complete batch rolling back opaquely.

        Returns {total, success, failed, errors[]} — same shape the
        existing CSV import jobs use so the UI can render it with the
        same table.
        """
        from app.schemas.billing import PaymentCreate
        from app.models.billing import PaymentMethod

        tenant_id = get_tenant_id()
        success = 0
        failed = 0
        errors: list[dict] = []

        for row in rows:
            row_num = row.get("_row_number", 0)

            # Resolve the invoice — explicit invoice_number wins; if blank,
            # use the student_id's oldest unpaid invoice (OVERDUE > SENT >
            # PARTIALLY_PAID, oldest first).
            invoice: BillingInvoice | None = None
            inv_num = (row.get("invoice_number") or "").strip()
            if inv_num:
                q = select(BillingInvoice).where(
                    BillingInvoice.tenant_id == tenant_id,
                    BillingInvoice.invoice_number == inv_num,
                    BillingInvoice.deleted_at.is_(None),
                )
                invoice = (await db.execute(q)).scalar_one_or_none()
                if not invoice:
                    errors.append({
                        "row": row_num, "field": "invoice_number",
                        "value": inv_num,
                        "message": f"No invoice '{inv_num}' found on this school.",
                    })
                    failed += 1
                    continue
            else:
                student_id_str = (row.get("student_id") or "").strip()
                if not student_id_str:
                    errors.append({
                        "row": row_num, "field": "student_id",
                        "value": "",
                        "message": "Row has no invoice_number and no student_id.",
                    })
                    failed += 1
                    continue
                try:
                    student_uuid = uuid.UUID(student_id_str)
                except ValueError:
                    errors.append({
                        "row": row_num, "field": "student_id",
                        "value": student_id_str,
                        "message": "student_id is not a valid UUID.",
                    })
                    failed += 1
                    continue
                q = select(BillingInvoice).where(
                    BillingInvoice.tenant_id == tenant_id,
                    BillingInvoice.student_id == student_uuid,
                    BillingInvoice.deleted_at.is_(None),
                    BillingInvoice.status.in_([
                        InvoiceStatus.SENT.value,
                        InvoiceStatus.PARTIALLY_PAID.value,
                        InvoiceStatus.OVERDUE.value,
                    ]),
                ).order_by(BillingInvoice.due_date.asc(), BillingInvoice.created_at.asc())
                invoice = (await db.execute(q)).scalars().first()
                if not invoice:
                    errors.append({
                        "row": row_num, "field": "invoice_number",
                        "value": "",
                        "message": "No open invoice for this student.",
                    })
                    failed += 1
                    continue

            # Amount
            amount = row.get("amount")
            if amount is None:
                errors.append({
                    "row": row_num, "field": "amount",
                    "value": "",
                    "message": "Amount is missing or not a number.",
                })
                failed += 1
                continue
            try:
                amt = Decimal(str(amount))
            except Exception:
                errors.append({
                    "row": row_num, "field": "amount",
                    "value": str(amount),
                    "message": "Amount could not be parsed.",
                })
                failed += 1
                continue
            if amt <= 0:
                errors.append({
                    "row": row_num, "field": "amount",
                    "value": str(amount),
                    "message": "Amount must be greater than zero.",
                })
                failed += 1
                continue

            # Payment method
            method_raw = (row.get("payment_method") or "BANK_TRANSFER").strip().upper()
            try:
                method = PaymentMethod(method_raw)
            except ValueError:
                errors.append({
                    "row": row_num, "field": "payment_method",
                    "value": method_raw,
                    "message": f"Not a valid payment method: {method_raw}.",
                })
                failed += 1
                continue

            # Payment date
            date_raw = (row.get("payment_date") or "").strip()
            if not date_raw:
                errors.append({
                    "row": row_num, "field": "payment_date",
                    "value": "",
                    "message": "Payment date is required (YYYY-MM-DD).",
                })
                failed += 1
                continue
            try:
                from datetime import date as _date
                pay_date = _date.fromisoformat(date_raw)
            except ValueError:
                errors.append({
                    "row": row_num, "field": "payment_date",
                    "value": date_raw,
                    "message": "Date must be YYYY-MM-DD.",
                })
                failed += 1
                continue

            # Apply the payment the same way the UI flow does — this
            # updates invoice balance + creates the accounting entry.
            try:
                payload = PaymentCreate(
                    invoice_id=invoice.id,
                    amount=amt,
                    payment_method=method,
                    reference_number=(row.get("reference_number") or "").strip() or None,
                    payment_date=pay_date,
                    notes=(row.get("notes") or "").strip() or None,
                )
                await self.record_payment(db, payload)
                success += 1
            except ValidationException as exc:
                errors.append({
                    "row": row_num, "field": "amount",
                    "value": str(amt),
                    "message": str(exc.errors if hasattr(exc, "errors") else exc),
                })
                failed += 1
            except Exception as exc:
                logger.exception("Bulk payment row %s failed", row_num)
                errors.append({
                    "row": row_num, "field": "general",
                    "value": "", "message": str(exc),
                })
                failed += 1

        return {
            "total": len(rows),
            "success": success,
            "failed": failed,
            "errors": errors,
        }

    async def delete_payment(
        self, db: AsyncSession, payment_id: uuid.UUID
    ) -> None:
        """Delete a payment and recalculate invoice balance."""
        tenant_id = get_tenant_id()

        query = select(BillingPayment).where(
            BillingPayment.id == payment_id,
            BillingPayment.tenant_id == tenant_id,
            BillingPayment.deleted_at.is_(None),
        )
        result = await db.execute(query)
        payment = result.scalar_one_or_none()
        if not payment:
            raise NotFoundException("Payment not found")

        # Same lock as record_payment, so a delete and a new payment on one
        # invoice can't interleave their balance updates.
        invoice = await self.get_invoice(db, payment.invoice_id, lock=True)
        await db.refresh(payment, ["deleted_at"])
        if payment.deleted_at is not None:  # deleted by a concurrent request
            raise NotFoundException("Payment not found")

        # Soft-delete the payment
        payment.deleted_at = datetime.now(timezone.utc)

        # The auto-linked income goes with its source payment (it can't be
        # deleted from Accounting directly).
        from app.models.accounting import AccountingTransaction
        await db.execute(
            update(AccountingTransaction)
            .where(
                AccountingTransaction.tenant_id == tenant_id,
                AccountingTransaction.billing_payment_id == payment.id,
                AccountingTransaction.deleted_at.is_(None),
            )
            .values(deleted_at=datetime.now(timezone.utc))
        )

        await db.flush()
        await self._recompute_invoice_totals(db, invoice)
        await db.flush()

    # -------------------------------------------------------------------------
    # Payment integrity helpers
    # -------------------------------------------------------------------------

    async def _live_payments_total(self, db: AsyncSession, invoice_id: uuid.UUID) -> Decimal:
        """Sum of the invoice's non-deleted payments (the source of truth)."""
        total = (await db.execute(
            select(func.coalesce(func.sum(BillingPayment.amount), 0)).where(
                BillingPayment.tenant_id == get_tenant_id(),
                BillingPayment.invoice_id == invoice_id,
                BillingPayment.deleted_at.is_(None),
            )
        )).scalar()
        return Decimal(total or 0)

    async def _recompute_invoice_totals(self, db: AsyncSession, invoice: BillingInvoice) -> None:
        """Set amount_paid / balance / status from the live payment rows.

        A DRAFT stays a draft (a payment must not publish it to parents;
        ``send_invoice`` settles its status) and a CANCELLED invoice stays
        cancelled (deleting one of its payments must not revive it)."""
        paid = await self._live_payments_total(db, invoice.id)
        invoice.amount_paid = paid
        balance = invoice.total_amount - paid
        if invoice.status in (InvoiceStatus.DRAFT.value, InvoiceStatus.CANCELLED.value):
            invoice.balance = max(balance, Decimal("0.00"))
            return
        if balance <= Decimal("0.00"):
            invoice.balance = Decimal("0.00")
            invoice.status = InvoiceStatus.PAID.value
        elif paid > Decimal("0.00"):
            invoice.balance = balance
            # An overdue invoice stays overdue after a part-payment: flipping
            # it to part-paid made the nightly check re-mark it overdue and
            # send the parent the overdue notice again.
            if invoice.status != InvoiceStatus.OVERDUE.value:
                invoice.status = InvoiceStatus.PARTIALLY_PAID.value
        else:
            invoice.balance = balance
            if invoice.status in (InvoiceStatus.PAID.value, InvoiceStatus.PARTIALLY_PAID.value):
                invoice.status = InvoiceStatus.SENT.value

    async def _payment_by_idempotency_key(
        self, db: AsyncSession, key: uuid.UUID,
    ) -> BillingPayment | None:
        return (await db.execute(
            select(BillingPayment)
            .where(
                BillingPayment.tenant_id == get_tenant_id(),
                BillingPayment.idempotency_key == key,
            )
            .execution_options(populate_existing=True)
        )).scalar_one_or_none()

    async def _replayed_payment(
        self, db: AsyncSession, original: BillingPayment, data: PaymentCreate,
    ) -> BillingPayment:
        """A retry of an already-recorded payment: hand back the original.
        The same key on a different invoice or amount is a client bug."""
        if original.invoice_id != data.invoice_id or original.amount != data.amount:
            raise ConflictException(
                "This idempotency key was already used for a different payment."
            )
        from app.models.accounting import AccountingTransaction
        linked = (await db.execute(
            select(AccountingTransaction.id).where(
                AccountingTransaction.tenant_id == get_tenant_id(),
                AccountingTransaction.billing_payment_id == original.id,
            )
        )).first() is not None
        logger.info("Payment %s replayed by idempotency key", original.id)
        original.accounting_linked = linked  # type: ignore[attr-defined]
        original.replayed = True  # type: ignore[attr-defined]
        return original

    async def _ensure_reference_free(self, db: AsyncSession, reference: str) -> None:
        """409 when a live payment on this school already has the reference."""
        clash = (await db.execute(
            select(BillingPayment.id, BillingInvoice.invoice_number)
            .join(BillingInvoice, BillingInvoice.id == BillingPayment.invoice_id)
            .where(
                BillingPayment.tenant_id == get_tenant_id(),
                BillingPayment.reference_number == reference,
                BillingPayment.deleted_at.is_(None),
            )
            .limit(1)
        )).first()
        if clash is not None:
            raise ConflictException(
                f"A payment with reference '{reference}' is already recorded "
                f"(invoice {clash.invoice_number})."
            )

    # =========================================================================
    # Statement
    # =========================================================================

    async def get_student_statement(
        self, db: AsyncSession, student_id: uuid.UUID
    ) -> StudentStatement:
        """Build a chronological statement for a student."""
        hide_drafts = await _ensure_parent_owns_student(db, student_id)
        statements = await self._build_statements(db, [student_id], hide_drafts)
        if student_id not in statements:
            raise NotFoundException("Student not found")
        return statements[student_id]

    async def get_student_statements(
        self, db: AsyncSession, student_ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, StudentStatement]:
        """Statements for several students in three queries. A parent
        viewer only gets their own children (others are left out) and
        never sees drafts."""
        parent_id = _parent_viewer_id()
        if parent_id is not None:
            owned = set((await db.execute(
                parent_student_ids(parent_id).where(ParentStudent.student_id.in_(student_ids))
            )).scalars().all())
            student_ids = [sid for sid in student_ids if sid in owned]
        return await self._build_statements(db, student_ids, parent_id is not None)

    async def _build_statements(
        self, db: AsyncSession, student_ids: list[uuid.UUID], hide_drafts: bool,
    ) -> dict[uuid.UUID, StudentStatement]:
        """Statements from the ledger rows (``_ledger_source``): the same
        rows, read in one statement, that ``_balances_for`` sums, so a
        statement's closing balance always equals the balance."""
        tenant_id = get_tenant_id()
        if not student_ids:
            return {}
        students = (await db.execute(
            select(Student).where(
                Student.id.in_(student_ids),
                Student.tenant_id == tenant_id,
                Student.deleted_at.is_(None),
            ).options(lazyload("*"))
        )).scalars().all()

        src = _ledger_source(tenant_id, student_ids, hide_drafts)
        rows = (await db.execute(
            select(src).order_by(src.c.kind, src.c.issued_at, src.c.payment_date, src.c.entry_id)
        )).all()
        invoices = [
            SimpleNamespace(id=r.entry_id, student_id=r.student_id, invoice_number=r.number,
                            total_amount=r.amount, sent_at=r.issued_at, created_at=None,
                            due_date=r.due_date)
            for r in rows if r.kind == _CHARGE
        ]
        payments = [
            SimpleNamespace(id=r.entry_id, student_id=r.student_id, invoice_id=r.invoice_id,
                            amount=r.amount, payment_date=r.payment_date,
                            payment_method=r.method, reference_number=r.reference)
            for r in rows if r.kind == _PAYMENT
        ]

        tz = _statement_tz(await db.get(Tenant, tenant_id))
        out: dict[uuid.UUID, StudentStatement] = {}
        for student in students:
            entries = _statement_rows(
                [i for i in invoices if i.student_id == student.id],
                [p for p in payments if p.student_id == student.id],
                tz,
            )
            total_invoiced = sum((e.debit for e in entries), Decimal("0.00"))
            total_paid = sum((e.credit for e in entries), Decimal("0.00"))
            out[student.id] = StudentStatement(
                student_id=student.id,
                student_name=f"{student.first_name} {student.last_name}",
                entries=entries,
                total_invoiced=total_invoiced,
                total_paid=total_paid,
                balance=total_invoiced - total_paid,
            )
        return out

    # =========================================================================
    # Balances: the one balance function
    # =========================================================================

    async def _balances_for(
        self, db: AsyncSession, student_ids: list[uuid.UUID], *, hide_drafts: bool,
        tenant_id: uuid.UUID | None = None,
    ) -> dict[uuid.UUID, StudentBalance]:
        """The single balance query (design 10.8): per student, the
        ledger rows a statement lists (``_ledger_source``) summed as
        charges minus payments, in ONE SQL statement, so a concurrent
        payment is counted entirely or not at all. ``hide_drafts``
        applies the parent visibility rule. Authorisation is the
        caller's job. A student with no rows gets a zero balance and
        ``has_activity=False``."""
        tenant_id = tenant_id or get_tenant_id()
        out = {sid: StudentBalance.empty(sid) for sid in student_ids}
        if not student_ids:
            return out
        src = _ledger_source(tenant_id, student_ids, hide_drafts)
        charge = src.c.kind == _CHARGE
        q = select(
            src.c.student_id,
            func.coalesce(func.sum(case((charge, src.c.amount), else_=0)), 0),
            func.coalesce(func.sum(case((charge, 0), else_=src.c.amount)), 0),
            func.count().filter(and_(charge, src.c.status == InvoiceStatus.OVERDUE.value)),
            func.count().filter(charge),
            func.count().filter(src.c.kind == _PAYMENT),
        ).group_by(src.c.student_id)
        for sid, invoiced, paid, overdue, n_inv, n_pay in (await db.execute(q)).all():
            invoiced = Decimal(str(invoiced or 0))
            paid = Decimal(str(paid or 0))
            out[sid] = StudentBalance(
                student_id=sid, total_invoiced=invoiced, total_paid=paid,
                balance=invoiced - paid, overdue_count=int(overdue or 0),
                invoice_count=int(n_inv or 0), payment_count=int(n_pay or 0),
            )
        return out

    async def get_student_balance(
        self, db: AsyncSession, student_id: uuid.UUID
    ) -> dict:
        """Current balance for a student (``_balances_for``). A parent
        viewer must own the child and never counts drafts; teachers get
        not-found."""
        hide_drafts = await _ensure_parent_owns_student(db, student_id)
        bal = (await self._balances_for(db, [student_id], hide_drafts=hide_drafts))[student_id]
        return {
            "student_id": student_id,
            "total_invoiced": bal.total_invoiced,
            "total_paid": bal.total_paid,
            "balance": bal.balance,
            "overdue_count": bal.overdue_count,
            "invoice_count": bal.invoice_count,
            "payment_count": bal.payment_count,
        }

    async def get_children_balances(
        self, db: AsyncSession, parent_id: uuid.UUID
    ) -> list[ChildBalance]:
        """Balances for all children of a parent (``_balances_for``),
        authorised as ``get_student_balance``: a parent viewer must own
        each child and never counts drafts; teachers get not-found."""
        tenant_id = get_tenant_id()
        viewer = _parent_viewer_id()

        children_q = (
            select(Student)
            .join(ParentStudent, ParentStudent.student_id == Student.id)
            .where(
                ParentStudent.parent_id == parent_id,
                Student.tenant_id == tenant_id,
                Student.deleted_at.is_(None),
            )
        )
        children = list(
            (await db.execute(children_q.options(lazyload("*")))).scalars().unique().all()
        )
        if not children:
            return []
        if viewer is not None and viewer != parent_id:
            for child in children:
                await _ensure_parent_owns_student(db, child.id)

        balances = await self._balances_for(
            db, [c.id for c in children], hide_drafts=viewer is not None,
        )
        out = []
        for child in children:
            bal = balances[child.id]
            out.append(ChildBalance(
                student_id=child.id,
                student_name=f"{child.first_name} {child.last_name}",
                total_invoiced=bal.total_invoiced,
                total_paid=bal.total_paid,
                balance=bal.balance,
                overdue_count=bal.overdue_count,
                invoice_count=bal.invoice_count,
                payment_count=bal.payment_count,
            ))
        return out

    async def get_family_balance(
        self, db: AsyncSession, parent_id: uuid.UUID,
        student_ids: list[uuid.UUID] | None = None,
    ) -> FamilyBalance:
        """All of a parent's children at this school together (design
        10.5): each child's balance from ``get_children_balances`` (same
        rules, same authorisation) and the family figures summed here,
        so no other layer adds money up. ``student_ids`` narrows to those
        children (the WhatsApp turn's live links).

        ``total_to_pay`` sums the children who owe (the parent portal's
        "Family total to pay"); ``net_balance`` also nets off children in
        credit (negative: the family is in credit overall)."""
        children = await self.get_children_balances(db, parent_id)
        if student_ids is not None:
            wanted = set(student_ids)
            children = [c for c in children if c.student_id in wanted]
        zero = Decimal("0.00")
        return FamilyBalance(
            parent_id=parent_id,
            children=children,
            net_balance=sum((c.balance for c in children), zero),
            total_to_pay=sum((c.balance for c in children if c.balance > 0), zero),
            total_in_credit=sum((-c.balance for c in children if c.balance < 0), zero),
            owing_children=sum(1 for c in children if c.balance > 0),
            overdue_count=sum(c.overdue_count for c in children),
            has_activity=any(c.invoice_count or c.payment_count for c in children),
        )

    # =========================================================================
    # Summary
    # =========================================================================

    async def get_billing_summary(self, db: AsyncSession) -> BillingSummary:
        """Get billing dashboard summary stats."""
        tenant_id = get_tenant_id()

        base_filter = and_(
            BillingInvoice.tenant_id == tenant_id,
            BillingInvoice.deleted_at.is_(None),
            # Billed = issued invoices: drafts aren't billed yet, cancelled
            # ones are no longer owed.
            BillingInvoice.status.notin_(
                (InvoiceStatus.CANCELLED.value, InvoiceStatus.DRAFT.value)
            ),
        )

        total_invoiced = Decimal(
            str(
                (
                    await db.execute(
                        select(func.coalesce(func.sum(BillingInvoice.total_amount), 0)).where(base_filter)
                    )
                ).scalar()
                or 0
            )
        )

        total_collected = Decimal(
            str(
                (
                    await db.execute(
                        select(func.coalesce(func.sum(BillingPayment.amount), 0))
                        .join(BillingInvoice, BillingInvoice.id == BillingPayment.invoice_id)
                        .where(
                            BillingPayment.tenant_id == tenant_id,
                            BillingPayment.deleted_at.is_(None),
                            base_filter,
                        )
                    )
                ).scalar()
                or 0
            )
        )

        outstanding_q = select(
            func.coalesce(func.sum(BillingInvoice.balance), 0)
        ).where(
            base_filter,
            BillingInvoice.status.in_([
                InvoiceStatus.SENT.value,
                InvoiceStatus.PARTIALLY_PAID.value,
                InvoiceStatus.OVERDUE.value,
            ]),
        )
        total_outstanding = Decimal(str((await db.execute(outstanding_q)).scalar() or 0))

        overdue_q = select(
            func.coalesce(func.sum(BillingInvoice.balance), 0)
        ).where(
            base_filter,
            BillingInvoice.status == InvoiceStatus.OVERDUE.value,
        )
        total_overdue = Decimal(str((await db.execute(overdue_q)).scalar() or 0))

        invoice_count = (
            await db.execute(
                select(func.count()).select_from(
                    select(BillingInvoice).where(base_filter).subquery()
                )
            )
        ).scalar() or 0

        overdue_count = (
            await db.execute(
                select(func.count()).select_from(
                    select(BillingInvoice)
                    .where(base_filter, BillingInvoice.status == InvoiceStatus.OVERDUE.value)
                    .subquery()
                )
            )
        ).scalar() or 0

        payment_count = (
            await db.execute(
                select(func.count()).select_from(
                    select(BillingPayment.id)
                    .join(BillingInvoice, BillingInvoice.id == BillingPayment.invoice_id)
                    .where(
                        BillingPayment.tenant_id == tenant_id,
                        BillingPayment.deleted_at.is_(None),
                        base_filter,
                    )
                    .subquery()
                )
            )
        ).scalar() or 0

        return BillingSummary(
            total_invoiced=total_invoiced,
            total_collected=total_collected,
            total_outstanding=total_outstanding,
            total_overdue=total_overdue,
            invoice_count=invoice_count,
            overdue_count=overdue_count,
            payment_count=payment_count,
        )

    # =========================================================================
    # Arrears / Ageing Report
    # =========================================================================

    async def get_arrears_report(
        self,
        db: AsyncSession,
        class_id: uuid.UUID | None = None,
    ) -> list[dict]:
        """Get arrears/ageing report grouped by student.

        Returns per-student: total_due, total_paid, outstanding, and ageing
        buckets by days past the due date: current (not yet due), 1-30
        (``days_30``), 31-60 (``days_60``), 61-90 (``days_90``) and over 90
        (``days_90_plus``), all in the school's timezone.
        """
        tenant_id = get_tenant_id()
        today = await self._school_today(db)

        # Get all non-cancelled invoices with outstanding balance
        query = (
            select(BillingInvoice)
            .join(Student, BillingInvoice.student_id == Student.id)
            .where(
                BillingInvoice.tenant_id == tenant_id,
                BillingInvoice.deleted_at.is_(None),
                BillingInvoice.status.in_([
                    InvoiceStatus.SENT.value,
                    InvoiceStatus.PARTIALLY_PAID.value,
                    InvoiceStatus.OVERDUE.value,
                ]),
            )
        )
        if class_id:
            query = query.where(Student.class_id == class_id)

        query = query.order_by(Student.last_name, Student.first_name).options(
            lazyload("*"), _student_with_class(BillingInvoice.student),
        )
        result = await db.execute(query)
        invoices = list(result.scalars().unique().all())

        # Group by student
        student_data: dict[uuid.UUID, dict] = {}
        for inv in invoices:
            sid = inv.student_id
            if sid not in student_data:
                student_data[sid] = {
                    "student": inv.student,
                    "total_due": Decimal("0"),
                    "total_paid": Decimal("0"),
                    "outstanding": Decimal("0"),
                    "current": Decimal("0"),
                    "days_30": Decimal("0"),
                    "days_60": Decimal("0"),
                    "days_90": Decimal("0"),
                    "days_90_plus": Decimal("0"),
                    "invoices": [],
                }

            entry = student_data[sid]
            entry["total_due"] += inv.total_amount or Decimal("0")
            entry["total_paid"] += inv.amount_paid or Decimal("0")
            balance = inv.balance or Decimal("0")
            entry["outstanding"] += balance

            # Ageing buckets based on due date
            if inv.due_date:
                days_overdue = (today - inv.due_date).days
                if days_overdue <= 0:
                    entry["current"] += balance
                elif days_overdue <= 30:
                    entry["days_30"] += balance
                elif days_overdue <= 60:
                    entry["days_60"] += balance
                elif days_overdue <= 90:
                    entry["days_90"] += balance
                else:
                    entry["days_90_plus"] += balance
            else:
                entry["current"] += balance

            entry["invoices"].append(inv)

        return list(student_data.values())

    # =========================================================================
    # Overdue Detection
    # =========================================================================

    async def check_overdue_invoices(self, db: AsyncSession) -> int:
        """Find and mark overdue invoices, notify parents. Returns count."""
        tenant_id = get_tenant_id()
        today = await self._school_today(db)

        query = select(BillingInvoice).where(
            BillingInvoice.tenant_id == tenant_id,
            BillingInvoice.deleted_at.is_(None),
            BillingInvoice.status.in_([
                InvoiceStatus.SENT.value,
                InvoiceStatus.PARTIALLY_PAID.value,
            ]),
            BillingInvoice.due_date < today,
        ).with_for_update(of=BillingInvoice, skip_locked=True)
        result = await db.execute(query)
        overdue_invoices = list(result.scalars().unique().all())

        for invoice in overdue_invoices:
            invoice.status = InvoiceStatus.OVERDUE.value
            try:
                await self._notify_parents_overdue(db, invoice)
            except Exception:
                logger.exception("Failed to notify for overdue invoice %s", invoice.id)

        await db.flush()
        return len(overdue_invoices)

    async def send_overdue_reminders(self, db: AsyncSession) -> int:
        """Send recurring reminders for overdue invoices. Returns count sent."""
        from app.config import get_settings
        from app.models import Tenant
        from app.services.email_service import get_email_service
        from app.services.notification_service import get_notification_service

        tenant_id = get_tenant_id()

        # Load tenant and check settings
        tenant = await db.get(Tenant, tenant_id)
        if not tenant:
            return 0

        tenant_settings = tenant.settings or {}
        if not tenant_settings.get("billing_overdue_reminders_enabled", False):
            return 0

        interval_days = tenant_settings.get("billing_overdue_reminder_interval_days", 7)
        interval_days = max(1, min(90, interval_days))

        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(days=interval_days)

        # Find overdue invoices eligible for a reminder
        query = select(BillingInvoice).where(
            BillingInvoice.tenant_id == tenant_id,
            BillingInvoice.deleted_at.is_(None),
            BillingInvoice.status == InvoiceStatus.OVERDUE.value,
            BillingInvoice.balance > 0,
            (
                BillingInvoice.last_reminder_sent_at.is_(None)
                | (BillingInvoice.last_reminder_sent_at < cutoff)
            ),
        ).with_for_update(of=BillingInvoice, skip_locked=True)
        result = await db.execute(query)
        invoices = list(result.scalars().unique().all())

        if not invoices:
            return 0

        app_settings = get_settings()
        email_service = get_email_service()
        notification_service = get_notification_service()
        currency = await billing_currency_symbol(db, tenant)
        view_url = f"{app_settings.app_base_url}/billing"
        sent_count = 0

        for invoice in invoices:
            parent_ids = await self._get_parent_ids_for_student(db, invoice.student_id)
            if not parent_ids:
                continue

            student_name = (
                f"{invoice.student.first_name} {invoice.student.last_name}"
                if invoice.student
                else "Student"
            )
            due_date_str = invoice.due_date.strftime("%d %b %Y")
            balance_str = money(currency, invoice.balance)

            # Load parent users for email
            parents_q = select(User).where(
                User.id.in_(parent_ids),
                User.is_active == True,
                User.deleted_at.is_(None),
            )
            parents = list((await db.execute(parents_q)).scalars().all())

            # A PDF problem must not stop the reminder.
            attachments = None
            if parents:
                try:
                    from app.services.document_pdf import invoice_document
                    filename, pdf_bytes = await invoice_document(db, invoice, tenant)
                    attachments = [{"filename": filename, "content": pdf_bytes}]
                except Exception:
                    logger.exception("Failed to generate PDF for invoice %s", invoice.id)

            # Send emails
            emailed: list[uuid.UUID] = []
            from app.services import parent_notifier
            for parent in parents:
                try:
                    if not parent_notifier.can_notify_email(parent, event="invoices"):
                        raise _SkipEmail
                    message_id = await email_service.send_overdue_reminder(
                        to=parent.email,
                        parent_name=parent.first_name,
                        student_name=student_name,
                        invoice_number=invoice.invoice_number,
                        outstanding_balance=balance_str,
                        due_date=due_date_str,
                        view_url=view_url,
                        tenant_name=tenant.name,
                        banking_details=tenant_settings.get("billing_banking_details"),
                        payment_instructions=tenant_settings.get("billing_payment_instructions"),
                        attachments=attachments,
                        tenant=tenant,
                        invoice_amount=money(currency, invoice.total_amount),
                        billing_period=billing_period_text(invoice),
                    )
                    if attachments and message_id is not None:
                        emailed.append(parent.id)
                except _SkipEmail:
                    pass
                except Exception:
                    logger.exception(
                        "Failed to send overdue reminder email to parent %s for invoice %s",
                        parent.id, invoice.id,
                    )
                from app.services import parent_notifier
                from app.services import notification_rate_limit
                # Cap WhatsApp overdue reminders at one per 7 days per
                # parent-per-invoice — if the admin's email cadence is
                # daily, the parent still only gets one WhatsApp a week
                # on the same invoice. 2026-11-18 tuning.
                skip_wa = await notification_rate_limit.should_skip(
                    "invoice_overdue", parent.id,
                    ttl_seconds=7 * 24 * 3600,
                    reference_id=str(invoice.id),
                )
                if not skip_wa:
                    await parent_notifier.notify_invoice_overdue(
                        db, parent,
                        tenant_name=tenant.name, student_name=student_name,
                        invoice_number=invoice.invoice_number,
                        outstanding_balance=invoice.balance,
                        due_date_str=due_date_str,
                        invoice_id=str(invoice.id),
                        currency=currency,
                    )

            await audit_emailed_pdf(
                db, document_type="invoice", document_id=invoice.id,
                student_id=invoice.student_id, recipient_ids=emailed,
                filename=attachments[0]["filename"] if attachments else "",
            )

            # Send in-app notifications
            try:
                await notification_service.create_bulk_notifications(
                    db=db,
                    user_ids=parent_ids,
                    title=f"Reminder: {invoice.invoice_number} overdue",
                    body=f"Invoice {invoice.invoice_number} for {student_name} is still overdue. Outstanding balance: {balance_str}",
                    notification_type="INVOICE_OVERDUE",
                    reference_type="invoice",
                    reference_id=invoice.id,
                    student_id=invoice.student_id,
                )
            except Exception:
                logger.exception(
                    "Failed to send overdue reminder notification for invoice %s",
                    invoice.id,
                )

            invoice.last_reminder_sent_at = now
            sent_count += 1

        await db.flush()
        return sent_count

    # =========================================================================
    # Parent Access Helpers
    # =========================================================================

    async def get_parent_invoices(
        self,
        db: AsyncSession,
        parent_id: uuid.UUID,
        page: int = 1,
        page_size: int = 20,
        student_id: uuid.UUID | None = None,
    ) -> tuple[list[BillingInvoice], int]:
        """Get invoices for a parent's children (non-draft only), optionally
        narrowed to one child — a non-child student_id yields nothing."""
        tenant_id = get_tenant_id()

        query = (
            select(BillingInvoice)
            .join(ParentStudent, BillingInvoice.student_id == ParentStudent.student_id)
            .where(
                BillingInvoice.tenant_id == tenant_id,
                BillingInvoice.deleted_at.is_(None),
                ParentStudent.parent_id == parent_id,
                BillingInvoice.status != InvoiceStatus.DRAFT.value,
            )
        )
        if student_id:
            query = query.where(BillingInvoice.student_id == student_id)

        count_query = select(func.count()).select_from(query.subquery())
        total = (await db.execute(count_query)).scalar() or 0

        query = query.order_by(BillingInvoice.created_at.desc())
        query = query.offset((page - 1) * page_size).limit(page_size)
        query = query.options(*_invoice_view_options())

        result = await db.execute(query)
        return list(result.scalars().unique().all()), total

    async def get_parent_invoices_by_child(
        self,
        db: AsyncSession,
        parent_id: uuid.UUID,
        student_ids: list[uuid.UUID],
        per_child: int = 200,
    ) -> dict[uuid.UUID, list[BillingInvoice]]:
        """``get_parent_invoices`` for several children in one query
        (newest first, at most ``per_child`` each). Loads each invoice's
        student and line items only — what the parent Fees page reads."""
        tenant_id = get_tenant_id()
        out: dict[uuid.UUID, list[BillingInvoice]] = {sid: [] for sid in student_ids}
        if not student_ids:
            return out
        query = (
            select(BillingInvoice)
            .join(ParentStudent, BillingInvoice.student_id == ParentStudent.student_id)
            .where(
                BillingInvoice.tenant_id == tenant_id,
                BillingInvoice.deleted_at.is_(None),
                ParentStudent.parent_id == parent_id,
                BillingInvoice.status != InvoiceStatus.DRAFT.value,
                BillingInvoice.student_id.in_(student_ids),
            )
            .order_by(BillingInvoice.created_at.desc())
            .options(
                lazyload("*"),
                selectinload(BillingInvoice.student).lazyload("*"),
                selectinload(BillingInvoice.items).lazyload("*"),
            )
        )
        for inv in (await db.execute(query)).scalars().unique().all():
            rows = out.setdefault(inv.student_id, [])
            if len(rows) < per_child:
                rows.append(inv)
        return out

    async def verify_parent_access(
        self, db: AsyncSession, parent_id: uuid.UUID, invoice_id: uuid.UUID
    ) -> bool:
        """Check if parent has access to an invoice (owns the student).

        Same visibility as ``get_invoice`` (404 when not visible), but
        reads only the invoice's student id.
        """
        tenant_id = get_tenant_id()
        query = select(BillingInvoice.student_id).where(
            BillingInvoice.id == invoice_id,
            BillingInvoice.tenant_id == tenant_id,
            BillingInvoice.deleted_at.is_(None),
        )
        viewer = _parent_viewer_id()
        if viewer is not None:
            query = query.where(
                BillingInvoice.student_id.in_(parent_student_ids(viewer)),
                BillingInvoice.status != InvoiceStatus.DRAFT.value,
            )
        student_id = (await db.execute(query)).scalar_one_or_none()
        if student_id is None:
            raise NotFoundException("Invoice not found")
        q = select(ParentStudent.id).where(
            ParentStudent.parent_id == parent_id,
            ParentStudent.student_id == student_id,
        )
        result = await db.execute(q)
        return result.first() is not None

    # =========================================================================
    # Notification Helpers
    # =========================================================================

    async def _queue_generated_invoice_notices(
        self, db: AsyncSession, invoices: list[BillingInvoice], tenant: Tenant | None,
    ) -> int:
        """In-app rows + outbox rows for freshly generated invoices.

        Same recipients and content as ``_notify_parents_invoice`` and
        ``_email_parents_invoice`` (in-app: every live parent link; email
        and WhatsApp: active parents), but with a fixed number of
        statements whatever the number of invoices. Returns how many
        invoices have no parent to tell.
        """
        from app.config import get_settings
        from app.models.notification import Notification
        from app.services import notification_outbox_service as outbox
        from app.services import parent_notifier

        if not invoices:
            return 0
        rows = (await db.execute(
            select(ParentStudent.student_id, User)
            .join(User, User.id == ParentStudent.parent_id)
            .where(
                ParentStudent.student_id.in_({inv.student_id for inv in invoices}),
                link_is_live(),
            )
            .options(lazyload("*"))
        )).all()
        parents_by_student: dict[uuid.UUID, list[User]] = {}
        for student_id, parent in rows:
            parents_by_student.setdefault(student_id, []).append(parent)

        tenant_settings = (tenant.settings if tenant else None) or {}
        currency = await billing_currency_symbol(db, tenant) if tenant else None
        view_url = f"{get_settings().app_base_url}/billing"
        actor_id = get_current_user_id_or_none()  # None for the automatic run
        actor_role = get_current_user_role()

        notifications: list[Notification] = []
        outbox_rows: list[dict] = []
        without_parents = 0
        for inv in invoices:
            parents = parents_by_student.get(inv.student_id, [])
            if not parents:
                without_parents += 1
                logger.info(
                    f"Invoice {inv.invoice_number} created for student "
                    f"{inv.student_id} who has no parent registered — "
                    f"invoice exists in DB, no email/notification sent"
                )
                continue
            student_name = (
                f"{inv.student.first_name} {inv.student.last_name}" if inv.student else "Student"
            )
            for parent in parents:
                notifications.append(Notification(
                    tenant_id=inv.tenant_id, user_id=parent.id, student_id=inv.student_id,
                    title=f"Invoice: {inv.invoice_number}",
                    body=(f"An invoice for {student_name} has been issued. "
                          f"Amount: {inv.total_amount:.2f}"),
                    notification_type="INVOICE_SENT", reference_type="invoice",
                    reference_id=inv.id,
                ))
            if tenant is None:
                continue  # no school record: no email (as before)
            due_date_str = inv.due_date.strftime("%d %b %Y")
            payload = {
                "invoice_id": str(inv.id),
                "student_id": str(inv.student_id),
                "student_name": student_name,
                "invoice_number": inv.invoice_number,
                "total_amount": f"{inv.total_amount:.2f}",
                "formatted_amount": parent_notifier._fmt_amount(inv.total_amount, currency),
                "due_date": due_date_str,
                "view_url": view_url,
                "tenant_name": tenant.name,
                "billing_period": billing_period_text(inv),
                "line_items": [{
                    "description": item.description,
                    "quantity": item.quantity,
                    "unit_amount": float(item.unit_amount),
                    "total_amount": float(item.total_amount),
                } for item in (inv.items or [])],
                "currency": currency,
                "tenant_address": tenant.address,
                "tenant_phone": tenant.phone,
                "tenant_email": tenant.email,
                "banking_details": tenant_settings.get("billing_banking_details", "") or None,
                "payment_instructions": (
                    tenant_settings.get("billing_payment_instructions", "") or None),
                "actor_user_id": str(actor_id) if actor_id else None,
                "actor_role": actor_role,
            }
            for parent in parents:
                if not parent.is_active or parent.deleted_at is not None:
                    continue
                common = dict(
                    tenant_id=inv.tenant_id, kind="invoice_sent", recipient_user_id=parent.id,
                    source_type="billing_invoice", source_id=inv.id, version="sent",
                    payload=payload,
                )
                if parent.email:
                    outbox_rows.append(outbox.outbox_row(channel="EMAIL", **common))
                if parent.whatsapp_phone and parent.whatsapp_opted_in:
                    outbox_rows.append(outbox.outbox_row(channel="WHATSAPP", **common))

        if notifications:
            db.add_all(notifications)
            await db.flush()
        await outbox.queue(db, outbox_rows)
        return without_parents

    async def _get_parent_ids_for_student(
        self, db: AsyncSession, student_id: uuid.UUID
    ) -> list[uuid.UUID]:
        """Parents to notify about a student (lapsed leavers' links excluded)."""
        return await live_parent_ids(db, student_id)

    async def _email_parents_invoice(
        self, db: AsyncSession, invoice: BillingInvoice
    ) -> None:
        """Send invoice email with PDF attachment to all parents of the student."""
        from app.config import get_settings
        from app.models import Tenant
        from app.services.email_service import get_email_service
        from app.services.document_pdf import invoice_document

        app_settings = get_settings()
        email_service = get_email_service()

        # Get parent users
        parent_ids = await self._get_parent_ids_for_student(db, invoice.student_id)
        if not parent_ids:
            return

        parents_q = select(User).where(
            User.id.in_(parent_ids),
            User.is_active == True,
            User.deleted_at.is_(None),
        )
        from app.services import parent_notifier
        parents = [
            p for p in (await db.execute(parents_q)).scalars().all()
            if parent_notifier.can_notify_email(p, event="invoices")
        ]
        if not parents:
            return

        # Load tenant for contact info + billing settings
        tenant = await db.get(Tenant, invoice.tenant_id)
        if not tenant:
            return

        tenant_settings = tenant.settings or {}
        currency = await billing_currency_symbol(db, tenant)
        banking_details = tenant_settings.get("billing_banking_details", "") or None
        payment_instructions = tenant_settings.get("billing_payment_instructions", "") or None

        student_name = (
            f"{invoice.student.first_name} {invoice.student.last_name}"
            if invoice.student
            else "Student"
        )

        # Build line items from invoice items
        line_items = []
        for item in (invoice.items or []):
            line_items.append({
                "description": item.description,
                "quantity": item.quantity,
                "unit_amount": float(item.unit_amount),
                "total_amount": float(item.total_amount),
            })

        view_url = f"{app_settings.app_base_url}/billing"
        due_date_str = invoice.due_date.strftime("%d %b %Y")
        total_str = f"{invoice.total_amount:.2f}"

        # Generate PDF attachment
        try:
            filename, pdf_bytes = await invoice_document(db, invoice, tenant)
            attachments = [{"filename": filename, "content": pdf_bytes}]
        except Exception:
            logger.exception("Failed to generate PDF for invoice %s", invoice.id)
            attachments = None

        emailed: list[uuid.UUID] = []
        for parent in parents:
            try:
                message_id = await email_service.send_invoice_notification(
                    to=parent.email,
                    parent_name=parent.first_name,
                    student_name=student_name,
                    invoice_number=invoice.invoice_number,
                    total_amount=total_str,
                    due_date=due_date_str,
                    view_url=view_url,
                    tenant_name=tenant.name,
                    line_items=line_items,
                    currency=currency,
                    tenant_address=tenant.address,
                    tenant_phone=tenant.phone,
                    tenant_email=tenant.email,
                    banking_details=banking_details,
                    payment_instructions=payment_instructions,
                    attachments=attachments,
                    tenant=tenant,
                    billing_period=billing_period_text(invoice),
                    outstanding_amount=f"{currency} {invoice.balance:.2f}",
                )
                if attachments and message_id is not None:
                    emailed.append(parent.id)
            except Exception:
                logger.exception(
                    "Failed to send invoice email to parent %s for invoice %s",
                    parent.id, invoice.id,
                )
            from app.services import parent_notifier
            # Not passing pdf_bytes to WhatsApp: the invoice_sent
            # template deliberately has no DOCUMENT header (would need
            # a two-step sample upload to submit to Meta). The email
            # already carries the PDF attachment; the WhatsApp message
            # is the "you've got a new invoice, tap to view" nudge —
            # the URL button lands the parent on the invoice page
            # where they can download the PDF.
            await parent_notifier.notify_invoice_sent(
                db, parent,
                tenant_name=tenant.name, student_name=student_name,
                invoice_number=invoice.invoice_number,
                total_amount=invoice.total_amount,
                due_date_str=due_date_str,
                invoice_id=str(invoice.id),
                currency=currency,
            )

        await audit_emailed_pdf(
            db, document_type="invoice", document_id=invoice.id,
            student_id=invoice.student_id, recipient_ids=emailed,
            filename=attachments[0]["filename"] if attachments else "",
        )

    async def _notify_parents_invoice(
        self, db: AsyncSession, invoice: BillingInvoice
    ) -> None:
        """Send invoice notification to parents."""
        from app.services.notification_service import get_notification_service

        parent_ids = await self._get_parent_ids_for_student(db, invoice.student_id)
        if not parent_ids:
            return

        notification_service = get_notification_service()
        student_name = (
            f"{invoice.student.first_name} {invoice.student.last_name}"
            if invoice.student
            else "Student"
        )

        await notification_service.create_bulk_notifications(
            db=db,
            user_ids=parent_ids,
            title=f"Invoice: {invoice.invoice_number}",
            body=f"An invoice for {student_name} has been issued. Amount: {invoice.total_amount:.2f}",
            notification_type="INVOICE_SENT",
            reference_type="invoice",
            reference_id=invoice.id,
            student_id=invoice.student_id,
        )

    async def _notify_parents_payment(
        self, db: AsyncSession, payment: BillingPayment, invoice: BillingInvoice,
        parent_ids: list[uuid.UUID],
    ) -> None:
        """Send payment confirmation notification to parents.

        Fires three channels: in-app notification (always), email (if
        template renders), WhatsApp (if opted-in). Each is best-effort
        — a failure in one channel never blocks the others.
        """
        from app.services.notification_service import get_notification_service
        from app.services.email_service import get_email_service
        from app.config import get_settings as _get_settings

        if not parent_ids:
            return

        notification_service = get_notification_service()
        email_service = get_email_service()
        student_name = (
            f"{invoice.student.first_name} {invoice.student.last_name}"
            if invoice.student
            else "Student"
        )

        # In-app: bulk-create (unchanged behaviour).
        await notification_service.create_bulk_notifications(
            db=db,
            user_ids=parent_ids,
            title=f"Payment Received: {invoice.invoice_number}",
            body=f"A payment of {payment.amount:.2f} for {student_name} has been recorded. Remaining balance: {invoice.balance:.2f}",
            notification_type="PAYMENT_RECEIVED",
            reference_type="invoice",
            reference_id=invoice.id,
            student_id=invoice.student_id,
        )

        # Fetch tenant + parents for email/WhatsApp addressing.
        from app.models import Tenant, User
        tenant = await db.get(Tenant, invoice.tenant_id)
        tenant_name = tenant.name if tenant else "ClassUp"
        currency = await billing_currency_symbol(db, tenant)
        payment_amount_str = money(currency, payment.amount)
        remaining_str = money(currency, invoice.balance)
        view_url = (
            f"{_get_settings().app_base_url.rstrip('/')}/billing/invoices/{invoice.id}"
        )

        parents_q = select(User).where(
            User.id.in_(parent_ids),
            User.is_active.is_(True),
            User.deleted_at.is_(None),
        )
        parents = list((await db.execute(parents_q)).scalars().all())

        # A PDF problem must not stop the email.
        attachments = None
        try:
            from app.services.document_pdf import receipt_document
            filename, pdf_bytes = await receipt_document(db, payment, invoice, tenant)
            attachments = [{"filename": filename, "content": pdf_bytes}]
        except Exception:
            logger.exception("Failed to generate receipt PDF for payment %s", payment.id)

        from app.services import parent_notifier
        emailed: list[uuid.UUID] = []
        for parent in parents:
            # Email: uses the existing payment_received.html template.
            # Gated by email_opted_in + per-event prefs so a parent who
            # turned off invoice emails doesn't still get a receipt
            # (2026-11-18 audit + granular prefs).
            if parent_notifier.can_notify_email(parent, event="invoices"):
                try:
                    message_id = await email_service.send_payment_confirmation(
                        to=parent.email,
                        parent_name=parent.first_name,
                        student_name=student_name,
                        invoice_number=invoice.invoice_number,
                        payment_amount=payment_amount_str,
                        remaining_balance=remaining_str,
                        payment_method=(payment.payment_method or "").replace("_", " ").title(),
                        view_url=view_url,
                        tenant_name=tenant_name,
                        attachments=attachments,
                        tenant=tenant,
                    )
                    if attachments and message_id is not None:
                        emailed.append(parent.id)
                except Exception:
                    logger.exception(
                        "Failed to email payment confirmation to %s for payment %s",
                        parent.email, payment.id,
                    )
            # WhatsApp mirror.
            try:
                # payment_date shown to the parent is the payment.payment_date
                # they recorded (not today) — matches what the email + PDF
                # receipt show. Fallback to today if somehow missing.
                pay_date = payment.payment_date if getattr(payment, "payment_date", None) else None
                payment_date_str = (
                    pay_date.strftime("%d %b %Y") if pay_date else "today"
                )
                await parent_notifier.notify_payment_received(
                    db, parent,
                    tenant_name=tenant_name,
                    student_name=student_name,
                    invoice_number=invoice.invoice_number,
                    payment_amount=payment.amount,
                    remaining_balance=invoice.balance,
                    invoice_id=str(invoice.id),
                    payment_date=payment_date_str,
                    currency=currency,
                )
            except Exception:
                logger.exception(
                    "Failed to WhatsApp payment confirmation to %s", parent.id,
                )

        await audit_emailed_pdf(
            db, document_type="payment_receipt", document_id=payment.id,
            student_id=payment.student_id, recipient_ids=emailed,
            filename=attachments[0]["filename"] if attachments else "",
        )

        # Admin receipt notification — one of the key enrolment / billing
        # events admins want to see in their inbox. Previously fired parent
        # notifications but left the admin blind (2026-11-18 tester bug).
        try:
            await email_service.notify_admins(
                db=db,
                tenant_id=invoice.tenant_id,
                notification_type="PAYMENT_RECEIVED",
                title=(
                    f"Payment recorded: {payment_amount_str} for {student_name}"
                ),
                body=(
                    f"A {payment.payment_method or 'payment'} of "
                    f"{payment_amount_str} was recorded against invoice "
                    f"{invoice.invoice_number} for {student_name}. "
                    f"Remaining balance: {remaining_str}."
                ),
                action_url=view_url,
            )
        except Exception:
            logger.exception(
                "Failed admin receipt notification for payment %s", payment.id,
            )

    async def _notify_parents_overdue(
        self, db: AsyncSession, invoice: BillingInvoice
    ) -> None:
        """Send overdue notification to parents."""
        from app.services.notification_service import get_notification_service

        parent_ids = await self._get_parent_ids_for_student(db, invoice.student_id)
        if not parent_ids:
            return

        notification_service = get_notification_service()
        student_name = (
            f"{invoice.student.first_name} {invoice.student.last_name}"
            if invoice.student
            else "Student"
        )

        await notification_service.create_bulk_notifications(
            db=db,
            user_ids=parent_ids,
            title=f"Overdue: {invoice.invoice_number}",
            body=f"Invoice {invoice.invoice_number} for {student_name} is overdue. Outstanding balance: {invoice.balance:.2f}",
            notification_type="INVOICE_OVERDUE",
            reference_type="invoice",
            reference_id=invoice.id,
            student_id=invoice.student_id,
        )


# Singleton
_billing_service: BillingService | None = None


def get_billing_service() -> BillingService:
    """Get the billing service singleton."""
    global _billing_service
    if _billing_service is None:
        _billing_service = BillingService()
    return _billing_service
