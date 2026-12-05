"""P-COMM-01: every parent-facing writer creates in-app inbox rows.

Real database, WP6 fixture school (parent Pam: Leo in Lions, Tia in
Tigers; Otto: Lara in Lions, Toby in Tigers). Email sending is stubbed;
the test users have no WhatsApp number, so the WhatsApp gate skips.

Pins the owner rulings:
Q-C2  ABSENT / LATE / EXCUSED rows count toward the badge, PRESENT and
      checked-out rows are quiet.
Q-C3  the archive job archives rows older than 12 months, idempotently,
      without deleting them.
Q-C4  announcements write a row per parent even with announcement
      email turned off.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import BillingInvoice, DailyReport, ParentStudent, Student, Tenant
from app.models.message import Message
from app.models.notification import Notification, is_quiet_type
from app.services.email_service import EmailService
from app.services.notification_service import get_notification_service
from app.utils.tenant_context import _current_user_id, _current_user_role
from tests.test_api.test_route_speed_wp6 import school  # noqa: F401  (fixture)


@pytest_asyncio.fixture
async def w(db: AsyncSession, school, monkeypatch):  # noqa: F811
    """WP6 school with email stubbed; ends with a commit so the WP6
    teardown's rollback doesn't expire its objects."""
    sent = AsyncMock(return_value=None)
    monkeypatch.setattr(EmailService, "send", sent)
    monkeypatch.setattr(EmailService, "send_event_invitation", AsyncMock(return_value=None))
    try:
        yield {**school, "email_send": sent}
    finally:
        await db.commit()


async def _rows(db, user_id, ntype=None) -> list[Notification]:
    q = select(Notification).where(Notification.user_id == user_id)
    if ntype:
        q = q.where(Notification.notification_type == ntype)
    return list((await db.execute(q.order_by(Notification.created_at))).scalars().all())


async def _student(db, student_id) -> Student:
    return (await db.execute(
        select(Student).options(
            selectinload(Student.parent_students).selectinload(ParentStudent.parent)
        ).where(Student.id == student_id).execution_options(populate_existing=True)
    )).scalar_one()


def _as(user):
    return _current_user_id.set(user.id), _current_user_role.set(user.role)


def _reset(tokens):
    _current_user_id.reset(tokens[0])
    _current_user_role.reset(tokens[1])


# ---------------------------------------------------------------------------
# Attendance
# ---------------------------------------------------------------------------

def _last_school_day() -> date:
    """A past weekday (the fixture already marks today)."""
    d = date.today() - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


async def _attendance(db, w, student, action, status=None, *, at=None):
    """Apply one action through the attendance engine, as the admin."""
    from app.services.attendance_events_service import AttendanceCommand, get_attendance_events_service

    tokens = _as(w["admin"])
    try:
        outcome = await get_attendance_events_service().process(db, [AttendanceCommand(
            event_id=uuid.uuid4(), student_id=student.id, class_id=student.class_id,
            attendance_date=_last_school_day(), action=action, status=status,
            occurred_at=at or datetime.now(timezone.utc) - timedelta(minutes=1),
        )])
        await db.commit()
    finally:
        _reset(tokens)
    return outcome.results[0]


class TestAttendance:
    @pytest.mark.parametrize("status,ntype", [
        ("ABSENT", "ATTENDANCE_ABSENT"), ("LATE", "ATTENDANCE_LATE"),
        ("EXCUSED", "ATTENDANCE_EXCUSED"),
    ])
    async def test_exception_creates_counted_row_with_student(self, db, w, status, ntype):
        leo = w["leo"]
        res = await _attendance(db, w, leo, "MARK", status)
        assert res.status.value == "ACCEPTED", res.reason
        rows = await _rows(db, w["parent"].id, ntype)
        assert len(rows) == 1
        row = rows[0]
        assert row.student_id == leo.id
        assert row.reference_type == "attendance" and row.reference_id == leo.id
        assert row.reference_url == f"/attendance/student/{leo.id}"
        assert not is_quiet_type(row.notification_type)
        count = await get_notification_service().get_unread_count(db, w["parent"].id)
        assert count == 1

    async def test_present_creates_quiet_row(self, db, w):
        from app.models import NotificationOutbox

        leo = w["leo"]
        await _attendance(db, w, leo, "MARK", "PRESENT")
        rows = await _rows(db, w["parent"].id, "ATTENDANCE_MARKED")
        assert len(rows) == 1 and rows[0].student_id == leo.id and rows[0].is_quiet
        assert await get_notification_service().get_unread_count(db, w["parent"].id) == 0
        # No email / WhatsApp queued for a routine "present".
        queued = (await db.execute(select(NotificationOutbox).where(
            NotificationOutbox.tenant_id == w["tenant"].id))).scalars().all()
        assert queued == []
        w["email_send"].assert_not_called()

    async def test_pickup_creates_quiet_row(self, db, w):
        leo = w["leo"]
        now = datetime.now(timezone.utc)
        await _attendance(db, w, leo, "CHECK_IN", at=now - timedelta(hours=3))
        res = await _attendance(db, w, leo, "CHECK_OUT", at=now - timedelta(minutes=1))
        assert res.status.value == "ACCEPTED", res.reason
        rows = await _rows(db, w["parent"].id, "ATTENDANCE_CHECKED_OUT")
        assert len(rows) == 1 and rows[0].student_id == leo.id and rows[0].is_quiet
        assert await get_notification_service().get_unread_count(db, w["parent"].id) == 0


# ---------------------------------------------------------------------------
# Announcements (Q-C4)
# ---------------------------------------------------------------------------

class TestAnnouncements:
    async def test_row_written_even_with_announcement_email_off(self, db, w):
        from app.services.announcement_service import AnnouncementService

        pam = w["parent"]
        pam.notification_prefs = {"announcements": {"email": False}}
        pam.email_opted_in = False
        await db.commit()
        tokens = _as(w["admin"])
        try:
            ann = await AnnouncementService().create_announcement(db, {
                "title": "Water outage", "body": "School closes at noon.",
                "level": "SCHOOL", "severity": "URGENT",
            })
        finally:
            _reset(tokens)
        rows = await _rows(db, pam.id)
        assert [r.notification_type for r in rows] == ["ANNOUNCEMENT_URGENT"]
        assert rows[0].reference_id == ann.id and rows[0].student_id is None
        assert await get_notification_service().get_unread_count(db, pam.id) == 1
        # ...but no email reached Pam (preferences govern external channels).
        emailed = [c.kwargs.get("to") or (c.args[1] if len(c.args) > 1 else None)
                   for c in w["email_send"].call_args_list]
        assert pam.email not in emailed
        # Otto still gets his row too.
        assert len(await _rows(db, w["other_parent"].id, "ANNOUNCEMENT_URGENT")) == 1

    async def test_routine_announcement_is_quiet(self, db, w):
        from app.services.announcement_service import AnnouncementService

        tokens = _as(w["admin"])
        try:
            await AnnouncementService().create_announcement(db, {
                "title": "Picture day", "body": "Smile!", "level": "SCHOOL", "severity": "INFO",
            })
        finally:
            _reset(tokens)
        rows = await _rows(db, w["parent"].id)
        assert [r.notification_type for r in rows] == ["ANNOUNCEMENT"]
        assert await get_notification_service().get_unread_count(db, w["parent"].id) == 0


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------

class TestEvents:
    async def _event(self, db, w, scope="CLASS"):
        from app.services import event_service

        event = await event_service.create_event(
            db, tenant_id=w["tenant"].id, created_by=w["admin"].id,
            title="Parents evening", description=None, event_type="PARENT_MEETING",
            scope=scope, starts_at=datetime.now(timezone.utc) + timedelta(days=3),
            ends_at=None, class_id=w["lions"].id if scope == "CLASS" else None,
            student_id=w["tia"].id if scope == "STUDENT" else None, location="Hall",
            rsvp_required=False, rsvp_deadline=None, timezone_name="Africa/Harare",
        )
        await db.commit()
        return await event_service.get_event(db, event.id, w["tenant"].id)

    async def test_invite_creates_one_row_per_audience_parent(self, db, w):
        import app.api.v1.events as events_api

        event = await self._event(db, w)
        await events_api._send_invitations(db, event, method="REQUEST")
        pam = await _rows(db, w["parent"].id, "EVENT_INVITED")
        otto = await _rows(db, w["other_parent"].id, "EVENT_INVITED")
        assert len(pam) == 1 and len(otto) == 1
        # CLASS scope: tagged with the parent's child in that class.
        assert pam[0].student_id == w["leo"].id and otto[0].student_id == w["lara"].id
        assert pam[0].reference_url == f"/events/{event.id}"
        assert not pam[0].is_quiet

    async def test_update_cancel_and_reminder_rows(self, db, w):
        import app.api.v1.events as events_api

        event = await self._event(db, w, scope="STUDENT")
        await events_api._send_invitations(db, event, method="REQUEST", kind="updated")
        await events_api._send_invitations(db, event, method="CANCEL")
        await events_api._send_reminders(db, event, label="24h")
        await db.commit()
        types = [r.notification_type for r in await _rows(db, w["parent"].id)]
        assert types == ["EVENT_UPDATED", "EVENT_CANCELLED", "EVENT_REMINDER"]
        assert all(r.student_id == w["tia"].id for r in await _rows(db, w["parent"].id))
        assert await _rows(db, w["other_parent"].id) == []  # not in a STUDENT audience


# ---------------------------------------------------------------------------
# Reports, billing, messages, child links
# ---------------------------------------------------------------------------

class TestOtherWriters:
    async def test_report_finalized(self, db, w, monkeypatch):
        from app.services import report_pdf
        from app.services.report_service import ReportService

        async def no_pdf(*a, **k):
            raise RuntimeError("no pdf in tests")

        monkeypatch.setattr(report_pdf, "render_report_pdf", no_pdf)
        report = (await db.execute(
            select(DailyReport).where(DailyReport.student_id == w["leo"].id)
        )).scalar_one()
        report.student = await _student(db, w["leo"].id)
        await ReportService()._notify_parents_report_ready(db, report)
        rows = await _rows(db, w["parent"].id, "REPORT_FINALIZED")
        assert len(rows) == 1 and rows[0].student_id == w["leo"].id
        assert rows[0].reference_url == f"/reports/{report.id}"

    async def test_invoice_sent(self, db, w):
        from app.services.billing_service import BillingService

        invoice = (await db.execute(select(BillingInvoice).where(BillingInvoice.id == w["inv_leo"].id).options(selectinload(BillingInvoice.items), selectinload(BillingInvoice.student)))).scalar_one()
        await BillingService()._queue_generated_invoice_notices(db, [invoice], await db.get(Tenant, invoice.tenant_id))
        rows = await _rows(db, w["parent"].id, "INVOICE_SENT")
        assert len(rows) == 1 and rows[0].student_id == w["leo"].id
        assert rows[0].reference_url == f"/billing/invoices/{invoice.id}"
        assert await _rows(db, w["other_parent"].id, "INVOICE_SENT") == []

    async def test_message_received(self, db, w, monkeypatch):
        from app.services import realtime_service
        from app.services.message_service import MessageService

        sent_counts = []

        class FakeManager:
            async def send_message_received(self, **kw):
                pass

            async def send_unread_count(self, **kw):
                sent_counts.append(kw)

        monkeypatch.setattr(realtime_service, "get_connection_manager", lambda: FakeManager())
        msg = Message(
            id=uuid.uuid4(), tenant_id=w["tenant"].id, sender_id=w["teacher"].id,
            message_type="STUDENT_MESSAGE", subject=None, body="Leo did great today",
            student_id=w["leo"].id,
        )
        db.add(msg)
        await db.commit()
        msg = (await db.execute(select(Message).where(Message.id == msg.id))).scalar_one()
        tokens = _as(w["teacher"])  # the sender is the request user
        try:
            await MessageService()._send_message_notifications(db, msg, w["parent"].id)
        finally:
            _reset(tokens)
        rows = await _rows(db, w["parent"].id, "MESSAGE_RECEIVED")
        assert len(rows) == 1 and rows[0].student_id == w["leo"].id
        assert rows[0].reference_url == f"/messages/thread/{msg.id}"
        # The websocket count goes to the RECIPIENT with their real counts.
        assert sent_counts and sent_counts[0]["user_id"] == str(w["parent"].id)
        assert sent_counts[0]["notifications"] == 1

    async def test_child_linked_is_quiet(self, db, w):
        from app.config import get_settings
        from app.services.student_service import StudentService

        await StudentService()._notify_parent_new_child(
            db, w["parent"], "Test School", "Tia Parentkid",
            EmailService(), get_settings(), student_id=w["tia"].id,
        )
        await db.commit()
        rows = await _rows(db, w["parent"].id, "CHILD_LINKED")
        assert len(rows) == 1 and rows[0].student_id == w["tia"].id and rows[0].is_quiet


# ---------------------------------------------------------------------------
# Archive job (Q-C3)
# ---------------------------------------------------------------------------

class TestArchive:
    async def test_archive_is_idempotent_and_keeps_rows(self, db, w):
        svc = get_notification_service()
        old = datetime.now(timezone.utc) - timedelta(days=400)
        recent = datetime.now(timezone.utc) - timedelta(days=30)
        rows = [
            Notification(id=uuid.uuid4(), tenant_id=w["tenant"].id, user_id=w["parent"].id,
                         title="Old", body="b", notification_type="INVOICE_SENT",
                         created_at=old, updated_at=old),
            Notification(id=uuid.uuid4(), tenant_id=w["tenant"].id, user_id=w["parent"].id,
                         title="Recent", body="b", notification_type="INVOICE_SENT",
                         created_at=recent, updated_at=recent),
        ]
        db.add_all(rows)
        await db.commit()

        assert await svc.archive_old(db, w["tenant"].id) == 1
        await db.commit()
        assert await svc.archive_old(db, w["tenant"].id) == 0  # second run: nothing new
        await db.commit()
        for r in rows:
            await db.refresh(r)
        assert rows[0].archived_at is not None and rows[1].archived_at is None
        # Archived rows are kept, but leave the inbox and the count.
        listed, total, _ = await svc.list_inbox(db, w["parent"].id, "PARENT")
        assert [n.id for n in listed] == [rows[1].id] and total == 1
        assert await svc.get_unread_count(db, w["parent"].id) == 1

    async def test_job_runs_per_school(self, db, w, monkeypatch):
        """Registered job → archive_old once per school (stubbed so the
        shared dev database's other schools are never touched)."""
        from app import jobs
        from app.services.notification_service import NotificationService
        from app.utils.tenant_context import get_tenant_id

        seen = []

        async def fake(self, session, tenant_id, **kw):
            assert get_tenant_id() == tenant_id
            seen.append(tenant_id)
            return 3 if tenant_id == w["tenant"].id else 0

        monkeypatch.setattr(NotificationService, "archive_old", fake)
        result = await jobs.run_now("notifications_archive")
        assert w["tenant"].id in seen
        assert result[str(w["tenant"].id)] == {"archived": 3}
