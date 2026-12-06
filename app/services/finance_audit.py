"""Financial audit events (school-finance phase 8).

Every financial write records ONE row in the existing audit log
(``audit_service.log_event``; no second log) with:

* ``action``: ``billing.<area>.<verb>`` or ``accounting.<area>.<verb>``
  (the ``/settings/audit`` area filters match on these prefixes);
* ``resource_type`` / ``resource_id``: the record changed;
* ``details.summary``: one sentence in school language
  ("Payment of ZAR 1,500.00 recorded for Thandi Mokoena");
* ``details.before`` / ``details.after``: only the fields that changed,
  money as strings ("1500.00"), dates as ISO strings. A new record has an
  empty ``before``; a removed one an empty ``after``;
* ``details.items``: for batch writes (invoices generated, invoices marked
  overdue), one ``{label, before, after}`` per record;
* ``details.system``: True when an automatic job made the change. Those
  rows carry no user: ``user_name`` "System (automatic)", role "SYSTEM".

The row is written inside a SAVEPOINT of the caller's session, so it
commits with the money operation and a failure undoes only the audit row
(logged, never raised): a failed audit write never blocks a payment.

**One row per request.** The audit middleware also records every write
request. For a request whose financial write recorded its row here, the
middleware skips its own generic row on success (``start_request`` /
``wrote_row``); a failed request (4xx / 5xx), or one whose audit row could
not be written, still gets the middleware row. Reads (GET) are never
audited by either.

**Nested writes.** A write made as part of a bigger audited one (each
payment of a bulk import is its own row; the matching done when an invoice
is sent is part of "invoice sent") is covered by the outer row: wrap the
inner call in ``part_of_bigger_change()``.
"""

from __future__ import annotations

import logging
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Iterable, Iterator, Mapping

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.utils.tenant_context import (
    get_current_user_id_or_none,
    get_current_user_role,
    get_tenant_id_or_none,
)

logger = logging.getLogger(__name__)

SYSTEM_NAME = "System (automatic)"
SYSTEM_ROLE = "SYSTEM"
MAX_ITEMS = 200            # batch rows list at most this many records

# Set by the audit middleware for the length of one request; flipped when
# this module writes a row, so the middleware doesn't add a second one.
_request_marker: ContextVar[dict | None] = ContextVar("finance_audit_request", default=None)
# >0 while inside a bigger audited change (inner rows are skipped).
_nested: ContextVar[int] = ContextVar("finance_audit_nested", default=0)
# True while an automatic job / safety net runs (rows attributed to the system).
_system: ContextVar[bool] = ContextVar("finance_audit_system", default=False)


# ---------------------------------------------------------------------------
# Request / nesting / system context
# ---------------------------------------------------------------------------

def start_request() -> tuple[dict, Any]:
    """Called by the audit middleware before the endpoint runs."""
    marker = {"written": False}
    return marker, _request_marker.set(marker)


def end_request(token: Any) -> None:
    try:
        _request_marker.reset(token)
    except ValueError:  # pragma: no cover - reset from another context
        pass


def wrote_row(marker: dict | None) -> bool:
    return bool(marker and marker.get("written"))


@contextmanager
def part_of_bigger_change() -> Iterator[None]:
    token = _nested.set(_nested.get() + 1)
    try:
        yield
    finally:
        _nested.reset(token)


@contextmanager
def as_system() -> Iterator[None]:
    """Attribute rows written inside to the system (jobs, safety nets)."""
    token = _system.set(True)
    try:
        yield
    finally:
        _system.reset(token)


# ---------------------------------------------------------------------------
# Values and diffs
# ---------------------------------------------------------------------------

def plain(value: Any) -> Any:
    """A JSON-ready value: money as "1500.00", dates ISO, ids as strings."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, Decimal):
        cents = value.quantize(Decimal("0.01"))
        return str(cents) if cents == value else str(value)
    if isinstance(value, float):
        return f"{Decimal(str(value)).quantize(Decimal('0.01'))}"
    if isinstance(value, Enum):
        return plain(value.value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, Mapping):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [plain(v) for v in value]
    return str(value)


def snapshot(obj: Any, fields: Iterable[str]) -> dict[str, Any]:
    """The named attributes of ``obj`` as plain values (missing → None)."""
    if obj is None:
        return {}
    return {f: plain(getattr(obj, f, None)) for f in fields}


def _blank(v: Any) -> bool:
    return v is None or v == "" or v == [] or v == {}


def diff(before: Mapping[str, Any] | None, after: Mapping[str, Any] | None
         ) -> tuple[dict[str, Any], dict[str, Any]]:
    """Only the fields that changed. Empty or missing values are left out
    of a created (no before) or removed (no after) record."""
    b = {k: plain(v) for k, v in (before or {}).items()}
    a = {k: plain(v) for k, v in (after or {}).items()}
    if not b:
        return {}, {k: v for k, v in a.items() if v not in (None, "", [], {})}
    if not a:
        return {k: v for k, v in b.items() if v not in (None, "", [], {})}, {}
    # Empty text and "not set" are the same to a reader: not a change.
    keys = [k for k in dict.fromkeys([*b, *a])
            if b.get(k) != a.get(k) and not (_blank(b.get(k)) and _blank(a.get(k)))]
    return {k: b.get(k) for k in keys}, {k: a.get(k) for k in keys}


def money_words(amount: Any, currency: str | None) -> str:
    try:
        value = Decimal(str(amount if amount is not None else 0))
    except Exception:  # noqa: BLE001
        return str(amount)
    text = f"{value:,.2f}"
    return f"{currency} {text}" if currency else text


# ---------------------------------------------------------------------------
# Small lookups for summaries (best-effort, inside the savepoint)
# ---------------------------------------------------------------------------

async def currency(db: AsyncSession) -> str | None:
    """The school's fee currency code, or None."""
    try:
        from app.models import Tenant
        from app.services.jurisdiction_service import billing_currency_code

        tid = get_tenant_id_or_none()
        if tid is None:
            return None
        return await billing_currency_code(db, await db.get(Tenant, tid))
    except Exception:  # noqa: BLE001 - only used for wording
        logger.debug("finance audit: currency lookup failed", exc_info=True)
        return None


async def student_name(db: AsyncSession, student_id: Any) -> str | None:
    if not student_id:
        return None
    try:
        from sqlalchemy import select

        from app.models import Student

        row = (await db.execute(
            select(Student.first_name, Student.last_name).where(
                Student.id == student_id, Student.tenant_id == get_tenant_id_or_none(),
            )
        )).first()
        return f"{row.first_name} {row.last_name}".strip() if row else None
    except Exception:  # noqa: BLE001
        logger.debug("finance audit: learner lookup failed", exc_info=True)
        return None


# Reference fields shown by name, not id: field -> (model, how to name it).
def _ref_models() -> dict[str, tuple[Any, Any]]:
    from app.models import Student
    from app.models.accounting import BankAccount, ChartAccount, Vendor
    from app.models.billing import BillingFeeCategory, BillingFeeItem, BillingInvoice
    from app.models.grade_level import GradeLevel
    from app.models.school_class import SchoolClass

    by_name = lambda r: r.name  # noqa: E731
    return {
        "class_id": (SchoolClass, by_name),
        "grade_level_id": (GradeLevel, by_name),
        "category_id": (BillingFeeCategory, by_name),
        "fee_item_id": (BillingFeeItem, by_name),
        "overrides_fee_item_id": (BillingFeeItem, by_name),
        "income_account_id": (ChartAccount, lambda r: f"{r.code} {r.name}"),
        "account_id": (ChartAccount, lambda r: f"{r.code} {r.name}"),
        "bank_account_id": (BankAccount, by_name),
        "transfer_to_bank_account_id": (BankAccount, by_name),
        "vendor_id": (Vendor, by_name),
        "invoice_id": (BillingInvoice, lambda r: r.invoice_number),
        "student_id": (Student, lambda r: f"{r.first_name} {r.last_name}".strip()),
    }


async def _named(db: AsyncSession, tenant_id: Any, *dicts: dict[str, Any]) -> None:
    """Replace reference ids in the before / after dicts by what the school
    calls them ("5010 Rent", "Grade 3", "INV-2026-0042"), in place. Lookups
    are pinned to the school; an id that isn't found stays as it is."""
    models = _ref_models()
    wanted: dict[str, set[str]] = {}
    for d in dicts:
        for k, v in d.items():
            if k in models and v:
                wanted.setdefault(k, set()).add(str(v))
    names: dict[tuple[str, str], str] = {}
    for field, ids in wanted.items():
        model, name_of = models[field]
        try:
            async with db.begin_nested():
                rows = (await db.execute(select(model).where(
                    model.tenant_id == tenant_id,
                    model.id.in_([uuid.UUID(i) for i in ids]),
                ))).scalars().all()
        except Exception:  # noqa: BLE001 - names are a nicety, ids still say it
            logger.debug("finance audit: name lookup failed for %s", field, exc_info=True)
            continue
        for r in rows:
            names[(field, str(r.id))] = name_of(r)
    for d in dicts:
        for k, v in list(d.items()):
            if (k, str(v)) in names:
                d[k] = names[(k, str(v))]


# ---------------------------------------------------------------------------
# Write
# ---------------------------------------------------------------------------

async def record(
    db: AsyncSession,
    action: str,
    *,
    resource_type: str,
    resource_id: Any,
    summary: str,
    before: Mapping[str, Any] | None = None,
    after: Mapping[str, Any] | None = None,
    items: list[dict] | None = None,
    student_id: Any = None,
    extra: Mapping[str, Any] | None = None,
    system: bool | None = None,
) -> bool:
    """Write the audit row for one financial write. Never raises; returns
    whether a row was written. ``before`` / ``after`` may be full
    snapshots: only changed fields are kept."""
    if _nested.get() > 0:
        return False
    tenant_id = get_tenant_id_or_none()
    if tenant_id is None:
        logger.warning("finance audit: no school in context for %s", action)
        return False
    is_system = bool(system) if system is not None else (
        _system.get() or get_current_user_id_or_none() is None)
    b, a = diff(before, after)
    try:
        from app.models import Tenant, User
        from app.services.audit_service import get_audit_service

        async with db.begin_nested():
            await _named(db, tenant_id, b, a)
            details: dict[str, Any] = {"summary": summary[:500], "before": b, "after": a}
            if items:
                details["items"] = []
                for i in items[:MAX_ITEMS]:
                    ib, ia = diff(i.get("before"), i.get("after"))
                    await _named(db, tenant_id, ib, ia)
                    details["items"].append(
                        {"label": str(i.get("label", ""))[:120], "before": ib, "after": ia})
                if len(items) > MAX_ITEMS:
                    details["items_not_listed"] = len(items) - MAX_ITEMS
            if student_id:
                details["student_id"] = str(student_id)
                name = await student_name(db, student_id)
                if name:
                    details["student_name"] = name
            if extra:
                details.update({k: plain(v) for k, v in extra.items()})
            if is_system:
                details["system"] = True
                user_id = None
                user_email = None
                user_name = SYSTEM_NAME
                role = SYSTEM_ROLE
            else:
                user_id = get_current_user_id_or_none()
                actor = await db.get(User, user_id) if user_id else None
                user_email = actor.email if actor else None
                user_name = f"{actor.first_name} {actor.last_name}".strip() if actor else None
                role = get_current_user_role()
            tenant = await db.get(Tenant, tenant_id)
            await get_audit_service().log_event(
                db,
                action=action,
                user_id=user_id,
                user_email=user_email,
                user_name=user_name,
                user_role=role,
                tenant_id=tenant_id,
                tenant_name=tenant.name if tenant else None,
                resource_type=resource_type,
                resource_id=str(resource_id) if resource_id is not None else None,
                details=details,
            )
    except Exception:  # noqa: BLE001 - the audit row never blocks the money operation
        logger.exception("finance audit: could not write %s for %s %s",
                         action, resource_type, resource_id)
        return False
    marker = _request_marker.get()
    if marker is not None:
        marker["written"] = True
    return True


# ---------------------------------------------------------------------------
# Words for the /settings/audit page (school language)
# ---------------------------------------------------------------------------

FIELD_LABELS: dict[str, str] = {
    # fees
    "name": "Name", "description": "Description", "amount": "Amount",
    "frequency": "How often", "applies_to": "Charged to", "class_id": "Class",
    "grade_level_id": "Grade", "category_id": "Fee category", "is_active": "In use",
    "is_optional": "Optional fee", "effective_from": "Charged from",
    "effective_to": "Charged until", "overrides_fee_item_id": "Replaces fee",
    "income_account_id": "Income category in the books", "display_order": "Order",
    "is_hidden": "Hidden",
    # fee arrangements / adjustments
    "fee_item_id": "Fee", "override_amount": "Amount for this learner",
    "is_exempt": "Exempt", "opted_in": "Taking this optional fee", "notes": "Notes",
    "kind": "Type", "scope": "Applies to", "value_type": "Percentage or fixed",
    "value": "Discount", "student_id": "Learner", "starts_on": "From",
    "ends_on": "Until", "reason": "Reason",
    # invoices
    "invoice_number": "Invoice", "status": "Status", "due_date": "Due date",
    "billing_period_start": "Period from", "billing_period_end": "Period to",
    "total_amount": "Invoice total", "amount_paid": "Paid", "amount_credited": "Credit notes",
    "balance": "Still owed", "sent_at": "Sent on", "lines": "Lines",
    "invoices_created": "Invoices created", "already_billed": "Already billed (skipped)",
    "send": "Sent to parents",
    # payments, credits, refunds
    "payment_date": "Payment date", "payment_method": "Paid by",
    "reference_number": "Reference", "invoice_id": "Invoice",
    "reversed_at": "Reversed on", "reversal_reason": "Why it was reversed",
    "matched": "Matched to invoices", "account_credit": "Account credit",
    "credit_note_number": "Credit note", "refund_date": "Refund date",
    "deleted": "Removed",
    # payment arrangements
    "start_date": "First instalment", "instalments": "Instalments",
    "cancel_reason": "Why it was cancelled",
    # settings
    "schedule": "Automatic invoicing", "reminders": "Payment reminders",
    "allocation_policy": "How payments are matched", "broken_after_days": "Days late before broken",
    "enabled": "On", "day_of_month": "Day of the month", "send_hour": "Send time",
    "action": "Draft or send", "due_in_days": "Due after (days)", "bill_for": "Which month",
    "steps": "Reminder steps", "billing_currency": "Currency",
    "billing_banking_details": "Banking details",
    "billing_payment_instructions": "Payment instructions",
    "billing_overdue_reminders_enabled": "Overdue reminders",
    "billing_overdue_reminder_interval_days": "Overdue reminder every (days)",
    "subject": "Email subject", "body": "Message",
    # accounting
    "code": "Code", "type": "Type", "date": "Date", "account_id": "Category",
    "bank_account_id": "Bank account", "transfer_to_bank_account_id": "Moved to bank account",
    "vendor_id": "Supplier", "reference": "Reference", "vat_amount": "VAT",
    "vat_rate": "VAT rate", "bank_name": "Bank", "account_number": "Account number",
    "branch_code": "Branch code", "account_type": "Account type", "currency": "Currency",
    "opening_balance": "Opening balance", "opening_balance_date": "Opening balance date",
    "is_default": "Main account", "contact_person": "Contact person", "email": "Email",
    "phone": "Phone", "address": "Address", "vat_number": "VAT number",
    "banking_details": "Banking details",
}

VALUE_LABELS: dict[str, dict[str, str]] = {
    "status": {
        "DRAFT": "Draft (not sent)", "SENT": "Awaiting payment", "PARTIALLY_PAID": "Part-paid",
        "PAID": "Paid in full", "OVERDUE": "Overdue", "CANCELLED": "Cancelled",
        "ACTIVE": "Active", "COMPLETED": "Completed", "BROKEN": "Broken: an instalment was missed",
    },
    "frequency": {
        "MONTHLY": "Monthly", "TERMLY": "Per term", "ANNUALLY": "Yearly",
        "ONCE_OFF": "Once-off", "WEEKLY": "Weekly", "FORTNIGHTLY": "Every two weeks",
        "CUSTOM": "On agreed dates",
    },
    "payment_method": {
        "CASH": "Cash", "BANK_TRANSFER": "Bank transfer", "EFT": "EFT", "CARD": "Card",
        "CHEQUE": "Cheque", "OTHER": "Other",
    },
    "applies_to": {"ALL": "Every learner", "CLASS": "One class", "GRADE": "One grade"},
    "allocation_policy": {"oldest_first": "Oldest invoice first", "manual": "Only the invoice chosen"},
    "type": {"INCOME": "Money in", "EXPENSE": "Money out", "TRANSFER": "Transfer",
             "ASSET": "Asset", "LIABILITY": "Liability"},
}

ACTION_LABELS: dict[str, str] = {
    "billing.fee_items.create": "Fee added",
    "billing.fee_items.update": "Fee changed",
    "billing.fee_items.delete": "Fee removed",
    "billing.fee_categories.create": "Fee category added",
    "billing.fee_categories.update": "Fee category changed",
    "billing.fee_categories.delete": "Fee category removed",
    "billing.fee_arrangements.set": "Learner fee arrangement saved",
    "billing.fee_arrangements.remove": "Learner fee arrangement removed",
    "billing.fee_adjustments.create": "Discount or bursary added",
    "billing.fee_adjustments.update": "Discount or bursary changed",
    "billing.fee_adjustments.delete": "Discount or bursary removed",
    "billing.invoices.create": "Invoice created",
    "billing.invoices.generate": "Invoices created for learners",
    "billing.invoices.update": "Invoice changed",
    "billing.invoices.delete": "Draft invoice deleted",
    "billing.invoices.send": "Invoice sent",
    "billing.invoices.cancel": "Invoice cancelled",
    "billing.invoices.mark_overdue": "Invoices became overdue",
    "billing.payments.record": "Payment recorded",
    "billing.payments.delete": "Payment removed (entered by mistake)",
    "billing.payments.reverse": "Payment reversed",
    "billing.payments.match": "Account credit matched to an invoice",
    "billing.credit_notes.issue": "Credit note issued",
    "billing.refunds.record": "Refund paid to the family",
    "billing.payment_plans.create": "Payment arrangement set up",
    "billing.payment_plans.cancel": "Payment arrangement cancelled",
    "billing.payment_plans.status": "Payment arrangement status changed",
    "billing.settings.schedule": "Automatic invoicing changed",
    "billing.settings.reminders": "Payment reminders changed",
    "billing.settings.allocation": "Payment matching changed",
    "billing.settings.fee_messages": "Fee messages changed",
    "billing.settings.payment_plans": "Payment arrangement setting changed",
    "billing.settings.general": "Billing settings changed",
    "accounting.transactions.create": "Financial transaction recorded",
    "accounting.transactions.update": "Financial transaction changed",
    "accounting.transactions.delete": "Financial transaction removed",
    "accounting.banks.create": "Bank account added",
    "accounting.banks.update": "Bank account changed",
    "accounting.banks.delete": "Bank account removed",
    "accounting.accounts.create": "Category added to the chart of accounts",
    "accounting.accounts.update": "Chart of accounts category changed",
    "accounting.accounts.delete": "Chart of accounts category removed",
    "accounting.vendors.create": "Supplier added",
    "accounting.vendors.update": "Supplier changed",
    "accounting.vendors.delete": "Supplier removed",
}


def page_words() -> dict[str, Any]:
    """Labels the /settings/audit page uses to show before/after."""
    return {"fields": FIELD_LABELS, "values": VALUE_LABELS, "actions": ACTION_LABELS}
