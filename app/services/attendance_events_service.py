"""The one place attendance actions are applied (offline-first sync).

Every way of taking attendance turns into ``AttendanceCommand``s and goes
through :meth:`AttendanceEventsService.process`: the register's offline
sync (``POST /api/v1/attendance/events/sync``), the older single / bulk /
check-out endpoints, and later QR / RFID / biometric devices (``source``).

Per command, inside its own SAVEPOINT:

1. Claim the device's event id: ``INSERT .. ON CONFLICT DO NOTHING`` on
   UNIQUE(tenant_id, event_id). A repeat with the same payload returns the
   first result (ALREADY_PROCESSED); the same id with different data is a
   CONFLICT. A concurrent duplicate waits on the unique index, then sees
   the committed row.
2. Lock the child's day (``attendance_records`` row, UNIQUE(student_id,
   date)) with SELECT .. FOR UPDATE, creating it with ON CONFLICT DO
   NOTHING when missing, so two devices can never both "first check in".
3. Apply the transition; record the outcome on the event row (the audit
   trail: who, device, device time, server time, offline, previous status,
   correction).
4. When the day changed in a way parents hear about, write the in-app
   notifications and the email / WhatsApp outbox rows in the same
   transaction. Nothing is sent here: ``notification_outbox`` jobs send
   after commit.

A failure in one command rolls back only its savepoint (result RETRY), so
one bad row never sinks the batch. Commands are applied in (student,
device time) order so locks are always taken in the same order.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import lazyload

from app.models import AttendanceRecord, SchoolClass, Student, Tenant, User
from app.models.attendance import (
    AttendanceAction,
    AttendanceEvent,
    AttendanceEventOutcome,
    AttendanceEventSource,
    AttendanceStatus,
)
from app.models.notification_outbox import NotificationOutbox, OutboxChannel
from app.models.parent_access import link_is_live
from app.models.student import ParentStudent
from app.models.user import Role
from app.utils.access_scope import scope_to_viewer, teacher_class_ids
from app.utils.tenant_context import get_current_user_id, get_current_user_role, get_tenant_id
from app.utils import tenant_dates
from app.utils.tenant_dates import tenant_today

logger = logging.getLogger(__name__)

MAX_BATCH = 200
# Device clocks drift; anything further ahead than this is refused.
MAX_FUTURE_SKEW = timedelta(minutes=10)
# Offline marks older than this are refused rather than rewriting history.
MAX_EVENT_AGE = timedelta(days=14)
MAX_NOTE_CHARS = 1000

IN_SCHOOL = {AttendanceStatus.PRESENT.value, AttendanceStatus.LATE.value}
# Statuses parents also hear about by email / WhatsApp (in-app: all).
EXTERNAL_STATUSES = {
    AttendanceStatus.ABSENT.value, AttendanceStatus.LATE.value, AttendanceStatus.EXCUSED.value,
}
STATUS_VALUES = {s.value for s in AttendanceStatus}


class SyncStatus(str, Enum):
    """Per-event result. The device drops the event from its queue on every
    status except RETRY; CONFLICT and REJECTED are shown to the teacher."""

    ACCEPTED = "ACCEPTED"
    ALREADY_PROCESSED = "ALREADY_PROCESSED"
    DUPLICATE = "DUPLICATE"
    CONFLICT = "CONFLICT"
    REJECTED = "REJECTED"
    RETRY = "RETRY"


@dataclass
class AttendanceCommand:
    event_id: uuid.UUID
    student_id: uuid.UUID
    attendance_date: date
    action: str
    occurred_at: datetime
    status: str | None = None
    class_id: uuid.UUID | None = None
    note: str | None = None
    source: str = AttendanceEventSource.MANUAL.value
    offline: bool = False
    # True when the server stamped ``occurred_at`` (older endpoints): the
    # time then differs on every retry, so it is left out of payload_hash.
    server_time: bool = False


@dataclass
class EventResult:
    event_id: uuid.UUID
    status: SyncStatus
    reason: str | None = None
    record_id: uuid.UUID | None = None
    record: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "event_id": str(self.event_id),
            "status": self.status.value,
            "reason": self.reason,
            "record_id": str(self.record_id) if self.record_id else None,
            "record": self.record,
        }


@dataclass
class BatchOutcome:
    results: list[EventResult]
    outbox_channels: set[str] = field(default_factory=set)


def payload_hash(cmd: AttendanceCommand) -> str:
    """Hash of what the event asks for (not device / offline flags), so a
    faithful retry matches and a reused id with other data doesn't."""
    occurred = cmd.occurred_at.astimezone(timezone.utc).isoformat(timespec="microseconds")
    body = {
        "student_id": str(cmd.student_id),
        "class_id": str(cmd.class_id) if cmd.class_id else None,
        "date": cmd.attendance_date.isoformat(),
        "action": cmd.action,
        "status": cmd.status,
        "note": cmd.note,
        "occurred_at": None if cmd.server_time else occurred,
        "source": cmd.source,
    }
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def record_view(record: AttendanceRecord | None) -> dict[str, Any] | None:
    """The canonical state of the child's day, sent back to the device."""
    if record is None:
        return None
    return {
        "id": str(record.id),
        "student_id": str(record.student_id),
        "date": record.date.isoformat(),
        "status": record.status,
        "check_in_time": record.check_in_time.isoformat() if record.check_in_time else None,
        "check_out_time": record.check_out_time.isoformat() if record.check_out_time else None,
        "notes": record.notes,
        "source": record.source,
    }


def date_phrase(on: date, today: date) -> str:
    """'today' / 'yesterday' / 'on Monday 1 December' for parent texts."""
    if on == today:
        return "today"
    if on == today - timedelta(days=1):
        return "yesterday"
    return f"on {on.strftime('%A')} {on.day} {on.strftime('%B')}"


@dataclass
class _Context:
    tenant: Tenant
    tenant_id: uuid.UUID
    actor_id: uuid.UUID | None
    device_id: str | None
    today: date
    now: datetime
    students: dict[uuid.UUID, Student]
    class_ids: set[uuid.UUID]
    reports: dict[tuple[uuid.UUID, date], Any]
    parents: dict[uuid.UUID, list[User]]
    channels: set[str] = field(default_factory=set)


class AttendanceEventsService:
    async def process(
        self,
        db: AsyncSession,
        commands: list[AttendanceCommand],
        *,
        device_id: str | None = None,
    ) -> BatchOutcome:
        """Apply a batch. Caller commits, then kicks the outbox."""
        if len(commands) > MAX_BATCH:
            raise ValueError(f"At most {MAX_BATCH} events per batch")
        ctx = await self._load_context(db, commands, device_id)

        results: dict[int, EventResult] = {}
        order = sorted(range(len(commands)),
                       key=lambda i: (str(commands[i].student_id), commands[i].occurred_at.timestamp()))
        for i in order:
            cmd = commands[i]
            try:
                async with db.begin_nested():
                    results[i] = await self._process_one(db, ctx, cmd)
            except Exception as exc:
                # Only this event's savepoint is rolled back; the rest of
                # the batch stands. The device sends it again later.
                logger.exception("Attendance event %s failed; device should retry", cmd.event_id)
                reason = "Server busy, will retry" if isinstance(exc, SQLAlchemyError) \
                    else "Server error, will retry"
                results[i] = EventResult(cmd.event_id, SyncStatus.RETRY, reason)
        from app.services.notification_outbox_service import note_kick

        note_kick(db, ctx.tenant_id, ctx.channels)
        return BatchOutcome([results[i] for i in range(len(commands))], ctx.channels)

    # ------------------------------------------------------------------
    # Loading (one query per kind, never per child)
    # ------------------------------------------------------------------

    async def _load_context(self, db, commands, device_id) -> _Context:
        from app.services.absence_service import get_absence_service

        tenant_id = get_tenant_id()
        tenant = await db.get(Tenant, tenant_id)
        now = tenant_dates.now_utc()

        student_ids = {c.student_id for c in commands}
        students: dict[uuid.UUID, Student] = {}
        if student_ids:
            rows = (await db.execute(scope_to_viewer(
                select(Student).where(
                    Student.id.in_(student_ids),
                    Student.tenant_id == tenant_id,
                    Student.deleted_at.is_(None),
                ).options(lazyload("*")),
                student_col=Student.id, class_col=Student.class_id,
            ))).scalars().all()
            students = {s.id: s for s in rows}

        wanted_classes = {c.class_id for c in commands if c.class_id} | {
            s.class_id for s in students.values() if s.class_id
        }
        class_ids: set[uuid.UUID] = set()
        if wanted_classes:
            q = select(SchoolClass.id).where(
                SchoolClass.id.in_(wanted_classes),
                SchoolClass.tenant_id == tenant_id,
                SchoolClass.deleted_at.is_(None),
            )
            if get_current_user_role() == Role.TEACHER.value:
                q = q.where(SchoolClass.id.in_(teacher_class_ids(get_current_user_id())))
            class_ids = set((await db.execute(q)).scalars().all())

        reports: dict[tuple[uuid.UUID, date], Any] = {}
        absence = get_absence_service()
        by_date: dict[date, set[uuid.UUID]] = {}
        for c in commands:
            if c.student_id in students:
                by_date.setdefault(c.attendance_date, set()).add(c.student_id)
        for d, ids in by_date.items():
            for sid, rep in (await absence.active_reports_covering(db, list(ids), d)).items():
                reports[(sid, d)] = rep

        parents: dict[uuid.UUID, list[User]] = {}
        if students:
            rows = (await db.execute(
                select(ParentStudent.student_id, User)
                .join(User, User.id == ParentStudent.parent_id)
                .where(
                    ParentStudent.student_id.in_(list(students)),
                    link_is_live(),
                    User.tenant_id == tenant_id,
                    User.is_active.is_(True),
                    User.deleted_at.is_(None),
                )
                .options(lazyload("*"))
            )).all()
            for sid, user in rows:
                parents.setdefault(sid, []).append(user)

        return _Context(
            tenant=tenant, tenant_id=tenant_id, actor_id=get_current_user_id(),
            device_id=(device_id or None), today=tenant_today(tenant), now=now,
            students=students, class_ids=class_ids, reports=reports, parents=parents,
        )

    # ------------------------------------------------------------------
    # One command
    # ------------------------------------------------------------------

    async def _process_one(self, db: AsyncSession, ctx: _Context, cmd: AttendanceCommand) -> EventResult:
        student = ctx.students.get(cmd.student_id)
        if student is None:
            # Unknown, other school's, or not this teacher's child: nothing
            # to attach an event to. Logged for the security trail.
            logger.warning("attendance sync: student %s not visible to user %s (tenant %s)",
                           cmd.student_id, ctx.actor_id, ctx.tenant_id)
            return EventResult(cmd.event_id, SyncStatus.REJECTED, "Student not found")
        if cmd.occurred_at.tzinfo is None:
            return EventResult(cmd.event_id, SyncStatus.REJECTED, "Time must include a timezone")

        class_id = cmd.class_id or student.class_id
        digest = payload_hash(cmd)
        reason = self._validate(ctx, cmd, student, class_id)

        # 1. Claim the event id.
        claimed = (await db.execute(
            pg_insert(AttendanceEvent)
            .values(
                id=uuid.uuid4(), tenant_id=ctx.tenant_id, event_id=cmd.event_id,
                payload_hash=digest, student_id=cmd.student_id,
                class_id=class_id if class_id in ctx.class_ids else None,
                attendance_date=cmd.attendance_date, action=cmd.action, status=cmd.status,
                note=cmd.note, source=cmd.source, actor_user_id=ctx.actor_id,
                device_id=ctx.device_id, occurred_at=cmd.occurred_at, offline=cmd.offline,
                outcome=AttendanceEventOutcome.REJECTED.value,  # set properly below
            )
            .on_conflict_do_nothing(constraint="uq_attendance_events_tenant_event")
            .returning(AttendanceEvent.id)
        )).scalar_one_or_none()
        if claimed is None:
            return await self._replay(db, ctx, cmd, digest)

        event = await db.get(AttendanceEvent, claimed)
        if reason is not None:
            self._finish(event, AttendanceEventOutcome.REJECTED, reason, None)
            await db.flush()
            return EventResult(cmd.event_id, SyncStatus.REJECTED, reason)

        # 2. Lock (or create) the child's day.
        record = await self._lock_day(db, ctx, cmd)
        # 3. Apply.
        outcome, why, notify, record = await self._apply(db, ctx, cmd, record, class_id, event)
        self._finish(event, outcome, why, record)
        await db.flush()

        # 4. Tell parents (written now, sent after commit).
        if notify:
            await self._queue_notifications(db, ctx, student, record, event, notify)

        status = {
            AttendanceEventOutcome.ACCEPTED: SyncStatus.ACCEPTED,
            AttendanceEventOutcome.DUPLICATE: SyncStatus.DUPLICATE,
            AttendanceEventOutcome.CONFLICT: SyncStatus.CONFLICT,
            AttendanceEventOutcome.REJECTED: SyncStatus.REJECTED,
        }[outcome]
        return EventResult(cmd.event_id, status, why,
                           record.id if record is not None else None, record_view(record))

    def _validate(self, ctx: _Context, cmd: AttendanceCommand, student: Student,
                  class_id: uuid.UUID | None) -> str | None:
        from app.services.attendance_service import AttendanceService
        from app.exceptions import ValidationException

        if cmd.action not in {a.value for a in AttendanceAction}:
            return "Unknown action"
        if cmd.source not in {s.value for s in AttendanceEventSource}:
            return "Unknown source"
        if cmd.action == AttendanceAction.MARK.value and cmd.status not in STATUS_VALUES:
            return "A status is needed"
        if cmd.action == AttendanceAction.CHECK_IN.value and cmd.status not in (None, *IN_SCHOOL):
            return "Check-in status must be Present or Late"
        if cmd.action == AttendanceAction.NOTE.value and cmd.note is None:
            return "A note is needed"
        if cmd.note is not None and len(cmd.note) > MAX_NOTE_CHARS:
            return "Note is too long"
        if class_id is None or class_id not in ctx.class_ids:
            return "Class not found"
        if cmd.occurred_at.tzinfo is None:
            return "Time must include a timezone"
        if cmd.occurred_at > ctx.now + MAX_FUTURE_SKEW:
            return "Time is in the future (check the device clock)"
        if cmd.occurred_at < ctx.now - MAX_EVENT_AGE:
            return "Too old to sync; record it again on the register"
        try:
            AttendanceService()._validate_attendance_date(
                cmd.attendance_date,
                residence=student.effective_residence(ctx.tenant.school_type if ctx.tenant else None),
                today=ctx.today,
            )
        except ValidationException as exc:
            errors = getattr(exc, "errors", None)
            if isinstance(errors, list) and errors:
                return errors[0].get("message") or "Invalid date"
            return getattr(exc, "message", None) or "Invalid date"
        return None

    async def _replay(self, db, ctx, cmd, digest) -> EventResult:
        prior = (await db.execute(select(AttendanceEvent).where(
            AttendanceEvent.tenant_id == ctx.tenant_id, AttendanceEvent.event_id == cmd.event_id,
        ))).scalar_one()
        if prior.payload_hash != digest:
            logger.warning("attendance sync: event id %s reused with different data (user %s)",
                           cmd.event_id, ctx.actor_id)
            return EventResult(cmd.event_id, SyncStatus.CONFLICT,
                               "This event id was already used for a different change")
        record = None
        if prior.attendance_record_id:
            record = await db.get(AttendanceRecord, prior.attendance_record_id)
        return EventResult(cmd.event_id, SyncStatus.ALREADY_PROCESSED,
                           f"Already processed ({prior.outcome.lower()})",
                           prior.attendance_record_id, record_view(record))

    async def _lock_day(self, db, ctx, cmd) -> AttendanceRecord | None:
        query = (
            select(AttendanceRecord)
            .where(
                AttendanceRecord.tenant_id == ctx.tenant_id,
                AttendanceRecord.student_id == cmd.student_id,
                AttendanceRecord.date == cmd.attendance_date,
            )
            .options(lazyload("*"))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return (await db.execute(query)).scalar_one_or_none()

    async def _create_day(self, db, ctx, cmd, class_id, status) -> tuple[AttendanceRecord, bool]:
        """Insert the day if no one else has; then lock whichever row won.
        Returns (row, True if this call created it)."""
        inserted = (await db.execute(
            pg_insert(AttendanceRecord)
            .values(
                id=uuid.uuid4(), tenant_id=ctx.tenant_id, student_id=cmd.student_id,
                class_id=class_id, date=cmd.attendance_date, status=status,
                recorded_by=ctx.actor_id,
            )
            .on_conflict_do_nothing(constraint="uq_attendance_student_date")
            .returning(AttendanceRecord.id)
        )).scalar_one_or_none()
        return await self._lock_day(db, ctx, cmd), inserted is not None

    async def _apply(self, db, ctx, cmd, record, class_id, event):
        """Decide and apply the transition. Returns (outcome, reason,
        notify, record); notify is None, ("status", external) or ("pickup",)."""
        out = AttendanceEventOutcome
        action = cmd.action
        prev = record.status if record is not None else None
        event.previous_status = prev
        report = ctx.reports.get((cmd.student_id, cmd.attendance_date))

        if action == AttendanceAction.NOTE.value:
            if record is None:
                return out.CONFLICT, "Mark the child before adding a note", None, record
            if (record.notes or "") == (cmd.note or ""):
                return out.DUPLICATE, "Note unchanged", None, record
            record.notes = cmd.note or None
            return out.ACCEPTED, None, None, record

        if action == AttendanceAction.CHECK_OUT.value:
            if record is None or record.status not in IN_SCHOOL:
                return out.CONFLICT, "Not checked in today", None, record
            if record.check_out_time is not None:
                return out.DUPLICATE, "Already checked out", None, record
            if record.check_in_time and cmd.occurred_at < record.check_in_time:
                return out.REJECTED, "Check-out is earlier than check-in", None, record
            record.check_out_time = cmd.occurred_at
            record.check_out_event_id = cmd.event_id
            return out.ACCEPTED, None, ("pickup",), record

        # MARK or CHECK_IN
        new_status = cmd.status or AttendanceStatus.PRESENT.value
        if action == AttendanceAction.CHECK_IN.value and cmd.status is None \
                and record is not None and record.status in IN_SCHOOL:
            new_status = record.status  # a plain check-in keeps Late as Late
        if record is None:
            record, created = await self._create_day(db, ctx, cmd, class_id, new_status)
            # Lost the race: another device created the day first, so this
            # is a change to its row, not a first mark.
            prev = None if created else record.status
            event.previous_status = prev

        if action == AttendanceAction.CHECK_IN.value and record.status in IN_SCHOOL \
                and record.check_in_time is not None and prev is not None:
            return out.DUPLICATE, "Already checked in", None, record

        if prev == new_status:
            changed = False
            if action == AttendanceAction.CHECK_IN.value and record.check_in_time is None:
                record.check_in_time = cmd.occurred_at
                record.check_in_event_id = cmd.event_id
                changed = True
            if cmd.note is not None and (record.notes or "") != cmd.note:
                record.notes = cmd.note or None
                changed = True
            if not changed:
                return out.DUPLICATE, "Already marked " + new_status.lower(), None, record
            record.last_event_at = max(record.last_event_at or cmd.occurred_at, cmd.occurred_at)
            return out.ACCEPTED, None, None, record

        # A different status that is older than what's on the register:
        # e.g. an offline "absent" arriving after another device marked the
        # child present. Kept as a CONFLICT event; the register keeps the
        # newer decision.
        if prev is not None and record.last_event_at and cmd.occurred_at < record.last_event_at:
            return out.CONFLICT, "A newer change is already on the register", None, record

        # The status changes (first mark, or a correction).
        record.status = new_status
        record.recorded_by = ctx.actor_id
        record.last_event_at = cmd.occurred_at
        if new_status in IN_SCHOOL:
            if record.check_in_time is None:
                record.check_in_time = cmd.occurred_at
                record.check_in_event_id = cmd.event_id
        else:
            record.check_in_time = None
            record.check_in_event_id = None
        if cmd.note is not None:
            record.notes = cmd.note or None
        if class_id and record.class_id != class_id and prev is None:
            record.class_id = class_id
        from app.services.absence_service import apply_report_to_record

        apply_report_to_record(record, report, new_status)
        event.is_correction = prev is not None

        # An Excused that confirms the parent's own report isn't echoed back.
        if report is not None and new_status == AttendanceStatus.EXCUSED.value:
            return out.ACCEPTED, None, None, record
        return out.ACCEPTED, None, ("status", new_status in EXTERNAL_STATUSES), record

    def _finish(self, event, outcome, reason, record) -> None:
        event.outcome = outcome.value
        event.outcome_reason = reason[:300] if reason else None
        event.attendance_record_id = record.id if record is not None else None
        event.processed_at = datetime.now(timezone.utc)

    # ------------------------------------------------------------------
    # Notifications (same transaction; sending happens after commit)
    # ------------------------------------------------------------------

    async def _queue_notifications(self, db, ctx, student, record, event, notify) -> None:
        from app.models.notification import ATTENDANCE_TYPE_BY_STATUS, NotificationType
        from app.services.notification_service import get_notification_service

        parents = ctx.parents.get(student.id, [])
        if not parents:
            return
        name = f"{student.first_name} {student.last_name}".strip()
        when = date_phrase(record.date, ctx.today)
        tenant_name = ctx.tenant.name if ctx.tenant else ""
        svc = get_notification_service()

        if notify[0] == "pickup":
            time_str = record.check_out_time.astimezone(_tz(ctx.tenant)).strftime("%H:%M")
            await svc.create_bulk_notifications(
                db=db, user_ids=[p.id for p in parents],
                title=f"Pick-up: {name}", body=f"{name} was checked out at {time_str}.",
                notification_type="ATTENDANCE_CHECKED_OUT", reference_type="attendance",
                reference_id=student.id, student_id=student.id, commit=False,
            )
            kind = "attendance_pickup"
            payload = {"student_name": name, "checkout_time": time_str,
                       "date": record.date.isoformat(), "tenant_name": tenant_name}
            external = True
        else:
            status = record.status
            await svc.create_bulk_notifications(
                db=db, user_ids=[p.id for p in parents],
                title=f"Attendance: {name}", body=f"{name} was marked {status.lower()} {when}.",
                notification_type=ATTENDANCE_TYPE_BY_STATUS.get(
                    status, NotificationType.ATTENDANCE_MARKED.value),
                reference_type="attendance", reference_id=student.id,
                student_id=student.id, commit=False,
            )
            kind = "attendance_alert"
            payload = {"student_name": name, "status": status,
                       "date": record.date.isoformat(), "tenant_name": tenant_name}
            external = notify[1]

        if not external:
            return
        rows = []
        for parent in parents:
            channels = []
            if parent.email:
                channels.append(OutboxChannel.EMAIL.value)
            if parent.whatsapp_phone and parent.whatsapp_opted_in:
                channels.append(OutboxChannel.WHATSAPP.value)
            for channel in channels:
                rows.append({
                    "id": uuid.uuid4(), "tenant_id": ctx.tenant_id, "channel": channel,
                    "kind": kind, "recipient_user_id": parent.id,
                    "source_type": "attendance_event", "source_id": event.id,
                    "dedupe_key": f"attendance_event:{event.id}:{channel}:{parent.id}",
                    "payload": payload, "status": "PENDING", "attempts": 0,
                })
                ctx.channels.add(channel)
        if rows:
            await db.execute(
                pg_insert(NotificationOutbox).values(rows)
                .on_conflict_do_nothing(constraint="uq_notification_outbox_dedupe")
            )


def _tz(tenant):
    from app.utils.tenant_dates import tenant_tz

    return tenant_tz(tenant)


def get_attendance_events_service() -> AttendanceEventsService:
    return AttendanceEventsService()
