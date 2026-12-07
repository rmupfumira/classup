"""Parent notices for payment arrangements (school-finance phase 6).

Three moments, each told to every linked parent of the learner (the same
recipients as the instalment reminders: live parent links, active
accounts):

* **agreed** (``billing_plan_service.create_plan``): in-app row, email in
  the school's own words (fee message ``payment_plan_agreed``) with the
  full instalment table, WhatsApp through the approved ``announcement``
  template;
* **cancelled** (``cancel_plan``): the arrangement has ended and the
  invoices are due as normal again (fee message ``payment_plan_cancelled``);
* **broken** (``mark_plans`` moves ACTIVE -> BROKEN): an instalment was
  not paid in time, so the arrangement has ended; invoices due as normal;
  contact the school (fee message ``payment_plan_broken``). Attributed to
  the system.

Outbox kinds ``payment_plan_agreed`` and ``payment_plan_ended`` (cancelled
and broken share it, so a family gets at most one "it has ended" message
per arrangement and channel). They honour the "invoices" preference, the
email opt-out and the WhatsApp gate when the outbox sends.

**Once only.** Every notice is written in the same transaction as the
status change it reports, and that change is made once: ``create_plan``
inserts the row, ``cancel_plan`` and ``mark_plans`` hold the arrangement's
row lock (``mark_plans`` with SKIP LOCKED, so a parallel worker skips it
and later finds it already BROKEN). On top of that the outbox dedupe key
is one per arrangement x event x channel x parent, so even a repeated
write queues nothing new.

**Re-checked just before sending** (``still_holds``):

* agreed: dropped if the arrangement was deleted or cancelled before it
  went out (the family then hears only that it ended);
* cancelled: sent only while the arrangement is still CANCELLED;
* broken: sent only while it is still BROKEN (paid in full meanwhile ->
  COMPLETED -> dropped). The outstanding amount is filled in live.

Cancelling an arrangement that was already BROKEN sends nothing: the
family was already told it had ended.

What staff typed (the cancel reason, the arrangement notes) is never put
in any message.
"""

from __future__ import annotations

import logging
import uuid
from datetime import date
from decimal import Decimal
from typing import Any, Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import lazyload

from app.models.billing_plan import BillingPaymentPlan, PlanFrequency, PlanStatus
from app.models.notification import Notification
from app.models.parent_access import link_is_live
from app.models.student import ParentStudent, Student
from app.models.tenant import Tenant
from app.models.user import User

logger = logging.getLogger(__name__)

AGREED, CANCELLED, BROKEN = "agreed", "cancelled", "broken"
KIND_AGREED = "payment_plan_agreed"
KIND_ENDED = "payment_plan_ended"
KINDS = (KIND_AGREED, KIND_ENDED)
SOURCE_TYPE = "billing_payment_plan"
TEMPLATE_KEYS = {AGREED: "payment_plan_agreed", CANCELLED: "payment_plan_cancelled",
                 BROKEN: "payment_plan_broken"}
NOTIFICATION_TYPES = {AGREED: "PAYMENT_PLAN_AGREED", CANCELLED: "PAYMENT_PLAN_ENDED",
                      BROKEN: "PAYMENT_PLAN_ENDED"}

# "3 monthly instalments"; CUSTOM: "3 instalments on agreed dates".
_FREQUENCY_ADJECTIVE = {
    PlanFrequency.MONTHLY.value: "monthly",
    PlanFrequency.FORTNIGHTLY.value: "fortnightly",
    PlanFrequency.WEEKLY.value: "weekly",
}


def fmt_date(d: date) -> str:
    return f"{d.day} {d.strftime('%b %Y')}"


def instalments_phrase(count: int, frequency: str | None) -> str:
    """"3 monthly instalments", "1 instalment", "4 instalments on agreed dates"."""
    if count == 1:
        return "1 instalment"
    adjective = _FREQUENCY_ADJECTIVE.get(frequency or "")
    if adjective:
        return f"{count} {adjective} instalments"
    return f"{count} instalments on agreed dates"


def _whatsapp_subject(long: str, short: str) -> str:
    """The approved announcement template takes about 120 characters."""
    return long if len(long) <= 120 else short[:120]


async def _parents_by_student(db: AsyncSession, student_ids: Iterable[uuid.UUID]
                              ) -> dict[uuid.UUID, list[User]]:
    ids = list(set(student_ids))
    out: dict[uuid.UUID, list[User]] = {}
    if not ids:
        return out
    for sid, parent in (await db.execute(
        select(ParentStudent.student_id, User).join(User, User.id == ParentStudent.parent_id).where(
            ParentStudent.student_id.in_(ids), link_is_live(),
            User.is_active.is_(True), User.deleted_at.is_(None),
        ).options(lazyload("*"))
    )).all():
        out.setdefault(sid, []).append(parent)
    return out


async def _context(db: AsyncSession, tenant_id: uuid.UUID, student_ids: Iterable[uuid.UUID]):
    from app.config import get_settings
    from app.services.jurisdiction_service import billing_currency_symbol

    ids = list(set(student_ids))
    tenant = await db.get(Tenant, tenant_id)
    students = {s.id: s for s in (await db.execute(
        select(Student).where(Student.id.in_(ids), Student.tenant_id == tenant_id)
        .options(lazyload("*")))).scalars()}
    parents = await _parents_by_student(db, ids)
    currency = await billing_currency_symbol(db, tenant) if tenant is not None else ""
    return tenant, students, parents, currency, get_settings().app_base_url.rstrip("/")


def _names(student) -> tuple[str, str]:
    if student is None:
        return "your child", "your child"
    return (student.first_name or "your child",
            f"{student.first_name} {student.last_name}".strip())


def _rows(tenant_id, plan_id, event_version: str, kind: str, parents: list[User],
          payload: dict) -> list[dict]:
    from app.services import notification_outbox_service as outbox

    rows = []
    for p in parents:
        common = dict(tenant_id=tenant_id, kind=kind, recipient_user_id=p.id,
                      source_type=SOURCE_TYPE, source_id=plan_id, version=event_version,
                      payload=payload)
        if p.email:
            rows.append(outbox.outbox_row(channel="EMAIL", **common))
        if p.whatsapp_phone:
            rows.append(outbox.outbox_row(channel="WHATSAPP", **common))
    return rows


def _school_payload(tenant, currency: str) -> dict:
    settings = (tenant.settings or {}) if tenant is not None else {}
    return {
        "currency": currency, "tenant_name": tenant.name if tenant is not None else "",
        "banking_details": settings.get("billing_banking_details") or None,
        "payment_instructions": settings.get("billing_payment_instructions") or None,
    }


# ---------------------------------------------------------------------------
# Writers (same transaction as the change)
# ---------------------------------------------------------------------------

async def safely(db: AsyncSession, writer, *args, **kwargs) -> int:
    """Run a writer in a savepoint: a failure to queue a notice is logged
    and never blocks or rolls back the arrangement change itself."""
    try:
        async with db.begin_nested():
            return await writer(db, *args, **kwargs)
    except Exception:
        logger.exception("payment arrangement notice could not be queued (%s)",
                         getattr(writer, "__name__", writer))
        return 0

async def queue_agreed(db: AsyncSession, plan: BillingPaymentPlan,
                       instalments: list[tuple[date, Decimal]]) -> int:
    """In-app rows now, email / WhatsApp as outbox rows. Returns the
    number of parents told."""
    from app.services import fee_messages
    from app.services import notification_outbox_service as outbox
    from app.services.invoice_pdf import money
    from app.utils.tenant_context import get_current_user_id_or_none

    tenant, students, parents_by, currency, base = await _context(
        db, plan.tenant_id, [plan.student_id])
    parents = parents_by.get(plan.student_id) or []
    if not parents:
        return 0
    first_name, full_name = _names(students.get(plan.student_id))
    ordered = sorted(instalments, key=lambda r: r[0])
    first_date, first_amount = ordered[0]
    phrase = instalments_phrase(len(ordered), plan.frequency)
    total_s = money(currency, plan.total_amount)
    first_s = money(currency, first_amount)
    variables = {
        **fee_messages.school_variables(tenant), "guardian_name": "",
        "student_name": full_name, "arrangement_total": total_s,
        "instalments_summary": phrase, "first_instalment_amount": first_s,
        "first_instalment_date": fmt_date(first_date),
    }
    subject, _ = fee_messages.render(tenant, TEMPLATE_KEYS[AGREED], variables)
    body = (f"Payment arrangement agreed for {first_name}: {total_s} in {phrase}, "
            f"first {first_s} on {fmt_date(first_date)}.")
    db.add_all([Notification(
        tenant_id=plan.tenant_id, user_id=p.id, student_id=plan.student_id,
        title=subject[:255], body=body, notification_type=NOTIFICATION_TYPES[AGREED],
        reference_type="fee_statement", reference_id=plan.student_id,
    ) for p in parents])
    actor = get_current_user_id_or_none()
    payload = {
        "plan_id": str(plan.id), "event": AGREED, "template_key": TEMPLATE_KEYS[AGREED],
        "student_id": str(plan.student_id), "student_name": full_name,
        "student_first_name": first_name,
        **{k: v for k, v in variables.items() if k != "guardian_name"},
        "instalments": [{"number": n, "due_date": fmt_date(d), "amount": money(currency, a)}
                        for n, (d, a) in enumerate(ordered, start=1)],
        "whatsapp_subject": _whatsapp_subject(
            f"Payment arrangement agreed for {first_name}: {total_s} in {phrase}, "
            f"first {first_s} on {fmt_date(first_date)}.",
            f"Payment arrangement agreed for {first_name}: first instalment {first_s} "
            f"on {fmt_date(first_date)}."),
        "view_url": f"{base}/billing/statement?child_id={plan.student_id}",
        "actor_user_id": str(actor) if actor else None,
        **_school_payload(tenant, currency),
    }
    await outbox.queue(db, _rows(plan.tenant_id, plan.id, AGREED, KIND_AGREED, parents, payload))
    await db.flush()
    return len(parents)


async def queue_ended(db: AsyncSession, items: list[tuple[BillingPaymentPlan, Decimal]],
                      event: str, *, system: bool = False) -> int:
    """"The arrangement has ended" for each (plan, still owed on its
    invoices). ``event``: CANCELLED or BROKEN. Returns parents told."""
    from app.services import fee_messages
    from app.services import notification_outbox_service as outbox
    from app.services.invoice_pdf import money
    from app.utils.tenant_context import get_current_user_id_or_none

    if not items:
        return 0
    tenant_id = items[0][0].tenant_id
    tenant, students, parents_by, currency, base = await _context(
        db, tenant_id, [p.student_id for p, _ in items])
    actor = None if system else get_current_user_id_or_none()
    notifications, rows, told = [], [], 0
    key = TEMPLATE_KEYS[event]
    for plan, owed in items:
        parents = parents_by.get(plan.student_id) or []
        if not parents:
            continue
        first_name, full_name = _names(students.get(plan.student_id))
        owed_s = money(currency, owed)
        variables = {**fee_messages.school_variables(tenant), "guardian_name": "",
                     "student_name": full_name, "outstanding_amount": owed_s}
        subject, _ = fee_messages.render(tenant, key, variables)
        if event == BROKEN:
            body = (f"An instalment of the payment arrangement for {first_name} wasn't paid in "
                    f"time, so the arrangement has ended. The invoices are due as normal again "
                    f"({owed_s} still to pay); please contact the school office.")
            wa = _whatsapp_subject(
                f"{first_name}'s payment arrangement has ended: an instalment wasn't paid in time. "
                f"Invoices are due as normal; please contact us.",
                f"{first_name}'s payment arrangement has ended. Please contact the school.")
        else:
            body = (f"The payment arrangement for {first_name} has ended. The invoices are due "
                    f"as normal again ({owed_s} still to pay).")
            wa = _whatsapp_subject(
                f"The payment arrangement for {first_name} has ended. "
                f"The invoices are due as normal again ({owed_s}).",
                f"The payment arrangement for {first_name} has ended. Invoices are due as normal.")
        notifications.extend(Notification(
            tenant_id=tenant_id, user_id=p.id, student_id=plan.student_id,
            title=subject[:255], body=body, notification_type=NOTIFICATION_TYPES[event],
            reference_type="fee_statement", reference_id=plan.student_id,
        ) for p in parents)
        payload = {
            "plan_id": str(plan.id), "event": event, "template_key": key,
            "student_id": str(plan.student_id), "student_name": full_name,
            "student_first_name": first_name, "outstanding_amount": owed_s,
            "whatsapp_subject": wa,
            "view_url": f"{base}/billing/statement?child_id={plan.student_id}",
            "actor_user_id": str(actor) if actor else None,
            "actor": "system" if system else "user",
            **_school_payload(tenant, currency),
        }
        # One "ended" notice per arrangement, whichever way it ended.
        rows.extend(_rows(tenant_id, plan.id, "ended", KIND_ENDED, parents, payload))
        told += len(parents)
    if notifications:
        db.add_all(notifications)
        await db.flush()
    await outbox.queue(db, rows)
    return told


# ---------------------------------------------------------------------------
# Just before sending (the outbox)
# ---------------------------------------------------------------------------

async def still_holds(db: AsyncSession, payload: dict, tenant_id: uuid.UUID) -> tuple[bool, str | None, str]:
    """(send?, live outstanding amount or None, reason when not). Tenant
    context is set by the caller."""
    from app.services import billing_plan_service as plans
    from app.services.invoice_pdf import money

    plan_id = uuid.UUID(str(payload["plan_id"]))
    found = await plans._load(db, BillingPaymentPlan.id == plan_id,
                              BillingPaymentPlan.tenant_id == tenant_id)
    if not found:
        return False, None, "The payment arrangement was removed before this went out"
    plan = found[0]
    event = payload.get("event")
    if event == AGREED:
        if plan.status == PlanStatus.CANCELLED.value:
            return False, None, "The arrangement was cancelled before this went out"
        return True, None, ""
    expected = PlanStatus.BROKEN.value if event == BROKEN else PlanStatus.CANCELLED.value
    if plan.status != expected:
        return False, None, "The arrangement's status changed before this went out"
    [v] = await plans.views(db, found)
    if event == BROKEN and v.status != PlanStatus.BROKEN.value:
        return False, None, "The arrangement was paid in full before this went out"
    return True, money(payload.get("currency") or "", v.still_owed_on_invoices), ""


def whatsapp_subject(payload: dict) -> str:
    return (payload.get("whatsapp_subject") or "")[:120]


def email_variables(payload: dict, guardian_name: str) -> dict[str, Any]:
    keys = ("student_name", "arrangement_total", "instalments_summary",
            "first_instalment_amount", "first_instalment_date", "outstanding_amount",
            "school_name", "school_phone", "school_email")
    out = {k: payload[k] for k in keys if k in payload}
    out["guardian_name"] = guardian_name
    out["payment_link"] = payload.get("view_url") or ""
    return out
