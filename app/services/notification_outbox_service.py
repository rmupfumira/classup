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
        if row.channel == OutboxChannel.EMAIL.value:
            if not parent_notifier.can_notify_email(user, event="attendance"):
                return user, None, SendOutcome(False, skipped=True, error="Parent opted out of email")
            db.expunge(user)
            return user, None, None
        if not await parent_notifier._can_notify_whatsapp(db, user, event="attendance"):
            return user, None, SendOutcome(False, skipped=True, error="WhatsApp not enabled for this parent")
        from app.services.whatsapp_service import get_whatsapp_service_from_db

        svc = await get_whatsapp_service_from_db(db)
        db.expunge(user)
        return user, svc, None


async def _send_email(row: NotificationOutbox, user) -> SendOutcome:
    from app.services.email_service import get_email_service

    p = row.payload or {}
    when = _pretty_date(p.get("date"))
    svc = get_email_service()
    try:
        if row.kind == "attendance_pickup":
            msg_id = await svc.send_pickup_alert(
                to=user.email, parent_name=user.first_name, student_name=p["student_name"],
                checkout_time=p["checkout_time"], date=when, tenant_name=p.get("tenant_name") or "",
                raise_errors=True,
            )
        else:
            msg_id = await svc.send_attendance_alert(
                to=user.email, parent_name=user.first_name, student_name=p["student_name"],
                status=p["status"], date=when, tenant_name=p.get("tenant_name") or "",
                raise_errors=True,
            )
    except Exception as exc:  # classified, logged by the caller
        return classify_email_error(exc)
    return SendOutcome(True, provider_id=str(msg_id) if msg_id else None)


async def _send_whatsapp(row: NotificationOutbox, user, svc) -> SendOutcome:
    p = row.payload or {}
    if svc is None or not getattr(svc, "is_configured", False):
        return SendOutcome(False, skipped=True, error="WhatsApp is not configured")
    language = user.language or "en"
    try:
        if row.kind == "attendance_pickup":
            subject = f"{p['student_name']} was checked out at {p['checkout_time']}."
            result = await svc.send_announcement(
                user.whatsapp_phone, p.get("tenant_name") or "", subject[:120], language=language,
            )
            template = "announcement"
        else:
            result = await svc.send_attendance_alert(
                user.whatsapp_phone, p["student_name"], p["status"], p.get("tenant_name") or "",
                language=language,
            )
            template = "attendance_alert"
    except Exception as exc:
        return SendOutcome(False, retryable=True, error=f"{type(exc).__name__}: {exc}"[:ERROR_CHARS])

    if result is not None:
        meta_id = ((result.get("messages") or [{}])[0] or {}).get("id") if isinstance(result, dict) else None

        return SendOutcome(True, provider_id=meta_id, template=template,
                           response=result if isinstance(result, dict) else None)
    return SendOutcome(False, retryable=bool(getattr(svc, "last_send_retryable", False)),
                       error=(getattr(svc, "last_send_error", None) or "WhatsApp send failed")[:ERROR_CHARS],
                       template=template)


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
                    body_text=" · ".join(str(v) for k, v in (row.payload or {}).items()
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
            outcome = await _send_email(row, user)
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


# Session-level note of what to send once the caller has committed.
_KICK_KEY = "classup_outbox_kick"


def note_kick(db: AsyncSession, tenant_id: uuid.UUID, channels) -> None:
    """Remember that this transaction wrote outbox rows (see kick_pending)."""
    if channels:
        db.info.setdefault(_KICK_KEY, set()).update((tenant_id, c) for c in channels)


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
