"""Setting up what a school charges: fee categories, per-learner fee
arrangements, and discount / bursary rules. Invoice generation reads
these through ``fee_engine`` (see billing_service.generate_invoices)."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import ConflictException, NotFoundException, ValidationException
from app.models.billing import (
    AdjustmentKind,
    AdjustmentMethod,
    AdjustmentScope,
    BillingFeeAdjustment,
    BillingFeeAssignment,
    BillingFeeCategory,
    BillingFeeItem,
    FeeAssignmentKind,
)
from app.models.grade_level import GradeLevel
from app.models.school_class import SchoolClass
from app.models.student import Student
from app.services import finance_audit
from app.utils.tenant_context import get_current_user_id, get_tenant_id

CATEGORY_AUDIT_FIELDS = ("name", "description", "income_account_id", "display_order", "is_active")
ASSIGNMENT_AUDIT_FIELDS = ("kind", "amount", "effective_from", "effective_to", "reason")
ADJUSTMENT_AUDIT_FIELDS = (
    "name", "kind", "method", "value", "scope", "grade_level_id", "class_id", "student_id",
    "fee_item_id", "category_id", "sibling_position", "effective_from", "effective_to",
    "is_active", "notes",
)

# docs/school-finance/terminology.md §5. Seeded once per school; the school
# renames, hides or adds its own.
DEFAULT_CATEGORIES = (
    "Tuition fees", "Registration fees", "Enrolment fees", "Daycare fees",
    "Aftercare fees", "Transport fees", "Meal fees", "Extracurricular fees",
    "Activity fees", "Uniform", "Stationery", "Development levy", "Other",
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _one(db: AsyncSession, model, row_id: uuid.UUID, label: str):
    row = (await db.execute(
        select(model).where(
            model.id == row_id, model.tenant_id == get_tenant_id(),
            model.deleted_at.is_(None),
        )
    )).scalar_one_or_none()
    if row is None:
        raise NotFoundException(f"{label} not found")
    return row


async def _exists(db: AsyncSession, model, row_id, label: str) -> None:
    if row_id is not None:
        await _one(db, model, row_id, label)


# ---------------------------------------------------------------------------
# Fee categories
# ---------------------------------------------------------------------------

async def ensure_default_categories(db: AsyncSession) -> None:
    """Seed the default categories the first time a school opens its fees."""
    tenant_id = get_tenant_id()
    have = (await db.execute(
        select(BillingFeeCategory.id).where(BillingFeeCategory.tenant_id == tenant_id).limit(1)
    )).first()
    if have is not None:
        return
    for i, name in enumerate(DEFAULT_CATEGORIES):
        db.add(BillingFeeCategory(tenant_id=tenant_id, name=name, display_order=i))
    await db.flush()


async def list_categories(db: AsyncSession, include_inactive: bool = False):
    await ensure_default_categories(db)
    q = select(BillingFeeCategory).where(
        BillingFeeCategory.tenant_id == get_tenant_id(),
        BillingFeeCategory.deleted_at.is_(None),
    )
    if not include_inactive:
        q = q.where(BillingFeeCategory.is_active.is_(True))
    q = q.order_by(BillingFeeCategory.display_order, BillingFeeCategory.name)
    return list((await db.execute(q)).scalars().all())


async def _check_category_name(db, name: str, exclude: uuid.UUID | None = None) -> str:
    name = (name or "").strip()
    if not name:
        raise ValidationException("Give the category a name")
    q = select(BillingFeeCategory.id).where(
        BillingFeeCategory.tenant_id == get_tenant_id(),
        BillingFeeCategory.deleted_at.is_(None),
        BillingFeeCategory.name.ilike(name),
    )
    if exclude is not None:
        q = q.where(BillingFeeCategory.id != exclude)
    if (await db.execute(q)).first() is not None:
        raise ConflictException(f"There is already a category called '{name}'")
    return name


async def _check_income_account(db, account_id) -> None:
    if account_id is None:
        return
    from app.models.accounting import ChartAccount

    acct = await _one(db, ChartAccount, account_id, "Income category")
    if acct.type != "INCOME":
        raise ValidationException("Choose an income category")


async def create_category(db: AsyncSession, data) -> BillingFeeCategory:
    name = await _check_category_name(db, data.name)
    await _check_income_account(db, data.income_account_id)
    row = BillingFeeCategory(
        tenant_id=get_tenant_id(), name=name, description=data.description,
        income_account_id=data.income_account_id, display_order=data.display_order or 0,
        is_active=True if data.is_active is None else data.is_active,
    )
    db.add(row)
    await db.flush()
    await finance_audit.record(
        db, "billing.fee_categories.create", resource_type="billing_fee_category",
        resource_id=row.id, summary=f"Fee category added: {row.name}",
        after=finance_audit.snapshot(row, CATEGORY_AUDIT_FIELDS),
    )
    return row


async def update_category(db: AsyncSession, category_id: uuid.UUID, data) -> BillingFeeCategory:
    row = await _one(db, BillingFeeCategory, category_id, "Fee category")
    before = finance_audit.snapshot(row, CATEGORY_AUDIT_FIELDS)
    values = data.model_dump(exclude_unset=True)
    if "name" in values:
        values["name"] = await _check_category_name(db, values["name"], exclude=row.id)
    if "income_account_id" in values:
        await _check_income_account(db, values["income_account_id"])
    for k, v in values.items():
        setattr(row, k, v)
    await db.flush()
    await finance_audit.record(
        db, "billing.fee_categories.update", resource_type="billing_fee_category",
        resource_id=row.id, summary=f"Fee category changed: {row.name}",
        before=before, after=finance_audit.snapshot(row, CATEGORY_AUDIT_FIELDS),
    )
    return row


async def delete_category(db: AsyncSession, category_id: uuid.UUID) -> None:
    """Fees in the category keep working; they just lose the grouping."""
    row = await _one(db, BillingFeeCategory, category_id, "Fee category")
    row.deleted_at = _now()
    await db.flush()
    await finance_audit.record(
        db, "billing.fee_categories.delete", resource_type="billing_fee_category",
        resource_id=row.id, summary=f"Fee category removed: {row.name}",
        before=finance_audit.snapshot(row, ("name",)),
    )


# ---------------------------------------------------------------------------
# Learner fee arrangements (override / exempt / opt in)
# ---------------------------------------------------------------------------

async def list_arrangements(db: AsyncSession, student_id: uuid.UUID):
    await _one(db, Student, student_id, "Student")
    return list((await db.execute(
        select(BillingFeeAssignment).where(
            BillingFeeAssignment.tenant_id == get_tenant_id(),
            BillingFeeAssignment.student_id == student_id,
            BillingFeeAssignment.deleted_at.is_(None),
        ).order_by(BillingFeeAssignment.created_at)
    )).scalars().all())


async def set_arrangement(db: AsyncSession, student_id: uuid.UUID, data) -> BillingFeeAssignment:
    """One arrangement per learner per fee: saving again replaces it."""
    await _one(db, Student, student_id, "Student")
    fee = await _one(db, BillingFeeItem, data.fee_item_id, "Fee")
    kind = FeeAssignmentKind(data.kind).value
    if kind == FeeAssignmentKind.OVERRIDE.value:
        if data.amount is None or data.amount < 0:
            raise ValidationException("Enter the amount this learner pays")
    if data.effective_from and data.effective_to and data.effective_to < data.effective_from:
        raise ValidationException("The end date must be after the start date")
    existing = (await db.execute(
        select(BillingFeeAssignment).where(
            BillingFeeAssignment.tenant_id == get_tenant_id(),
            BillingFeeAssignment.student_id == student_id,
            BillingFeeAssignment.fee_item_id == fee.id,
            BillingFeeAssignment.deleted_at.is_(None),
        ).with_for_update()
    )).scalar_one_or_none()
    before = finance_audit.snapshot(existing, ASSIGNMENT_AUDIT_FIELDS)
    if existing is not None:
        # Keep the history: the old arrangement ends, a new row begins.
        existing.deleted_at = _now()
        await db.flush()
    row = BillingFeeAssignment(
        tenant_id=get_tenant_id(), student_id=student_id, fee_item_id=fee.id, kind=kind,
        amount=data.amount if kind == FeeAssignmentKind.OVERRIDE.value else None,
        effective_from=data.effective_from, effective_to=data.effective_to,
        reason=(data.reason or "").strip() or None, created_by=get_current_user_id(),
    )
    db.add(row)
    await db.flush()
    await finance_audit.record(
        db, "billing.fee_arrangements.set", resource_type="billing_fee_assignment",
        resource_id=row.id, student_id=student_id,
        summary=f"Fee arrangement saved for the fee {fee.name}",
        before=before, after=finance_audit.snapshot(row, ASSIGNMENT_AUDIT_FIELDS),
        extra={"fee_name": fee.name},
    )
    return row


async def remove_arrangement(db: AsyncSession, student_id: uuid.UUID,
                             arrangement_id: uuid.UUID) -> None:
    row = await _one(db, BillingFeeAssignment, arrangement_id, "Fee arrangement")
    if row.student_id != student_id:
        raise NotFoundException("Fee arrangement not found")
    row.deleted_at = _now()
    await db.flush()
    await finance_audit.record(
        db, "billing.fee_arrangements.remove", resource_type="billing_fee_assignment",
        resource_id=row.id, student_id=student_id, summary="Fee arrangement removed",
        before=finance_audit.snapshot(row, ASSIGNMENT_AUDIT_FIELDS),
    )


# ---------------------------------------------------------------------------
# Discounts, bursaries, scholarships
# ---------------------------------------------------------------------------

async def list_adjustments(db: AsyncSession, include_inactive: bool = True):
    q = select(BillingFeeAdjustment).where(
        BillingFeeAdjustment.tenant_id == get_tenant_id(),
        BillingFeeAdjustment.deleted_at.is_(None),
    )
    if not include_inactive:
        q = q.where(BillingFeeAdjustment.is_active.is_(True))
    return list((await db.execute(
        q.order_by(BillingFeeAdjustment.kind, BillingFeeAdjustment.name)
    )).scalars().all())


async def _check_adjustment(db: AsyncSession, values: dict) -> dict:
    kind = AdjustmentKind(values["kind"]).value
    method = AdjustmentMethod(values["method"]).value
    scope = AdjustmentScope(values.get("scope") or "ALL").value
    value = Decimal(values["value"])
    if value <= 0:
        raise ValidationException("The discount must be more than zero")
    if method == "PERCENT" and value > 100:
        raise ValidationException("A percentage can't be more than 100")
    need = {"GRADE": "grade_level_id", "CLASS": "class_id", "STUDENT": "student_id"}.get(scope)
    if need and not values.get(need):
        raise ValidationException({
            "grade_level_id": "Choose the grade", "class_id": "Choose the class",
            "student_id": "Choose the learner",
        }[need])
    # Only the target that matches the scope is kept.
    for key in ("grade_level_id", "class_id", "student_id"):
        if key != need:
            values[key] = None
    if kind == "SIBLING":
        pos = values.get("sibling_position") or 2
        if pos < 2:
            raise ValidationException("A sibling discount starts from the second child")
        values["sibling_position"] = pos
    else:
        values["sibling_position"] = None
    start, end = values.get("effective_from"), values.get("effective_to")
    if start and end and end < start:
        raise ValidationException("The end date must be after the start date")
    await _exists(db, GradeLevel, values.get("grade_level_id"), "Grade")
    await _exists(db, SchoolClass, values.get("class_id"), "Class")
    await _exists(db, Student, values.get("student_id"), "Student")
    await _exists(db, BillingFeeItem, values.get("fee_item_id"), "Fee")
    await _exists(db, BillingFeeCategory, values.get("category_id"), "Fee category")
    values.update(kind=kind, method=method, scope=scope, value=value)
    name = (values.get("name") or "").strip()
    if not name:
        raise ValidationException("Give the discount a name parents will understand")
    values["name"] = name
    return values


async def create_adjustment(db: AsyncSession, data) -> BillingFeeAdjustment:
    values = await _check_adjustment(db, data.model_dump())
    row = BillingFeeAdjustment(tenant_id=get_tenant_id(), **values)
    db.add(row)
    await db.flush()
    await finance_audit.record(
        db, "billing.fee_adjustments.create", resource_type="billing_fee_adjustment",
        resource_id=row.id, student_id=row.student_id,
        summary=f"Discount or bursary added: {row.name}",
        after=finance_audit.snapshot(row, ADJUSTMENT_AUDIT_FIELDS),
    )
    return row


async def update_adjustment(db: AsyncSession, adjustment_id: uuid.UUID, data) -> BillingFeeAdjustment:
    """Invoices already issued keep their discount lines; changes apply to
    invoices generated from now on."""
    row = await _one(db, BillingFeeAdjustment, adjustment_id, "Discount")
    before = finance_audit.snapshot(row, ADJUSTMENT_AUDIT_FIELDS)
    current = {c: getattr(row, c) for c in (
        "name", "kind", "method", "value", "scope", "grade_level_id", "class_id",
        "student_id", "fee_item_id", "category_id", "sibling_position",
        "effective_from", "effective_to", "is_active", "notes",
    )}
    current.update(data.model_dump(exclude_unset=True))
    values = await _check_adjustment(db, current)
    for k, v in values.items():
        setattr(row, k, v)
    await db.flush()
    await finance_audit.record(
        db, "billing.fee_adjustments.update", resource_type="billing_fee_adjustment",
        resource_id=row.id, student_id=row.student_id,
        summary=f"Discount or bursary changed: {row.name}",
        before=before, after=finance_audit.snapshot(row, ADJUSTMENT_AUDIT_FIELDS),
    )
    return row


async def delete_adjustment(db: AsyncSession, adjustment_id: uuid.UUID) -> None:
    row = await _one(db, BillingFeeAdjustment, adjustment_id, "Discount")
    row.deleted_at = _now()
    await db.flush()
    await finance_audit.record(
        db, "billing.fee_adjustments.delete", resource_type="billing_fee_adjustment",
        resource_id=row.id, student_id=row.student_id,
        summary=f"Discount or bursary removed: {row.name}",
        before=finance_audit.snapshot(row, ("name", "kind", "method", "value")),
    )


def describe_adjustment(adj: BillingFeeAdjustment, currency: str = "") -> str:
    """Plain words for the list: "10% off tuition from the 2nd child"."""
    amount = (f"{adj.value.normalize():f}%" if adj.method == "PERCENT"
              else f"{currency}{adj.value:,.2f}".strip())
    who = {
        "ALL": "every learner",
        "GRADE": "one grade",
        "CLASS": "one class",
        "STUDENT": "one learner",
    }.get(adj.scope, "")
    if adj.kind == "SIBLING":
        n = adj.sibling_position or 2
        suffix = {2: "nd", 3: "rd"}.get(n, "th")
        who = f"the {n}{suffix} child and younger"
    return f"{amount} off, for {who}"

