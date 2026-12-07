"""Fee reports API (school-finance phase 7): read-only JSON for the
principal and the bursar. School admins only (teachers and parents get
403); the router is mounted under ``/api/v1/billing/reports`` behind the
billing feature gate. Figures come from ``billing_report_service``."""

from __future__ import annotations

import uuid
from dataclasses import asdict
from datetime import date

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.exceptions import ValidationException
from app.models.user import Role
from app.schemas.common import APIResponse
from app.services import billing_report_service as reports
from app.services.billing_report_service import ReportFilters
from app.utils.permissions import require_role

router = APIRouter()


def report_filters(
    date_from: date | None = Query(None, description="From (inclusive)"),
    date_to: date | None = Query(None, description="To (inclusive)"),
    class_id: uuid.UUID | None = None,
    grade_level_id: uuid.UUID | None = None,
    category_id: uuid.UUID | None = None,
    status: str | None = Query(None, description="Invoice status (invoices register)"),
    method: str | None = Query(None, description="Payment method (payments register)"),
    plan_status: str | None = Query(
        None, description="Arrangement status: ACTIVE, BROKEN, COMPLETED or CANCELLED"),
) -> ReportFilters:
    return ReportFilters(date_from=date_from, date_to=date_to, class_id=class_id,
                         grade_level_id=grade_level_id, category_id=category_id,
                         status=(status or "").upper() or None, method=(method or "").upper() or None,
                         plan_status=(plan_status or "").upper() or None)


def parse_month(month: str | None) -> tuple[int | None, int | None]:
    """``YYYY-MM`` -> (year, month); empty -> (None, None) = next month."""
    if not month:
        return None, None
    try:
        y, m = (int(x) for x in month.split("-", 1))
        date(y, m, 1)
    except (TypeError, ValueError):
        raise ValidationException("Choose a month as YYYY-MM") from None
    return y, m


def overview_data(ov: reports.Overview) -> dict:
    data = asdict(ov)
    data["net_billed"] = ov.net_billed
    data["collection_rate"] = ov.collection_rate
    return data


def expected_data(exp: reports.ExpectedIncome) -> dict:
    data = asdict(exp)
    data["label"] = exp.label
    data["month_key"] = exp.month_key
    return data


@router.get("/overview", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN)
async def fee_overview(f: ReportFilters = Depends(report_filters),
                       db: AsyncSession = Depends(get_db)):
    """Billed, collected, collection rate, outstanding, overdue, credit
    notes, refunds and account credit held, for invoices issued in the
    date range (all time when none)."""
    return APIResponse(data=overview_data(await reports.overview(db, f)))


@router.get("/expected-income", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN)
async def expected_income(month: str | None = Query(None, description="YYYY-MM (default next month)"),
                          f: ReportFilters = Depends(report_filters),
                          db: AsyncSession = Depends(get_db)):
    """What the fee engine would bill for the month (not yet billed)."""
    y, m = parse_month(month)
    return APIResponse(data=expected_data(await reports.expected_income(db, y, m, f)))


@router.get("/outstanding", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN)
async def outstanding(f: ReportFilters = Depends(report_filters),
                      db: AsyncSession = Depends(get_db)):
    """Outstanding fees by age, per learner, with parent contact."""
    return APIResponse(data=await reports.outstanding_by_age(db, f))


@router.get("/invoices", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN)
async def invoice_register(f: ReportFilters = Depends(report_filters),
                           db: AsyncSession = Depends(get_db)):
    return APIResponse(data=await reports.invoice_register(db, f))


@router.get("/payments", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN)
async def payment_register(f: ReportFilters = Depends(report_filters),
                           db: AsyncSession = Depends(get_db)):
    return APIResponse(data=await reports.payment_register(db, f))


@router.get("/credits", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN)
async def credit_register(f: ReportFilters = Depends(report_filters),
                          db: AsyncSession = Depends(get_db)):
    """Credit notes and refunds."""
    return APIResponse(data=await reports.credit_register(db, f))


@router.get("/discounts", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN)
async def discounts(f: ReportFilters = Depends(report_filters),
                    db: AsyncSession = Depends(get_db)):
    """Discounts and bursaries by type and by learner."""
    return APIResponse(data=await reports.discounts(db, f))


@router.get("/monthly", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN)
async def monthly(f: ReportFilters = Depends(report_filters),
                  db: AsyncSession = Depends(get_db)):
    """Per month: billed, collected, credit notes, refunds, closing owed."""
    return APIResponse(data=await reports.monthly_summary(db, f))


@router.get("/arrangements", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN)
async def arrangements(f: ReportFilters = Depends(report_filters),
                       db: AsyncSession = Depends(get_db)):
    """Payment arrangements agreed in the date range: amount covered,
    instalments, paid so far, next instalment, missed instalments and
    today's status (no cancel reasons or notes)."""
    return APIResponse(data=await reports.arrangements(db, f))
