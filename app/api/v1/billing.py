"""Billing API endpoints."""

import uuid
from datetime import date

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.user import Role
from app.schemas.billing import (
    BillingSummary,
    ChildBalance,
    FeeItemCreate,
    FeeItemResponse,
    FeeItemUpdate,
    GenerateInvoicesRequest,
    GenerateInvoicesResponse,
    InvoiceCreate,
    InvoiceResponse,
    InvoiceUpdate,
    PaymentCreate,
    PaymentResponse,
    StudentStatement,
)
from app.schemas.common import APIResponse, PaginationMeta
from app.services.billing_service import get_billing_service
from app.services.payment_template_service import get_payment_template_service
from app.utils.permissions import require_role
from app.utils.tenant_context import get_current_user_id, get_current_user_role, get_tenant_id

router = APIRouter()


# =========================================================================
# Response Builders
# =========================================================================

def _build_fee_item_response(item) -> FeeItemResponse:
    return FeeItemResponse(
        id=item.id,
        tenant_id=item.tenant_id,
        name=item.name,
        description=item.description,
        amount=item.amount,
        frequency=item.frequency,
        applies_to=item.applies_to,
        class_id=item.class_id,
        class_name=item.school_class.name if item.school_class else None,
        is_active=item.is_active,
        display_order=item.display_order,
        applies_to_term=item.applies_to_term,
        category_id=item.category_id,
        category_name=item.category.name if item.category else None,
        grade_level_id=item.grade_level_id,
        effective_from=item.effective_from,
        effective_to=item.effective_to,
        is_optional=bool(item.is_optional),
        overrides_fee_item_id=item.overrides_fee_item_id,
        created_at=item.created_at,
        updated_at=item.updated_at,
    )


def _build_invoice_response(invoice) -> InvoiceResponse:
    return InvoiceResponse(
        id=invoice.id,
        tenant_id=invoice.tenant_id,
        student_id=invoice.student_id,
        student_name=(
            f"{invoice.student.first_name} {invoice.student.last_name}"
            if invoice.student
            else None
        ),
        class_name=(
            invoice.student.school_class.name
            if invoice.student and invoice.student.school_class
            else None
        ),
        invoice_number=invoice.invoice_number,
        billing_period_start=invoice.billing_period_start,
        billing_period_end=invoice.billing_period_end,
        due_date=invoice.due_date,
        subtotal=invoice.subtotal,
        total_amount=invoice.total_amount,
        amount_paid=invoice.amount_paid,
        balance=invoice.balance,
        status=invoice.status,
        notes=invoice.notes,
        created_by=invoice.created_by,
        created_by_name=(
            f"{invoice.created_by_user.first_name} {invoice.created_by_user.last_name}"
            if invoice.created_by_user
            else None
        ),
        sent_at=invoice.sent_at,
        created_at=invoice.created_at,
        updated_at=invoice.updated_at,
        items=[
            {
                "id": li.id,
                "invoice_id": li.invoice_id,
                "fee_item_id": li.fee_item_id,
                "description": li.description,
                "quantity": li.quantity,
                "unit_amount": li.unit_amount,
                "total_amount": li.total_amount,
                "created_at": li.created_at,
            }
            for li in (invoice.items or [])
        ],
        payments=[
            _build_payment_response(p) for p in (invoice.payments or [])
            if p.deleted_at is None
        ],
    )


def _build_payment_response(payment) -> PaymentResponse:
    return PaymentResponse(
        id=payment.id,
        tenant_id=payment.tenant_id,
        invoice_id=payment.invoice_id,
        student_id=payment.student_id,
        student_name=(
            f"{payment.student.first_name} {payment.student.last_name}"
            if payment.student
            else None
        ),
        invoice_number=(
            payment.invoice.invoice_number if payment.invoice else None
        ),
        amount=payment.amount,
        payment_method=payment.payment_method,
        reference_number=payment.reference_number,
        payment_date=payment.payment_date,
        notes=payment.notes,
        recorded_by=payment.recorded_by,
        recorded_by_name=(
            f"{payment.recorded_by_user.first_name} {payment.recorded_by_user.last_name}"
            if payment.recorded_by_user
            else None
        ),
        created_at=payment.created_at,
        updated_at=payment.updated_at,
    )


# =========================================================================
# Fee Items
# =========================================================================

@router.get("/fee-items", response_model=APIResponse[list[FeeItemResponse]])
@require_role(Role.SCHOOL_ADMIN)
async def list_fee_items(
    is_active: bool | None = Query(None),
    class_id: uuid.UUID | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
):
    """List fee items."""
    service = get_billing_service()
    items, total = await service.get_fee_items(
        db, is_active=is_active, class_id=class_id, page=page, page_size=page_size
    )
    total_pages = (total + page_size - 1) // page_size
    return APIResponse(
        data=[_build_fee_item_response(i) for i in items],
        pagination=PaginationMeta(
            page=page, page_size=page_size, total_items=total,
            total_pages=total_pages, has_next=page < total_pages, has_prev=page > 1,
        ),
    )


@router.post("/fee-items", response_model=APIResponse[FeeItemResponse])
@require_role(Role.SCHOOL_ADMIN)
async def create_fee_item(
    data: FeeItemCreate,
    db: AsyncSession = Depends(get_db),
):
    """Create a fee item."""
    service = get_billing_service()
    item = await service.create_fee_item(db, data)
    return APIResponse(data=_build_fee_item_response(item), message="Fee item created")


@router.get("/fee-items/{fee_item_id}", response_model=APIResponse[FeeItemResponse])
@require_role(Role.SCHOOL_ADMIN)
async def get_fee_item(
    fee_item_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Get a fee item."""
    service = get_billing_service()
    item = await service.get_fee_item(db, fee_item_id)
    return APIResponse(data=_build_fee_item_response(item))


@router.put("/fee-items/{fee_item_id}", response_model=APIResponse[FeeItemResponse])
@require_role(Role.SCHOOL_ADMIN)
async def update_fee_item(
    fee_item_id: uuid.UUID,
    data: FeeItemUpdate,
    db: AsyncSession = Depends(get_db),
):
    """Update a fee item."""
    service = get_billing_service()
    item = await service.update_fee_item(db, fee_item_id, data)
    return APIResponse(data=_build_fee_item_response(item), message="Fee item updated")


@router.delete("/fee-items/{fee_item_id}", response_model=APIResponse)
@require_role(Role.SCHOOL_ADMIN)
async def delete_fee_item(
    fee_item_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Delete a fee item."""
    service = get_billing_service()
    await service.delete_fee_item(db, fee_item_id)
    return APIResponse(message="Fee item deleted")


# =========================================================================
# Invoices
# =========================================================================

@router.get("/invoices", response_model=APIResponse[list[InvoiceResponse]])
@require_role(Role.SCHOOL_ADMIN, Role.PARENT)
async def list_invoices(
    student_id: uuid.UUID | None = Query(None),
    class_id: uuid.UUID | None = Query(None),
    status: str | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
):
    """List invoices. Parents see only their children's non-draft invoices."""
    service = get_billing_service()
    role = get_current_user_role()

    if role == Role.PARENT.value:
        parent_id = get_current_user_id()
        invoices, total = await service.get_parent_invoices(
            db, parent_id, page=page, page_size=page_size, student_id=student_id,
        )
    else:
        invoices, total = await service.get_invoices(
            db, student_id=student_id, class_id=class_id, status=status,
            page=page, page_size=page_size,
        )

    total_pages = (total + page_size - 1) // page_size
    return APIResponse(
        data=[_build_invoice_response(i) for i in invoices],
        pagination=PaginationMeta(
            page=page, page_size=page_size, total_items=total,
            total_pages=total_pages, has_next=page < total_pages, has_prev=page > 1,
        ),
    )


@router.post("/invoices", response_model=APIResponse[InvoiceResponse])
@require_role(Role.SCHOOL_ADMIN)
async def create_invoice(
    data: InvoiceCreate,
    db: AsyncSession = Depends(get_db),
):
    """Create a single invoice."""
    service = get_billing_service()
    invoice = await service.create_invoice(db, data)
    return APIResponse(data=_build_invoice_response(invoice), message="Invoice created")


@router.post("/invoices/generate", response_model=APIResponse[GenerateInvoicesResponse])
@require_role(Role.SCHOOL_ADMIN)
async def generate_invoices(
    data: GenerateInvoicesRequest,
    db: AsyncSession = Depends(get_db),
):
    """Batch generate invoices for students.

    Students without a registered parent get an invoice in the DB but no
    email or in-app notification (there's no recipient to send to). The
    response message surfaces the count so the admin knows.
    """
    from app.services import notification_outbox_service as outbox

    service = get_billing_service()
    invoices = await service.generate_invoices(db, data)
    # Parent emails / WhatsApps are outbox rows written with the invoices:
    # commit, then queue the send.
    await db.commit()
    await outbox.kick_pending(db)

    no_parent = getattr(invoices, "students_without_parents", 0)
    skipped = getattr(invoices, "skipped_duplicates", 0)
    action = "generated" if data.send else "saved as drafts"
    parts = [f"{len(invoices)} invoice(s) {action}."]
    if skipped:
        parts.append(
            f"{skipped} fee(s) were already invoiced for this period and were not charged again."
        )
    if no_parent:
        parts.append(
            f"{no_parent} learner(s) have no parent registered yet, so no message was sent "
            f"for them. Invite their parents to send future invoices."
        )
    message = " ".join(parts)

    return APIResponse(
        data=GenerateInvoicesResponse(
            invoices_created=len(invoices),
            invoice_ids=[i.id for i in invoices],
            already_billed=skipped,
        ),
        message=message,
    )


@router.get("/invoices/{invoice_id}", response_model=APIResponse[InvoiceResponse])
@require_role(Role.SCHOOL_ADMIN, Role.PARENT)
async def get_invoice(
    invoice_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Get invoice detail."""
    service = get_billing_service()
    role = get_current_user_role()

    if role == Role.PARENT.value:
        parent_id = get_current_user_id()
        has_access = await service.verify_parent_access(db, parent_id, invoice_id)
        if not has_access:
            from fastapi import HTTPException
            raise HTTPException(status_code=403, detail="Access denied")

    invoice = await service.get_invoice(db, invoice_id, view=True)
    return APIResponse(data=_build_invoice_response(invoice))


@router.put("/invoices/{invoice_id}", response_model=APIResponse[InvoiceResponse])
@require_role(Role.SCHOOL_ADMIN)
async def update_invoice(
    invoice_id: uuid.UUID,
    data: InvoiceUpdate,
    db: AsyncSession = Depends(get_db),
):
    """Update a draft invoice."""
    service = get_billing_service()
    invoice = await service.update_invoice(db, invoice_id, data)
    return APIResponse(data=_build_invoice_response(invoice), message="Invoice updated")


@router.delete("/invoices/{invoice_id}", response_model=APIResponse)
@require_role(Role.SCHOOL_ADMIN)
async def delete_invoice(
    invoice_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Delete a draft invoice."""
    service = get_billing_service()
    await service.delete_invoice(db, invoice_id)
    return APIResponse(message="Invoice deleted")


@router.post("/invoices/{invoice_id}/send", response_model=APIResponse[InvoiceResponse])
@require_role(Role.SCHOOL_ADMIN)
async def send_invoice(
    invoice_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Send invoice to parents."""
    from app.services import notification_outbox_service as outbox

    service = get_billing_service()
    invoice = await service.send_invoice(db, invoice_id)
    # Email / WhatsApp are outbox rows written with the change: commit,
    # then queue the send.
    response = _build_invoice_response(invoice)
    await db.commit()
    await outbox.kick_pending(db)
    return APIResponse(data=response, message="Invoice sent")


@router.post("/invoices/{invoice_id}/cancel", response_model=APIResponse[InvoiceResponse])
@require_role(Role.SCHOOL_ADMIN)
async def cancel_invoice(
    invoice_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Cancel an invoice."""
    service = get_billing_service()
    invoice = await service.cancel_invoice(db, invoice_id)
    return APIResponse(data=_build_invoice_response(invoice), message="Invoice cancelled")


# =========================================================================
# Payments
# =========================================================================

@router.get("/payments", response_model=APIResponse[list[PaymentResponse]])
@require_role(Role.SCHOOL_ADMIN)
async def list_payments(
    student_id: uuid.UUID | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
):
    """List payments."""
    service = get_billing_service()
    payments, total = await service.get_payments(
        db, student_id=student_id, page=page, page_size=page_size
    )
    total_pages = (total + page_size - 1) // page_size
    return APIResponse(
        data=[_build_payment_response(p) for p in payments],
        pagination=PaginationMeta(
            page=page, page_size=page_size, total_items=total,
            total_pages=total_pages, has_next=page < total_pages, has_prev=page > 1,
        ),
    )


@router.post("/payments", response_model=APIResponse[PaymentResponse])
@require_role(Role.SCHOOL_ADMIN)
async def record_payment(
    data: PaymentCreate,
    db: AsyncSession = Depends(get_db),
):
    """Record a payment against an invoice."""
    from app.services import notification_outbox_service as outbox

    service = get_billing_service()
    payment = await service.record_payment(db, data)
    response = _build_payment_response(payment)
    # The receipt email / WhatsApp are outbox rows: commit, then send.
    await db.commit()
    await outbox.kick_pending(db)

    # Surface whether the income was auto-posted so the school admin gets
    # explicit feedback — no surprises later when they go to Accounting.
    linked = getattr(payment, "accounting_linked", False)
    if getattr(payment, "replayed", False):
        message = "Payment already recorded."
    elif linked:
        message = "Payment recorded. Income posted to Accounting (Tuition Fees)."
    else:
        message = "Payment recorded."
    return APIResponse(data=response, message=message)


@router.delete("/payments/{payment_id}", response_model=APIResponse)
@require_role(Role.SCHOOL_ADMIN)
async def delete_payment(
    payment_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Delete a payment and recalculate invoice balance."""
    service = get_billing_service()
    await service.delete_payment(db, payment_id)
    return APIResponse(message="Payment deleted")


# =========================================================================
# Bulk payment upload — one XLSX, many payments
# =========================================================================

@router.get("/payments/import/template.xlsx")
@require_role(Role.SCHOOL_ADMIN)
async def bulk_payments_template(db: AsyncSession = Depends(get_db)):
    """Download the bulk-payment XLSX template.

    Pre-populates every active student with their oldest unpaid invoice +
    current balance so the admin only has to type the amount being paid.
    """
    from app.models.billing import BillingInvoice, InvoiceStatus
    from app.models.student import Student

    tenant_id = get_tenant_id()
    # Active students for this tenant
    students = (await db.execute(
        select(Student).where(
            Student.tenant_id == tenant_id,
            Student.is_active == True,  # noqa: E712
            Student.deleted_at.is_(None),
        ).order_by(Student.last_name, Student.first_name)
    )).scalars().all()

    # Build an index of the oldest open invoice per student in one round-trip.
    open_invoices = (await db.execute(
        select(BillingInvoice).where(
            BillingInvoice.tenant_id == tenant_id,
            BillingInvoice.deleted_at.is_(None),
            BillingInvoice.status.in_([
                InvoiceStatus.SENT.value,
                InvoiceStatus.PARTIALLY_PAID.value,
                InvoiceStatus.OVERDUE.value,
            ]),
        ).order_by(BillingInvoice.due_date.asc(), BillingInvoice.created_at.asc())
    )).scalars().all()
    oldest_by_student: dict = {}
    for inv in open_invoices:
        oldest_by_student.setdefault(inv.student_id, inv)

    rows = []
    for s in students:
        inv = oldest_by_student.get(s.id)
        rows.append({
            "student_id": str(s.id),
            "student_name": f"{s.last_name}, {s.first_name}",
            "invoice_number": inv.invoice_number if inv else "",
            "current_balance": float(inv.balance) if inv else 0,
        })

    svc = get_payment_template_service()
    data = svc.generate_template(
        students_with_invoices=rows,
        default_payment_date=date.today(),
    )
    return StreamingResponse(
        iter([data]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": (
                f'attachment; filename="bulk-payments-template_{date.today().isoformat()}.xlsx"'
            ),
        },
    )


@router.post("/payments/import", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN)
async def bulk_payments_import(
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
):
    """Upload a filled bulk-payment template.

    Returns a per-row result so the admin sees which rows succeeded and
    which failed. The whole batch commits at once — failures land in the
    error list, successful rows persist.
    """
    if not file.filename or not file.filename.lower().endswith(".xlsx"):
        raise HTTPException(
            status_code=400,
            detail="Upload must be a .xlsx file saved from the template.",
        )
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="Upload was empty.")
    try:
        rows, total = get_payment_template_service().parse_excel(data)
    except Exception as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Could not read the file: {exc}",
        )
    if not rows:
        return APIResponse(data={
            "total": 0, "success": 0, "failed": 0, "errors": [],
        }, message="No rows with an amount to import.")

    result = await get_billing_service().bulk_import_payments(db, rows)
    await db.commit()
    from app.services import notification_outbox_service as outbox

    await outbox.kick_pending(db)
    msg = (
        f"Imported {result['success']} of {result['total']} rows"
        + (f" — {result['failed']} failed" if result["failed"] else "")
        + "."
    )
    return APIResponse(data=result, message=msg)


# =========================================================================
# Statements & Balances
# =========================================================================

@router.get("/students/{student_id}/statement", response_model=APIResponse[StudentStatement])
@require_role(Role.SCHOOL_ADMIN, Role.PARENT)
async def get_student_statement(
    student_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Get chronological statement for a student."""
    service = get_billing_service()
    statement = await service.get_student_statement(db, student_id)
    return APIResponse(data=statement)


@router.get("/students/{student_id}/balance", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN, Role.PARENT)
async def get_student_balance(
    student_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Get current balance for a student."""
    service = get_billing_service()
    balance = await service.get_student_balance(db, student_id)
    return APIResponse(data=balance)


@router.get("/my-children/balances", response_model=APIResponse[list[ChildBalance]])
@require_role(Role.PARENT)
async def get_my_children_balances(
    db: AsyncSession = Depends(get_db),
):
    """Get balances for all of the parent's children."""
    service = get_billing_service()
    parent_id = get_current_user_id()
    balances = await service.get_children_balances(db, parent_id)
    return APIResponse(data=balances)


# =========================================================================
# Summary
# =========================================================================

@router.get("/summary", response_model=APIResponse[BillingSummary])
@require_role(Role.SCHOOL_ADMIN)
async def get_billing_summary(
    db: AsyncSession = Depends(get_db),
):
    """Get billing dashboard summary stats."""
    service = get_billing_service()
    summary = await service.get_billing_summary(db)
    return APIResponse(data=summary)


# =========================================================================
# Fee setup: categories, learner fee arrangements, discounts and bursaries
# =========================================================================

from app.schemas.billing import (  # noqa: E402
    FeeAdjustmentCreate,
    FeeAdjustmentResponse,
    FeeAdjustmentUpdate,
    FeeArrangementResponse,
    FeeArrangementSet,
    FeeCategoryCreate,
    FeeCategoryResponse,
    FeeCategoryUpdate,
)
from app.services import fee_setup_service as fee_setup  # noqa: E402


@router.get("/fee-categories", response_model=APIResponse[list[FeeCategoryResponse]])
@require_role(Role.SCHOOL_ADMIN)
async def list_fee_categories(
    include_inactive: bool = Query(False),
    db: AsyncSession = Depends(get_db),
):
    rows = await fee_setup.list_categories(db, include_inactive=include_inactive)
    return APIResponse(data=[FeeCategoryResponse.model_validate(r) for r in rows])


@router.post("/fee-categories", response_model=APIResponse[FeeCategoryResponse])
@require_role(Role.SCHOOL_ADMIN)
async def create_fee_category(data: FeeCategoryCreate, db: AsyncSession = Depends(get_db)):
    row = await fee_setup.create_category(db, data)
    return APIResponse(data=FeeCategoryResponse.model_validate(row), message="Fee category added")


@router.put("/fee-categories/{category_id}", response_model=APIResponse[FeeCategoryResponse])
@require_role(Role.SCHOOL_ADMIN)
async def update_fee_category(
    category_id: uuid.UUID, data: FeeCategoryUpdate, db: AsyncSession = Depends(get_db),
):
    row = await fee_setup.update_category(db, category_id, data)
    return APIResponse(data=FeeCategoryResponse.model_validate(row), message="Fee category saved")


@router.delete("/fee-categories/{category_id}", response_model=APIResponse[None])
@require_role(Role.SCHOOL_ADMIN)
async def delete_fee_category(category_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    await fee_setup.delete_category(db, category_id)
    return APIResponse(message="Fee category removed. Its fees keep working.")


@router.get("/students/{student_id}/fee-arrangements",
            response_model=APIResponse[list[FeeArrangementResponse]])
@require_role(Role.SCHOOL_ADMIN)
async def list_fee_arrangements(student_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    rows = await fee_setup.list_arrangements(db, student_id)
    return APIResponse(data=[FeeArrangementResponse.model_validate(r) for r in rows])


@router.post("/students/{student_id}/fee-arrangements",
             response_model=APIResponse[FeeArrangementResponse])
@require_role(Role.SCHOOL_ADMIN)
async def set_fee_arrangement(
    student_id: uuid.UUID, data: FeeArrangementSet, db: AsyncSession = Depends(get_db),
):
    row = await fee_setup.set_arrangement(db, student_id, data)
    return APIResponse(data=FeeArrangementResponse.model_validate(row),
                       message="Fee arrangement saved. It applies to invoices from now on.")


@router.delete("/students/{student_id}/fee-arrangements/{arrangement_id}",
               response_model=APIResponse[None])
@require_role(Role.SCHOOL_ADMIN)
async def remove_fee_arrangement(
    student_id: uuid.UUID, arrangement_id: uuid.UUID, db: AsyncSession = Depends(get_db),
):
    await fee_setup.remove_arrangement(db, student_id, arrangement_id)
    return APIResponse(message="Fee arrangement removed")


def _adjustment_response(row, currency: str = "") -> FeeAdjustmentResponse:
    out = FeeAdjustmentResponse.model_validate(row)
    out.summary = fee_setup.describe_adjustment(row, currency)
    return out


@router.get("/fee-adjustments", response_model=APIResponse[list[FeeAdjustmentResponse]])
@require_role(Role.SCHOOL_ADMIN)
async def list_fee_adjustments(db: AsyncSession = Depends(get_db)):
    rows = await fee_setup.list_adjustments(db)
    return APIResponse(data=[_adjustment_response(r) for r in rows])


@router.post("/fee-adjustments", response_model=APIResponse[FeeAdjustmentResponse])
@require_role(Role.SCHOOL_ADMIN)
async def create_fee_adjustment(data: FeeAdjustmentCreate, db: AsyncSession = Depends(get_db)):
    row = await fee_setup.create_adjustment(db, data)
    return APIResponse(data=_adjustment_response(row),
                       message="Saved. It applies to invoices generated from now on.")


@router.put("/fee-adjustments/{adjustment_id}", response_model=APIResponse[FeeAdjustmentResponse])
@require_role(Role.SCHOOL_ADMIN)
async def update_fee_adjustment(
    adjustment_id: uuid.UUID, data: FeeAdjustmentUpdate, db: AsyncSession = Depends(get_db),
):
    row = await fee_setup.update_adjustment(db, adjustment_id, data)
    return APIResponse(data=_adjustment_response(row),
                       message="Saved. Invoices already issued keep their discount.")


@router.delete("/fee-adjustments/{adjustment_id}", response_model=APIResponse[None])
@require_role(Role.SCHOOL_ADMIN)
async def delete_fee_adjustment(adjustment_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    await fee_setup.delete_adjustment(db, adjustment_id)
    return APIResponse(message="Removed. Invoices already issued keep their discount.")


# =========================================================================
# Payment reminders (school-finance phase 4)
# =========================================================================

from app.schemas.billing_reminders import (  # noqa: E402
    InvoiceMessage,
    ReminderHoldCreate,
    ReminderHoldResponse,
    ReminderPolicy,
)
from app.services import billing_reminder_service as reminders  # noqa: E402


@router.get("/reminder-policy", response_model=APIResponse[ReminderPolicy])
@require_role(Role.SCHOOL_ADMIN)
async def get_reminder_policy(db: AsyncSession = Depends(get_db)):
    from app.models import Tenant

    tenant = await db.get(Tenant, get_tenant_id())
    return APIResponse(data=ReminderPolicy(**reminders.get_policy(tenant)))


@router.put("/reminder-policy", response_model=APIResponse[ReminderPolicy])
@require_role(Role.SCHOOL_ADMIN)
async def save_reminder_policy(data: ReminderPolicy, db: AsyncSession = Depends(get_db)):
    policy = await reminders.save_policy(db, data.model_dump())
    message = "Payment reminders saved." if policy["enabled"] else "Payment reminders are off."
    return APIResponse(data=ReminderPolicy(**policy), message=message)


@router.get("/students/{student_id}/reminder-holds",
            response_model=APIResponse[list[ReminderHoldResponse]])
@require_role(Role.SCHOOL_ADMIN)
async def list_reminder_holds(student_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    rows = await reminders.list_holds(db, student_id)
    return APIResponse(data=[ReminderHoldResponse.model_validate(r) for r in rows])


@router.post("/students/{student_id}/reminder-holds",
             response_model=APIResponse[list[ReminderHoldResponse]])
@require_role(Role.SCHOOL_ADMIN)
async def create_reminder_hold(
    student_id: uuid.UUID, data: ReminderHoldCreate, db: AsyncSession = Depends(get_db),
):
    rows = await reminders.create_hold(db, student_id, data.until_date, data.reason,
                                       include_siblings=data.include_siblings)
    until = data.until_date.strftime("%d %b %Y")
    others = len(rows) - 1
    message = f"Reminders paused until {until}" + (
        f" for this family ({len(rows)} children)." if others else ".")
    return APIResponse(data=[ReminderHoldResponse.model_validate(r) for r in rows], message=message)


@router.delete("/reminder-holds/{hold_id}", response_model=APIResponse[None])
@require_role(Role.SCHOOL_ADMIN)
async def end_reminder_hold(hold_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    await reminders.end_hold(db, hold_id)
    return APIResponse(message="Reminders resumed.")


@router.get("/invoices/{invoice_id}/messages", response_model=APIResponse[list[InvoiceMessage]])
@require_role(Role.SCHOOL_ADMIN)
async def invoice_messages(invoice_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """What was sent to the family about this invoice: when, how, and
    whether it went out."""
    invoice = await get_billing_service().get_invoice(db, invoice_id)
    entries = await reminders.invoice_timeline(db, invoice)
    return APIResponse(data=[InvoiceMessage(when=e.when, what=e.what, channel=e.channel,
                                            recipient=e.recipient, status=e.status, tone=e.tone,
                                            detail=e.detail) for e in entries])
