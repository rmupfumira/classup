"""Attendance service for tracking student attendance."""

import logging
import uuid
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import lazyload, selectinload

from app.exceptions import ConflictException, NotFoundException, ValidationException
from app.models import AttendanceRecord, SchoolClass, Student, Tenant
from app.models.attendance import AttendanceStatus
from app.models.user import Role
from app.schemas.attendance import (
    AttendanceRecordCreate,
    AttendanceRecordUpdate,
    AttendanceStatsResponse,
    BulkAttendanceCreate,
    BulkAttendanceResponse,
    StudentAttendanceSummary,
)
from app.utils.access_scope import scope_to_viewer, teacher_class_ids
from app.utils.tenant_context import get_current_user_id, get_current_user_role, get_tenant_id
from app.utils import tenant_dates
from app.utils.tenant_dates import tenant_today
from app.services.absence_service import get_absence_service

logger = logging.getLogger(__name__)

# Event ids for an Idempotency-Key bulk save: uuid5(namespace, tenant:key:student).
_BULK_NAMESPACE = uuid.UUID("6f1b8f8e-2a4c-4f0e-9d39-1c5a8a0f7b21")


def _aware(value: datetime | None) -> datetime | None:
    """Times without a timezone from older clients are taken as UTC."""
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def attendance_rate(present_days: int, late_days: int, total_days: int) -> float:
    """The attendance rate parents see: late days count as in school.

    One definition for the attendance page and the dashboard concern
    card (N-03), so the two numbers can never disagree.
    """
    if not total_days:
        return 0
    return round((present_days + late_days) / total_days * 100, 1)


async def term_range(db: AsyncSession, tenant: Tenant | None, today: date) -> tuple[date, date, str]:
    """(start, end, label) of "this term": the school calendar's current
    (or most recent) term, capped at today; else the calendar quarter.

    Shared by the attendance page's "This term" preset and the parent
    dashboard so both count the same days. One read (the calendar row).
    """
    try:
        from app.services import calendar_service
        country = str(((tenant.settings if tenant else None) or {}).get("country") or "ZA").upper()
        cal = await calendar_service.get_calendar(db, country, today.year)
        if cal is not None and cal.terms:
            current = cal.term_for(today)
            if current is None:
                past = [t for t in cal.terms if t.start <= today]
                current = past[-1] if past else None
            if current is not None:
                return current.start, min(current.end, today), f"{current.name} (this term)"
    except Exception:
        logger.debug("term_range: calendar lookup failed", exc_info=True)
    q_start = date(today.year, 3 * ((today.month - 1) // 3) + 1, 1)
    return q_start, today, "This term"


class AttendanceService:
    """Service for managing attendance records."""

    async def get_attendance_records(
        self,
        db: AsyncSession,
        class_id: uuid.UUID | None = None,
        student_id: uuid.UUID | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        status: AttendanceStatus | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[AttendanceRecord], int]:
        """Get attendance records with optional filters."""
        tenant_id = get_tenant_id()

        query = (
            select(AttendanceRecord)
            .where(AttendanceRecord.tenant_id == tenant_id)
            # Every caller reads only the student / class / recorder's own
            # columns (names, photo); skip their eager graphs.
            .options(
                lazyload("*"),
                selectinload(AttendanceRecord.student).lazyload("*"),
                selectinload(AttendanceRecord.school_class).lazyload("*"),
                selectinload(AttendanceRecord.recorded_by_user).lazyload("*"),
            )
        )

        # Teachers: own classes; for one named student, also that student's
        # earlier classes if they teach them now. Parents: own children.
        query = scope_to_viewer(
            query, student_col=AttendanceRecord.student_id,
            class_col=None if student_id else AttendanceRecord.class_id,
        )

        # Apply filters
        if class_id:
            query = query.where(AttendanceRecord.class_id == class_id)
        if student_id:
            query = query.where(AttendanceRecord.student_id == student_id)
        if date_from:
            query = query.where(AttendanceRecord.date >= date_from)
        if date_to:
            query = query.where(AttendanceRecord.date <= date_to)
        if status:
            query = query.where(AttendanceRecord.status == status.value)

        # Get total count
        count_query = select(func.count()).select_from(query.subquery())
        total = (await db.execute(count_query)).scalar() or 0

        # Apply pagination and ordering
        query = query.order_by(AttendanceRecord.date.desc(), AttendanceRecord.created_at.desc())
        query = query.offset((page - 1) * page_size).limit(page_size)

        result = await db.execute(query)
        records = list(result.scalars().unique().all())

        return records, total

    async def get_attendance_record(
        self,
        db: AsyncSession,
        record_id: uuid.UUID,
    ) -> AttendanceRecord:
        """Get a single attendance record by ID."""
        tenant_id = get_tenant_id()

        query = (
            select(AttendanceRecord)
            .where(
                AttendanceRecord.id == record_id,
                AttendanceRecord.tenant_id == tenant_id,
            )
            .options(
                selectinload(AttendanceRecord.student),
                selectinload(AttendanceRecord.school_class),
                selectinload(AttendanceRecord.recorded_by_user),
            )
        )
        query = scope_to_viewer(
            query, student_col=AttendanceRecord.student_id, class_col=AttendanceRecord.class_id,
        )

        result = await db.execute(query)
        record = result.scalar_one_or_none()

        if not record:
            raise NotFoundException("Attendance record")

        return record

    async def create_attendance_record(
        self,
        db: AsyncSession,
        data: AttendanceRecordCreate,
    ) -> AttendanceRecord:
        """Create a single attendance record."""
        tenant_id = get_tenant_id()
        get_current_user_id()

        # Verify student exists and belongs to tenant
        student = await self._get_student(db, data.student_id)

        # Validate date: no future dates; weekends allowed only when
        # the student's effective residence is a boarder role (needs
        # the tenant's school_type to resolve).
        tenant = await db.get(Tenant, tenant_id)
        residence = student.effective_residence(
            tenant.school_type if tenant else None,
        )
        self._validate_attendance_date(data.date, residence=residence, today=tenant_today(tenant))

        # Verify class exists
        await self._get_class(db, data.class_id)

        # Check for existing record
        existing = await self._get_existing_record(db, data.student_id, data.date)
        if existing:
            raise ConflictException("Attendance record already exists for this student on this date")

        # Applied through the attendance engine (events + outbox), like
        # every other way of taking attendance.
        from app.services.attendance_events_service import AttendanceCommand

        now = tenant_dates.now_utc()
        commands = [AttendanceCommand(
            event_id=uuid.uuid4(), student_id=data.student_id, class_id=data.class_id,
            attendance_date=data.date, action="MARK", status=data.status.value,
            occurred_at=_aware(data.check_in_time) or now, note=data.notes,
        )]
        if data.check_out_time is not None:
            commands.append(AttendanceCommand(
                event_id=uuid.uuid4(), student_id=data.student_id, class_id=data.class_id,
                attendance_date=data.date, action="CHECK_OUT",
                occurred_at=_aware(data.check_out_time),
            ))
        results = await self._apply_events(db, commands)
        self._raise_for(results[0])
        record = await self._get_existing_record(db, data.student_id, data.date)
        await db.refresh(record)
        return record

    async def _apply_events(self, db: AsyncSession, commands) -> list:
        from app.services.attendance_events_service import get_attendance_events_service

        outcome = await get_attendance_events_service().process(db, commands, device_id="api")
        return outcome.results

    @staticmethod
    def _raise_for(result) -> None:
        """Older single-record endpoints answer with HTTP errors."""
        from app.services.attendance_events_service import SyncStatus

        if result.status == SyncStatus.REJECTED:
            if result.reason in ("Student not found",):
                raise NotFoundException("Student")
            if result.reason == "Class not found":
                raise NotFoundException("Class")
            raise ValidationException(result.reason or "Invalid attendance")
        if result.status == SyncStatus.CONFLICT:
            raise ConflictException(result.reason or "Attendance conflict")
        if result.status == SyncStatus.RETRY:
            raise ConflictException("Attendance is busy, please try again")

    async def update_attendance_record(
        self,
        db: AsyncSession,
        record_id: uuid.UUID,
        data: AttendanceRecordUpdate,
    ) -> AttendanceRecord:
        """Update an attendance record."""
        record = await self.get_attendance_record(db, record_id)
        from app.services.attendance_events_service import AttendanceCommand

        # Status, notes and check-out go through the attendance engine
        # (audit events + outbox notifications). A corrected check-in time
        # is a plain edit, logged below.
        update_data = data.model_dump(exclude_unset=True)
        now = tenant_dates.now_utc()
        base = dict(student_id=record.student_id, class_id=record.class_id,
                    attendance_date=record.date)
        commands = []
        if update_data.get("status"):
            commands.append(AttendanceCommand(event_id=uuid.uuid4(), action="MARK",
                                              status=update_data["status"].value,
                                              occurred_at=now, **base))
        if "notes" in update_data:
            commands.append(AttendanceCommand(event_id=uuid.uuid4(), action="NOTE",
                                              note=update_data["notes"] or "",
                                              occurred_at=now, **base))
        if update_data.get("check_out_time"):
            commands.append(AttendanceCommand(event_id=uuid.uuid4(), action="CHECK_OUT",
                                              occurred_at=_aware(update_data["check_out_time"]),
                                              **base))
        if commands:
            for result in await self._apply_events(db, commands):
                self._raise_for(result)
        if "check_in_time" in update_data:
            logger.info("attendance %s: check-in time edited by %s", record.id, get_current_user_id())
            record.check_in_time = update_data["check_in_time"]
        await db.flush()
        await db.refresh(record)
        return record

    def _validate_attendance_date(
        self,
        target_date: date,
        *,
        residence: str = "DAY",
        today: date | None = None,
    ) -> None:
        """Reject future dates. Reject weekends unless the student
        is a boarder.

        ``residence`` is the student's effective residence after
        resolving tenant.school_type (see
        ``Student.effective_residence``):

        - DAY: Mon-Fri only. Sat and Sun are rejected.
        - FULL_BOARDER: 7 days a week — boarders live on-site and
          need weekend attendance (and EXEAT for sanctioned leave).
        - WEEKLY_BOARDER: Mon-Fri + Sun (boarders return Sun
          evening); Sat is rejected because they're off-site.

        Previously every tenant rejected weekends unconditionally,
        which broke boarding schools from day one. 2026-10-12.
        """
        if target_date > (today or date.today()):
            raise ValidationException("Cannot record attendance for a future date")

        weekday = target_date.weekday()  # Mon=0 … Sun=6
        if weekday < 5:  # Mon-Fri — always allowed.
            return

        res = (residence or "DAY").upper()
        if res == "FULL_BOARDER":
            return  # Any day is fine for a full boarder.
        if res == "WEEKLY_BOARDER" and weekday == 6:  # Sun
            return
        # DAY (default), or WEEKLY_BOARDER on a Saturday → reject.
        day_name = "Saturday" if weekday == 5 else "Sunday"
        raise ValidationException(
            f"Cannot record attendance for a day scholar on {day_name}. "
            "Only full boarders may be marked on weekends; weekly boarders "
            "may be marked on Sunday."
        )

    async def record_bulk_attendance(
        self,
        db: AsyncSession,
        data: BulkAttendanceCreate,
        *,
        idempotency_key: str | None = None,
    ) -> BulkAttendanceResponse:
        """Record attendance for multiple students at once.

        Each row becomes a MARK event in the attendance engine, so a re-save
        that changes nothing is a no-op (no repeat alerts to parents) and
        notifications go through the outbox. With ``idempotency_key`` the
        event ids are derived from it, so a retried request is recognised.
        """
        from app.services.attendance_events_service import AttendanceCommand, SyncStatus

        # Future-date and class checks fail the whole request, as before.
        tenant = await db.get(Tenant, get_tenant_id())
        if data.date > tenant_today(tenant):
            raise ValidationException("Cannot record attendance for a future date")
        await self._get_class(db, data.class_id)

        now = tenant_dates.now_utc()
        commands = []
        for row in data.records:
            event_id = (
                uuid.uuid5(_BULK_NAMESPACE, f"{get_tenant_id()}:{idempotency_key}:{row.student_id}")
                if idempotency_key else uuid.uuid4()
            )
            commands.append(AttendanceCommand(
                event_id=event_id, student_id=row.student_id, class_id=data.class_id,
                attendance_date=data.date, action="MARK", status=row.status.value,
                occurred_at=now, note=row.notes, server_time=True,
            ))
        results = await self._apply_events(db, commands)

        ok = {SyncStatus.ACCEPTED, SyncStatus.ALREADY_PROCESSED, SyncStatus.DUPLICATE}
        errors = [
            {"student_id": str(cmd.student_id), "error": res.reason or res.status.value}
            for cmd, res in zip(commands, results) if res.status not in ok
        ]
        return BulkAttendanceResponse(
            success_count=len(results) - len(errors),
            error_count=len(errors),
            errors=errors,
        )

    async def get_class_attendance_for_date(
        self,
        db: AsyncSession,
        class_id: uuid.UUID,
        target_date: date,
    ) -> dict:
        """Get attendance data for a class on a specific date."""
        tenant_id = get_tenant_id()

        # Get the class (only its name is read here)
        school_class = await self._get_class(db, class_id, light=True)

        # The class as it was on that date: after a year-end rollover the
        # current class list is a different group of students.
        from app.services.year_end_service import roster_ids

        past_ids = await roster_ids(db, class_id, on=target_date)
        roster = (
            [Student.class_id == class_id, Student.is_active.is_(True)]
            if past_ids is None else [Student.id.in_(past_ids)]
        )
        students_query = (
            select(Student)
            .where(
                Student.tenant_id == tenant_id,
                *roster,
                Student.deleted_at.is_(None),
            )
            .order_by(Student.first_name, Student.last_name)
            # Only student columns are read; skip the eager graph.
            .options(lazyload("*"))
        )
        students_result = await db.execute(students_query)
        students = list(students_result.scalars().all())

        # Get existing attendance records for this date
        records_query = (
            select(AttendanceRecord)
            .where(
                AttendanceRecord.tenant_id == tenant_id,
                AttendanceRecord.class_id == class_id,
                AttendanceRecord.date == target_date,
            )
            .options(lazyload("*"))
        )
        records_result = await db.execute(records_query)
        existing_records = {r.student_id: r for r in records_result.scalars().all()}

        # Parents' absence reports overlay the register (P-ATT-03, lazy:
        # unmarked reported days have no row until the teacher saves).
        overlays = await get_absence_service().register_overlays(
            db, [s.id for s in students], existing_records, target_date,
        )

        # Build student list with attendance status
        student_data = []
        present_count = 0
        absent_count = 0
        late_count = 0
        excused_count = 0

        for student in students:
            record = existing_records.get(student.id)
            status = record.status if record else None
            check_in_time = record.check_in_time if record else None
            check_out_time = record.check_out_time if record else None
            notes = record.notes if record else None
            overlay = overlays.get(student.id)

            student_data.append({
                "student_id": str(student.id),
                "student_name": f"{student.first_name} {student.last_name}",
                "photo_path": student.photo_path,
                "status": status,
                "check_in_time": check_in_time.isoformat() if check_in_time else None,
                "check_out_time": check_out_time.isoformat() if check_out_time else None,
                "notes": notes,
                "record_id": str(record.id) if record else None,
                # Added 2026-10-09 for the parent-reported badge in the
                # teacher attendance view. Only the EXCUSED+PARENT_REPORTED
                # combination carries extra meaning for staff; everything
                # else is left to the plain status buttons.
                "source": record.source if record else None,
                # P-ATT-03: the parent's report for this day (staff only),
                # and the status the register pre-selects for an unmarked
                # reported day. The teacher's save is the decision.
                "absence_report": overlay,
                "suggested_status": (
                    AttendanceStatus.EXCUSED.value if overlay and record is None else None
                ),
            })

            if status == AttendanceStatus.PRESENT.value:
                present_count += 1
            elif status == AttendanceStatus.ABSENT.value:
                absent_count += 1
            elif status == AttendanceStatus.LATE.value:
                late_count += 1
            elif status == AttendanceStatus.EXCUSED.value:
                excused_count += 1

        total_students = len(students)
        attendance_rate = (present_count + late_count) / total_students * 100 if total_students > 0 else 0

        return {
            "class_id": str(class_id),
            "class_name": school_class.name,
            "date": target_date.isoformat(),
            "students": student_data,
            "reported_pending_count": sum(1 for o in overlays.values() if o.get("pending")),
            "stats": {
                "total_students": total_students,
                "present_count": present_count,
                "absent_count": absent_count,
                "late_count": late_count,
                "excused_count": excused_count,
                "attendance_rate": round(attendance_rate, 1),
            },
        }

    async def get_student_attendance_history(
        self,
        db: AsyncSession,
        student_id: uuid.UUID,
        date_from: date | None = None,
        date_to: date | None = None,
        page: int = 1,
        page_size: int = 30,
    ) -> tuple[list[AttendanceRecord], int, StudentAttendanceSummary]:
        """Get attendance history for a specific student."""
        tenant_id = get_tenant_id()

        # Verify student exists (only the name is read below)
        student = await self._get_student(db, student_id, light=True)

        # Default to last 30 days if no date range specified
        if not date_from:
            date_from = date.today() - timedelta(days=30)
        if not date_to:
            date_to = date.today()

        # Get records
        records, total = await self.get_attendance_records(
            db,
            student_id=student_id,
            date_from=date_from,
            date_to=date_to,
            page=page,
            page_size=page_size,
        )

        # Calculate summary stats
        stats_query = (
            select(
                func.count().label("total"),
                func.count().filter(AttendanceRecord.status == AttendanceStatus.PRESENT.value).label("present"),
                func.count().filter(AttendanceRecord.status == AttendanceStatus.ABSENT.value).label("absent"),
                func.count().filter(AttendanceRecord.status == AttendanceStatus.LATE.value).label("late"),
                func.count().filter(AttendanceRecord.status == AttendanceStatus.EXCUSED.value).label("excused"),
            )
            .where(
                AttendanceRecord.tenant_id == tenant_id,
                AttendanceRecord.student_id == student_id,
                AttendanceRecord.date >= date_from,
                AttendanceRecord.date <= date_to,
            )
        )
        stats_result = await db.execute(stats_query)
        stats = stats_result.one()

        total_days = stats.total or 0
        present_days = stats.present or 0
        absent_days = stats.absent or 0
        late_days = stats.late or 0
        excused_days = stats.excused or 0

        summary = StudentAttendanceSummary(
            student_id=student_id,
            student_name=f"{student.first_name} {student.last_name}",
            total_days=total_days,
            present_days=present_days,
            absent_days=absent_days,
            late_days=late_days,
            excused_days=excused_days,
            attendance_rate=attendance_rate(present_days, late_days, total_days),
        )

        return records, total, summary

    async def get_attendance_stats(
        self,
        db: AsyncSession,
        class_id: uuid.UUID | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
    ) -> AttendanceStatsResponse:
        """Get overall attendance statistics."""
        tenant_id = get_tenant_id()

        # Default to current month if no date range
        if not date_from:
            today = date.today()
            date_from = today.replace(day=1)
        if not date_to:
            date_to = date.today()

        query = select(
            func.count(func.distinct(AttendanceRecord.student_id)).label("total_students"),
            func.count().filter(AttendanceRecord.status == AttendanceStatus.PRESENT.value).label("present"),
            func.count().filter(AttendanceRecord.status == AttendanceStatus.ABSENT.value).label("absent"),
            func.count().filter(AttendanceRecord.status == AttendanceStatus.LATE.value).label("late"),
            func.count().filter(AttendanceRecord.status == AttendanceStatus.EXCUSED.value).label("excused"),
        ).where(
            AttendanceRecord.tenant_id == tenant_id,
            AttendanceRecord.date >= date_from,
            AttendanceRecord.date <= date_to,
        )
        query = scope_to_viewer(
            query, student_col=AttendanceRecord.student_id, class_col=AttendanceRecord.class_id,
        )

        if class_id:
            query = query.where(AttendanceRecord.class_id == class_id)

        result = await db.execute(query)
        stats = result.one()

        total_records = (stats.present or 0) + (stats.absent or 0) + (stats.late or 0) + (stats.excused or 0)
        present_count = (stats.present or 0) + (stats.late or 0)
        attendance_rate = present_count / total_records * 100 if total_records > 0 else 0

        return AttendanceStatsResponse(
            total_students=stats.total_students or 0,
            present_count=stats.present or 0,
            absent_count=stats.absent or 0,
            late_count=stats.late or 0,
            excused_count=stats.excused or 0,
            attendance_rate=round(attendance_rate, 1),
        )

    async def report_absence_by_parent(
        self,
        db: AsyncSession,
        student_id: uuid.UUID,
        absence_date: date | None,
        reason: str,
    ) -> dict:
        """Single-day report (the old ``/report-absence`` call). Files a
        one-day absence report through ``AbsenceService`` — no register row
        is written; the teacher's register decides (P-ATT-03)."""
        from app.services.absence_service import get_absence_service as _svc

        if absence_date is None:
            absence_date = tenant_today(await db.get(Tenant, get_tenant_id()))
        text = (reason or "").strip()
        lowered = text.lower()
        code = "OTHER"
        for key, value in (("sick", "SICK"), ("ill", "SICK"), ("medic", "MEDICAL"),
                           ("doctor", "MEDICAL"), ("dentist", "MEDICAL"),
                           ("family", "FAMILY"), ("travel", "TRAVEL")):
            if key in lowered:
                code = value
                break
        return await _svc().create_report(
            db, student_id=student_id, start_date=absence_date, end_date=absence_date,
            reason_code=code, note=text or None,
        )

    async def _get_student(
        self, db: AsyncSession, student_id: uuid.UUID, *, light: bool = False,
    ) -> Student:
        """Get and verify a student exists (``light``: own columns only)."""
        tenant_id = get_tenant_id()

        query = select(Student).where(
            Student.id == student_id,
            Student.tenant_id == tenant_id,
            Student.deleted_at.is_(None),
        )
        if light:
            query = query.options(lazyload("*"))
        query = scope_to_viewer(query, student_col=Student.id, class_col=Student.class_id)
        result = await db.execute(query)
        student = result.scalar_one_or_none()

        if not student:
            raise NotFoundException("Student")

        return student

    async def _get_class(
        self, db: AsyncSession, class_id: uuid.UUID, *, light: bool = False,
    ) -> SchoolClass:
        """Get and verify a class exists.

        ``light`` skips the class's eager relationships (teachers, grade
        level, ...) for callers that only read its columns.
        """
        tenant_id = get_tenant_id()

        query = select(SchoolClass).where(
            SchoolClass.id == class_id,
            SchoolClass.tenant_id == tenant_id,
            SchoolClass.deleted_at.is_(None),
        )
        if get_current_user_role() == Role.TEACHER.value:
            query = query.where(SchoolClass.id.in_(teacher_class_ids(get_current_user_id())))
        if light:
            query = query.options(lazyload("*"))
        result = await db.execute(query)
        school_class = result.scalar_one_or_none()

        if not school_class:
            raise NotFoundException("Class")

        return school_class

    async def _get_existing_record(
        self,
        db: AsyncSession,
        student_id: uuid.UUID,
        target_date: date,
    ) -> AttendanceRecord | None:
        """Check if attendance record already exists."""
        tenant_id = get_tenant_id()

        query = select(AttendanceRecord).where(
            AttendanceRecord.tenant_id == tenant_id,
            AttendanceRecord.student_id == student_id,
            AttendanceRecord.date == target_date,
        )
        result = await db.execute(query)
        return result.scalar_one_or_none()


def get_attendance_service() -> AttendanceService:
    """Get attendance service instance."""
    return AttendanceService()
