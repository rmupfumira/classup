"""Accounting service — chart of accounts, banks, vendors, transactions, reports.

Single-entry accounting for small/medium schools. Each transaction row is
one money movement. P&L / cash position reports are derived by aggregating
these rows.
"""

from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, desc, func, literal, or_, select, union_all, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, lazyload, selectinload

from app.exceptions import NotFoundException, ValidationException
from app.models import (
    AccountType,
    AccountingTransaction,
    BankAccount,
    BankAccountType,
    ChartAccount,
    TransactionType,
    Vendor,
)
from app.services import finance_audit
from app.utils.tenant_context import get_current_user_id_or_none, get_tenant_id

# Fields recorded in the financial audit log (before / after).
ACCOUNT_AUDIT_FIELDS = ("code", "name", "type", "description", "is_active", "invoice_only")
BANK_AUDIT_FIELDS = (
    "name", "bank_name", "account_number", "branch_code", "account_type", "currency",
    "opening_balance", "opening_balance_date", "is_default", "is_active", "notes",
)
VENDOR_AUDIT_FIELDS = (
    "name", "contact_person", "email", "phone", "address", "vat_number", "banking_details",
    "notes", "is_active",
)
TX_AUDIT_FIELDS = (
    "date", "type", "amount", "currency", "account_id", "bank_account_id",
    "transfer_to_bank_account_id", "vendor_id", "student_id", "description", "reference",
    "vat_amount", "vat_rate",
)
_TX_WORDS = {"INCOME": "Money in", "EXPENSE": "Expense", "TRANSFER": "Transfer"}


def _tx_summary(tx, verb: str) -> str:
    what = _TX_WORDS.get(tx.type, "Transaction")
    text = f"{what} of {finance_audit.money_words(tx.amount, tx.currency)} {verb}"
    return text + (f": {tx.description}" if tx.description else "")

logger = logging.getLogger(__name__)


# Code prefix conventions:
#   1xxx = Assets / banks
#   2xxx = Liabilities
#   4xxx = Income
#   5xxx = Expenses
DEFAULT_INCOME_ACCOUNTS: list[tuple[str, str, bool]] = [
    # (code, name, is_system)
    ("4000", "Tuition Fees", True),         # default target for billing payments
    ("4010", "Registration Fees", False),
    ("4020", "Uniform Sales", False),
    ("4030", "Donations", False),
    ("4040", "Fundraising", False),
    ("4050", "Government Grants", False),
    ("4900", "Other Income", False),
    # Contra-income: school fees paid back to families (billing refunds).
    ("4950", "Fee refunds", True),
]
DEFAULT_EXPENSE_ACCOUNTS: list[tuple[str, str, bool]] = [
    ("5000", "Salaries & Wages", False),
    ("5010", "Rent", False),
    ("5020", "Utilities", False),
    ("5030", "Stationery & Supplies", False),
    ("5040", "Maintenance & Repairs", False),
    ("5050", "Transport", False),
    ("5060", "Insurance", False),
    ("5070", "Marketing", False),
    ("5080", "Bank Charges", False),
    ("5090", "Cleaning", False),
    ("5100", "Catering", False),
    ("5110", "Training & Development", False),
    ("5900", "Other Expenses", False),
]
DEFAULT_ASSET_ACCOUNTS: list[tuple[str, str, bool]] = [
    ("1000", "Cash on Hand", False),
]
DEFAULT_LIABILITY_ACCOUNTS: list[tuple[str, str, bool]] = [
    ("2000", "Loans Payable", False),
    ("2010", "Accrued Expenses", False),
]
# 3xxx = Equity. Covers both for-profit ownership and non-profit fund
# accounting so admins can pick what fits their model. They can deactivate
# the ones they don't use rather than us guessing at tenant create time.
DEFAULT_EQUITY_ACCOUNTS: list[tuple[str, str, bool]] = [
    ("3000", "Retained Earnings", False),
    ("3010", "Owner's Capital", False),
    ("3020", "Net Assets — Unrestricted", False),
    ("3030", "Net Assets — Restricted", False),
]


# Code that the system considers the "tuition" / default-income account
SYSTEM_TUITION_CODE = "4000"
# Fee refunds (contra-income): refunds post money out against it.
SYSTEM_REFUNDS_CODE = "4950"


class AccountingService:
    """Operations for the school's basic accounting module."""

    # ============================================================
    # Seeding (called when a tenant is created)
    # ============================================================

    async def seed_defaults_for_tenant(
        self, db: AsyncSession, tenant_id: uuid.UUID
    ) -> None:
        """Idempotent: insert any default chart-of-accounts entries the
        tenant doesn't already have, and create a default Operating bank if
        none exists. Safe to call repeatedly — uses per-code dedup, not a
        whole-tenant existence check, so adding a new default (e.g. EQUITY)
        in code automatically backfills existing tenants on next call.
        """
        # Fetch every code the tenant already has so we can skip them
        existing_codes_result = await db.execute(
            select(ChartAccount.code).where(
                ChartAccount.tenant_id == tenant_id,
                ChartAccount.deleted_at.is_(None),
            )
        )
        existing_codes = {row[0] for row in existing_codes_result.all()}

        # Figure out the next display_order across all types
        max_order_result = await db.execute(
            select(func.max(ChartAccount.display_order)).where(
                ChartAccount.tenant_id == tenant_id,
            )
        )
        order = (max_order_result.scalar() or 0) + 1

        inserted = 0
        for type_, defaults in (
            (AccountType.INCOME, DEFAULT_INCOME_ACCOUNTS),
            (AccountType.EXPENSE, DEFAULT_EXPENSE_ACCOUNTS),
            (AccountType.ASSET, DEFAULT_ASSET_ACCOUNTS),
            (AccountType.LIABILITY, DEFAULT_LIABILITY_ACCOUNTS),
            (AccountType.EQUITY, DEFAULT_EQUITY_ACCOUNTS),
        ):
            for code, name, is_system in defaults:
                if code in existing_codes:
                    continue  # Tenant already has this account
                # Billing's auto-link target (the system Tuition account) is
                # invoice-only by definition. Other seeded accounts aren't —
                # admins can flip it per-account later.
                invoice_only = bool(is_system and type_ == AccountType.INCOME)
                db.add(ChartAccount(
                    tenant_id=tenant_id,
                    code=code,
                    name=name,
                    type=type_.value,
                    is_active=True,
                    is_system=is_system,
                    invoice_only=invoice_only,
                    display_order=order,
                ))
                order += 1
                inserted += 1

        # Seed a default operating bank account if none exists
        bank_count = await db.execute(
            select(func.count(BankAccount.id)).where(
                BankAccount.tenant_id == tenant_id,
                BankAccount.deleted_at.is_(None),
            )
        )
        if (bank_count.scalar() or 0) == 0:
            db.add(BankAccount(
                tenant_id=tenant_id,
                name="Operating Account",
                currency=await home_currency(db, tenant_id),
                account_type=BankAccountType.OPERATING.value,
                opening_balance=Decimal("0.00"),
                is_default=True,
                is_active=True,
            ))

        if inserted:
            logger.info(
                f"Accounting seed for tenant {tenant_id}: inserted "
                f"{inserted} new default account(s)"
            )
        await db.flush()

    # ============================================================
    # Chart of accounts CRUD
    # ============================================================

    async def list_chart_accounts(
        self,
        db: AsyncSession,
        type_filter: str | None = None,
        active_only: bool = True,
    ) -> list[ChartAccount]:
        tenant_id = get_tenant_id()
        stmt = select(ChartAccount).where(
            ChartAccount.tenant_id == tenant_id,
            ChartAccount.deleted_at.is_(None),
        )
        if active_only:
            stmt = stmt.where(ChartAccount.is_active == True)  # noqa: E712
        if type_filter:
            stmt = stmt.where(ChartAccount.type == type_filter.upper())
        stmt = stmt.order_by(ChartAccount.type, ChartAccount.display_order, ChartAccount.code)
        result = await db.execute(stmt)
        return list(result.scalars().all())

    async def get_chart_account(
        self, db: AsyncSession, account_id: uuid.UUID
    ) -> ChartAccount:
        tenant_id = get_tenant_id()
        result = await db.execute(
            select(ChartAccount).where(
                ChartAccount.id == account_id,
                ChartAccount.tenant_id == tenant_id,
                ChartAccount.deleted_at.is_(None),
            )
        )
        acct = result.scalar_one_or_none()
        if not acct:
            raise NotFoundException("Account")
        return acct

    async def get_account_by_code(
        self, db: AsyncSession, code: str
    ) -> ChartAccount | None:
        tenant_id = get_tenant_id()
        result = await db.execute(
            select(ChartAccount).where(
                ChartAccount.tenant_id == tenant_id,
                ChartAccount.code == code,
                ChartAccount.deleted_at.is_(None),
            )
        )
        return result.scalar_one_or_none()

    async def create_chart_account(
        self,
        db: AsyncSession,
        code: str,
        name: str,
        type_: str,
        description: str | None = None,
    ) -> ChartAccount:
        tenant_id = get_tenant_id()
        type_norm = type_.upper()
        if type_norm not in {a.value for a in AccountType}:
            raise ValidationException([{"field": "type", "message": "Invalid account type"}])
        if not code.strip():
            raise ValidationException([{"field": "code", "message": "Code is required"}])
        if not name.strip():
            raise ValidationException([{"field": "name", "message": "Name is required"}])

        existing = await self.get_account_by_code(db, code.strip())
        if existing:
            raise ValidationException([{"field": "code", "message": f"Account code {code} already exists"}])

        # Determine display_order — append to end of its type group
        max_order = await db.execute(
            select(func.max(ChartAccount.display_order)).where(
                ChartAccount.tenant_id == tenant_id,
                ChartAccount.type == type_norm,
            )
        )
        next_order = (max_order.scalar() or 0) + 1

        acct = ChartAccount(
            tenant_id=tenant_id,
            code=code.strip(),
            name=name.strip(),
            type=type_norm,
            description=description,
            is_active=True,
            display_order=next_order,
        )
        db.add(acct)
        await db.flush()
        await db.refresh(acct)
        await finance_audit.record(
            db, "accounting.accounts.create", resource_type="chart_account", resource_id=acct.id,
            summary=f"Category {acct.code} {acct.name} added to the chart of accounts",
            after=finance_audit.snapshot(acct, ACCOUNT_AUDIT_FIELDS),
        )
        return acct

    async def update_chart_account(
        self,
        db: AsyncSession,
        account_id: uuid.UUID,
        name: str | None = None,
        description: str | None = None,
        is_active: bool | None = None,
        invoice_only: bool | None = None,
    ) -> ChartAccount:
        acct = await self.get_chart_account(db, account_id)
        before = finance_audit.snapshot(acct, ACCOUNT_AUDIT_FIELDS)
        if name is not None:
            if not name.strip():
                raise ValidationException([{"field": "name", "message": "Name cannot be empty"}])
            acct.name = name.strip()
        if description is not None:
            acct.description = description.strip() if description.strip() else None
        if is_active is not None:
            if not is_active and acct.is_system:
                raise ValidationException([
                    {"field": "is_active", "message": "Cannot deactivate a system account"}
                ])
            acct.is_active = is_active
        if invoice_only is not None:
            # invoice_only only makes sense for INCOME accounts.
            if invoice_only and acct.type != AccountType.INCOME.value:
                raise ValidationException([{
                    "field": "invoice_only",
                    "message": "Only Income accounts can be marked invoice-only.",
                }])
            # The system Tuition account must stay invoice-only — it's the
            # billing auto-link target and flipping it off would let someone
            # bypass invoice tracking.
            if not invoice_only and acct.is_system:
                raise ValidationException([{
                    "field": "invoice_only",
                    "message": (
                        "This system account must stay invoice-only. "
                        "Create a separate Income category instead."
                    ),
                }])
            acct.invoice_only = invoice_only
        await db.flush()
        await db.refresh(acct)
        await finance_audit.record(
            db, "accounting.accounts.update", resource_type="chart_account", resource_id=acct.id,
            summary=f"Chart of accounts category {acct.code} {acct.name} changed",
            before=before, after=finance_audit.snapshot(acct, ACCOUNT_AUDIT_FIELDS),
        )
        return acct

    async def delete_chart_account(
        self, db: AsyncSession, account_id: uuid.UUID
    ) -> None:
        acct = await self.get_chart_account(db, account_id)
        if acct.is_system:
            raise ValidationException([
                {"field": "id", "message": "Cannot delete a system account; deactivate instead"}
            ])
        # Block deletion if the account is referenced by transactions
        used = await db.execute(
            select(func.count(AccountingTransaction.id)).where(
                AccountingTransaction.account_id == account_id,
                AccountingTransaction.deleted_at.is_(None),
            )
        )
        if (used.scalar() or 0) > 0:
            raise ValidationException([
                {"field": "id", "message": "Account is in use by existing transactions; deactivate instead"}
            ])
        acct.deleted_at = datetime.utcnow()
        acct.is_active = False
        await db.flush()
        await finance_audit.record(
            db, "accounting.accounts.delete", resource_type="chart_account", resource_id=acct.id,
            summary=f"Chart of accounts category {acct.code} {acct.name} removed",
            before=finance_audit.snapshot(acct, ("code", "name", "type")),
        )

    # ============================================================
    # Bank accounts CRUD
    # ============================================================

    async def list_bank_accounts(
        self, db: AsyncSession, active_only: bool = True
    ) -> list[BankAccount]:
        tenant_id = get_tenant_id()
        stmt = select(BankAccount).where(
            BankAccount.tenant_id == tenant_id,
            BankAccount.deleted_at.is_(None),
        )
        if active_only:
            stmt = stmt.where(BankAccount.is_active == True)  # noqa: E712
        stmt = stmt.order_by(desc(BankAccount.is_default), BankAccount.name)
        result = await db.execute(stmt)
        return list(result.scalars().all())

    async def get_bank_account(
        self, db: AsyncSession, bank_id: uuid.UUID
    ) -> BankAccount:
        tenant_id = get_tenant_id()
        result = await db.execute(
            select(BankAccount).where(
                BankAccount.id == bank_id,
                BankAccount.tenant_id == tenant_id,
                BankAccount.deleted_at.is_(None),
            )
        )
        bank = result.scalar_one_or_none()
        if not bank:
            raise NotFoundException("Bank account")
        return bank

    async def get_default_bank_account(
        self, db: AsyncSession
    ) -> BankAccount | None:
        tenant_id = get_tenant_id()
        result = await db.execute(
            select(BankAccount).where(
                BankAccount.tenant_id == tenant_id,
                BankAccount.deleted_at.is_(None),
                BankAccount.is_active == True,  # noqa: E712
            ).order_by(desc(BankAccount.is_default), BankAccount.name)
        )
        return result.scalars().first()

    async def create_bank_account(
        self,
        db: AsyncSession,
        name: str,
        bank_name: str | None = None,
        account_number: str | None = None,
        branch_code: str | None = None,
        account_type: str = "OPERATING",
        currency: str | None = None,
        opening_balance: Decimal = Decimal("0"),
        opening_balance_date: date | None = None,
        is_default: bool = False,
        notes: str | None = None,
    ) -> BankAccount:
        tenant_id = get_tenant_id()
        if not name.strip():
            raise ValidationException([{"field": "name", "message": "Name is required"}])
        if account_type.upper() not in {a.value for a in BankAccountType}:
            raise ValidationException([{"field": "account_type", "message": "Invalid account type"}])

        # If marking as default, unset others
        if is_default:
            await self._unset_default_banks(db)

        bank = BankAccount(
            tenant_id=tenant_id,
            name=name.strip(),
            bank_name=bank_name.strip() if bank_name else None,
            account_number=account_number.strip() if account_number else None,
            branch_code=branch_code.strip() if branch_code else None,
            account_type=account_type.upper(),
            currency=(currency or await home_currency(db, tenant_id)).strip().upper()[:3],
            opening_balance=opening_balance or Decimal("0"),
            opening_balance_date=opening_balance_date,
            is_default=is_default,
            is_active=True,
            notes=notes,
        )
        db.add(bank)
        await db.flush()
        await db.refresh(bank)
        await finance_audit.record(
            db, "accounting.banks.create", resource_type="bank_account", resource_id=bank.id,
            summary=f"Bank account added: {bank.name}",
            after=finance_audit.snapshot(bank, BANK_AUDIT_FIELDS),
        )
        return bank

    async def update_bank_account(
        self,
        db: AsyncSession,
        bank_id: uuid.UUID,
        **fields,
    ) -> BankAccount:
        bank = await self.get_bank_account(db, bank_id)
        before = finance_audit.snapshot(bank, BANK_AUDIT_FIELDS)

        if "is_default" in fields and fields["is_default"]:
            await self._unset_default_banks(db, except_id=bank_id)

        editable = {
            "name", "bank_name", "account_number", "branch_code", "account_type",
            "currency", "opening_balance", "opening_balance_date", "is_default",
            "is_active", "notes",
        }
        for k, v in fields.items():
            if k not in editable or v is None:
                continue
            if k == "name" and not str(v).strip():
                raise ValidationException([{"field": "name", "message": "Name cannot be empty"}])
            if k == "account_type" and v.upper() not in {a.value for a in BankAccountType}:
                raise ValidationException([{"field": "account_type", "message": "Invalid"}])
            if k == "currency":
                v = (v or "USD").strip().upper()[:3]
                if v != bank.currency:
                    await self._check_currency_change(db, bank, v)
            elif k == "account_type":
                v = v.upper()
            setattr(bank, k, v)
        # A transaction is always in its bank's currency, so correcting the
        # bank's currency corrects every amount recorded against it.
        await db.execute(
            update(AccountingTransaction)
            .where(AccountingTransaction.bank_account_id == bank.id,
                   AccountingTransaction.currency != bank.currency)
            .values(currency=bank.currency)
        )
        await db.flush()
        await db.refresh(bank)
        await finance_audit.record(
            db, "accounting.banks.update", resource_type="bank_account", resource_id=bank.id,
            summary=f"Bank account changed: {bank.name}",
            before=before, after=finance_audit.snapshot(bank, BANK_AUDIT_FIELDS),
        )
        return bank

    async def _check_currency_change(
        self, db: AsyncSession, bank: BankAccount, new_currency: str
    ) -> None:
        """Refuse a currency change that would leave a transfer between two
        banks in different currencies (there are no exchange rates)."""
        other = aliased(BankAccount)
        clash = await db.execute(
            select(func.count(AccountingTransaction.id))
            .join(other, or_(
                and_(AccountingTransaction.bank_account_id == bank.id,
                     other.id == AccountingTransaction.transfer_to_bank_account_id),
                and_(AccountingTransaction.transfer_to_bank_account_id == bank.id,
                     other.id == AccountingTransaction.bank_account_id),
            ))
            .where(
                AccountingTransaction.type == TransactionType.TRANSFER.value,
                AccountingTransaction.deleted_at.is_(None),
                other.currency != new_currency,
            )
        )
        if clash.scalar():
            raise ValidationException([{
                "field": "currency",
                "message": "This account has transfers with an account in another currency. "
                           "Remove those transfers before changing its currency.",
            }])

    async def delete_bank_account(
        self, db: AsyncSession, bank_id: uuid.UUID
    ) -> None:
        bank = await self.get_bank_account(db, bank_id)
        used = await db.execute(
            select(func.count(AccountingTransaction.id)).where(
                or_(
                    AccountingTransaction.bank_account_id == bank_id,
                    AccountingTransaction.transfer_to_bank_account_id == bank_id,
                ),
                AccountingTransaction.deleted_at.is_(None),
            )
        )
        if (used.scalar() or 0) > 0:
            raise ValidationException([
                {"field": "id", "message": "Bank account has transactions; deactivate instead"}
            ])
        bank.deleted_at = datetime.utcnow()
        bank.is_active = False
        await db.flush()
        await finance_audit.record(
            db, "accounting.banks.delete", resource_type="bank_account", resource_id=bank.id,
            summary=f"Bank account removed: {bank.name}",
            before=finance_audit.snapshot(bank, ("name", "bank_name", "currency")),
        )

    async def _unset_default_banks(
        self, db: AsyncSession, except_id: uuid.UUID | None = None
    ) -> None:
        tenant_id = get_tenant_id()
        stmt = select(BankAccount).where(
            BankAccount.tenant_id == tenant_id,
            BankAccount.is_default == True,  # noqa: E712
        )
        if except_id is not None:
            stmt = stmt.where(BankAccount.id != except_id)
        for b in (await db.execute(stmt)).scalars().all():
            b.is_default = False

    async def get_bank_balance(
        self, db: AsyncSession, bank_id: uuid.UUID, as_of: date | None = None
    ) -> Decimal:
        """Calculate the running balance: opening + sum of incomes/transfers in
        − sum of expenses/transfers out, up to the as_of date inclusive."""
        bank = await self.get_bank_account(db, bank_id)
        return (await self.bank_balances(db, [bank], as_of=as_of))[bank.id]

    async def bank_balances(
        self, db: AsyncSession, banks: list[BankAccount], as_of: date | None = None
    ) -> dict[uuid.UUID, Decimal]:
        """Running balance of each bank (as ``get_bank_balance``) from ONE
        grouped query, however many banks there are.

        Per bank: opening + income − expenses − transfers out + transfers
        in, counting transactions dated up to ``as_of`` inclusive (all of
        them when ``as_of`` is None), soft-deleted ones excluded.
        """
        if not banks:
            return {}
        tenant_id = get_tenant_id()
        ids = [b.id for b in banks]
        T = AccountingTransaction
        def total(*cond):
            agg = func.sum(T.amount)
            return func.coalesce(agg.filter(*cond) if cond else agg, 0)

        base = [T.tenant_id == tenant_id, T.deleted_at.is_(None)]
        if as_of:
            base.append(T.date <= as_of)

        # Rows booked against the bank (income, expenses, transfers out)...
        from_bank = (
            select(
                T.bank_account_id.label("bank_id"),
                total(T.type == TransactionType.INCOME.value).label("income"),
                total(T.type == TransactionType.EXPENSE.value).label("expense"),
                total(T.type == TransactionType.TRANSFER.value).label("transfer_out"),
                literal(0).label("transfer_in"),
            )
            .where(*base, T.bank_account_id.in_(ids))
            .group_by(T.bank_account_id)
        )
        # ...and transfers into it.
        into_bank = (
            select(
                T.transfer_to_bank_account_id.label("bank_id"),
                literal(0), literal(0), literal(0),
                total().label("transfer_in"),
            )
            .where(*base, T.type == TransactionType.TRANSFER.value,
                   T.transfer_to_bank_account_id.in_(ids))
            .group_by(T.transfer_to_bank_account_id)
        )
        sums: dict[uuid.UUID, dict[str, Decimal]] = defaultdict(
            lambda: {"income": Decimal(0), "expense": Decimal(0),
                     "transfer_out": Decimal(0), "transfer_in": Decimal(0)}
        )
        for r in (await db.execute(union_all(from_bank, into_bank))).all():
            line = sums[r.bank_id]
            for k in ("income", "expense", "transfer_out", "transfer_in"):
                line[k] += Decimal(r._mapping[k] or 0)

        out: dict[uuid.UUID, Decimal] = {}
        for b in banks:
            line = sums.get(b.id)
            balance = Decimal(b.opening_balance or 0)
            if line:
                balance += line["income"]
                balance -= line["expense"]
                balance -= line["transfer_out"]
                balance += line["transfer_in"]
            out[b.id] = balance
        return out

    # ============================================================
    # Vendors CRUD
    # ============================================================

    async def list_vendors(
        self, db: AsyncSession, active_only: bool = True, search: str | None = None
    ) -> list[Vendor]:
        tenant_id = get_tenant_id()
        stmt = select(Vendor).where(
            Vendor.tenant_id == tenant_id,
            Vendor.deleted_at.is_(None),
        )
        if active_only:
            stmt = stmt.where(Vendor.is_active == True)  # noqa: E712
        if search and search.strip():
            q = f"%{search.strip()}%"
            stmt = stmt.where(
                or_(
                    Vendor.name.ilike(q),
                    Vendor.contact_person.ilike(q),
                    Vendor.email.ilike(q),
                )
            )
        stmt = stmt.order_by(Vendor.name)
        result = await db.execute(stmt)
        return list(result.scalars().all())

    async def get_vendor(self, db: AsyncSession, vendor_id: uuid.UUID) -> Vendor:
        tenant_id = get_tenant_id()
        result = await db.execute(
            select(Vendor).where(
                Vendor.id == vendor_id,
                Vendor.tenant_id == tenant_id,
                Vendor.deleted_at.is_(None),
            )
        )
        v = result.scalar_one_or_none()
        if not v:
            raise NotFoundException("Vendor")
        return v

    async def create_vendor(
        self, db: AsyncSession, **fields
    ) -> Vendor:
        tenant_id = get_tenant_id()
        if not fields.get("name", "").strip():
            raise ValidationException([{"field": "name", "message": "Name is required"}])

        v = Vendor(
            tenant_id=tenant_id,
            name=fields["name"].strip(),
            contact_person=fields.get("contact_person"),
            email=fields.get("email"),
            phone=fields.get("phone"),
            address=fields.get("address"),
            vat_number=fields.get("vat_number"),
            banking_details=fields.get("banking_details"),
            notes=fields.get("notes"),
            is_active=True,
        )
        db.add(v)
        await db.flush()
        await db.refresh(v)
        await finance_audit.record(
            db, "accounting.vendors.create", resource_type="vendor", resource_id=v.id,
            summary=f"Supplier added: {v.name}",
            after=finance_audit.snapshot(v, VENDOR_AUDIT_FIELDS),
        )
        return v

    async def update_vendor(
        self, db: AsyncSession, vendor_id: uuid.UUID, **fields
    ) -> Vendor:
        v = await self.get_vendor(db, vendor_id)
        before = finance_audit.snapshot(v, VENDOR_AUDIT_FIELDS)
        editable = {
            "name", "contact_person", "email", "phone", "address",
            "vat_number", "banking_details", "notes", "is_active",
        }
        for k, val in fields.items():
            if k in editable and val is not None:
                if k == "name" and not str(val).strip():
                    raise ValidationException([{"field": "name", "message": "Name cannot be empty"}])
                setattr(v, k, val.strip() if isinstance(val, str) else val)
        await db.flush()
        await db.refresh(v)
        await finance_audit.record(
            db, "accounting.vendors.update", resource_type="vendor", resource_id=v.id,
            summary=f"Supplier changed: {v.name}",
            before=before, after=finance_audit.snapshot(v, VENDOR_AUDIT_FIELDS),
        )
        return v

    async def delete_vendor(self, db: AsyncSession, vendor_id: uuid.UUID) -> None:
        v = await self.get_vendor(db, vendor_id)
        v.deleted_at = datetime.utcnow()
        v.is_active = False
        await db.flush()
        await finance_audit.record(
            db, "accounting.vendors.delete", resource_type="vendor", resource_id=v.id,
            summary=f"Supplier removed: {v.name}", before=finance_audit.snapshot(v, ("name",)),
        )

    # ============================================================
    # Transactions
    # ============================================================

    async def list_transactions(
        self,
        db: AsyncSession,
        type_filter: str | None = None,
        from_date: date | None = None,
        to_date: date | None = None,
        bank_account_id: uuid.UUID | None = None,
        account_id: uuid.UUID | None = None,
        vendor_id: uuid.UUID | None = None,
        search: str | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> tuple[list[AccountingTransaction], int]:
        tenant_id = get_tenant_id()
        stmt = select(AccountingTransaction).where(
            AccountingTransaction.tenant_id == tenant_id,
            AccountingTransaction.deleted_at.is_(None),
        )
        if type_filter:
            stmt = stmt.where(AccountingTransaction.type == type_filter.upper())
        if from_date:
            stmt = stmt.where(AccountingTransaction.date >= from_date)
        if to_date:
            stmt = stmt.where(AccountingTransaction.date <= to_date)
        if bank_account_id:
            stmt = stmt.where(
                or_(
                    AccountingTransaction.bank_account_id == bank_account_id,
                    AccountingTransaction.transfer_to_bank_account_id == bank_account_id,
                )
            )
        if account_id:
            stmt = stmt.where(AccountingTransaction.account_id == account_id)
        if vendor_id:
            stmt = stmt.where(AccountingTransaction.vendor_id == vendor_id)
        if search and search.strip():
            q = f"%{search.strip()}%"
            stmt = stmt.where(
                or_(
                    AccountingTransaction.description.ilike(q),
                    AccountingTransaction.reference.ilike(q),
                )
            )

        count_stmt = select(func.count()).select_from(stmt.subquery())
        total = (await db.execute(count_stmt)).scalar() or 0

        stmt = stmt.order_by(desc(AccountingTransaction.date), desc(AccountingTransaction.created_at))
        stmt = stmt.offset((page - 1) * page_size).limit(page_size)
        # The list and the CSV read only names off these six links. Without
        # the options each row's student also pulled in its class, grade,
        # grading system, teachers and parents, and each user their links.
        stmt = stmt.options(
            lazyload("*"),
            *(selectinload(rel).lazyload("*") for rel in (
                AccountingTransaction.account,
                AccountingTransaction.bank_account,
                AccountingTransaction.transfer_to_bank_account,
                AccountingTransaction.vendor,
                AccountingTransaction.student,
                AccountingTransaction.created_by_user,
            )),
        )
        result = await db.execute(stmt)
        return list(result.scalars().all()), total

    async def get_transaction(
        self, db: AsyncSession, tx_id: uuid.UUID
    ) -> AccountingTransaction:
        tenant_id = get_tenant_id()
        result = await db.execute(
            select(AccountingTransaction).where(
                AccountingTransaction.id == tx_id,
                AccountingTransaction.tenant_id == tenant_id,
                AccountingTransaction.deleted_at.is_(None),
            )
        )
        tx = result.scalar_one_or_none()
        if not tx:
            raise NotFoundException("Transaction")
        return tx

    async def record_expense(
        self,
        db: AsyncSession,
        date_: date,
        amount: Decimal,
        account_id: uuid.UUID,
        bank_account_id: uuid.UUID,
        vendor_id: uuid.UUID | None = None,
        description: str | None = None,
        reference: str | None = None,
        vat_amount: Decimal | None = None,
        vat_rate: Decimal | None = None,
        receipt_file_id: uuid.UUID | None = None,
    ) -> AccountingTransaction:
        if amount <= 0:
            raise ValidationException([{"field": "amount", "message": "Amount must be > 0"}])
        # Validate account is EXPENSE
        acct = await self.get_chart_account(db, account_id)
        if acct.type != AccountType.EXPENSE.value:
            raise ValidationException([
                {"field": "account_id", "message": "Selected account must be an Expense account"}
            ])
        bank = await self.get_bank_account(db, bank_account_id)

        tenant_id = get_tenant_id()
        tx = AccountingTransaction(
            tenant_id=tenant_id,
            date=date_,
            type=TransactionType.EXPENSE.value,
            amount=amount,
            currency=bank.currency,
            account_id=account_id,
            bank_account_id=bank_account_id,
            vendor_id=vendor_id,
            description=description,
            reference=reference,
            vat_amount=vat_amount,
            vat_rate=vat_rate,
            receipt_file_id=receipt_file_id,
            created_by=get_current_user_id_or_none(),
        )
        db.add(tx)
        await db.flush()
        await db.refresh(tx)
        await self._audit_new_tx(db, tx)
        return tx

    async def _audit_new_tx(self, db: AsyncSession, tx: AccountingTransaction) -> None:
        await finance_audit.record(
            db, "accounting.transactions.create", resource_type="accounting_transaction",
            resource_id=tx.id, student_id=tx.student_id, summary=_tx_summary(tx, "recorded"),
            after=finance_audit.snapshot(tx, TX_AUDIT_FIELDS),
        )

    async def record_income(
        self,
        db: AsyncSession,
        date_: date,
        amount: Decimal,
        account_id: uuid.UUID,
        bank_account_id: uuid.UUID,
        student_id: uuid.UUID | None = None,
        description: str | None = None,
        reference: str | None = None,
        vat_amount: Decimal | None = None,
        vat_rate: Decimal | None = None,
        receipt_file_id: uuid.UUID | None = None,
    ) -> AccountingTransaction:
        if amount <= 0:
            raise ValidationException([{"field": "amount", "message": "Amount must be > 0"}])
        acct = await self.get_chart_account(db, account_id)
        if acct.type != AccountType.INCOME.value:
            raise ValidationException([
                {"field": "account_id", "message": "Selected account must be an Income account"}
            ])
        # Invoice-only accounts (e.g. Tuition Fees) can only be credited
        # through the billing flow — record a payment against the parent's
        # invoice and the matching AccountingTransaction is auto-created.
        # Blocks double-counting revenue against the same category.
        if acct.invoice_only:
            raise ValidationException([{
                "field": "account_id",
                "message": (
                    f"'{acct.name}' can only receive income via Billing. "
                    "Record a payment against the student's invoice instead."
                ),
            }])
        bank = await self.get_bank_account(db, bank_account_id)

        tenant_id = get_tenant_id()
        tx = AccountingTransaction(
            tenant_id=tenant_id,
            date=date_,
            type=TransactionType.INCOME.value,
            amount=amount,
            currency=bank.currency,
            account_id=account_id,
            bank_account_id=bank_account_id,
            student_id=student_id,
            description=description,
            reference=reference,
            vat_amount=vat_amount,
            vat_rate=vat_rate,
            receipt_file_id=receipt_file_id,
            created_by=get_current_user_id_or_none(),
        )
        db.add(tx)
        await db.flush()
        await db.refresh(tx)
        await self._audit_new_tx(db, tx)
        return tx

    async def record_transfer(
        self,
        db: AsyncSession,
        date_: date,
        amount: Decimal,
        from_bank_id: uuid.UUID,
        to_bank_id: uuid.UUID,
        description: str | None = None,
        reference: str | None = None,
    ) -> AccountingTransaction:
        if amount <= 0:
            raise ValidationException([{"field": "amount", "message": "Amount must be > 0"}])
        if from_bank_id == to_bank_id:
            raise ValidationException([
                {"field": "to_bank_id", "message": "Source and destination must differ"}
            ])
        source = await self.get_bank_account(db, from_bank_id)
        target = await self.get_bank_account(db, to_bank_id)
        if source.currency != target.currency:
            raise ValidationException([{
                "field": "to_bank_id",
                "message": f"Transfers must be between accounts in the same currency "
                           f"({source.currency} and {target.currency} differ).",
            }])

        tenant_id = get_tenant_id()
        tx = AccountingTransaction(
            tenant_id=tenant_id,
            date=date_,
            type=TransactionType.TRANSFER.value,
            amount=amount,
            currency=source.currency,
            bank_account_id=from_bank_id,
            transfer_to_bank_account_id=to_bank_id,
            description=description,
            reference=reference,
            created_by=get_current_user_id_or_none(),
        )
        db.add(tx)
        await db.flush()
        await db.refresh(tx)
        await self._audit_new_tx(db, tx)
        return tx

    async def update_transaction(
        self,
        db: AsyncSession,
        tx_id: uuid.UUID,
        **fields,
    ) -> AccountingTransaction:
        tx = await self.get_transaction(db, tx_id)
        # Don't allow updating auto-linked billing payments — they're driven
        # by the source. Flag instead and tell the user.
        if tx.billing_payment_id or tx.billing_refund_id:
            raise ValidationException([
                {"field": "id", "message": "This transaction is auto-linked from a billing payment; edit the source payment instead"}
            ])
        before = finance_audit.snapshot(tx, TX_AUDIT_FIELDS)
        editable = {
            "date", "amount", "account_id", "bank_account_id", "vendor_id",
            "student_id", "description", "reference", "vat_amount", "vat_rate",
            "receipt_file_id",
        }
        for k, v in fields.items():
            if k in editable and v is not None:
                if k == "bank_account_id":
                    bank = await self.get_bank_account(db, v)
                    if tx.type == TransactionType.TRANSFER.value and tx.transfer_to_bank_account_id:
                        target = await self.get_bank_account(db, tx.transfer_to_bank_account_id)
                        if target.currency != bank.currency:
                            raise ValidationException([{
                                "field": "bank_account_id",
                                "message": "Transfers must be between accounts in the same currency.",
                            }])
                    tx.currency = bank.currency
                setattr(tx, k, v)
        await db.flush()
        await db.refresh(tx)
        await finance_audit.record(
            db, "accounting.transactions.update", resource_type="accounting_transaction",
            resource_id=tx.id, student_id=tx.student_id, summary=_tx_summary(tx, "changed"),
            before=before, after=finance_audit.snapshot(tx, TX_AUDIT_FIELDS),
        )
        return tx

    async def delete_transaction(
        self, db: AsyncSession, tx_id: uuid.UUID
    ) -> None:
        tx = await self.get_transaction(db, tx_id)
        if tx.billing_payment_id or tx.billing_refund_id:
            raise ValidationException([
                {"field": "id", "message": "This transaction is auto-linked from a billing payment; delete the source payment to remove it"}
            ])
        tx.deleted_at = datetime.utcnow()
        await db.flush()
        await finance_audit.record(
            db, "accounting.transactions.delete", resource_type="accounting_transaction",
            resource_id=tx.id, student_id=tx.student_id, summary=_tx_summary(tx, "removed"),
            before=finance_audit.snapshot(tx, ("date", "type", "amount", "description",
                                               "reference")),
        )

    # ============================================================
    # Auto-link from billing
    # ============================================================

    async def _fee_income_account(self, db: AsyncSession, code: str) -> ChartAccount | None:
        """A system fee account (4000 / 4950), seeding the school's chart
        first if it has none yet (the billing flow can run before anyone
        opens the accounting module)."""
        acct = await self.get_account_by_code(db, code)
        if acct is None:
            tenant_id = get_tenant_id()
            if tenant_id:
                try:
                    await self.seed_defaults_for_tenant(db, tenant_id)
                    acct = await self.get_account_by_code(db, code)
                except Exception:
                    logger.exception(
                        f"Failed to backfill accounting defaults for tenant {tenant_id}"
                    )
        return acct

    async def _fees_bank(self, db: AsyncSession, what: str) -> BankAccount | None:
        """The bank fee money goes through: the default bank if it holds the
        school's fees currency, else any active bank that does, else the
        default bank in another currency (flagged in the log)."""
        tenant_id = get_tenant_id()
        fees_currency = await home_currency(db, tenant_id)
        bank = await self.get_default_bank_account(db)
        if bank and bank.currency != fees_currency:
            match = (await db.execute(
                select(BankAccount).where(
                    BankAccount.tenant_id == tenant_id,
                    BankAccount.deleted_at.is_(None),
                    BankAccount.is_active.is_(True),
                    BankAccount.currency == fees_currency,
                ).order_by(BankAccount.created_at).limit(1)
            )).scalar_one_or_none()
            if match:
                bank = match
            else:
                logger.warning(
                    f"{what}: no {fees_currency} bank account for tenant {tenant_id}; "
                    f"recording in {bank.name} ({bank.currency})"
                )
        if not bank:
            logger.warning(f"{what} not linked: no default bank account for tenant {tenant_id}")
        return bank

    async def sync_billing_payment(
        self,
        db: AsyncSession,
        billing_payment,
        *,
        on_date: date | None = None,
    ) -> list[AccountingTransaction]:
        """Make a fee payment's accounting rows add up to what it means now.

        Target (``billing_credit_service.payment_posting_target``): each
        invoice match posts to its fees' income accounts (fee → category →
        4000), the part not matched yet to 4000; a reversed payment means
        nothing. Current: the payment's live rows (INCOME adds, EXPENSE —
        a counter-entry — takes away). Only the difference is written, as
        new rows, so history is never edited:

        - first posting: INCOME rows dated the payment date (``PAYMENT``);
        - matched later to another category: a counter-entry on the old
          account and income on the new one, dated ``on_date`` (``MATCH``);
        - reversed: counter-entries dated ``on_date`` (``REVERSAL``).

        Idempotent: a second call with nothing changed writes nothing.
        Callers hold the learner lock. Returns the rows written.
        """
        from app.services import billing_credit_service as credit

        tenant_id = get_tenant_id()
        default = await self._fee_income_account(db, SYSTEM_TUITION_CODE)
        if default is None:
            logger.warning(
                f"Payment {billing_payment.id} not linked: Tuition Fees account "
                f"missing for tenant {tenant_id} (chart of accounts not seeded)"
            )
            return []
        target = await credit.payment_posting_target(db, billing_payment, default.id)
        rows = list((await db.execute(
            select(AccountingTransaction).where(
                AccountingTransaction.tenant_id == tenant_id,
                AccountingTransaction.billing_payment_id == billing_payment.id,
                AccountingTransaction.deleted_at.is_(None),
            ).order_by(AccountingTransaction.created_at, AccountingTransaction.id)
            .options(lazyload("*"))
        )).scalars())
        current: dict = defaultdict(lambda: Decimal("0"))
        for r in rows:
            sign = 1 if r.type == TransactionType.INCOME.value else -1
            current[r.account_id] += sign * Decimal(r.amount)
        deltas = {
            acct: Decimal(target.get(acct, 0)) - current.get(acct, Decimal("0"))
            for acct in set(target) | set(current)
        }
        deltas = {a: d for a, d in deltas.items() if d != 0}
        if not deltas:
            return []

        if rows:
            bank = await db.get(BankAccount, rows[0].bank_account_id)
        else:
            bank = await self._fees_bank(db, f"Payment {billing_payment.id}")
        if not bank:
            return []
        first = not rows
        if first:
            event, when = "PAYMENT", billing_payment.payment_date
        elif billing_payment.reversed_at is not None:
            event, when = "REVERSAL", on_date or date.today()
        else:
            event, when = "MATCH", on_date or date.today()
        ref = billing_payment.reference_number
        words = {
            "PAYMENT": f"School fees received {ref or ''}".strip(),
            "MATCH": f"School fees matched to an invoice {ref or ''}".strip(),
            "REVERSAL": f"School fee payment reversed {ref or ''}".strip(),
        }
        created: list[AccountingTransaction] = []
        # Money taken away first, then added: a reader of the bank list sees
        # the move in order.
        for acct, delta in sorted(deltas.items(), key=lambda kv: (kv[1] > 0, str(kv[0]))):
            tx = AccountingTransaction(
                tenant_id=tenant_id,
                date=when,
                type=(TransactionType.INCOME if delta > 0 else TransactionType.EXPENSE).value,
                amount=abs(delta),
                currency=bank.currency,
                account_id=acct,
                bank_account_id=bank.id,
                student_id=billing_payment.student_id,
                billing_payment_id=billing_payment.id,
                billing_event=event,
                description=words[event],
                reference=ref,
                created_by=get_current_user_id_or_none() or billing_payment.recorded_by,
            )
            db.add(tx)
            created.append(tx)
        await db.flush()
        logger.info(
            f"Payment {billing_payment.id}: {event} posted {len(created)} accounting row(s) "
            f"in {bank.currency}"
        )
        return created

    async def link_billing_payment(
        self,
        db: AsyncSession,
        billing_payment,
    ) -> AccountingTransaction | None:
        """Called when a BillingPayment is recorded: posts its fee income
        (``sync_billing_payment``). Idempotent — returns None when the
        payment's books are already up to date, else the first row written.

        Backfill behaviour: if the tenant hasn't been seeded yet (no chart
        of accounts, no bank), we seed them HERE so the first ever payment
        already produces an accounting record.
        """
        rows = await self.sync_billing_payment(db, billing_payment)
        if not rows:
            return None
        await db.refresh(rows[0])
        return rows[0]

    async def post_billing_refund(self, db: AsyncSession, refund) -> AccountingTransaction | None:
        """Money paid back to a family: one money-out row on 4950 Fee
        refunds (contra-income) from the fees bank. Idempotent per refund."""
        tenant_id = get_tenant_id()
        existing = (await db.execute(select(AccountingTransaction.id).where(
            AccountingTransaction.tenant_id == tenant_id,
            AccountingTransaction.billing_refund_id == refund.id,
        ))).first()
        if existing is not None:
            return None
        acct = await self._fee_income_account(db, SYSTEM_REFUNDS_CODE)
        bank = await self._fees_bank(db, f"Refund {refund.id}")
        if acct is None or bank is None:
            logger.warning(f"Refund {refund.id} not posted: no Fee refunds account or bank")
            return None
        tx = AccountingTransaction(
            tenant_id=tenant_id,
            date=refund.refund_date,
            type=TransactionType.EXPENSE.value,
            amount=refund.amount,
            currency=bank.currency,
            account_id=acct.id,
            bank_account_id=bank.id,
            student_id=refund.student_id,
            billing_refund_id=refund.id,
            billing_event="REFUND",
            description=f"School fees paid back to the family {refund.reference_number or ''}".strip(),
            reference=refund.reference_number,
            created_by=refund.refunded_by,
        )
        db.add(tx)
        await db.flush()
        return tx

    # ============================================================
    # Reports
    # ============================================================

    async def profit_and_loss(
        self,
        db: AsyncSession,
        from_date: date,
        to_date: date,
        home: str | None = None,
    ) -> dict[str, Any]:
        """Aggregate income vs expenses for the date range.

        Amounts in different currencies are never added together. Each
        account row carries its ``currency``; ``totals`` has one entry per
        currency, home currency first. The flat ``income_total`` /
        ``expense_total`` / ``net_profit`` / ``currency`` describe the home
        currency (the school's fees currency), so single-currency schools
        see no change.
        """
        tenant_id = get_tenant_id()

        # Income and expense rows in one grouped query.
        stmt = (
            select(
                AccountingTransaction.type,
                ChartAccount.id,
                ChartAccount.code,
                ChartAccount.name,
                ChartAccount.type.label("account_type"),
                AccountingTransaction.currency,
                func.coalesce(func.sum(AccountingTransaction.amount), 0).label("total"),
            )
            .join(
                AccountingTransaction,
                AccountingTransaction.account_id == ChartAccount.id,
            )
            .where(
                AccountingTransaction.tenant_id == tenant_id,
                AccountingTransaction.deleted_at.is_(None),
                AccountingTransaction.type.in_(
                    [TransactionType.INCOME.value, TransactionType.EXPENSE.value]
                ),
                AccountingTransaction.date >= from_date,
                AccountingTransaction.date <= to_date,
            )
            .group_by(AccountingTransaction.type, ChartAccount.id, ChartAccount.code,
                      ChartAccount.name, ChartAccount.type, AccountingTransaction.currency)
            .order_by(ChartAccount.code, AccountingTransaction.currency)
        )
        income: list[dict[str, Any]] = []
        expense: list[dict[str, Any]] = []
        income_rows: dict[tuple, dict[str, Any]] = {}
        for r in (await db.execute(stmt)).all():
            total = Decimal(str(r.total or 0))
            # Money out against an income account (fee refunds on 4950, a
            # reversed fee payment) is contra-income: it reduces income,
            # it is not an expense.
            is_income_side = (
                r.type == TransactionType.INCOME.value
                or r.account_type == AccountType.INCOME.value
            )
            if is_income_side:
                key = (r.id, r.currency)
                line = income_rows.get(key)
                if line is None:
                    line = income_rows[key] = {
                        "account_id": str(r.id), "code": r.code, "name": r.name,
                        "currency": r.currency, "total": Decimal("0"),
                    }
                    income.append(line)
                line["total"] += total if r.type == TransactionType.INCOME.value else -total
                continue
            expense.append({
                "account_id": str(r.id),
                "code": r.code,
                "name": r.name,
                "currency": r.currency,
                "total": total,
            })
        if home is None:
            home = await home_currency(db, tenant_id)

        zero = Decimal("0")
        by: dict[str, dict[str, Decimal]] = {home: {"income_total": zero, "expense_total": zero}}
        for key, rows in (("income_total", income), ("expense_total", expense)):
            for r in rows:
                line = by.setdefault(r["currency"], {"income_total": zero, "expense_total": zero})
                line[key] += r["total"]
        totals = [
            {"currency": c, **t, "net_profit": t["income_total"] - t["expense_total"]}
            for c, t in sorted(by.items(), key=lambda kv: (kv[0] != home, kv[0]))
        ]
        main = totals[0]
        return {
            "from_date": from_date.isoformat(),
            "to_date": to_date.isoformat(),
            "currency": home,
            "income": income,
            "expense": expense,
            "income_total": main["income_total"],
            "expense_total": main["expense_total"],
            "net_profit": main["net_profit"],
            "totals": totals,
        }

    async def expenses_by_category(
        self,
        db: AsyncSession,
        from_date: date,
        to_date: date,
    ) -> list[dict[str, Any]]:
        """Sum of expenses per category and currency, largest first."""
        tenant_id = get_tenant_id()
        stmt = (
            select(
                ChartAccount.id,
                ChartAccount.code,
                ChartAccount.name,
                AccountingTransaction.currency,
                func.coalesce(func.sum(AccountingTransaction.amount), 0).label("total"),
                func.count(AccountingTransaction.id).label("count"),
            )
            .join(
                AccountingTransaction,
                AccountingTransaction.account_id == ChartAccount.id,
            )
            .where(
                AccountingTransaction.tenant_id == tenant_id,
                AccountingTransaction.deleted_at.is_(None),
                AccountingTransaction.type == TransactionType.EXPENSE.value,
                # Fee refunds / reversals reduce income; they aren't expenses.
                ChartAccount.type != AccountType.INCOME.value,
                AccountingTransaction.date >= from_date,
                AccountingTransaction.date <= to_date,
            )
            .group_by(ChartAccount.id, ChartAccount.code, ChartAccount.name,
                      AccountingTransaction.currency)
            .order_by(AccountingTransaction.currency, desc("total"))
        )
        rows = (await db.execute(stmt)).all()
        return [
            {
                "account_id": str(r.id),
                "code": r.code,
                "name": r.name,
                "currency": r.currency,
                "total": Decimal(str(r.total or 0)),
                "count": int(r.count or 0),
            }
            for r in rows
        ]

    async def cash_position(
        self, db: AsyncSession, as_of: date | None = None, home: str | None = None,
    ) -> dict:
        """Cash on hand across all bank accounts, totalled per currency.
        ``total`` / ``currency`` are the home-currency total."""
        as_of = as_of or date.today()
        banks = await self.list_bank_accounts(db, active_only=False)
        if home is None:
            home = await home_currency(db, get_tenant_id())
        balances = await self.bank_balances(db, banks, as_of=as_of)
        items = []
        by: dict[str, Decimal] = {home: Decimal("0")}
        for b in banks:
            bal = balances[b.id]
            by[b.currency] = by.get(b.currency, Decimal("0")) + bal
            items.append({
                "bank_account_id": str(b.id),
                "name": b.name,
                "bank_name": b.bank_name,
                "account_type": b.account_type,
                "currency": b.currency,
                "is_default": b.is_default,
                "is_active": b.is_active,
                "balance": bal,
            })
        totals = [{"currency": c, "total": t}
                  for c, t in sorted(by.items(), key=lambda kv: (kv[0] != home, kv[0]))]
        return {"as_of": as_of.isoformat(), "currency": home, "total": by[home],
                "totals": totals, "banks": items}

    async def dashboard_summary(self, db: AsyncSession) -> dict:
        """A small summary for the accounting landing page: this-month income
        & expense and cash position. Per-currency figures are in ``totals``
        (home currency first); the flat fields are the home currency.
        """
        today = date.today()
        first = today.replace(day=1)
        # Calculate month end
        if today.month == 12:
            next_month_first = today.replace(year=today.year + 1, month=1, day=1)
        else:
            next_month_first = today.replace(month=today.month + 1, day=1)
        month_end = next_month_first - timedelta(days=1)

        home = await home_currency(db, get_tenant_id())
        pl = await self.profit_and_loss(db, first, month_end, home=home)
        cash = await self.cash_position(db, today, home=home)
        cash_by = {c["currency"]: c["total"] for c in cash["totals"]}
        pl_by = {t["currency"]: t for t in pl["totals"]}
        currencies = list(pl_by) + [c for c in cash_by if c not in pl_by]
        zero = Decimal("0")
        totals = [{
            "currency": c,
            "income_this_month": pl_by.get(c, {}).get("income_total", zero),
            "expense_this_month": pl_by.get(c, {}).get("expense_total", zero),
            "net_this_month": pl_by.get(c, {}).get("net_profit", zero),
            "cash_total": cash_by.get(c, zero),
        } for c in currencies]
        return {
            "month_label": today.strftime("%B %Y"),
            "from_date": first.isoformat(),
            "to_date": month_end.isoformat(),
            "currency": pl["currency"],
            "income_this_month": pl["income_total"],
            "expense_this_month": pl["expense_total"],
            "net_this_month": pl["net_profit"],
            "cash_total": cash["total"],
            "totals": totals,
            "banks": cash["banks"],
        }


async def home_currency(db: AsyncSession, tenant_id) -> str:
    """The school's main currency: the same answer the fees screens use."""
    from app.models import Tenant
    from app.services.jurisdiction_service import billing_currency_code
    tenant = await db.get(Tenant, tenant_id) if tenant_id else None
    return await billing_currency_code(db, tenant)


_accounting_service: AccountingService | None = None


def get_accounting_service() -> AccountingService:
    global _accounting_service
    if _accounting_service is None:
        _accounting_service = AccountingService()
    return _accounting_service
