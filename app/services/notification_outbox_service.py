"""Send what the notification outbox holds (see app/models/notification_outbox.py).

Each run, per school and channel:

1. **Claim** up to ``batch`` due rows in one short transaction
   (``FOR UPDATE SKIP LOCKED``, so concurrent workers never take the same
   row): status SENDING, ``locked_until`` = now + CLAIM_SECONDS,
   ``attempts`` + 1. Rows stuck in SENDING past ``locked_until`` (a worker
   died mid-send) are claimed again.
2. **Prepare** each row in its own short session: load the parent and run
   the channel's gates; the session is closed before the provider call.
3. **Send** with no transaction open.
4. **Record** the result in a new short transaction, only if the row is
   still ours (same attempt number):

   * accepted → SENT (``sent_at``: the provider accepted it, which is not
     the same as delivered)
   * nothing to send (opted out, channel off) → SKIPPED
   * permanent error (bad address, rejected template) → FAILED
   * retryable error (timeout, 429, 5xx, email down) → PENDING again with
     exponential backoff and jitter; after MAX_ATTEMPTS → DEAD

Email and WhatsApp are separate runs (``channel``), so a slow or broken
provider never holds up the other, and each can get its own worker
concurrency later.

Kinds (``kind``) and what writes them:

* ``attendance_alert`` / ``attendance_pickup``: the attendance engine
* ``announcement``: URGENT / EMERGENCY announcements (announcement_service)
* ``event_invite``: event create / update / cancel, email carries the .ics
* ``invoice_sent``: invoices from bulk generation and single sends (billing_service)
* ``fee_reminder``: payment reminders (billing_reminder_service, the
  ``billing_reminders`` job); re-checked just before sending, dropped if
  the invoice was paid or cancelled in the meantime
* ``payment_received``: the receipt for a recorded payment (billing_service)
* ``instalment_reminder``: payment arrangement instalment reminders
  (billing_reminder_service); re-checked just before sending, dropped if
  the instalment was paid or the arrangement is no longer active
* ``payment_plan_agreed`` / ``payment_plan_ended``: a payment arrangement
  was agreed, or ended (cancelled by the school or broken by a missed
  instalment) (payment_plan_notices); re-checked just before sending,
  dropped if the arrangement's status changed meanwhile

Writers build rows with ``outbox_row`` and insert them with ``queue`` in
the same transaction as the change, then call ``kick_pending`` after the
commit.
"""

from __future__ import annotations

import asyncio
import logging
import random
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

from sqlalchemy import and_, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.notification_outbox import NotificationOutbox, OutboxChannel, OutboxStatus

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 6
BASE_DELAY_SECONDS = 30.0
MAX_DELAY_SECONDS = 3600.0
CLAIM_SECONDS = 300
DEFAULT_BATCH = 50
SEND_CONCURRENCY = 5
ERROR_CHARS = 1000


@dataclass
class SendOutcome:
    ok: bool
    retryable: bool = False
    skipped: bool = False
    error: str | None = None
    provider_id: str | None = None
    retry_after: float | None = None
    template: str | None = None   # WhatsApp: for the conversation log
    response: dict | None = None
    preview: str | None = None    # WhatsApp: body preview for the conversation log


# kind -> (email preference event or None, WhatsApp preference event).
# None: the email went to every audience parent before the outbox (event
# invitations), so no per-event email preference applies. Every fee
# message honours the parent's email opt-out and "invoices" preference.
KIND_PREFS: dict[str, tuple[str | None, str]] = {
    "attendance_alert": ("attendance", "attendance"),
    "attendance_pickup": ("attendance", "attendance"),
    "announcement": ("announcements", "announcements"),
    "event_invite": (None, "events"),
    "invoice_sent": ("invoices", "invoices"),
    "fee_reminder": ("invoices", "invoices"),
    "payment_received": ("invoices", "invoices"),
    "instalment_reminder": ("invoices", "invoices"),
    "payment_plan_agreed": ("invoices", "invoices"),
    "payment_plan_ended": ("invoices", "invoices"),
    # Calendar automation "balance notice": an announcement-style message
    # under the parent's invoices preference (sent only if still owing).
    "fee_notice": ("invoices", "invoices"),
    # Calendar automation "email fees statements": PDFs attached at send time.
    "fee_statement": ("invoices", "invoices"),
}


def backoff_seconds(attempt: int, rng: Callable[[], float] = random.random) -> float:
    """Wait after failed attempt ``attempt`` (1-based): 30s, 60s, 120s, ...
    capped at an hour, times a 0.5–1.5 jitter so a provider outage doesn't
    end with every queued message retrying in the same second."""
    base = min(MAX_DELAY_SECONDS, BASE_DELAY_SECONDS * (2 ** max(0, attempt - 1)))
    return base * (0.5 + rng())


def _session_factory(session_factory=None):
    if session_factory is not None:
        return session_factory
    from app.database import async_session_factory

    return async_session_factory


# ---------------------------------------------------------------------------
# Senders: one per (channel, kind). Each returns a SendOutcome, never raises.
# ---------------------------------------------------------------------------

def classify_email_error(exc: BaseException) -> SendOutcome:
    from app.services.email_service import EmailNotConfigured

    message = f"{type(exc).__name__}: {exc}"[:ERROR_CHARS]
    if isinstance(exc, EmailNotConfigured):
        return SendOutcome(False, skipped=True, error="Email is not configured")
    try:
        import aiosmtplib

        if isinstance(exc, aiosmtplib.SMTPRecipientsRefused):
            return SendOutcome(False, retryable=False, error=message)
        if isinstance(exc, aiosmtplib.SMTPResponseException):
            # 4xx = try later (greylisting, mailbox busy); 5xx = refused.
            return SendOutcome(False, retryable=400 <= exc.code < 500, error=message)
        if isinstance(exc, (aiosmtplib.SMTPConnectError, aiosmtplib.SMTPTimeoutError,
                            aiosmtplib.SMTPServerDisconnected)):
            return SendOutcome(False, retryable=True, error=message)
    except ImportError:  # pragma: no cover
        pass
    code = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if isinstance(code, str) and code.isdigit():
        code = int(code)
    if isinstance(code, int):
        # 401 / 403: our provider credentials are wrong. That's fixed in
        # settings, not per message, so keep retrying (bounded) rather than
        # dropping every parent's alert until someone notices.
        return SendOutcome(False, retryable=code in (401, 403, 429) or code >= 500, error=message)
    if "api key" in message.lower() or "unauthor" in message.lower():
        return SendOutcome(False, retryable=True, error=message)
    from jinja2 import TemplateError

    if isinstance(exc, (TemplateError, ValueError, KeyError)):
        return SendOutcome(False, retryable=False, error=message)
    # Network trouble and anything unknown: retry; MAX_ATTEMPTS bounds it.
    return SendOutcome(False, retryable=True, error=message)


async def _prepare(row: NotificationOutbox, factory) -> tuple[Any, Any, SendOutcome | None]:
    """Load the parent and run the gates in a short session.
    Returns (user, whatsapp service or None, early outcome or None)."""
    from app.models import User
    from app.services import parent_notifier

    async with factory() as db:
        user = await db.get(User, row.recipient_user_id) if row.recipient_user_id else None
        if user is None or not user.is_active or user.deleted_at is not None:
            return None, None, SendOutcome(False, skipped=True, error="Parent account is gone")
        stale = await _source_gone(row, factory)
        if stale is not None:
            return user, None, stale
        email_event, wa_event = KIND_PREFS.get(row.kind, ("attendance", "attendance"))
        if row.channel == OutboxChannel.EMAIL.value:
            if email_event is None:
                if not user.email:
                    return user, None, SendOutcome(False, skipped=True, error="Parent has no email")
            elif not parent_notifier.can_notify_email(user, event=email_event):
                return user, None, SendOutcome(False, skipped=True, error="Parent opted out of email")
            db.expunge(user)
            return user, None, None
        if not await parent_notifier._can_notify_whatsapp(db, user, event=wa_event):
            return user, None, SendOutcome(False, skipped=True, error="WhatsApp not enabled for this parent")
        from app.services.whatsapp_service import get_whatsapp_service_from_db

        svc = await get_whatsapp_service_from_db(db)
        db.expunge(user)
        return user, svc, None


async def _send_email(row: NotificationOutbox, user, factory=None) -> SendOutcome:
    from app.services.email_service import get_email_service

    p = row.payload or {}
    if row.kind == "invoice_sent":
        return await _send_invoice_email(row, user, _session_factory(factory))
    if row.kind == "fee_reminder":
        return await _send_reminder_email(row, user, _session_factory(factory))
    if row.kind == "instalment_reminder":
        return await _send_instalment_email(row, user, _session_factory(factory))
    if row.kind == "payment_received":
        return await _send_receipt_email(row, user, _session_factory(factory))
    if row.kind in ("payment_plan_agreed", "payment_plan_ended"):
        return await _send_plan_notice_email(row, user, _session_factory(factory))
    if row.kind == "fee_statement":
        return await _send_statement_email(row, user, _session_factory(factory))
    svc = get_email_service()
    try:
        if row.kind in ("announcement", "fee_notice"):
            msg_id = await svc.send(
                to=user.email, subject=p["subject"], template_name="announcement_alert.html",
                context=p["context"], from_name=p.get("tenant_name") or None, raise_errors=True,
            )
        elif row.kind == "event_invite":
            msg_id = await svc.send_event_invitation(
                to=user.email, parent_name=user.first_name or "there",
                tenant_name=p["tenant_name"], event_title=p["event_title"],
                event_when=p["event_when"], event_location=p.get("event_location"),
                event_description=p.get("event_description"),
                event_type_label=p["event_type_label"], rsvp_required=bool(p.get("rsvp_required")),
                rsvp_deadline=p.get("rsvp_deadline"), view_url=p["view_url"],
                rsvp_yes_url=p.get("rsvp_yes_url"), rsvp_no_url=p.get("rsvp_no_url"),
                rsvp_maybe_url=p.get("rsvp_maybe_url"), ics_bytes=p["ics"].encode("utf-8"),
                ics_filename=p["ics_filename"], method=p["method"], raise_errors=True,
            )
        elif row.kind == "attendance_pickup":
            when = _pretty_date(p.get("date"))
            msg_id = await svc.send_pickup_alert(
                to=user.email, parent_name=user.first_name, student_name=p["student_name"],
                checkout_time=p["checkout_time"], date=when, tenant_name=p.get("tenant_name") or "",
                raise_errors=True,
            )
        else:
            when = _pretty_date(p.get("date"))
            msg_id = await svc.send_attendance_alert(
                to=user.email, parent_name=user.first_name, student_name=p["student_name"],
                status=p["status"], date=when, tenant_name=p.get("tenant_name") or "",
                raise_errors=True,
            )
    except Exception as exc:  # classified, logged by the caller
        return classify_email_error(exc)
    return SendOutcome(True, provider_id=str(msg_id) if msg_id else None)


async def _send_invoice_email(row: NotificationOutbox, user, factory) -> SendOutcome:
    """Invoice email with its PDF. The PDF is drawn here, in the worker,
    from the stored invoice; the email text is the snapshot taken when the
    invoice was generated. No PDF (drawing failed) -> sent without one,
    as before."""
    from app.services.email_service import get_email_service

    p = row.payload or {}
    try:
        attachments, gone = await _invoice_pdf(row, factory)
    except Exception:
        logger.exception("outbox %s: invoice PDF failed; sending without it", row.id)
        attachments, gone = None, False
    if gone:
        return SendOutcome(False, skipped=True, error="Invoice was deleted before it was sent")
    try:
        msg_id = await get_email_service().send_invoice_notification(
            to=user.email, parent_name=user.first_name, student_name=p["student_name"],
            invoice_number=p["invoice_number"], total_amount=p["total_amount"],
            due_date=p["due_date"], view_url=p["view_url"], tenant_name=p["tenant_name"],
            line_items=p.get("line_items") or [], currency=p.get("currency") or "USD",
            tenant_address=p.get("tenant_address"), tenant_phone=p.get("tenant_phone"),
            tenant_email=p.get("tenant_email"), banking_details=p.get("banking_details"),
            payment_instructions=p.get("payment_instructions"), attachments=attachments,
            raise_errors=True, tenant=await _school(row, factory),
            billing_period=p.get("billing_period"),
        )
    except Exception as exc:
        return classify_email_error(exc)
    if attachments and msg_id is not None:
        await _audit_invoice_pdf(row, user, attachments[0]["filename"], factory)
    return SendOutcome(True, provider_id=str(msg_id) if msg_id else None)


async def _source_gone(row: NotificationOutbox, factory) -> SendOutcome | None:
    """Fee messages about something that changed since they were queued:
    a reminder for an invoice paid / cancelled / deleted meanwhile, or a
    receipt for a payment that was removed. Fills in the live outstanding
    amount on a reminder. None = still send."""
    if row.kind not in ("fee_reminder", "payment_received", "instalment_reminder",
                        "payment_plan_agreed", "payment_plan_ended", "fee_notice"):
        return None
    from app.models import BillingInvoice, BillingPayment
    from app.utils.rls import tenant_scope

    p = row.payload or {}
    with tenant_scope(row.tenant_id):
        async with factory() as db:
            if row.kind == "fee_notice":
                from app.services.billing_service import get_billing_service

                ids = [uuid.UUID(str(i)) for i in p.get("student_ids") or []]
                balances = await get_billing_service()._balances_for(
                    db, ids, hide_drafts=True, tenant_id=row.tenant_id)
                if not any(b.balance > 0 for b in balances.values()):
                    return SendOutcome(False, skipped=True, error="Nothing owed any more")
                return None
            if row.kind in ("payment_plan_agreed", "payment_plan_ended"):
                from app.services import payment_plan_notices

                ok, owed, why = await payment_plan_notices.still_holds(db, p, row.tenant_id)
                if not ok:
                    return SendOutcome(False, skipped=True, error=why)
                if owed is not None:
                    row.payload = {**p, "outstanding_amount": owed}
                return None
            if row.kind == "instalment_reminder":
                from app.services import billing_plan_service
                from app.services.invoice_pdf import money as _money

                left = await billing_plan_service.instalment_still_due(
                    db, uuid.UUID(str(p["plan_id"])), uuid.UUID(str(p["instalment_id"])))
                if left is None:
                    return SendOutcome(False, skipped=True, error=(
                        "Instalment paid, or the arrangement ended, before the reminder went out"))
                row.payload = {**p, "outstanding_amount": _money(p.get("currency") or "", left)}
                return None
            if row.kind == "payment_received":
                pay = (await db.execute(select(
                    BillingPayment.deleted_at, BillingPayment.reversed_at,
                ).where(
                    BillingPayment.id == uuid.UUID(str(p["payment_id"])),
                    BillingPayment.tenant_id == row.tenant_id,
                ))).one_or_none()
                if pay is None or pay[0] is not None:
                    return SendOutcome(False, skipped=True,
                                       error="The payment was removed before the receipt went out")
                if pay[1] is not None:
                    return SendOutcome(False, skipped=True,
                                       error="The payment was reversed before the receipt went out")
                return None
            inv = (await db.execute(select(
                BillingInvoice.status, BillingInvoice.balance, BillingInvoice.deleted_at,
            ).where(
                BillingInvoice.id == uuid.UUID(str(p["invoice_id"])),
                BillingInvoice.tenant_id == row.tenant_id,
            ))).one_or_none()
    if (inv is None or inv.deleted_at is not None or inv.status in ("PAID", "CANCELLED", "DRAFT")
            or inv.balance is None or inv.balance <= 0):
        return SendOutcome(False, skipped=True, error="Paid or cancelled before the reminder went out")
    from app.services.invoice_pdf import money

    row.payload = {**p, "outstanding_amount": money(p.get("currency") or "", inv.balance)}
    return None


async def _send_reminder_email(row: NotificationOutbox, user, factory) -> SendOutcome:
    """A payment reminder in the school's own words (fee_messages
    ``payment_reminder`` / ``overdue_reminder``) with the invoice PDF."""
    from app.services.email_service import get_email_service

    p = row.payload or {}
    try:
        attachments, gone = await _invoice_pdf(row, factory)
    except Exception:
        logger.exception("outbox %s: invoice PDF failed; sending the reminder without it", row.id)
        attachments, gone = None, False
    if gone:
        return SendOutcome(False, skipped=True, error="Invoice was deleted before the reminder went out")
    try:
        msg_id = await get_email_service().send_overdue_reminder(
            to=user.email, parent_name=user.first_name, student_name=p["student_name"],
            invoice_number=p["invoice_number"], outstanding_balance=p["outstanding_amount"],
            due_date=p["due_date"], view_url=p["view_url"], tenant_name=p["tenant_name"],
            banking_details=p.get("banking_details"),
            payment_instructions=p.get("payment_instructions"), attachments=attachments,
            tenant=await _school(row, factory), invoice_amount=p.get("invoice_amount"),
            billing_period=p.get("billing_period"),
            template_key=p.get("template_key") or "overdue_reminder", raise_errors=True,
        )
    except Exception as exc:
        return classify_email_error(exc)
    if attachments and msg_id is not None:
        await _audit_invoice_pdf(row, user, attachments[0]["filename"], factory)
    return SendOutcome(True, provider_id=str(msg_id) if msg_id else None)


async def _send_instalment_email(row: NotificationOutbox, user, factory) -> SendOutcome:
    """A payment arrangement instalment reminder in the school's own words
    (fee_messages ``instalment_reminder`` / ``instalment_overdue``). No
    PDF: an instalment can cover several invoices."""
    from app.services.email_service import get_email_service

    p = row.payload or {}
    try:
        msg_id = await get_email_service().send_overdue_reminder(
            to=user.email, parent_name=user.first_name, student_name=p["student_name"],
            invoice_number=p.get("invoice_number") or "", outstanding_balance=p["outstanding_amount"],
            due_date=p["due_date"], view_url=p["view_url"], tenant_name=p["tenant_name"],
            banking_details=p.get("banking_details"),
            payment_instructions=p.get("payment_instructions"),
            tenant=await _school(row, factory),
            template_key=p.get("template_key") or "instalment_reminder", raise_errors=True,
            instalment={"instalment_number": p.get("instalment_number") or "",
                        "instalment_amount": p.get("instalment_amount") or ""},
        )
    except Exception as exc:
        return classify_email_error(exc)
    return SendOutcome(True, provider_id=str(msg_id) if msg_id else None)


async def _send_plan_notice_email(row: NotificationOutbox, user, factory) -> SendOutcome:
    """A payment arrangement agreed / ended notice in the school's own
    words; the agreed one lists every instalment."""
    from app.services import payment_plan_notices
    from app.services.email_service import get_email_service

    p = row.payload or {}
    try:
        msg_id = await get_email_service().send_payment_plan_notice(
            to=user.email, template_key=p["template_key"],
            variables=payment_plan_notices.email_variables(p, user.first_name or ""),
            student_name=p["student_name"], view_url=p["view_url"], tenant_name=p["tenant_name"],
            tenant=await _school(row, factory), instalments=p.get("instalments"),
            outstanding_amount=p.get("outstanding_amount"),
            banking_details=p.get("banking_details"),
            payment_instructions=p.get("payment_instructions"), raise_errors=True,
        )
    except Exception as exc:
        return classify_email_error(exc)
    return SendOutcome(True, provider_id=str(msg_id) if msg_id else None)


async def _send_receipt_email(row: NotificationOutbox, user, factory) -> SendOutcome:
    """Payment received, in the school's own words, with the receipt PDF
    drawn here from the stored payment."""
    from app.models import BillingInvoice, BillingPayment, Tenant
    from app.services import document_pdf
    from app.services.email_service import get_email_service
    from app.utils.rls import tenant_scope

    p = row.payload or {}
    attachments = None
    try:
        with tenant_scope(row.tenant_id):
            async with factory() as db:
                payment = (await db.execute(select(BillingPayment).where(
                    BillingPayment.id == uuid.UUID(str(p["payment_id"])),
                    BillingPayment.tenant_id == row.tenant_id,
                ))).scalar_one_or_none()
                invoice = None
                if p.get("invoice_id"):
                    invoice = (await db.execute(select(BillingInvoice).where(
                        BillingInvoice.id == uuid.UUID(str(p["invoice_id"])),
                        BillingInvoice.tenant_id == row.tenant_id,
                    ))).scalar_one_or_none()
                tenant = await db.get(Tenant, row.tenant_id)
                # A payment not matched to an invoice yet still gets its receipt.
                if payment is not None and (invoice is not None or not p.get("invoice_id")):
                    filename, pdf = await document_pdf.receipt_document(db, payment, invoice, tenant)
                    attachments = [{"filename": filename, "content": pdf}]
    except Exception:
        logger.exception("outbox %s: receipt PDF failed; sending without it", row.id)
        attachments = None
    try:
        msg_id = await get_email_service().send_payment_confirmation(
            to=user.email, parent_name=user.first_name, student_name=p["student_name"],
            invoice_number=p["invoice_number"], payment_amount=p["payment_amount"],
            remaining_balance=p["remaining_balance"], payment_method=p.get("payment_method") or "",
            view_url=p["view_url"], tenant_name=p["tenant_name"], attachments=attachments,
            tenant=await _school(row, factory), raise_errors=True,
        )
    except Exception as exc:
        return classify_email_error(exc)
    if attachments and msg_id is not None:
        await _audit_invoice_pdf(row, user, attachments[0]["filename"], factory,
                                 document_type="payment_receipt", document_id=p["payment_id"])
    return SendOutcome(True, provider_id=str(msg_id) if msg_id else None)


async def _send_statement_email(row: NotificationOutbox, user, factory) -> SendOutcome:
    """Fees statements (calendar automation): one PDF per child, drawn now
    as this parent sees it (their own children, no drafts). A child the
    parent is no longer linked to is left out; none left = skipped."""
    from app.services.email_service import get_email_service
    from app.utils.rls import tenant_scope
    from app.utils.tenant_context import _current_user_id, _current_user_role, _tenant_id
    from app.exceptions import NotFoundException
    from app.web.billing import statement_pdf_document

    p = row.payload or {}
    attachments = []
    tokens = (_tenant_id.set(row.tenant_id), _current_user_id.set(user.id),
              _current_user_role.set("PARENT"))
    try:
        with tenant_scope(row.tenant_id):
            async with factory() as db:
                for sid in p.get("student_ids") or []:
                    try:
                        filename, pdf, _student, _data = await statement_pdf_document(db, uuid.UUID(str(sid)))
                    except NotFoundException:
                        continue
                    attachments.append({"filename": filename, "content": pdf, "student_id": str(sid)})
    except Exception as exc:  # a statement that can't be drawn now may work on the retry
        logger.exception("outbox %s: statement PDF failed", row.id)
        return SendOutcome(False, retryable=True, error=f"Statement PDF failed: {type(exc).__name__}")
    finally:
        _current_user_role.reset(tokens[2])
        _current_user_id.reset(tokens[1])
        _tenant_id.reset(tokens[0])
    if not attachments:
        return SendOutcome(False, skipped=True, error="No child to send a statement for")
    try:
        msg_id = await get_email_service().send(
            to=user.email, subject=p["subject"], template_name="announcement_alert.html",
            context=p["context"], from_name=p.get("tenant_name") or None,
            attachments=[{"filename": a["filename"], "content": a["content"]} for a in attachments],
            raise_errors=True,
        )
    except Exception as exc:
        return classify_email_error(exc)
    if msg_id is not None:
        for a in attachments:
            await _audit_invoice_pdf(row, user, a["filename"], factory, document_type="fees_statement",
                                     document_id=a["student_id"])
    return SendOutcome(True, provider_id=str(msg_id) if msg_id else None)


async def _school(row: NotificationOutbox, factory):
    """The school record (for its fee message wording), or None: the
    email then uses the default wording."""
    from app.models import Tenant
    from app.utils.rls import tenant_scope

    try:
        with tenant_scope(row.tenant_id):
            async with factory() as db:
                return await db.get(Tenant, row.tenant_id)
    except Exception:
        logger.warning("outbox %s: school lookup failed; default wording", row.id, exc_info=True)
        return None


async def _invoice_pdf(row: NotificationOutbox, factory) -> tuple[list | None, bool]:
    """([attachment] or None, invoice gone?) in a short session."""
    from app.models import BillingInvoice, Tenant
    from app.services import document_pdf
    from app.utils.rls import tenant_scope

    invoice_id = uuid.UUID(str((row.payload or {})["invoice_id"]))
    with tenant_scope(row.tenant_id):
        async with factory() as db:
            invoice = (await db.execute(select(BillingInvoice).where(
                BillingInvoice.id == invoice_id, BillingInvoice.tenant_id == row.tenant_id,
            ))).scalar_one_or_none()
            if invoice is None or invoice.deleted_at is not None:
                return None, True
            tenant = await db.get(Tenant, row.tenant_id)
            filename, pdf = await document_pdf.invoice_document(db, invoice, tenant)
    return [{"filename": filename, "content": pdf}], False


async def _audit_invoice_pdf(row: NotificationOutbox, user, filename: str, factory,
                             document_type: str = "invoice", document_id: str | None = None) -> None:
    """``pdf.email`` audit row, as the admin who generated the invoice or
    recorded the payment (the same actor the in-request send recorded);
    no actor for the reminder job."""
    from app.services.pdf_share import audit_emailed_pdf
    from app.utils.rls import tenant_scope
    from app.utils.tenant_context import _current_user_id, _current_user_role, _tenant_id

    p = row.payload or {}
    actor = p.get("actor_user_id")
    tokens = (_tenant_id.set(row.tenant_id),
              _current_user_id.set(uuid.UUID(actor) if actor else None),
              _current_user_role.set(p.get("actor_role")))
    try:
        with tenant_scope(row.tenant_id):
            async with factory() as db:
                await audit_emailed_pdf(
                    db, document_type=document_type, document_id=document_id or p["invoice_id"],
                    student_id=p.get("student_id"), recipient_ids=[user.id], filename=filename,
                )
                await db.commit()
    except Exception:  # the email went; never turn that into a retry
        logger.warning("outbox %s: invoice PDF audit failed", row.id, exc_info=True)
    finally:
        _current_user_role.reset(tokens[2])
        _current_user_id.reset(tokens[1])
        _tenant_id.reset(tokens[0])


def _whatsapp_attempts(row: NotificationOutbox, user, svc, language: str) -> list[tuple]:
    """(template, call, preview) in order: a bespoke template first and,
    where parent_notifier had one, the generic ``announcement`` fallback."""
    from app.services.parent_notifier import _body_preview_from_args

    p = row.payload or {}
    phone = user.whatsapp_phone
    tenant_name = p.get("tenant_name") or ""

    def announcement(subject: str):
        return ("announcement",
                lambda: svc.send_announcement(phone, tenant_name, subject, language=language),
                _body_preview_from_args((tenant_name, subject), {}))

    if row.kind == "attendance_pickup":
        subject = f"{p['student_name']} was checked out at {p['checkout_time']}."
        return [("announcement",
                 lambda: svc.send_announcement(phone, tenant_name, subject[:120], language=language),
                 None)]
    if row.kind in ("announcement", "fee_notice", "fee_statement"):
        return [announcement(p["subject"])]
    if row.kind == "event_invite":
        kw = dict(event_title=p["event_title"], event_when=p["event_when"],
                  event_location=p.get("event_location"), event_id=p["event_id"])
        where = f" at {p['event_location']}" if p.get("event_location") else ""
        subject = (f"Event: {p['event_title']} — {p['event_when']}{where}. "
                   "Check email for details + calendar invite.")
        return [("event_invited", lambda: svc.send_event_invited(phone, language=language, **kw),
                 _body_preview_from_args((), kw)),
                announcement(subject[:120])]
    if row.kind == "fee_reminder":
        balance = p.get("outstanding_amount") or ""
        if p.get("overdue"):
            kw = dict(student_name=p["student_name"], formatted_balance=balance,
                      due_date=p["due_date"], invoice_id=p["invoice_id"])
            subject = (f"Reminder: {p['invoice_number']} for {p['student_name']} is overdue "
                       f"({balance}). Due was {p['due_date']}.")
            return [("invoice_overdue", lambda: svc.send_invoice_overdue(phone, language=language, **kw),
                     _body_preview_from_args((), kw)),
                    announcement(subject[:120])]
        # No Meta-approved "due soon" template: the approved announcement
        # template carries the friendly reminder.
        subject = (f"Friendly reminder: school fees for {p['student_name']} "
                   f"({balance}) are due {p['due_date']}.")
        return [announcement(subject[:120])]
    if row.kind == "instalment_reminder":
        # No Meta-approved instalment template: the approved announcement
        # template carries it (no new templates).
        balance = p.get("outstanding_amount") or ""
        if p.get("overdue"):
            subject = (f"Reminder: instalment {p['instalment_number']} for {p['student_name']} "
                       f"({balance}) was due {p['due_date']}.")
        else:
            subject = (f"Friendly reminder: instalment {p['instalment_number']} for "
                       f"{p['student_name']} ({balance}) is due {p['due_date']}.")
        return [announcement(subject[:120])]
    if row.kind in ("payment_plan_agreed", "payment_plan_ended"):
        # No Meta-approved arrangement template: the approved announcement
        # template carries it (owner ruling: no new templates).
        from app.services.payment_plan_notices import whatsapp_subject

        return [announcement(whatsapp_subject(p))]
    if row.kind == "payment_received" and not p.get("invoice_id"):
        # Not matched to an invoice yet: the approved receipt template's
        # button opens an invoice, so the announcement template carries it.
        subject = (f"Payment of {p['payment_amount']} received for {p['student_name']}. "
                   f"It is held as credit on the fees account.")
        return [announcement(subject[:120])]
    if row.kind == "payment_received":
        kw = dict(parent_name=user.first_name or "there", formatted_amount=p["payment_amount"],
                  student_name=p["student_name"], invoice_number=p["invoice_number"],
                  payment_date=p["payment_date"], invoice_id=p["invoice_id"])
        subject = (f"Payment of {p['payment_amount']} received for {p['student_name']} on "
                   f"{p['invoice_number']}. Outstanding now: {p['remaining_balance']}.")
        return [("payment_received", lambda: svc.send_payment_received(phone, language=language, **kw),
                 _body_preview_from_args((), kw)),
                announcement(subject[:120])]
    if row.kind == "invoice_sent":
        kw = dict(parent_name=user.first_name or "there", invoice_number=p["invoice_number"],
                  student_name=p["student_name"], formatted_amount=p["formatted_amount"],
                  due_date=p["due_date"], invoice_id=p["invoice_id"])
        subject = (f"Invoice {p['invoice_number']} for {p['student_name']}: "
                   f"{p['formatted_amount']} due {p['due_date']}.")
        return [("invoice_sent", lambda: svc.send_invoice_sent(phone, language=language, **kw),
                 _body_preview_from_args((), kw)),
                announcement(subject[:120])]
    return [("attendance_alert",
             lambda: svc.send_attendance_alert(phone, p["student_name"], p["status"], tenant_name,
                                               language=language),
             None)]


async def _send_whatsapp(row: NotificationOutbox, user, svc) -> SendOutcome:
    if svc is None or not getattr(svc, "is_configured", False):
        return SendOutcome(False, skipped=True, error="WhatsApp is not configured")
    language = user.language or "en"
    outcome = SendOutcome(False, retryable=True, error="WhatsApp send failed")
    for template, call, preview in _whatsapp_attempts(row, user, svc, language):
        try:
            result = await call()
        except Exception as exc:
            outcome = SendOutcome(False, retryable=True, template=template, preview=preview,
                                  error=f"{type(exc).__name__}: {exc}"[:ERROR_CHARS])
            continue
        if result is not None:
            meta_id = (((result.get("messages") or [{}])[0] or {}).get("id")
                       if isinstance(result, dict) else None)
            return SendOutcome(True, provider_id=meta_id, template=template, preview=preview,
                               response=result if isinstance(result, dict) else None)
        outcome = SendOutcome(
            False, retryable=bool(getattr(svc, "last_send_retryable", False)),
            error=(getattr(svc, "last_send_error", None) or "WhatsApp send failed")[:ERROR_CHARS],
            template=template, preview=preview)
    return outcome


def _pretty_date(iso: str | None) -> str:
    try:
        d = date.fromisoformat(iso or "")
    except ValueError:
        return iso or ""
    return f"{d.strftime('%A')} {d.day} {d.strftime('%B %Y')}"


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------

async def _claim(tenant_id: uuid.UUID, channel: str, batch: int, factory) -> list[NotificationOutbox]:
    from app.utils.rls import tenant_scope

    now = datetime.now(timezone.utc)
    with tenant_scope(tenant_id):
        async with factory() as db:
            due = (
                select(NotificationOutbox.id)
                .where(
                    NotificationOutbox.tenant_id == tenant_id,
                    NotificationOutbox.channel == channel,
                    or_(
                        and_(NotificationOutbox.status == OutboxStatus.PENDING.value,
                             NotificationOutbox.next_attempt_at <= now),
                        and_(NotificationOutbox.status == OutboxStatus.SENDING.value,
                             NotificationOutbox.locked_until < now),
                    ),
                )
                .order_by(NotificationOutbox.next_attempt_at)
                .limit(batch)
                .with_for_update(skip_locked=True)
            )
            rows = (await db.execute(
                update(NotificationOutbox)
                .where(NotificationOutbox.id.in_(due.scalar_subquery()))
                .values(
                    status=OutboxStatus.SENDING.value,
                    locked_until=now + timedelta(seconds=CLAIM_SECONDS),
                    attempts=NotificationOutbox.attempts + 1,
                    updated_at=now,
                )
                .returning(NotificationOutbox)
                .execution_options(synchronize_session=False)
            )).scalars().all()
            for r in rows:
                db.expunge(r)
            await db.commit()
    return list(rows)


async def _record(row: NotificationOutbox, outcome: SendOutcome, user, factory) -> str:
    from app.utils.rls import tenant_scope

    now = datetime.now(timezone.utc)
    values: dict[str, Any] = {"locked_until": None, "updated_at": now,
                              "last_error": outcome.error[:ERROR_CHARS] if outcome.error else None}
    if outcome.ok:
        values.update(status=OutboxStatus.SENT.value, sent_at=now,
                      provider_message_id=(outcome.provider_id or None) and outcome.provider_id[:200])
    elif outcome.skipped:
        values.update(status=OutboxStatus.SKIPPED.value)
    elif not outcome.retryable:
        values.update(status=OutboxStatus.FAILED.value)
    elif row.attempts >= MAX_ATTEMPTS:
        values.update(status=OutboxStatus.DEAD.value)
    else:
        wait = backoff_seconds(row.attempts)
        if outcome.retry_after:
            wait = max(wait, outcome.retry_after)
        values.update(status=OutboxStatus.PENDING.value, next_attempt_at=now + timedelta(seconds=wait))

    with tenant_scope(row.tenant_id):
        async with factory() as db:
            done = (await db.execute(
                update(NotificationOutbox)
                .where(
                    NotificationOutbox.id == row.id,
                    NotificationOutbox.status == OutboxStatus.SENDING.value,
                    NotificationOutbox.attempts == row.attempts,
                )
                .values(**values)
                .execution_options(synchronize_session=False)
            )).rowcount
            if row.channel == OutboxChannel.WHATSAPP.value and user is not None and not outcome.skipped:
                from app.services.whatsapp_log import record_outbound

                await record_outbound(
                    db, to_phone=user.whatsapp_phone or "", message_type="template",
                    template_name=outcome.template,
                    body_text=outcome.preview if outcome.preview is not None else " · ".join(
                        str(v) for k, v in (row.payload or {}).items()
                        if k in ("student_name", "status", "checkout_time")),
                    tenant_id=row.tenant_id, target_user_id=user.id,
                    response=outcome.response,
                    error=None if outcome.ok else outcome.error,
                )
            await db.commit()
    status = values["status"] if "status" in values else "?"
    if not done:
        logger.warning("outbox %s: claim was lost before the result was saved (%s)", row.id, status)
    elif status == OutboxStatus.DEAD.value:
        logger.error("outbox %s (%s %s) dead after %d attempts: %s",
                     row.id, row.channel, row.kind, row.attempts, outcome.error)
    elif status in (OutboxStatus.FAILED.value, OutboxStatus.PENDING.value):
        logger.warning("outbox %s (%s %s) attempt %d %s: %s", row.id, row.channel, row.kind,
                       row.attempts, "failed for good" if status == "FAILED" else "will retry",
                       outcome.error)
    return status


async def _deliver(row: NotificationOutbox, factory) -> str:
    try:
        user, svc, early = await _prepare(row, factory)
        if early is not None:
            outcome = early
        elif row.channel == OutboxChannel.EMAIL.value:
            outcome = await _send_email(row, user, factory)
        else:
            outcome = await _send_whatsapp(row, user, svc)
    except Exception as exc:  # a bug or the DB: retry, bounded by MAX_ATTEMPTS
        logger.exception("outbox %s: unexpected error", row.id)
        user, outcome = None, SendOutcome(False, retryable=True,
                                          error=f"{type(exc).__name__}: {exc}"[:ERROR_CHARS])
    return await _record(row, outcome, user, factory)


async def dispatch(
    tenant_id: uuid.UUID,
    channel: str,
    *,
    batch: int = DEFAULT_BATCH,
    session_factory=None,
) -> dict[str, int]:
    """Send one batch of due rows for a school and channel. Returns counts
    by resulting status (plus ``claimed``)."""
    factory = _session_factory(session_factory)
    rows = await _claim(tenant_id, channel, batch, factory)
    counts: dict[str, int] = {"claimed": len(rows)}
    if not rows:
        return counts
    sem = asyncio.Semaphore(SEND_CONCURRENCY)

    async def one(row):
        async with sem:
            return await _deliver(row, factory)

    for status in await asyncio.gather(*(one(r) for r in rows)):
        counts[status] = counts.get(status, 0) + 1
    return counts


async def dispatch_until_idle(tenant_id: uuid.UUID, channel: str, *, max_batches: int = 20,
                              session_factory=None) -> dict[str, int]:
    """Drain everything due now (bounded), e.g. a morning register burst."""
    total: dict[str, int] = {}
    for _ in range(max_batches):
        counts = await dispatch(tenant_id, channel, session_factory=session_factory)
        for k, v in counts.items():
            total[k] = total.get(k, 0) + v
        if counts["claimed"] < DEFAULT_BATCH:
            break
    return total


async def schools_with_due(session_factory=None) -> list[tuple[uuid.UUID, str]]:
    """(tenant, channel) pairs that have rows due now — the sweep's work list."""
    from app.utils.rls import rls_bypass

    factory = _session_factory(session_factory)
    with rls_bypass("outbox: find schools with notifications due"):
        async with factory() as db:
            rows = (await db.execute(text(
                "SELECT DISTINCT tenant_id, channel FROM notification_outbox "
                "WHERE (status = 'PENDING' AND next_attempt_at <= now()) "
                "   OR (status = 'SENDING' AND locked_until < now())"
            ))).all()
    return [(r[0], r[1]) for r in rows]


async def next_due_in(tenant_id: uuid.UUID, channel: str, session_factory=None) -> float | None:
    """Seconds until this school's next retry on a channel (None: nothing waiting)."""
    from app.utils.rls import tenant_scope

    factory = _session_factory(session_factory)
    with tenant_scope(tenant_id):
        async with factory() as db:
            nxt = (await db.execute(
                select(NotificationOutbox.next_attempt_at)
                .where(NotificationOutbox.tenant_id == tenant_id,
                       NotificationOutbox.channel == channel,
                       NotificationOutbox.status == OutboxStatus.PENDING.value)
                .order_by(NotificationOutbox.next_attempt_at).limit(1)
            )).scalar_one_or_none()
    if nxt is None:
        return None
    return max(0.0, (nxt - datetime.now(timezone.utc)).total_seconds())


async def has_due(db: AsyncSession, tenant_id: uuid.UUID) -> list[str]:
    """Channels with rows due for this school (page-load safety net)."""
    rows = (await db.execute(
        select(NotificationOutbox.channel).distinct().where(
            NotificationOutbox.tenant_id == tenant_id,
            or_(
                and_(NotificationOutbox.status == OutboxStatus.PENDING.value,
                     NotificationOutbox.next_attempt_at <= datetime.now(timezone.utc)),
                and_(NotificationOutbox.status == OutboxStatus.SENDING.value,
                     NotificationOutbox.locked_until < datetime.now(timezone.utc)),
            ),
        )
    )).scalars().all()
    return list(rows)


# ---------------------------------------------------------------------------
# Writing rows (callers: announcements, events, invoices; attendance writes
# its own in the attendance engine)
# ---------------------------------------------------------------------------

QUEUE_CHUNK = 1000  # rows per INSERT (stays well under the bind-parameter limit)


def outbox_row(*, tenant_id: uuid.UUID, channel: str, kind: str, recipient_user_id: uuid.UUID,
               source_type: str, source_id: uuid.UUID, version: str = "", payload: dict) -> dict:
    """One row. The dedupe key is one per source/version/channel/parent,
    so writing the same thing twice (a retried request) queues it once."""
    key = f"{source_type}:{source_id}:{version + ':' if version else ''}{channel}:{recipient_user_id}"
    return {
        "id": uuid.uuid4(), "tenant_id": tenant_id, "channel": channel, "kind": kind,
        "recipient_user_id": recipient_user_id, "source_type": source_type,
        "source_id": source_id, "dedupe_key": key[:200], "payload": payload,
        "status": OutboxStatus.PENDING.value, "attempts": 0,
    }


async def queue(db: AsyncSession, rows: list[dict]) -> int:
    """Insert rows in the caller's transaction (one statement per
    QUEUE_CHUNK rows; duplicates ignored) and note them for
    ``kick_pending``. Returns the number of rows offered."""
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    if not rows:
        return 0
    for i in range(0, len(rows), QUEUE_CHUNK):
        await db.execute(
            pg_insert(NotificationOutbox).values(rows[i:i + QUEUE_CHUNK])
            .on_conflict_do_nothing(constraint="uq_notification_outbox_dedupe")
        )
    by_tenant: dict[uuid.UUID, set[str]] = {}
    for r in rows:
        by_tenant.setdefault(r["tenant_id"], set()).add(r["channel"])
    for tenant_id, channels in by_tenant.items():
        note_kick(db, tenant_id, channels)
    return len(rows)


# Session-level note of what to send once the caller has committed.
_KICK_KEY = "classup_outbox_kick"


def note_kick(db: AsyncSession, tenant_id: uuid.UUID, channels) -> None:
    """Remember that this transaction wrote outbox rows (see kick_pending)."""
    if channels:
        db.info.setdefault(_KICK_KEY, set()).update((tenant_id, c) for c in channels)


def has_pending_kick(db: AsyncSession) -> bool:
    """True when this transaction wrote outbox rows not yet kicked."""
    return bool(db.info.get(_KICK_KEY))


async def kick_pending(db: AsyncSession) -> None:
    """Call right AFTER ``db.commit()``: queue sends for the rows the
    transaction wrote. Never raises; the per-minute sweep is the safety net."""
    from app.jobs import enqueue

    for tenant_id, channel in sorted(db.info.pop(_KICK_KEY, set()), key=str):
        try:
            await enqueue("notification_outbox", tenant_id=str(tenant_id), channel=channel)
        except Exception:
            logger.exception("Could not queue the outbox for tenant %s %s", tenant_id, channel)


def forget_pending(db: AsyncSession) -> None:
    """After a rollback: the rows are gone, so nothing to kick."""
    db.info.pop(_KICK_KEY, None)


# Register page-load safety net: at most once per school per process
# every few minutes, and never a query in the page request itself.
_SAFETY_NET_EVERY = timedelta(minutes=5)
_safety_net_last: dict[uuid.UUID, datetime] = {}


async def page_load_safety_net(tenant_id: uuid.UUID | None) -> None:
    if tenant_id is None:
        return
    now = datetime.now(timezone.utc)
    last = _safety_net_last.get(tenant_id)
    if last is not None and now - last < _SAFETY_NET_EVERY:
        return
    _safety_net_last[tenant_id] = now
    from app.jobs import enqueue

    try:
        await enqueue("notification_outbox_school", tenant_id=str(tenant_id))
    except Exception:
        logger.exception("outbox safety net could not be queued for %s", tenant_id)
