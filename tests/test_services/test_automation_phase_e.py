"""Calendar automations phase E: unfinished report cards, emailed fees
statements, and event reminders that survive a worker outage."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, select

from app.models import NotificationOutbox, ParentStudent, User
from app.models.notification import Notification
from app.models.report import DailyReport, ReportTemplate
from app.models.school_class import TeacherClass
from app.services import notification_outbox_service as outbox
from tests.test_services.test_automation_finance import (  # noqa: F401  (fixtures)
    INVOICE_NEXT, UTC, _auto, _go, quiet, school,
)


# ---------------------------------------------------------------------------
# academics.outstanding_marks
# ---------------------------------------------------------------------------

async def _cards(db, school, teacher_id, finalised_for=(), drafted_for=()):
    tpl = uuid.uuid4()
    db.add(ReportTemplate(id=tpl, tenant_id=school.id, name="Report card", report_type="REPORT_CARD",
                          frequency="TERMLY", sections=[], display_order=0, is_active=True))
    db.add(TeacherClass(id=uuid.uuid4(), teacher_id=teacher_id, class_id=school.klass, is_primary=True))
    await db.flush()
    for sid in finalised_for:
        db.add(DailyReport(id=uuid.uuid4(), tenant_id=school.id, student_id=sid, class_id=school.klass,
                           template_id=tpl, report_date=date(2027, 3, 25), report_data={},
                           status="FINALIZED", created_by=school.admin))
    for sid in drafted_for:
        db.add(DailyReport(id=uuid.uuid4(), tenant_id=school.id, student_id=sid, class_id=school.klass,
                           template_id=tpl, report_date=date(2027, 4, 5), report_data={},
                           status="DRAFT", created_by=school.admin))
    await db.commit()


MARKS = {"tell_admins": True}


async def test_teachers_hear_about_their_unfinished_cards(db, school, test_teacher):
    teacher = test_teacher.id
    await _cards(db, school, teacher, finalised_for=[school.kids[0]])
    aid = await _auto(db, school, "academics.outstanding_marks", MARKS, event="term.ended", offset=-7)
    run = await _go(db, school, aid, datetime(2027, 3, 1, tzinfo=UTC))
    assert run.status == "SUCCEEDED", run.error
    assert run.result["summary"] == "1 report card(s) still to finish in 1 class(es); 1 teacher(s) reminded"
    mine = (await db.execute(select(Notification).where(Notification.user_id == teacher))).scalar_one()
    assert mine.title == "Report cards for Term 1 2027"
    assert mine.body.endswith(": 1 not started.") and mine.reference_url == "/reports"
    admin = (await db.execute(select(Notification).where(Notification.user_id == school.admin))).scalar_one()
    assert "1 not started" in admin.body


async def test_drafts_count_as_unfinished_and_late_cards_count_for_the_term(db, school, test_teacher):
    # Ben's draft is dated after closing day: still the term's card (6-week grace).
    await _cards(db, school, test_teacher.id, finalised_for=[school.kids[0]], drafted_for=[school.kids[1]])
    aid = await _auto(db, school, "academics.outstanding_marks", {"tell_admins": False},
                      event="term.ended", offset=-7)
    run = await _go(db, school, aid, datetime(2027, 3, 1, tzinfo=UTC))
    assert run.result["details"]["classes"][0].endswith(": 1 drafted, not finalised")
    assert run.result["details"]["admins"] == 0


async def test_all_finalised_is_skipped(db, school, test_teacher):
    await _cards(db, school, test_teacher.id, finalised_for=school.kids)
    aid = await _auto(db, school, "academics.outstanding_marks", MARKS, event="term.ended", offset=-7)
    run = await _go(db, school, aid, datetime(2027, 3, 1, tzinfo=UTC))
    assert run.status == "SKIPPED"
    assert run.result["summary"] == "Every report card for Term 1 2027 is finalised"


async def test_school_without_report_cards_is_skipped(db, school):
    aid = await _auto(db, school, "academics.outstanding_marks", MARKS, event="term.ended", offset=-7)
    run = await _go(db, school, aid, datetime(2027, 3, 1, tzinfo=UTC))
    assert run.status == "SKIPPED"


# ---------------------------------------------------------------------------
# billing.send_statements
# ---------------------------------------------------------------------------

STATEMENTS = {"who": "owing", "title": "Fees statement for {title}", "body": "Here is your statement."}


async def _bill(db, school):
    inv = await _auto(db, school, "billing.invoice_term", {**INVOICE_NEXT, "which": "this", "send": True},
                      event="term.started", offset=-30)
    run = await _go(db, school, inv, datetime(2027, 3, 10, tzinfo=UTC))
    assert run.status == "SUCCEEDED", run.error


async def test_statements_are_queued_for_owing_families(db, school):
    await _bill(db, school)
    aid = await _auto(db, school, "billing.send_statements", STATEMENTS, event="term.ended", offset=0)
    run = await _go(db, school, aid, datetime(2027, 6, 1, tzinfo=UTC))
    assert run.status == "SUCCEEDED", run.error
    assert run.result["summary"] == "Statements sent to 1 families (2 learners)"
    rows = (await db.execute(select(NotificationOutbox).where(
        NotificationOutbox.tenant_id == school.id, NotificationOutbox.kind == "fee_statement"))).scalars().all()
    assert {r.channel for r in rows} == {"EMAIL", "WHATSAPP"}
    note = (await db.execute(select(Notification).where(
        Notification.user_id == school.parent, Notification.title == "Fees statement for Term 2 2027")
    )).scalar_one()
    assert note.reference_url.startswith("/billing/statement?child_id=")


async def test_statement_email_attaches_each_childs_pdf_as_the_parent_sees_it(db, school, monkeypatch):
    await _bill(db, school)
    aid = await _auto(db, school, "billing.send_statements", STATEMENTS, event="term.ended", offset=0)
    await _go(db, school, aid, datetime(2027, 6, 1, tzinfo=UTC))
    row = (await db.execute(select(NotificationOutbox).where(
        NotificationOutbox.tenant_id == school.id, NotificationOutbox.kind == "fee_statement",
        NotificationOutbox.channel == "EMAIL"))).scalar_one()
    sent = []

    class FakeEmail:
        async def send(self, **kw):
            sent.append(kw)
            return "msg-1"

    from app.services import email_service
    monkeypatch.setattr(email_service, "get_email_service", lambda: FakeEmail())
    parent = await db.get(User, school.parent)
    out = await outbox._send_statement_email(row, parent, outbox._session_factory())
    assert out.ok, out.error
    files = sent[0]["attachments"]
    assert len(files) == 2 and all(f["content"][:4] == b"%PDF" for f in files)
    assert {f["filename"].split("-")[0] for f in files} == {"Ama", "Ben"}
    # A child no longer linked to this parent is left out at send time.
    await db.execute(delete(ParentStudent).where(ParentStudent.student_id == school.kids[1]))
    await db.commit()
    sent.clear()
    await outbox._send_statement_email(row, parent, outbox._session_factory())
    assert len(sent[0]["attachments"]) == 1


async def test_nobody_owing_skips_statements(db, school):
    aid = await _auto(db, school, "billing.send_statements", STATEMENTS, event="term.ended", offset=0)
    run = await _go(db, school, aid, datetime(2027, 6, 1, tzinfo=UTC))
    assert run.status == "SKIPPED"


# ---------------------------------------------------------------------------
# Event reminders: catch-up after an outage, true wording
# ---------------------------------------------------------------------------

async def _event(db, tenant_id, admin_id, starts_in: timedelta, created_ago: timedelta):
    from app.models.school_event import EventScope, EventType, SchoolEvent

    now = datetime.now(timezone.utc)
    ev = SchoolEvent(id=uuid.uuid4(), tenant_id=tenant_id, created_by=admin_id, title="Sports day",
                     event_type=EventType.OTHER.value, scope=EventScope.SCHOOL.value,
                     starts_at=now + starts_in, timezone="Africa/Johannesburg")
    db.add(ev)
    await db.flush()
    ev.created_at = now - created_ago
    await db.commit()
    return ev.id


@pytest.fixture
def reminders(monkeypatch):
    import app.api.v1.events as events_api

    sent = []

    async def fake_send(session, ev, label):
        sent.append((ev.id, label))

    monkeypatch.setattr(events_api, "_send_reminders", fake_send)
    return sent


async def test_a_late_24h_reminder_still_goes_after_an_outage(db, test_tenant, test_admin, reminders):
    from app.services.event_service import send_due_reminders

    eid = await _event(db, test_tenant.id, test_admin.id, timedelta(hours=8), timedelta(days=3))
    stats = await send_due_reminders(db, tenant_id=test_tenant.id)
    assert stats["24h_sent"] == 1 and reminders == [(eid, "24h")]


async def test_last_minute_events_get_no_catch_up(db, test_tenant, test_admin, reminders):
    from app.services.event_service import send_due_reminders

    await _event(db, test_tenant.id, test_admin.id, timedelta(hours=8), timedelta(hours=1))
    await _event(db, test_tenant.id, test_admin.id, timedelta(minutes=30), timedelta(minutes=10))
    stats = await send_due_reminders(db, tenant_id=test_tenant.id)
    assert stats == {"24h_sent": 0, "1h_sent": 0}


async def test_inside_the_last_hour_only_the_1h_reminder_goes(db, test_tenant, test_admin, reminders):
    from app.services.event_service import send_due_reminders

    eid = await _event(db, test_tenant.id, test_admin.id, timedelta(minutes=20), timedelta(days=2))
    stats = await send_due_reminders(db, tenant_id=test_tenant.id)
    assert stats == {"24h_sent": 0, "1h_sent": 1} and reminders == [(eid, "1h")]


def test_reminder_words_say_the_real_day():
    from app.services.event_service import reminder_words

    now = datetime(2027, 5, 10, 6, 0, tzinfo=timezone.utc)            # 08:00 in Johannesburg
    tz = "Africa/Johannesburg"
    assert reminder_words(datetime(2027, 5, 11, 7, 0, tzinfo=timezone.utc), tz, "24h", now) == "tomorrow"
    assert reminder_words(datetime(2027, 5, 10, 16, 0, tzinfo=timezone.utc), tz, "24h", now) == "today"
    assert reminder_words(now + timedelta(minutes=50), tz, "1h", now) == "in about an hour"
    assert reminder_words(now + timedelta(minutes=10), tz, "1h", now) == "shortly"
