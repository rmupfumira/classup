"""Billing API endpoints."""

import uuid
from datetime import date
from decimal import Decimal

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
    AccountCreditResponse,
    AllocationPolicyIn,
    AllocationPolicyResponse,
    CreditMatch,
    CreditNoteCreate,
    CreditNoteResponse,
    PaymentAllocationResponse,
    PaymentCreate,
    PaymentResponse,
    PaymentReverse,
    RefundCreate,
    RefundResponse,
    StudentStatement,
    UnmatchedPaymentResponse,
)
from app.schemas.common import APIResponse, PaginationMeta
from app.services import billing_credit_service as credit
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
        income_account_id=getattr(item, "income_account_id", None),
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
        amount_credited=invoice.amount_credited or 0,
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


def _allocation_response(a, invoice_number: str | None = None) -> PaymentAllocationResponse:
    return PaymentAllocationResponse(
        id=a.id, payment_id=a.payment_id, invoice_id=a.invoice_id,
        invoice_number=invoice_number, amount=a.amount, source=a.source,
        created_at=a.created_at,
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
        reversed_at=payment.reversed_at,
        reversal_reason=payment.reversal_reason,
        unmatched_amount=getattr(payment, "unmatched_amount", None),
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
    response = _build_invoice_response(invoice)
    # A payment can be split over invoices: list what was matched here.
    by_payment: dict = {}
    for row in await credit.allocations_for_invoice(db, invoice_id):
        pay, alloc = row["payment"], row["allocation"]
        if pay.reversed_at is not None:
            continue
        by_payment.setdefault(pay.id, (pay, []))[1].append(alloc)
    if by_payment:
        payments = []
        for pay, allocs in by_payment.values():
            item = _build_payment_response(pay)
            item.allocations = [_allocation_response(a, invoice.invoice_number) for a in allocs]
            payments.append(item)
        response.payments = payments
    return APIResponse(data=response)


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
    unmatched = getattr(payment, "unmatched_amount", None) or 0
    if getattr(payment, "replayed", False):
        message = "Payment already recorded."
    else:
        message = "Payment recorded."
        if unmatched > 0:
            message += (f" {unmatched:,.2f} is held as account credit"
                        " (see Payments not yet matched).")
        if linked:
            message += " Income posted to Accounting."
    return APIResponse(data=response, message=message)


@router.delete("/payments/{payment_id}", response_model=APIResponse)
@require_role(Role.SCHOOL_ADMIN)
async def delete_payment(
    payment_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Remove a payment entered by mistake (wrong learner, typed twice).

    DELETE vs reverse: DELETE is for an entry that should never have
    existed. It soft-deletes the payment (kept in the database, gone from
    every screen and total), releases its matches and removes its
    accounting rows, as if it was never recorded. It is refused once the
    payment has been reversed or its money refunded. Money that really
    came in and then failed (bounced cheque, recalled EFT) is reversed
    instead (POST /payments/{id}/reverse): the payment stays on record,
    marked reversed with the reason, and the books get counter-entries.
    """
    service = get_billing_service()
    await service.delete_payment(db, payment_id)
    return APIResponse(message="Payment removed")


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


# =========================================================================
# Payments, credits, refunds (school-finance phase 5)
#
# School admins only, except account credit, which a parent may read for
# their own child. Teachers get 403 from require_role on every route.
# =========================================================================

async def _student_or_404(db: AsyncSession, student_id: uuid.UUID) -> None:
    from app.exceptions import NotFoundException
    from app.models import Student

    found = (await db.execute(select(Student.id).where(
        Student.id == student_id, Student.tenant_id == get_tenant_id(),
        Student.deleted_at.is_(None),
    ))).first()
    if found is None:
        raise NotFoundException("Student not found")


async def _payment_or_404(db: AsyncSession, payment_id: uuid.UUID):
    from app.exceptions import NotFoundException
    from app.models import BillingPayment

    payment = (await db.execute(
        select(BillingPayment).where(
            BillingPayment.id == payment_id, BillingPayment.tenant_id == get_tenant_id(),
            BillingPayment.deleted_at.is_(None),
        ).execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if payment is None:
        raise NotFoundException("Payment not found")
    return payment


def _unmatched_response(row) -> UnmatchedPaymentResponse:
    return UnmatchedPaymentResponse(
        payment=_build_payment_response(row["payment"]),
        student_id=row["payment"].student_id,
        student_name=row["student_name"],
        unmatched_amount=row["unmatched"],
    )


def _credit_note_response(note, invoice_number: str | None = None,
                          moved=None) -> CreditNoteResponse:
    out = CreditNoteResponse.model_validate(note)
    out.invoice_number = invoice_number
    if moved is not None:
        out.moved_to_credit = moved
    return out


@router.get("/allocation-policy", response_model=APIResponse[AllocationPolicyResponse])
@require_role(Role.SCHOOL_ADMIN)
async def get_allocation_policy(db: AsyncSession = Depends(get_db)):
    """How a payment is matched to invoices: oldest invoice first, or by hand."""
    from app.models import Tenant

    tenant = await db.get(Tenant, get_tenant_id())
    return APIResponse(data=AllocationPolicyResponse(
        allocation_policy=credit.allocation_policy(tenant)))


@router.put("/allocation-policy", response_model=APIResponse[AllocationPolicyResponse])
@require_role(Role.SCHOOL_ADMIN)
async def save_allocation_policy(data: AllocationPolicyIn, db: AsyncSession = Depends(get_db)):
    policy = await credit.save_allocation_policy(db, data.allocation_policy)
    message = ("Payments go to the oldest invoice first." if policy == "oldest_first"
               else "Payments go only to the invoice you choose; the rest is held as credit.")
    return APIResponse(data=AllocationPolicyResponse(allocation_policy=policy), message=message)


@router.get("/unmatched-payments", response_model=APIResponse[list[UnmatchedPaymentResponse]])
@require_role(Role.SCHOOL_ADMIN)
async def list_unmatched_payments(
    student_id: uuid.UUID | None = Query(None), db: AsyncSession = Depends(get_db),
):
    """Payments not yet matched to an invoice (the account credit)."""
    rows = await credit.unmatched_payments(db, student_id=student_id)
    return APIResponse(data=[_unmatched_response(r) for r in rows])


@router.get("/students/{student_id}/account-credit",
            response_model=APIResponse[AccountCreditResponse])
@require_role(Role.SCHOOL_ADMIN, Role.PARENT)
async def get_account_credit(student_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """The learner's account credit. Parents: own children only, and
    without the payment list (the bursar's working view)."""
    from app.services.billing_service import _ensure_parent_owns_student

    await _student_or_404(db, student_id)
    is_parent = await _ensure_parent_owns_student(db, student_id)
    amount = max(await credit.learner_credit(db, student_id), credit.ZERO)
    rows = [] if is_parent else await credit.unmatched_payments(db, student_id=student_id)
    return APIResponse(data=AccountCreditResponse(
        student_id=student_id, account_credit=amount,
        unmatched_payments=[_unmatched_response(r) for r in rows],
    ))


@router.post("/match", response_model=APIResponse[InvoiceResponse])
@require_role(Role.SCHOOL_ADMIN)
async def match_credit(data: CreditMatch, db: AsyncSession = Depends(get_db)):
    """Match account credit to an invoice (everything owed, or part)."""
    invoice, amount = await credit.match_credit(db, data.invoice_id, data.amount,
                                                payment_id=data.payment_id)
    invoice = await get_billing_service().get_invoice(db, data.invoice_id, view=True)
    response = _build_invoice_response(invoice)
    await db.commit()
    return APIResponse(data=response,
                       message=f"{amount:,.2f} matched to {response.invoice_number}.")


@router.get("/payments/{payment_id}/allocations",
            response_model=APIResponse[list[PaymentAllocationResponse]])
@require_role(Role.SCHOOL_ADMIN)
async def payment_allocations(payment_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """Where one payment went: the invoices it paid."""
    await _payment_or_404(db, payment_id)
    rows = await credit.allocations_for_payment(db, payment_id)
    return APIResponse(data=[_allocation_response(r["allocation"], r["invoice_number"])
                             for r in rows])


@router.get("/invoices/{invoice_id}/allocations",
            response_model=APIResponse[list[PaymentAllocationResponse]])
@require_role(Role.SCHOOL_ADMIN)
async def invoice_allocations(invoice_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """The payments matched to one invoice."""
    invoice = await get_billing_service().get_invoice(db, invoice_id, view=True)
    rows = await credit.allocations_for_invoice(db, invoice.id)
    return APIResponse(data=[_allocation_response(r["allocation"], invoice.invoice_number)
                             for r in rows])


@router.post("/payments/{payment_id}/reverse", response_model=APIResponse[PaymentResponse])
@require_role(Role.SCHOOL_ADMIN)
async def reverse_payment(payment_id: uuid.UUID, data: PaymentReverse,
                          db: AsyncSession = Depends(get_db)):
    """A payment that didn't go through (bounced cheque, recalled EFT).
    Kept on record as reversed; the invoices it paid are owed again."""
    await credit.reverse_payment(db, payment_id, data.reason)
    payments, _ = await get_billing_service().get_payments(db, page=1, page_size=1,
                                                         payment_ids=[payment_id])
    response = _build_payment_response(payments[0])
    await db.commit()
    return APIResponse(data=response,
                       message="Payment reversed. The invoices it paid are owed again.")


@router.get("/invoices/{invoice_id}/credit-notes",
            response_model=APIResponse[list[CreditNoteResponse]])
@require_role(Role.SCHOOL_ADMIN)
async def invoice_credit_notes(invoice_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    invoice = await get_billing_service().get_invoice(db, invoice_id, view=True)
    notes = await credit.credit_notes_for_invoice(db, invoice.id)
    return APIResponse(data=[_credit_note_response(n, invoice.invoice_number) for n in notes])


@router.post("/invoices/{invoice_id}/credit-notes", response_model=APIResponse[CreditNoteResponse])
@require_role(Role.SCHOOL_ADMIN)
async def issue_credit_note(invoice_id: uuid.UUID, data: CreditNoteCreate,
                            db: AsyncSession = Depends(get_db)):
    """Reduce what is owed on an issued invoice."""
    note, moved = await credit.issue_credit_note(db, invoice_id, data.amount, data.reason,
                                                 issued_on=data.issued_on)
    invoice = await get_billing_service().get_invoice(db, invoice_id, view=True)
    response = _credit_note_response(note, invoice.invoice_number, moved)
    await db.commit()
    message = f"Credit note {response.credit_note_number} issued."
    if moved > 0:
        message += f" {moved:,.2f} already paid is now held as account credit."
    return APIResponse(data=response, message=message)


@router.get("/credit-notes", response_model=APIResponse[list[CreditNoteResponse]])
@require_role(Role.SCHOOL_ADMIN)
async def list_credit_notes(student_id: uuid.UUID | None = Query(None),
                            db: AsyncSession = Depends(get_db)):
    from app.models import BillingInvoice

    notes = await credit.list_credit_notes(db, student_id=student_id)
    numbers = dict((await db.execute(select(BillingInvoice.id, BillingInvoice.invoice_number).where(
        BillingInvoice.tenant_id == get_tenant_id(),
        BillingInvoice.id.in_({n.invoice_id for n in notes}),
    ))).all()) if notes else {}
    return APIResponse(data=[_credit_note_response(n, numbers.get(n.invoice_id)) for n in notes])


@router.get("/students/{student_id}/refunds", response_model=APIResponse[list[RefundResponse]])
@require_role(Role.SCHOOL_ADMIN)
async def list_refunds(student_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    await _student_or_404(db, student_id)
    rows = await credit.list_refunds(db, student_id=student_id)
    return APIResponse(data=[RefundResponse.model_validate(r) for r in rows])


@router.post("/students/{student_id}/refunds", response_model=APIResponse[RefundResponse])
@require_role(Role.SCHOOL_ADMIN)
async def record_refund(student_id: uuid.UUID, data: RefundCreate,
                        db: AsyncSession = Depends(get_db)):
    """Pay account credit back to the family (never more than the credit)."""
    refund = await credit.record_refund(
        db, student_id, data.amount, reason=data.reason, refund_date=data.refund_date,
        payment_method=data.payment_method.value, reference_number=data.reference_number,
        idempotency_key=data.idempotency_key,
    )
    response = RefundResponse.model_validate(refund)
    replayed = getattr(refund, "replayed", False)
    linked = getattr(refund, "accounting_linked", False)
    await db.commit()
    if replayed:
        message = "Refund already recorded."
    else:
        message = "Refund recorded." + (" Posted to Accounting (Fee refunds)." if linked else "")
    return APIResponse(data=response, message=message)


# =========================================================================
# Payment arrangements (school-finance phase 6)
#
# School admins write; parents read their own children's arrangements
# (without the school's notes). Teachers get 403 from require_role.
# An arrangement never changes an invoice.
# =========================================================================

from app.schemas.billing_plans import (  # noqa: E402
    CoveredInvoiceResponse,
    InstalmentResponse,
    PaymentPlanCancel,
    PaymentPlanCreate,
    PaymentPlanPreview,
    PaymentPlanResponse,
    PaymentPlanSettings,
)
from app.services import billing_plan_service as plan_service  # noqa: E402


def _instalment_response(i) -> InstalmentResponse:
    return InstalmentResponse(id=i.id, sequence=i.sequence, due_date=i.due_date, amount=i.amount,
                              paid=i.paid, remaining=i.remaining, state=i.state, words=i.words)


def _plan_response(v, *, for_parent: bool = False) -> PaymentPlanResponse:
    p = v.plan
    nxt = v.next_instalment if v.is_open else None
    return PaymentPlanResponse(
        id=p.id, student_id=p.student_id, status=v.status, status_words=v.status_words,
        total_amount=v.total, paid=v.paid, remaining=v.remaining, start_date=p.start_date,
        frequency=p.frequency, notes=None if for_parent else p.notes, created_at=p.created_at,
        completed_at=p.completed_at, broken_at=p.broken_at, cancelled_at=p.cancelled_at,
        cancel_reason=None if for_parent else p.cancel_reason,
        next_instalment=_instalment_response(nxt) if nxt else None,
        instalments=[_instalment_response(i) for i in v.instalments],
        invoices=[CoveredInvoiceResponse(**c.__dict__) for c in v.covered],
    )


@router.get("/payment-plan-settings", response_model=APIResponse[PaymentPlanSettings])
@require_role(Role.SCHOOL_ADMIN)
async def get_payment_plan_settings(db: AsyncSession = Depends(get_db)):
    from app.models import Tenant

    tenant = await db.get(Tenant, get_tenant_id())
    return APIResponse(data=PaymentPlanSettings(
        broken_after_days=plan_service.broken_after_days(tenant)))


@router.put("/payment-plan-settings", response_model=APIResponse[PaymentPlanSettings])
@require_role(Role.SCHOOL_ADMIN)
async def save_payment_plan_settings(data: PaymentPlanSettings, db: AsyncSession = Depends(get_db)):
    saved = await plan_service.save_settings(db, data.broken_after_days)
    await db.commit()
    return APIResponse(data=PaymentPlanSettings(**saved), message=(
        f"An arrangement counts as broken once an instalment is {saved['broken_after_days']} "
        "days overdue."))


@router.get("/payment-plans", response_model=APIResponse[list[PaymentPlanResponse]])
@require_role(Role.SCHOOL_ADMIN)
async def list_payment_plans(
    status: str | None = Query(None, pattern="^(ACTIVE|COMPLETED|CANCELLED|BROKEN)$"),
    db: AsyncSession = Depends(get_db),
):
    """Every arrangement at the school, newest first (optionally one status,
    as stored; the response shows each one's status for today)."""
    rows = await plan_service.list_plans(db, statuses=[status] if status else None)
    return APIResponse(data=[_plan_response(v) for v in rows])


@router.get("/students/{student_id}/payment-plans",
            response_model=APIResponse[list[PaymentPlanResponse]])
@require_role(Role.SCHOOL_ADMIN, Role.PARENT)
async def student_payment_plans(student_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """A learner's arrangements, newest first. Parents: own children only."""
    from app.services.billing_service import _ensure_parent_owns_student

    await _student_or_404(db, student_id)
    is_parent = await _ensure_parent_owns_student(db, student_id)
    rows = await plan_service.list_for_student(db, student_id)
    return APIResponse(data=[_plan_response(v, for_parent=is_parent) for v in rows])


@router.get("/students/{student_id}/payment-plans/preview",
            response_model=APIResponse[PaymentPlanPreview])
@require_role(Role.SCHOOL_ADMIN)
async def preview_payment_plan(
    student_id: uuid.UUID,
    invoice_ids: list[uuid.UUID] | None = Query(None),
    amount: Decimal | None = Query(None, gt=0),
    start_date: date | None = Query(None),
    instalment_count: int | None = Query(None, ge=1, le=36),
    frequency: str = Query("MONTHLY", pattern="^(MONTHLY|FORTNIGHTLY|WEEKLY)$"),
    db: AsyncSession = Depends(get_db),
):
    """The instalments an arrangement would have, without saving anything."""
    t = await plan_service.plan_terms(
        db, student_id, invoice_ids=invoice_ids, amount=amount, start_date=start_date,
        instalment_count=instalment_count, frequency=frequency)
    from app.services import billing_credit_service as _credit

    return APIResponse(data=PaymentPlanPreview(
        total_amount=t["total"], owed_on_invoices=t["owed_total"], frequency=t["frequency"],
        invoices=[CoveredInvoiceResponse(invoice_id=i.id, invoice_number=i.invoice_number,
                                         status=i.status, balance=_credit.open_balance(i),
                                         owed_at_start=_credit.open_balance(i))
                  for i in t["invoices"]],
        instalments=[InstalmentResponse(sequence=n, due_date=d, amount=a, remaining=a,
                                        state="UPCOMING", words=f"Due {plan_service.fmt(d)}")
                     for n, (d, a) in enumerate(t["instalments"], start=1)],
    ))


@router.post("/students/{student_id}/payment-plans", response_model=APIResponse[PaymentPlanResponse])
@require_role(Role.SCHOOL_ADMIN)
async def create_payment_plan(student_id: uuid.UUID, data: PaymentPlanCreate,
                              db: AsyncSession = Depends(get_db)):
    """Agree a payment arrangement. The invoices it covers don't change."""
    plan = await plan_service.create_plan(
        db, student_id, invoice_ids=data.invoice_ids, amount=data.amount,
        start_date=data.start_date, instalment_count=data.instalment_count,
        frequency=data.frequency,
        instalments=[i.model_dump() for i in data.instalments] if data.instalments else None,
        notes=data.notes,
    )
    from app.services import notification_outbox_service as outbox

    view = await plan_service.get_view(db, plan.id)
    response = _plan_response(view)
    await db.commit()
    await outbox.kick_pending(db)  # the family's "arrangement agreed" notice
    return APIResponse(data=response, message=(
        f"Payment arrangement saved: {view.count} instalment{'s' if view.count != 1 else ''} "
        f"of {view.total:,.2f} in total."))


@router.get("/payment-plans/{plan_id}", response_model=APIResponse[PaymentPlanResponse])
@require_role(Role.SCHOOL_ADMIN, Role.PARENT)
async def get_payment_plan(plan_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    from app.exceptions import NotFoundException
    from app.services.billing_service import _ensure_parent_owns_student

    view = await plan_service.get_view(db, plan_id)
    try:
        is_parent = await _ensure_parent_owns_student(db, view.plan.student_id)
    except NotFoundException:
        raise NotFoundException("Payment arrangement not found")
    return APIResponse(data=_plan_response(view, for_parent=is_parent))


@router.post("/payment-plans/{plan_id}/cancel", response_model=APIResponse[PaymentPlanResponse])
@require_role(Role.SCHOOL_ADMIN)
async def cancel_payment_plan(plan_id: uuid.UUID, data: PaymentPlanCancel,
                              db: AsyncSession = Depends(get_db)):
    """Stop an arrangement. Its invoices get their normal reminders again."""
    from app.services import notification_outbox_service as outbox

    await plan_service.cancel_plan(db, plan_id, data.reason)
    response = _plan_response(await plan_service.get_view(db, plan_id))
    await db.commit()
    await outbox.kick_pending(db)  # the family's "arrangement ended" notice
    return APIResponse(data=response, message=(
        "Arrangement cancelled. The invoices are unchanged and get the normal reminders again."))
