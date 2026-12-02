"""Attendance API endpoints."""

import uuid
from datetime import date, datetime, timezone

from fastapi import APIRouter, Depends, Header, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.attendance import AttendanceStatus
from app.models.user import Role
from app.schemas.attendance import (
    AttendanceRecordCreate,
    AttendanceRecordResponse,
    AttendanceRecordUpdate,
    AttendanceStatsResponse,
    BulkAttendanceCreate,
    BulkAttendanceResponse,
    ClassAttendanceForDate,
    AbsenceReportCreate,
    AttendanceSyncRequest,
    AttendanceSyncResponse,
    ParentAbsenceReport,
    StudentAttendanceSummary,
)
from app.schemas.common import APIResponse, PaginationMeta
from app.services.absence_service import get_absence_service
from app.services.attendance_events_service import AttendanceCommand, get_attendance_events_service
from app.services.attendance_service import get_attendance_service
from app.services.notification_outbox_service import kick_pending
from app.utils.permissions import require_role
from app.utils.tenant_context import get_current_user_role


router = APIRouter()


def _build_attendance_response(record) -> AttendanceRecordResponse:
    """Build attendance record response with related data.

    The register note is staff-only (Q-N05): parents never receive it.
    """
    hide_notes = get_current_user_role() == Role.PARENT.value
    return AttendanceRecordResponse(
        id=record.id,
        tenant_id=record.tenant_id,
        student_id=record.student_id,
        class_id=record.class_id,
        date=record.date,
        status=record.status,
        check_in_time=record.check_in_time,
        check_out_time=record.check_out_time,
        recorded_by=record.recorded_by,
        notes=None if hide_notes else record.notes,
        created_at=record.created_at,
        updated_at=record.updated_at,
        student_name=f"{record.student.first_name} {record.student.last_name}" if record.student else None,
        class_name=record.school_class.name if record.school_class else None,
        recorded_by_name=f"{record.recorded_by_user.first_name} {record.recorded_by_user.last_name}" if record.recorded_by_user else None,
    )


@router.get("", response_model=APIResponse[list[AttendanceRecordResponse]])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER)
async def list_attendance(
    class_id: uuid.UUID | None = Query(None, description="Filter by class ID"),
    student_id: uuid.UUID | None = Query(None, description="Filter by student ID"),
    date_from: date | None = Query(None, description="Filter from date"),
    date_to: date | None = Query(None, description="Filter to date"),
    status: AttendanceStatus | None = Query(None, description="Filter by status"),
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page"),
    db: AsyncSession = Depends(get_db),
):
    """List attendance records with optional filters.

    Teachers only see attendance for their assigned classes.
    """
    service = get_attendance_service()
    records, total = await service.get_attendance_records(
        db,
        class_id=class_id,
        student_id=student_id,
        date_from=date_from,
        date_to=date_to,
        status=status,
        page=page,
        page_size=page_size,
    )

    total_pages = (total + page_size - 1) // page_size

    return APIResponse(
        data=[_build_attendance_response(r) for r in records],
        pagination=PaginationMeta(
            page=page,
            page_size=page_size,
            total_items=total,
            total_pages=total_pages,
            has_next=page < total_pages,
            has_prev=page > 1,
        ),
    )


@router.post("", response_model=APIResponse[AttendanceRecordResponse])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER)
async def create_attendance(
    data: AttendanceRecordCreate,
    db: AsyncSession = Depends(get_db),
):
    """Record attendance for a single student."""
    service = get_attendance_service()
    record = await service.create_attendance_record(db, data)
    await db.commit()
    await kick_pending(db)

    # Refresh to load relationships
    await db.refresh(record)

    return APIResponse(
        data=_build_attendance_response(record),
        message="Attendance recorded successfully",
    )


@router.post("/bulk", response_model=APIResponse[BulkAttendanceResponse])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER)
async def bulk_attendance(
    data: BulkAttendanceCreate,
    db: AsyncSession = Depends(get_db),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=100),
):
    """Record attendance for multiple students at once (whole-register save).

    Kept for older clients; the register now syncs through
    ``POST /events/sync``. Each row becomes a MARK event in the same
    engine. With an ``Idempotency-Key`` header a retried request is
    recognised per child (ALREADY_PROCESSED) and the same key with other
    data is reported as an error for that child.
    """
    service = get_attendance_service()
    result = await service.record_bulk_attendance(db, data, idempotency_key=idempotency_key)
    await db.commit()
    await kick_pending(db)

    return APIResponse(
        data=result,
        message=f"Attendance recorded: {result.success_count} successful, {result.error_count} errors",
    )


@router.post("/events/sync", response_model=APIResponse[AttendanceSyncResponse])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER)
async def sync_attendance_events(
    data: AttendanceSyncRequest,
    db: AsyncSession = Depends(get_db),
):
    """Apply a batch of attendance events from a device (offline-first sync).

    Every event gets its own result; one bad event never fails the batch.
    The device removes an event from its queue for every status except
    RETRY, and shows CONFLICT / REJECTED to the teacher:

    * ACCEPTED: applied.
    * ALREADY_PROCESSED: this event id was processed before (a retry);
      the original outcome is in ``reason``.
    * DUPLICATE: the day already says this (e.g. another device).
    * CONFLICT: not applied: a newer change is on the register, the
      transition is impossible, or the event id was reused with other data.
    * REJECTED: not applied: unknown child / class, not your class,
      invalid date or time.
    * RETRY: a server-side problem with this event; send it again.

    ``record`` is the child's day as the server now has it. Parent
    notifications for accepted events are queued in the same transaction
    and sent after commit.
    """
    commands = [
        AttendanceCommand(
            event_id=e.event_id, student_id=e.student_id, class_id=e.class_id,
            attendance_date=e.attendance_date, action=e.action.upper(),
            status=e.status.upper() if e.status else None, occurred_at=e.occurred_at,
            source=e.source.upper(), offline=e.offline, note=e.note,
        )
        for e in data.events
    ]
    outcome = await get_attendance_events_service().process(db, commands, device_id=data.device_id)
    await db.commit()
    await kick_pending(db)
    return APIResponse(data=AttendanceSyncResponse(
        results=[r.as_dict() for r in outcome.results],
        server_time=datetime.now(timezone.utc),
    ))


@router.get("/class/{class_id}/date/{target_date}", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER)
async def get_class_attendance_for_date(
    class_id: uuid.UUID,
    target_date: date,
    db: AsyncSession = Depends(get_db),
):
    """Get attendance data for a class on a specific date.

    Returns all students in the class with their attendance status for the day.
    This is used to populate the daily attendance form.
    """
    service = get_attendance_service()
    data = await service.get_class_attendance_for_date(db, class_id, target_date)

    return APIResponse(data=data)


@router.get("/student/{student_id}", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER, Role.PARENT)
async def get_student_attendance(
    student_id: uuid.UUID,
    date_from: date | None = Query(None, description="Filter from date"),
    date_to: date | None = Query(None, description="Filter to date"),
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(30, ge=1, le=100, description="Items per page"),
    db: AsyncSession = Depends(get_db),
):
    """Get attendance history for a specific student.

    Parents can only view their own children's attendance.
    """
    # Access is enforced in the service: get_student_attendance_history
    # loads the student through scope_to_viewer (parent: own children only,
    # teacher: own classes), so anyone else gets a 404. Covered by
    # tests/test_api/test_attendance_student_scope.py.

    service = get_attendance_service()
    records, total, summary = await service.get_student_attendance_history(
        db,
        student_id=student_id,
        date_from=date_from,
        date_to=date_to,
        page=page,
        page_size=page_size,
    )

    total_pages = (total + page_size - 1) // page_size

    return APIResponse(
        data={
            "records": [_build_attendance_response(r) for r in records],
            "summary": summary.model_dump(),
        },
        pagination=PaginationMeta(
            page=page,
            page_size=page_size,
            total_items=total,
            total_pages=total_pages,
            has_next=page < total_pages,
            has_prev=page > 1,
        ),
    )


@router.get("/stats", response_model=APIResponse[AttendanceStatsResponse])
@require_role(Role.SCHOOL_ADMIN)
async def get_attendance_stats(
    class_id: uuid.UUID | None = Query(None, description="Filter by class ID"),
    date_from: date | None = Query(None, description="Filter from date"),
    date_to: date | None = Query(None, description="Filter to date"),
    db: AsyncSession = Depends(get_db),
):
    """Get attendance statistics.

    Provides aggregate attendance data for reporting.
    """
    service = get_attendance_service()
    stats = await service.get_attendance_stats(
        db,
        class_id=class_id,
        date_from=date_from,
        date_to=date_to,
    )

    return APIResponse(data=stats)


@router.post("/report-absence", response_model=APIResponse[dict])
@require_role(Role.PARENT)
async def report_absence(
    data: ParentAbsenceReport,
    db: AsyncSession = Depends(get_db),
):
    """Single-day absence report (kept for older clients).

    Files a one-day absence report — see ``POST /absence-reports``.
    """
    service = get_attendance_service()
    result = await service.report_absence_by_parent(
        db,
        student_id=data.student_id,
        absence_date=data.date,
        reason=data.reason,
    )
    await db.commit()
    return APIResponse(data=result, message=result["receipt"])


@router.post("/absence-reports", response_model=APIResponse[dict])
@require_role(Role.PARENT)
async def create_absence_report(
    data: AbsenceReportCreate,
    db: AsyncSession = Depends(get_db),
):
    """Report a child away for one or more school days (P-ATT-03).

    Nothing is written to the register for unmarked days; the report
    shows on the teacher's register with Excused pre-selected and the
    teacher's save decides. Notifies the class teachers and the office,
    and sends the parent a receipt.
    """
    result = await get_absence_service().create_report(
        db,
        student_id=data.student_id,
        start_date=data.start_date,
        end_date=data.end_date,
        reason_code=data.reason_code.value,
        note=data.note,
    )
    await db.commit()
    return APIResponse(data=result, message=result["receipt"])


@router.post("/absence-reports/{report_id}/withdraw", response_model=APIResponse[dict])
@require_role(Role.PARENT)
async def withdraw_absence_report(
    report_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Withdraw your own report. Days already on the register stay."""
    result = await get_absence_service().withdraw_report(db, report_id)
    await db.commit()
    return APIResponse(data=result, message="Absence report withdrawn")


@router.get("/absence-reports", response_model=APIResponse[list[dict]])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER, Role.PARENT)
async def list_absence_reports(
    student_id: uuid.UUID = Query(..., description="The child"),
    db: AsyncSession = Depends(get_db),
):
    """Absence reports about one child (parents: own children; teachers:
    pupils of their own classes; admins: all)."""
    data = await get_absence_service().list_reports(db, student_id)
    return APIResponse(data=data)


@router.get("/{record_id}", response_model=APIResponse[AttendanceRecordResponse])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER)
async def get_attendance_record(
    record_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Get a single attendance record by ID."""
    service = get_attendance_service()
    record = await service.get_attendance_record(db, record_id)

    return APIResponse(data=_build_attendance_response(record))


@router.put("/{record_id}", response_model=APIResponse[AttendanceRecordResponse])
@require_role(Role.SCHOOL_ADMIN, Role.TEACHER)
async def update_attendance(
    record_id: uuid.UUID,
    data: AttendanceRecordUpdate,
    db: AsyncSession = Depends(get_db),
):
    """Update an attendance record.

    Can be used to update status, check-out time, or notes.
    """
    service = get_attendance_service()
    record = await service.update_attendance_record(db, record_id, data)
    await db.commit()
    await kick_pending(db)

    # Refresh to load relationships
    await db.refresh(record)

    return APIResponse(
        data=_build_attendance_response(record),
        message="Attendance updated successfully",
    )
