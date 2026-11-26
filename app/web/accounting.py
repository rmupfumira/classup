"""Accounting web routes — server-rendered pages for the school's
accounting module.

The first screen of the dashboard, expenses, income, banks and chart of
accounts pages is embedded in the page as JSON (``initial``), built by the
very same API functions the page's JS calls, so the numbers are there on
first paint without a second round trip. After that the JS uses the API
as before (saving, deleting, reloading)."""

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1 import accounting as api
from app.database import get_db
from app.exceptions import ForbiddenException
from app.models.user import Role, User
from app.services.auth_service import get_auth_service
from app.templates_config import templates
from app.utils.permissions import PermissionChecker
from app.utils.tenant_context import (
    get_current_language,
    get_current_user_id_or_none,
    get_tenant_id_or_none,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/accounting", tags=["accounting"])


async def _current_user(db: AsyncSession) -> User | None:
    user_id = get_current_user_id_or_none()
    if not user_id:
        return None
    try:
        return await get_auth_service().get_current_user(db, user_id)
    except Exception:
        return None


def _require_school_admin(user: User | None) -> None:
    if not user or user.role not in (Role.SCHOOL_ADMIN.value, Role.SUPER_ADMIN.value):
        raise ForbiddenException("Access denied")


async def _tenant_currency(db: AsyncSession) -> tuple[str, str]:
    """(code, symbol) of the school's home currency: the fees currency."""
    from app.services.accounting_service import home_currency
    from app.services.jurisdiction_service import CURRENCY_SYMBOLS
    code = await home_currency(db, get_tenant_id_or_none())
    return (code, CURRENCY_SYMBOLS.get(code, code))


def _symbols() -> dict[str, str]:
    from app.services.jurisdiction_service import CURRENCY_SYMBOLS
    return {k: v for k, v in CURRENCY_SYMBOLS.items() if len(k) == 3}


def _transactions(db: AsyncSession, type_: str):
    """Same call the expenses/income pages make first:
    ``/api/v1/accounting/transactions?type=<type>&page_size=100``."""
    return api.list_transactions(
        type=type_, from_date=None, to_date=None, bank_account_id=None,
        account_id=None, vendor_id=None, search=None, page=1, page_size=100, db=db,
    )


def _ctx(request: Request, user: User, *, currency: tuple[str, str], **extra) -> dict:
    return {
        "request": request,
        "user": user,
        "current_language": get_current_language(),
        "permissions": PermissionChecker(user.role),
        "currency_code": currency[0],
        "currency_symbol": currency[1],
        "currency_symbols": _symbols(),
        **extra,
    }


async def _first_screen(
    db: AsyncSession, user: User, loaders: dict[str, Callable[[], Awaitable[Any]]]
) -> dict | None:
    """Run the API calls the page would make on load and return their
    ``data`` exactly as the API would send it. On any failure return None
    so the page falls back to fetching from the API itself."""
    out: dict[str, Any] = {}
    try:
        for key, load in loaders.items():
            resp = await load()
            out[key] = resp.model_dump(mode="json")["data"]
    except Exception:
        logger.exception("Accounting first screen failed; the page will fetch it")
        await db.rollback()
        await db.refresh(user)  # the rollback expired it; the template reads it
        return None
    return out


@router.get("", response_class=HTMLResponse)
async def dashboard(request: Request, db: AsyncSession = Depends(get_db)):
    user = await _current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _require_school_admin(user)
    currency = await _tenant_currency(db)
    initial = await _first_screen(db, user, {"dashboard": lambda: api.dashboard_summary(db=db)})
    return templates.TemplateResponse(
        "accounting/dashboard.html", _ctx(request, user, currency=currency, initial=initial),
    )


@router.get("/expenses", response_class=HTMLResponse)
async def expenses(request: Request, db: AsyncSession = Depends(get_db)):
    user = await _current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _require_school_admin(user)
    currency = await _tenant_currency(db)
    initial = await _first_screen(db, user, {
        "transactions": lambda: _transactions(db, "EXPENSE"),
        "accounts": lambda: api.list_accounts(type="EXPENSE", active_only=True, db=db),
        "banks": lambda: api.list_banks(active_only=True, with_balance=False, db=db),
        "vendors": lambda: api.list_vendors(active_only=True, search=None, db=db),
    })
    return templates.TemplateResponse(
        "accounting/expenses.html", _ctx(request, user, currency=currency, initial=initial),
    )


@router.get("/income", response_class=HTMLResponse)
async def income(request: Request, db: AsyncSession = Depends(get_db)):
    user = await _current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _require_school_admin(user)
    currency = await _tenant_currency(db)
    initial = await _first_screen(db, user, {
        "transactions": lambda: _transactions(db, "INCOME"),
        "accounts": lambda: api.list_accounts(type="INCOME", active_only=True, db=db),
        "banks": lambda: api.list_banks(active_only=True, with_balance=False, db=db),
    })
    return templates.TemplateResponse(
        "accounting/income.html", _ctx(request, user, currency=currency, initial=initial),
    )


@router.get("/vendors", response_class=HTMLResponse)
async def vendors(request: Request, db: AsyncSession = Depends(get_db)):
    user = await _current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _require_school_admin(user)
    currency = await _tenant_currency(db)
    return templates.TemplateResponse("accounting/vendors.html", _ctx(request, user, currency=currency))


@router.get("/accounts", response_class=HTMLResponse)
async def accounts(request: Request, db: AsyncSession = Depends(get_db)):
    user = await _current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _require_school_admin(user)
    currency = await _tenant_currency(db)
    initial = await _first_screen(db, user, {
        "accounts": lambda: api.list_accounts(type=None, active_only=False, db=db),
    })
    return templates.TemplateResponse(
        "accounting/accounts.html", _ctx(request, user, currency=currency, initial=initial),
    )


@router.get("/banks", response_class=HTMLResponse)
async def banks(request: Request, db: AsyncSession = Depends(get_db)):
    user = await _current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _require_school_admin(user)
    currency = await _tenant_currency(db)
    initial = await _first_screen(db, user, {
        "banks": lambda: api.list_banks(active_only=True, with_balance=True, db=db),
    })
    return templates.TemplateResponse(
        "accounting/banks.html", _ctx(request, user, currency=currency, initial=initial),
    )


@router.get("/reports", response_class=HTMLResponse)
async def reports(request: Request, db: AsyncSession = Depends(get_db)):
    user = await _current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _require_school_admin(user)
    currency = await _tenant_currency(db)
    return templates.TemplateResponse("accounting/reports.html", _ctx(request, user, currency=currency))
