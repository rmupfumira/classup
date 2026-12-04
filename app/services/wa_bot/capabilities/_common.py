"""Small helpers shared by the capability modules (no business rules)."""

from __future__ import annotations

import uuid
from decimal import Decimal

from pydantic import ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.wa_bot import cards
from app.services.wa_bot.capabilities.runtime import FactSpec
from app.services.wa_bot.errors import CapabilityError, ErrorCode
from app.services.wa_bot.facts import FactKind, Money

# Requests reject unknown fields: the model can't smuggle extra inputs.
STRICT = ConfigDict(extra="forbid", frozen=True)


async def tenant_row(session: AsyncSession, tenant_id: uuid.UUID):
    from app.models import Tenant

    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise CapabilityError(ErrorCode.NOT_ALLOWED, "tenant missing")
    return tenant


async def currency_code(session: AsyncSession, tenant_id: uuid.UUID) -> str:
    """The ISO currency school fees are in (jurisdiction_service)."""
    from app.services.jurisdiction_service import billing_currency_code

    return await billing_currency_code(session, await tenant_row(session, tenant_id))


async def student_names(session: AsyncSession, tenant_id: uuid.UUID,
                        student_id: uuid.UUID) -> tuple[str, str, uuid.UUID | None]:
    """(first name, full name, class id) of a child already authorised by
    the capability layer."""
    from app.models import Student

    row = (await session.execute(
        select(Student.first_name, Student.last_name, Student.class_id).where(
            Student.id == student_id, Student.tenant_id == tenant_id,
            Student.deleted_at.is_(None),
        )
    )).one_or_none()
    if row is None:
        raise CapabilityError(ErrorCode.NOT_ALLOWED, "child not found")
    return row.first_name, f"{row.first_name} {row.last_name}".strip(), row.class_id


def money_fact(label: str, currency: str, amount: Decimal) -> FactSpec:
    amount = Decimal(amount)
    return FactSpec(FactKind.MONEY, Money(amount, currency), cards.money(currency, amount), label)


def balance_fact(label: str, currency: str, amount: Decimal, locale: str) -> FactSpec:
    """A balance: the value keeps its sign, the display says "in credit"
    instead of a minus (the portal's wording)."""
    amount = Decimal(amount)
    return FactSpec(FactKind.MONEY, Money(amount, currency),
                    cards.balance_money(currency, amount, locale), label)


def date_fact(label: str, value, locale: str) -> FactSpec:
    return FactSpec(FactKind.DATE, value, cards.fmt_date(value, locale), label)


def status_fact(label: str, status: str, locale: str) -> FactSpec:
    return FactSpec(FactKind.STATUS, str(status), cards.status_label(status, locale), label)


def count_fact(label: str, n: int) -> FactSpec:
    return FactSpec(FactKind.COUNT, int(n), str(int(n)), label)


def no_data_fact(label: str) -> FactSpec:
    return FactSpec(FactKind.NO_DATA, None, "", label)


def base_url() -> str:
    from app.config import get_settings

    return get_settings().app_base_url.rstrip("/")
