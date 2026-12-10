"""Parent-reported absences over a range of days (P-ATT-03).

Owner rulings:

* Q-A1 — a report is not a decision. The teacher's register shows the
  parent's report with Excused pre-selected; the teacher's save decides.
  Until then the parent sees "Reported", never "Excused".
* Q-A2 — parents may report up to ``LOOKBACK_SCHOOL_DAYS`` school days
  back. On a day the school already marked Absent (or Excused) the
  parent's reason is attached; Present / Late days are never touched.
* Q-A3 — at most ``MAX_SCHOOL_DAYS`` school days per report; longer
  absences go to the school office.
* Q-A5 — lazy: no register rows are written for unmarked days. ACTIVE
  reports overlay the register when that day's register is taken.
* N-12 — every "today" here is the tenant-local date.

School days: Monday–Friday, inside a term of the jurisdiction calendar
(``calendar_service``) and not on one of its holidays. Without a
jurisdiction calendar for that year the tenant's own
``settings.academic_terms`` are used; without either, every weekday
counts.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Iterable

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import lazyload

from app.exceptions import (
    ConflictException,
    ForbiddenException,
    NotFoundException,
    ValidationException,
)
from app.models import AttendanceRecord, Student, Tenant, User
from app.models.absence_report import (
    AbsenceReport,
    AbsenceReportStatus,
    reason_label,
)
from app.models.attendance import AttendanceSource, AttendanceStatus
from app.models.student import ParentStudent
from app.models.user import Role
from app.utils.access_scope import teacher_class_ids
from app.utils.tenant_context import get_current_user_id, get_current_user_role, get_tenant_id
from app.utils.tenant_dates import tenant_today, tenant_tz

logger = logging.getLogger(__name__)

MAX_SCHOOL_DAYS = 15
LOOKBACK_SCHOOL_DAYS = 5
# Reports further ahead than this are almost certainly a typo.
MAX_DAYS_AHEAD = 180
OFFICE_COMPOSE_URL = "/messages/compose?to=school&topic=ABSENCE"

# Statuses the parent's reason may be attached to (the school marked the
# child away). Anything else is the school's word and stays untouched.
_REASON_ATTACHABLE = {AttendanceStatus.ABSENT.value, AttendanceStatus.EXCUSED.value}


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------

def fmt_day(d: date, *, month: bool = True) -> str:
    """"Mon 23 Nov" (or "Mon 23")."""
    return f"{d:%a} {d.day} {d:%b}" if month else f"{d:%a} {d.day}"


def fmt_range(start: date, end: date) -> str:
    """"Mon 23 – Wed 25 Nov", "Mon 30 Nov – Tue 1 Dec" or "Mon 23 Nov"."""
    if start == end:
        return fmt_day(start)
    if (start.year, start.month) == (end.year, end.month):
        return f"{fmt_day(start, month=False)} – {fmt_day(end)}"
    return f"{fmt_day(start)} – {fmt_day(end)}"


# ---------------------------------------------------------------------------
# School days
# ---------------------------------------------------------------------------

@dataclass
class SchoolCalendar:
    """Which dates are school days for one tenant."""

    calendars: dict = field(default_factory=dict)   # year -> calendar_service.Calendar | None
    tenant_terms: list = field(default_factory=list)  # [(start, end)]

    def why_not(self, d: date) -> str | None:
        """None for a school day, else "weekend" or "holiday"."""
        if d.weekday() >= 5:
            return "weekend"
        cal = self.calendars.get(d.year)
        if cal is not None:
            if any(h.start <= d <= h.end for h in cal.holidays):
                return "holiday"
            return None if cal.term_for(d) is not None else "holiday"
        terms = [t for t in self.tenant_terms if t[0].year == d.year or t[1].year == d.year]
        if terms and not any(s <= d <= e for s, e in terms):
            return "holiday"
        return None

    def is_school_day(self, d: date) -> bool:
        return self.why_not(d) is None

    def school_days(self, start: date, end: date) -> list[date]:
        out, d = [], start
        while d <= end:
            if self.is_school_day(d):
                out.append(d)
            d += timedelta(days=1)
        return out

    def school_days_back(self, today: date, n: int) -> date:
        """The n-th school day before ``today`` (``today`` itself if none
        are found within ~2 months)."""
        d, found = today, 0
        for _ in range(62):
            d -= timedelta(days=1)
            if self.is_school_day(d):
                found += 1
                if found >= n:
                    return d
        return d if found else today


async def load_school_calendar(db: AsyncSession, tenant: Tenant | None, years: Iterable[int]) -> SchoolCalendar:
    """One read per year of the jurisdiction calendar (tenant terms come
    from the already-loaded tenant)."""
    from app.services import calendar_service

    settings = (tenant.settings if tenant else None) or {}
    country = str(settings.get("country") or "ZA").upper()
    cals = {}
    for y in sorted(set(years)):
        try:
            cals[y] = await calendar_service.get_calendar(db, country, y)
        except Exception:
            logger.debug("absence: calendar lookup failed", exc_info=True)
            cals[y] = None
    terms = []
    for t in settings.get("academic_terms") or []:
        try:
            terms.append((date.fromisoformat(t["start"]), date.fromisoformat(t["end"])))
        except (KeyError, TypeError, ValueError):
            continue
    return SchoolCalendar(calendars=cals, tenant_terms=terms)


def _years(start: date, end: date) -> range:
    return range(start.year, end.year + 1)


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

def _validation(message: str, code: str, **extra) -> ValidationException:
    return ValidationException([{"field": "general", "message": message, "code": code, **extra}])


class AbsenceService:
    """Create, withdraw, list and overlay parent absence reports."""

    # ---- loading -----------------------------------------------------

    async def _tenant(self, db: AsyncSession) -> Tenant | None:
        return await db.get(Tenant, get_tenant_id())

    async def _parent_student(self, db: AsyncSession, student_id: uuid.UUID) -> Student:
        """The student, if the current parent is linked to it (404 when the
        child isn't in this tenant, 403 when it's another family's)."""
        tenant_id = get_tenant_id()
        student = (await db.execute(
            select(Student).options(lazyload("*")).where(
                Student.id == student_id,
                Student.tenant_id == tenant_id,
                Student.deleted_at.is_(None),
            )
        )).scalar_one_or_none()
        if student is None:
            raise NotFoundException("Student")
        linked = (await db.execute(select(ParentStudent.id).where(
            ParentStudent.parent_id == get_current_user_id(),
            ParentStudent.student_id == student_id,
        ))).first()
        if not linked:
            raise ForbiddenException("You can only report absence for your own children")
        return student

    async def _records_between(
        self, db: AsyncSession, student_id: uuid.UUID, start: date, end: date,
    ) -> dict[date, AttendanceRecord]:
        rows = (await db.execute(
            select(AttendanceRecord).options(lazyload("*")).where(
                AttendanceRecord.tenant_id == get_tenant_id(),
                AttendanceRecord.student_id == student_id,
                AttendanceRecord.date >= start,
                AttendanceRecord.date <= end,
            )
        )).scalars().all()
        return {r.date: r for r in rows}

    # ---- create -------------------------------------------------------

    async def create_report(
        self,
        db: AsyncSession,
        *,
        student_id: uuid.UUID,
        start_date: date,
        end_date: date | None,
        reason_code: str,
        note: str | None,
    ) -> dict:
        """File a report for the current parent. Returns the report, its
        school days, any days the school had already marked, and the
        receipt line."""
        tenant_id = get_tenant_id()
        parent_id = get_current_user_id()
        end_date = end_date or start_date
        note = (note or "").strip() or None

        student = await self._parent_student(db, student_id)
        if not student.is_active:
            raise ForbiddenException("This child has left the school")
        if not student.class_id:
            raise _validation("Your child isn't in a class yet, so there's no register to tell.", "no_class")
        if end_date < start_date:
            raise _validation("The last day can't be before the first day.", "bad_range")

        tenant = await self._tenant(db)
        today = tenant_today(tenant)
        if end_date > today + timedelta(days=MAX_DAYS_AHEAD):
            raise _validation("That's too far ahead. Please pick dates in the next few months.", "too_far")

        cal = await load_school_calendar(
            db, tenant, _years(min(start_date, today - timedelta(days=62)), end_date))
        earliest = cal.school_days_back(today, LOOKBACK_SCHOOL_DAYS)
        if start_date < earliest:
            raise _validation(
                f"You can report up to {LOOKBACK_SCHOOL_DAYS} school days back "
                f"(from {fmt_day(earliest)}). For anything earlier, please message the school office.",
                "too_old", earliest=earliest.isoformat(), contact_url=OFFICE_COMPOSE_URL,
            )

        days = cal.school_days(start_date, end_date)
        if not days:
            reasons = {cal.why_not(start_date + timedelta(days=i))
                       for i in range((end_date - start_date).days + 1)}
            if "holiday" in reasons:
                raise _validation("That's during the school holiday, so there's nothing to report.", "holiday")
            raise _validation("Those days are a weekend, so there's nothing to report.", "weekend")
        if len(days) > MAX_SCHOOL_DAYS:
            raise _validation(
                f"That's {len(days)} school days. For absences longer than {MAX_SCHOOL_DAYS} "
                "school days, please contact the school office.",
                "too_long", school_days=len(days), contact_url=OFFICE_COMPOSE_URL,
            )

        # Store the school days' span: Fri–Sun becomes Fri, Sat–Tue Mon–Tue.
        start_date, end_date = days[0], days[-1]

        # One ACTIVE report per child per day.
        clash = (await db.execute(
            select(AbsenceReport).where(
                AbsenceReport.tenant_id == tenant_id,
                AbsenceReport.student_id == student_id,
                AbsenceReport.status == AbsenceReportStatus.ACTIVE.value,
                AbsenceReport.deleted_at.is_(None),
                AbsenceReport.start_date <= end_date,
                AbsenceReport.end_date >= start_date,
            ).limit(1)
        )).scalar_one_or_none()
        if clash is not None:
            exc = ConflictException(
                f"You already reported {student.first_name} away "
                f"{fmt_range(clash.start_date, clash.end_date)}. Withdraw that report first "
                "if the dates have changed."
            )
            exc.errors = [{
                "field": "general", "message": exc.message, "code": "overlap",
                "report": {"id": str(clash.id), "start_date": clash.start_date.isoformat(),
                           "end_date": clash.end_date.isoformat(),
                           "reason_code": clash.reason_code},
            }]
            raise exc

        records = await self._records_between(db, student_id, start_date, end_date)
        untouched = [d for d in days if d in records
                     and records[d].status not in _REASON_ATTACHABLE]
        if len(untouched) == len(days):
            exc = ConflictException(
                f"The school already marked {student.first_name} "
                + ", ".join(f"{records[d].status.lower()} on {fmt_day(d)}" for d in days)
                + ". Message the teacher if that's wrong."
            )
            exc.errors = [{"field": "general", "message": exc.message, "code": "already_marked"}]
            raise exc

        report = AbsenceReport(
            id=uuid.uuid4(), tenant_id=tenant_id, student_id=student_id,
            reported_by=parent_id, start_date=start_date, end_date=end_date,
            reason_code=reason_code, note=note, status=AbsenceReportStatus.ACTIVE.value,
        )
        db.add(report)
        await db.flush()

        conflicts = []
        for d in days:
            rec = records.get(d)
            if rec is None:
                continue
            if rec.status in _REASON_ATTACHABLE:
                # Q-A2: add the parent's reason; the status stays the school's.
                rec.absence_report_id = report.id
                rec.parent_reason = report.reason_code
                conflicts.append({
                    "date": d.isoformat(), "status": rec.status, "reason_added": True,
                    "message": f"{fmt_day(d)} was already marked {rec.status.title()} by the "
                               "school; we've added your reason.",
                })
            else:
                conflicts.append({
                    "date": d.isoformat(), "status": rec.status, "reason_added": False,
                    "message": f"{fmt_day(d)} was already marked {rec.status.title()} by the "
                               "school, so it hasn't changed.",
                })
        await db.flush()

        receipt = await self._notify_filed(db, tenant, student, report, days)
        return {
            "report": self.serialize(report, viewer_id=parent_id, show_note=True,
                                     tz=tenant_tz(tenant), days=days, records=records),
            "school_days": [d.isoformat() for d in days],
            "conflicts": conflicts,
            "receipt": receipt,
        }

    # ---- withdraw -----------------------------------------------------

    async def withdraw_report(self, db: AsyncSession, report_id: uuid.UUID) -> dict:
        """Withdraw the current parent's own ACTIVE report. Days already on
        the register stay as the teacher saved them; every other day is
        dropped. Refused when every school day is already registered."""
        tenant_id = get_tenant_id()
        parent_id = get_current_user_id()
        report = (await db.execute(
            select(AbsenceReport).where(
                AbsenceReport.id == report_id,
                AbsenceReport.tenant_id == tenant_id,
                AbsenceReport.reported_by == parent_id,
                AbsenceReport.deleted_at.is_(None),
            )
        )).scalar_one_or_none()
        if report is None:
            raise NotFoundException("Absence report")
        if report.status != AbsenceReportStatus.ACTIVE.value:
            raise ConflictException("This report has already been withdrawn.")

        tenant = await self._tenant(db)
        cal = await load_school_calendar(db, tenant, _years(report.start_date, report.end_date))
        days = cal.school_days(report.start_date, report.end_date)
        records = await self._records_between(db, report.student_id, report.start_date, report.end_date)
        dropped = [d for d in days if d not in records]
        kept = [d for d in days if d in records]
        if not dropped:
            raise ConflictException(
                "Every day of this report is already on the register, so there's nothing to "
                "withdraw. Message the teacher if something needs correcting."
            )
        report.status = AbsenceReportStatus.WITHDRAWN.value
        report.withdrawn_at = datetime.now(timezone.utc)
        await db.flush()

        student = await db.get(Student, report.student_id)
        try:
            await self._notify_withdrawn(db, student, report, dropped)
        except Exception:
            logger.exception("absence: withdraw notification failed for report %s", report.id)
        return {
            "report": self.serialize(report, viewer_id=parent_id, show_note=True,
                                     tz=tenant_tz(tenant), days=days, records=records),
            "dropped": [d.isoformat() for d in dropped],
            "kept": [d.isoformat() for d in kept],
        }

    # ---- reads --------------------------------------------------------

    async def list_reports(self, db: AsyncSession, student_id: uuid.UUID) -> list[dict]:
        """Reports about one child, newest first. Parents: own children
        (the note only on reports they wrote — a co-parent sees the reason
        code). Teachers: pupils of classes they're class teacher of.
        Admins: the whole tenant."""
        tenant_id = get_tenant_id()
        role = get_current_user_role()
        user_id = get_current_user_id()
        student_q = select(Student).options(lazyload("*")).where(
            Student.id == student_id, Student.tenant_id == tenant_id, Student.deleted_at.is_(None))
        if role == Role.TEACHER.value:
            student_q = student_q.where(Student.class_id.in_(teacher_class_ids(user_id)))
        student = (await db.execute(student_q)).scalar_one_or_none()
        if student is None:
            raise NotFoundException("Student")
        if role == Role.PARENT.value:
            linked = (await db.execute(select(ParentStudent.id).where(
                ParentStudent.parent_id == user_id, ParentStudent.student_id == student_id,
            ))).first()
            if not linked:
                raise ForbiddenException("You can only see your own children's reports")
        reports = (await db.execute(
            select(AbsenceReport).where(
                AbsenceReport.tenant_id == tenant_id,
                AbsenceReport.student_id == student_id,
                AbsenceReport.deleted_at.is_(None),
            ).order_by(AbsenceReport.start_date.desc(), AbsenceReport.created_at.desc()).limit(100)
        )).scalars().all()
        tz = tenant_tz(await self._tenant(db))
        staff = role != Role.PARENT.value
        return [self.serialize(r, viewer_id=user_id, show_note=staff or r.reported_by == user_id, tz=tz)
                for r in reports]

    async def parent_page_reports(
        self, db: AsyncSession, tenant: Tenant | None, student_id: uuid.UUID,
        parent_id: uuid.UUID, today: date,
    ) -> list[dict]:
        """The "Reported by you" card on the parent attendance page: ACTIVE
        reports that haven't ended, plus anything from the last 14 days,
        each with its school days and what the register says so far."""
        reports = (await db.execute(
            select(AbsenceReport).where(
                AbsenceReport.tenant_id == get_tenant_id(),
                AbsenceReport.student_id == student_id,
                AbsenceReport.deleted_at.is_(None),
                or_(
                    AbsenceReport.end_date >= today - timedelta(days=14),
                    and_(AbsenceReport.status == AbsenceReportStatus.ACTIVE.value,
                         AbsenceReport.end_date >= today),
                ),
            ).order_by(AbsenceReport.start_date.desc()).limit(10)
        )).scalars().all()
        if not reports:
            return []
        lo = min(r.start_date for r in reports)
        hi = max(r.end_date for r in reports)
        cal = await load_school_calendar(db, tenant, _years(lo, hi))
        records = await self._records_between(db, student_id, lo, hi)
        tz = tenant_tz(tenant)
        out = []
        for r in reports:
            days = cal.school_days(r.start_date, r.end_date)
            item = self.serialize(r, viewer_id=parent_id, show_note=r.reported_by == parent_id,
                                  tz=tz, days=days, records=records)
            item["can_withdraw"] = (
                r.status == AbsenceReportStatus.ACTIVE.value
                and r.reported_by == parent_id
                and any(d not in records for d in days)
            )
            out.append(item)
        return out

    async def reported_days(
        self, db: AsyncSession, student_id: uuid.UUID, start: date, end: date,
    ) -> dict[date, str]:
        """{date: reason_code} for ACTIVE reports covering unregistered days
        in [start, end] — the parent's "Reported" days (weekends kept out)."""
        reports = (await db.execute(
            select(AbsenceReport.start_date, AbsenceReport.end_date, AbsenceReport.reason_code).where(
                AbsenceReport.tenant_id == get_tenant_id(),
                AbsenceReport.student_id == student_id,
                AbsenceReport.status == AbsenceReportStatus.ACTIVE.value,
                AbsenceReport.deleted_at.is_(None),
                AbsenceReport.start_date <= end,
                AbsenceReport.end_date >= start,
            )
        )).all()
        out: dict[date, str] = {}
        for s, e, code in reports:
            d = max(s, start)
            while d <= min(e, end):
                if d.weekday() < 5:
                    out[d] = code
                d += timedelta(days=1)
        return out

    # ---- register overlay ---------------------------------------------

    async def register_overlays(
        self,
        db: AsyncSession,
        student_ids: list[uuid.UUID],
        records: dict[uuid.UUID, AttendanceRecord],
        target_date: date,
    ) -> dict[uuid.UUID, dict]:
        """{student_id: overlay} for the teacher's register on ``target_date``.

        An overlay is shown for a pupil with an ACTIVE report covering the
        day and no register row yet (Excused pre-selected), or whose saved
        row came from a report and is still Absent/Excused. One query; the
        calendar (for "day n of m") is only read when there are overlays.
        """
        if not student_ids:
            return {}
        linked_ids = {r.absence_report_id for r in records.values() if r.absence_report_id}
        cond = and_(
            AbsenceReport.status == AbsenceReportStatus.ACTIVE.value,
            AbsenceReport.start_date <= target_date,
            AbsenceReport.end_date >= target_date,
        )
        if linked_ids:
            cond = or_(cond, AbsenceReport.id.in_(linked_ids))
        rows = (await db.execute(
            select(AbsenceReport, User.first_name, User.last_name)
            .outerjoin(User, User.id == AbsenceReport.reported_by)
            .where(
                AbsenceReport.tenant_id == get_tenant_id(),
                AbsenceReport.student_id.in_(student_ids),
                AbsenceReport.deleted_at.is_(None),
                cond,
            )
        )).all()
        if not rows:
            return {}
        by_id = {r.id: (r, f"{fn or ''} {ln or ''}".strip()) for r, fn, ln in rows}
        chosen: dict[uuid.UUID, tuple[AbsenceReport, str]] = {}
        for sid in student_ids:
            rec = records.get(sid)
            if rec is not None:
                if rec.absence_report_id in by_id and rec.status in _REASON_ATTACHABLE:
                    chosen[sid] = by_id[rec.absence_report_id]
                continue
            for r, name in by_id.values():
                if r.student_id == sid and r.status == AbsenceReportStatus.ACTIVE.value \
                        and r.start_date <= target_date <= r.end_date:
                    chosen[sid] = (r, name)
                    break
        if not chosen:
            return {}
        tenant = await self._tenant(db)
        lo = min(r.start_date for r, _ in chosen.values())
        hi = max(r.end_date for r, _ in chosen.values())
        cal = await load_school_calendar(db, tenant, _years(lo, hi))
        tz = tenant_tz(tenant)
        out = {}
        for sid, (r, name) in chosen.items():
            days = cal.school_days(r.start_date, r.end_date)
            n = days.index(target_date) + 1 if target_date in days else None
            created = r.created_at
            if created is not None and created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            out[sid] = {
                "report_id": str(r.id),
                "reason_code": r.reason_code,
                "reason_label": reason_label(r.reason_code),
                "note": r.note,
                "day_n": n,
                "day_total": len(days),
                "range_text": fmt_range(r.start_date, r.end_date),
                "reported_by_name": name,
                "reported_on": fmt_day(created.astimezone(tz).date()) if created else "",
                "pending": records.get(sid) is None,
            }
        return out

    async def active_reports_covering(
        self, db: AsyncSession, student_ids: list[uuid.UUID], target_date: date,
    ) -> dict[uuid.UUID, AbsenceReport]:
        """{student_id: ACTIVE report covering target_date} (register save)."""
        if not student_ids:
            return {}
        rows = (await db.execute(select(AbsenceReport).where(
            AbsenceReport.tenant_id == get_tenant_id(),
            AbsenceReport.student_id.in_(student_ids),
            AbsenceReport.status == AbsenceReportStatus.ACTIVE.value,
            AbsenceReport.deleted_at.is_(None),
            AbsenceReport.start_date <= target_date,
            AbsenceReport.end_date >= target_date,
        ))).scalars().all()
        return {r.student_id: r for r in rows}

    # ---- serialisation --------------------------------------------------

    @staticmethod
    def serialize(
        report: AbsenceReport, *, viewer_id: uuid.UUID | None, show_note: bool, tz,
        days: list[date] | None = None, records: dict | None = None,
    ) -> dict:
        created = report.created_at or datetime.now(timezone.utc)
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        item = {
            "id": str(report.id),
            "student_id": str(report.student_id),
            "start_date": report.start_date.isoformat(),
            "end_date": report.end_date.isoformat(),
            "range_text": fmt_range(report.start_date, report.end_date),
            "reason_code": report.reason_code,
            "reason_label": reason_label(report.reason_code),
            "note": report.note if show_note else None,
            "status": report.status,
            "withdrawn_at": report.withdrawn_at.isoformat() if report.withdrawn_at else None,
            "reported_on": fmt_day(created.astimezone(tz).date()),
            "reported_by_me": viewer_id is not None and report.reported_by == viewer_id,
        }
        if days is not None:
            recs = records or {}
            item["days"] = [
                {
                    "date": d.isoformat(),
                    "label": fmt_day(d),
                    # The teacher's status once saved; "REPORTED" until then
                    # (Q-A1: never "Excused" before the teacher decides).
                    "state": recs[d].status if d in recs else (
                        "WITHDRAWN" if report.status == AbsenceReportStatus.WITHDRAWN.value
                        else "REPORTED"),
                }
                for d in days
            ]
            item["school_day_count"] = len(days)
        return item

    # ---- notifications -------------------------------------------------

    async def _staff_recipients(self, db: AsyncSession, tenant: Tenant | None, student: Student):
        from app.services import contact_service

        teachers = await contact_service.class_teachers(db, student)
        office = await contact_service.office_team(db, tenant) if tenant else []
        return teachers, office

    async def _notify_filed(
        self, db: AsyncSession, tenant: Tenant | None, student: Student,
        report: AbsenceReport, days: list[date],
    ) -> str:
        """One ABSENCE_REPORTED row for each class teacher and office member
        (counted toward their badge), teacher + admin emails, and the
        parent's receipt (quiet in-app row + email). Returns the receipt
        line. The free-text note stays out of every notification body."""
        from app.services import parent_notifier
        from app.services.email_service import get_email_service
        from app.services.notification_service import get_notification_service

        notifications = get_notification_service()
        email = get_email_service()
        tenant_name = tenant.name if tenant else "School"
        range_text = fmt_range(report.start_date, report.end_date)
        n_days = len(days)
        day_word = "school day" if n_days == 1 else "school days"
        summary = f"{student.first_name} {student.last_name} · {range_text} · {report.reason_label}"
        class_name = None
        if student.class_id:
            from app.models import SchoolClass
            cls = await db.get(SchoolClass, student.class_id)
            class_name = cls.name if cls else None

        teachers, office = [], []
        try:
            teachers, office = await self._staff_recipients(db, tenant, student)
        except Exception:
            logger.exception("absence: recipient lookup failed for student %s", student.id)

        staff_ids: list[uuid.UUID] = []
        for u in [*teachers, *office]:
            if u.id not in staff_ids:
                staff_ids.append(u.id)
        title = f"Absence reported: {student.first_name} {student.last_name}"
        body = (f"A parent reported {student.first_name} away {range_text} "
                f"({n_days} {day_word}) · {report.reason_label}. It shows on the register.")
        if staff_ids:
            try:
                await notifications.create_bulk_notifications(
                    db=db, user_ids=staff_ids, title=title, body=body,
                    notification_type="ABSENCE_REPORTED", reference_type="attendance",
                    reference_id=student.id, student_id=student.id, commit=False,
                )
            except Exception:
                logger.exception("absence: staff in-app notifications failed")
        for t in teachers:
            try:
                await email.send_teacher_notification(
                    to=t.email, teacher_name=t.first_name, notification_type="ABSENCE_REPORTED",
                    title=f"Absence reported: {summary}", body=body, tenant_name=tenant_name,
                )
            except Exception:
                logger.exception("absence: teacher email failed")
        try:
            await email.notify_admins(
                db=db, tenant_id=student.tenant_id, notification_type="ABSENCE_REPORTED",
                title=f"Absence reported: {summary}", body=body,
                in_app=False,  # office already has its ABSENCE_REPORTED row above
            )
        except Exception:
            logger.exception("absence: admin email failed")

        # Parent receipt.
        teacher = teachers[0] if teachers else None
        who = (f"{teacher.first_name} {teacher.last_name}".strip() if teacher else "The school office")
        where = f" ({class_name})" if class_name and teacher else ""
        receipt = (f"Done. {who}{where} will see this on the register: "
                   f"{student.first_name} away {range_text} ({n_days} {day_word}).")
        parent = await db.get(User, report.reported_by) if report.reported_by else None
        if parent is not None:
            try:
                await notifications.create_notification(
                    db=db, user_id=parent.id,
                    title=f"Absence reported: {student.first_name}",
                    body=(f"We've told the school {student.first_name} will be away {range_text} "
                          f"({report.reason_label}). You can withdraw it until the register is taken."),
                    notification_type="ABSENCE_REPORT_RECEIPT", reference_type="attendance",
                    reference_id=student.id, student_id=student.id, commit=False,
                )
            except Exception:
                logger.exception("absence: parent receipt row failed")
            if parent_notifier.can_notify_email(parent, event="attendance"):
                try:
                    await email.send_absence_receipt(
                        to=parent.email, parent_name=parent.first_name,
                        student_name=f"{student.first_name} {student.last_name}",
                        range_text=range_text, school_days=[fmt_day(d) for d in days],
                        reason=report.reason_label, recipient=f"{who}{where}",
                        tenant_name=tenant_name,
                    )
                except Exception:
                    logger.exception("absence: parent receipt email failed")
        return receipt

    async def _notify_withdrawn(
        self, db: AsyncSession, student: Student, report: AbsenceReport, dropped: list[date],
    ) -> None:
        from app.services.notification_service import get_notification_service

        tenant = await self._tenant(db)
        teachers, office = await self._staff_recipients(db, tenant, student)
        ids: list[uuid.UUID] = []
        for u in [*teachers, *office]:
            if u.id not in ids:
                ids.append(u.id)
        if not ids:
            return
        days = ", ".join(fmt_day(d) for d in dropped)
        await get_notification_service().create_bulk_notifications(
            db=db, user_ids=ids,
            title=f"Absence withdrawn: {student.first_name} {student.last_name}",
            body=f"The parent withdrew the absence report. {student.first_name} is expected in on: {days}.",
            notification_type="ABSENCE_WITHDRAWN", reference_type="attendance",
            reference_id=student.id, student_id=student.id, commit=False,
        )


def get_absence_service() -> AbsenceService:
    return AbsenceService()


def apply_report_to_record(record: AttendanceRecord, report: AbsenceReport | None, status: str) -> None:
    """Register save rule (source fix): the badge only survives when the
    teacher keeps the parent's report as Excused. Anything else is the
    school's word (``source=SCHOOL``); the report link stays for audit."""
    if report is not None and record.absence_report_id is None:
        record.absence_report_id = report.id
        record.parent_reason = report.reason_code
    if record.absence_report_id is not None and status == AttendanceStatus.EXCUSED.value:
        record.source = AttendanceSource.PARENT_REPORTED.value
    else:
        record.source = AttendanceSource.SCHOOL.value
