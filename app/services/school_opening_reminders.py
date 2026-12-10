""""School opens tomorrow": one reminder per term, the afternoon before a
term starts after the holidays (``school_year_view``), to every parent
with a child at the school.

Channels (push parity rule): an in-app notification (which also goes out
as an app / browser push through ``push_dispatch``), and email + WhatsApp
as ``announcement`` outbox rows (the approved WhatsApp ``announcement``
template; the parent's "announcements" email / WhatsApp preferences and
the WhatsApp gate are checked again when the outbox sends).

**Once only per term.** The term's start date is recorded in
``tenant.settings.school_year.opening_reminder_for`` in the same
transaction as the notifications, under a row lock on the school; the
outbox rows also dedupe on (school, term start, channel, parent).

**When.** The school's own date is the day before the term starts, and
its clock is at or past ``SEND_HOUR`` (the hourly job tries every hour,
so a missed run catches up the same evening). A school that has its own
term dates only gets the same treatment; a term start that is not after
a holiday (no gap) sends nothing.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import lazyload
from sqlalchemy.orm.attributes import flag_modified

from app.models import ParentStudent, Student, Tenant, User
from app.models.notification import Notification, NotificationType
from app.models.parent_access import link_is_live

logger = logging.getLogger(__name__)

SEND_HOUR = 16          # school's local time, the day before
SOURCE_TYPE = "term_opening"
_NS = uuid.UUID("8b0f5f0e-6c0e-4f55-9a43-2f1d7d1f3c01")


def reminder_id(tenant_id: uuid.UUID, term_start) -> uuid.UUID:
    """Stable id of "this school's reminder for this term start" (outbox
    dedupe and the notification's reference)."""
    return uuid.uuid5(_NS, f"{tenant_id}:{term_start.isoformat()}")


async def _parents(db: AsyncSession, tenant_id: uuid.UUID) -> list[User]:
    rows = await db.execute(
        select(User).distinct()
        .join(ParentStudent, ParentStudent.parent_id == User.id)
        .join(Student, Student.id == ParentStudent.student_id)
        .where(
            User.tenant_id == tenant_id, User.role == "PARENT",
            User.is_active.is_(True), User.deleted_at.is_(None),
            Student.tenant_id == tenant_id, Student.is_active.is_(True),
            Student.deleted_at.is_(None), link_is_live(),
        ).options(lazyload("*"))
    )
    return list(rows.scalars())


async def run_for_school(db: AsyncSession, tenant_id: uuid.UUID, *,
                         now: datetime | None = None) -> dict | None:
    """Send the reminder if it is due for this school. Writes only; the
    caller commits. Returns stats, or None when nothing was due."""
    from app.services import notification_outbox_service as outbox
    from app.services import parent_notifier
    from app.services import school_year_view as syv
    from app.utils.tenant_dates import now_utc, tenant_tz

    tenant = await db.get(Tenant, tenant_id)
    if tenant is None:
        return None
    local_now = (now or now_utc()).astimezone(tenant_tz(tenant))
    if local_now.hour < SEND_HOUR:
        return None
    view = await syv.load_view(db, tenant, today=local_now.date())
    if view is None or not view.on_holiday or view.next_term is None:
        return None
    term = view.next_term
    if term.start != local_now.date() + timedelta(days=1):
        return None

    # Lock the school row, then check the marker: two workers never both send.
    await db.refresh(tenant, with_for_update=True)
    settings = dict(tenant.settings or {})
    year_settings = dict(settings.get("school_year") or {})
    if year_settings.get("opening_reminder_for") == term.start.isoformat():
        return None

    parents = await _parents(db, tenant_id)
    year_settings["opening_reminder_for"] = term.start.isoformat()
    settings["school_year"] = year_settings
    tenant.settings = settings
    flag_modified(tenant, "settings")
    if not parents:
        return {"parents": 0}

    rid = reminder_id(tenant_id, term.start)
    day = syv.fmt_date(term.start, view.today)
    title = "School opens tomorrow"
    body = f"{term.name} starts tomorrow, {day}. We look forward to seeing everyone back."
    db.add_all([Notification(
        tenant_id=tenant_id, user_id=p.id, title=title, body=body,
        notification_type=NotificationType.TERM_OPENING.value,
        reference_type="school_calendar", reference_id=rid,
    ) for p in parents])

    email_payload = {
        "subject": f"{title}: {term.name} starts {day}",
        "tenant_name": tenant.name,
        "context": {"severity": "INFO", "title": f"{title}: {term.name}", "body": body,
                    "creator_name": None, "class_name": None, "tenant_name": tenant.name},
    }
    wa_payload = {"tenant_name": tenant.name,
                  "subject": f"School opens tomorrow: {term.name} starts {day}."}
    rows = []
    for p in parents:
        common = dict(tenant_id=tenant_id, kind="announcement", recipient_user_id=p.id,
                      source_type=SOURCE_TYPE, source_id=rid)
        if parent_notifier.can_notify_email(p, event="announcements"):
            rows.append(outbox.outbox_row(channel="EMAIL", payload=email_payload, **common))
        if p.whatsapp_phone and p.whatsapp_opted_in:
            rows.append(outbox.outbox_row(channel="WHATSAPP", payload=wa_payload, **common))
    queued = await outbox.queue(db, rows) if rows else 0
    await db.flush()
    logger.info("term opening reminder: school %s, term starts %s, %d parent(s), %d outbox row(s)",
                tenant_id, term.start, len(parents), queued)
    return {"parents": len(parents), "outbox": queued}
