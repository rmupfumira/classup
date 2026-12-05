"""School-finance phase 3: automatic invoicing (billing schedule +
``billing_recurring`` job)."""

import calendar
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm.attributes import flag_modified

from app import job_definitions
from app.exceptions import ValidationException
from app.models import Student, Tenant
from app.models.billing import BillingFeeItem, BillingInvoice, BillingInvoiceItem
from app.models.user import Role, User
from app.schemas.billing import GenerateInvoicesRequest
from app.services import billing_schedule
from app.services.billing_service import get_billing_service
from app.utils.security import hash_password
from app.utils.tenant_context import _current_user_id, _current_user_role, _tenant_id

UTC = timezone.utc


@pytest.fixture(autouse=True)
def _no_sends(monkeypatch):
    """Parent messages stay as outbox rows: nothing is dispatched."""
    from app.services import notification_outbox_service as outbox

    async def nothing(db):
        db.info.pop(outbox._KICK_KEY, None)

    monkeypatch.setattr(outbox, "kick_pending", nothing)


def _set(tenant: Tenant, *, schedule=None, tz=None, prorate=None, billing_feature=True):
    settings = dict(tenant.settings or {})
    billing = dict(settings.get("billing") or {})
    if schedule is not None:
        billing["schedule"] = {**billing_schedule.DEFAULTS, "enabled": True, **schedule}
    if prorate is not None:
        billing["prorate_new_enrolments"] = prorate
    settings["billing"] = billing
    settings["features"] = {**(settings.get("features") or {}), "billing": billing_feature}
    if tz:
        settings["timezone"] = tz
    tenant.settings = settings
    flag_modified(tenant, "settings")


async def _fee(db, tenant, name="Tuition", amount="3100", frequency="MONTHLY"):
    f = BillingFeeItem(id=uuid.uuid4(), tenant_id=tenant.id, name=name, description="",
                       amount=Decimal(amount), frequency=frequency, applies_to="ALL",
                       is_active=True, display_order=0)
    db.add(f)
    await db.commit()
    return f


async def _learner(db, tenant, klass, first, enrolled=None):
    s = Student(id=uuid.uuid4(), tenant_id=tenant.id, first_name=first, last_name="Moyo",
                class_id=klass.id if klass else None, is_active=True,
                enrollment_date=enrolled)
    db.add(s)
    await db.commit()
    return s


async def _invoices(db, tenant_id) -> list[BillingInvoice]:
    return list((await db.execute(
        select(BillingInvoice).where(BillingInvoice.tenant_id == tenant_id)
        .execution_options(populate_existing=True)
    )).scalars().all())


async def _fee_lines(db, tenant_id) -> list[BillingInvoiceItem]:
    return list((await db.execute(
        select(BillingInvoiceItem).where(BillingInvoiceItem.tenant_id == tenant_id,
                                         BillingInvoiceItem.line_type == "FEE")
    )).scalars().all())


# ---------------------------------------------------------------------------
# When a run is due (pure)
# ---------------------------------------------------------------------------

def _due(schedule, now, tz="UTC", last=None):
    from zoneinfo import ZoneInfo

    return billing_schedule.what_is_due(
        {**billing_schedule.DEFAULTS, **schedule}, last, now, ZoneInfo(tz))


def test_schedule_off_is_never_due():
    assert _due({"enabled": False}, datetime(2027, 3, 20, 12, tzinfo=UTC)) is None


def test_before_the_run_day_or_hour_nothing_is_due():
    s = {"enabled": True, "day_of_month": 15, "send_hour": 8}
    assert _due(s, datetime(2027, 3, 14, 23, tzinfo=UTC)) is None
    assert _due(s, datetime(2027, 3, 15, 7, 59, tzinfo=UTC)) is None
    due = _due(s, datetime(2027, 3, 15, 8, tzinfo=UTC))
    assert due.mode == "run" and due.period == "2027-03"
    # A late worker still runs on a later day, whatever the hour.
    assert _due(s, datetime(2027, 3, 20, 2, tzinfo=UTC)).mode == "run"


def test_school_timezone_decides_the_day():
    s = {"enabled": True, "day_of_month": 1, "send_hour": 1}
    # 23:30 UTC on 28 Feb is 01:30 on 1 March in Harare: March is due.
    late_feb = datetime(2027, 2, 28, 23, 30, tzinfo=UTC)
    due = _due(s, late_feb, "Africa/Harare", last={"period": "2027-02"})
    assert due.mode == "run" and due.period == "2027-03"
    # The same moment for a UTC school is still February (already run).
    assert _due(s, late_feb, "UTC", last={"period": "2027-02"}).mode == "catch_up"
    # 22:30 UTC = 00:30 in Harare: before the 01:00 run.
    assert _due(s, datetime(2027, 2, 28, 22, 30, tzinfo=UTC), "Africa/Harare",
                last={"period": "2027-02"}) is None


def test_done_month_only_catches_up_and_a_failed_month_reruns():
    s = {"enabled": True, "day_of_month": 1, "send_hour": 7}
    now = datetime(2027, 3, 10, 9, tzinfo=UTC)
    assert _due(s, now, last={"period": "2027-03"}).mode == "catch_up"
    assert _due(s, datetime(2027, 3, 10, 6, tzinfo=UTC), last={"period": "2027-03"}) is None
    assert _due(s, now, last={"period": "2027-03", "error": "boom"}).mode == "run"


# ---------------------------------------------------------------------------
# Settings validation
# ---------------------------------------------------------------------------

def test_clean_schedule_accepts_valid_values():
    out = billing_schedule.clean_schedule(enabled=True, day_of_month="25", send_hour="6",
                                          action="Send", due_in_days="10")
    assert out == {"enabled": True, "day_of_month": 25, "send_hour": 6, "action": "send",
                   "due_in_days": 10, "bill_for": "this_month"}


@pytest.mark.parametrize("field,value", [
    ("day_of_month", "29"), ("day_of_month", "0"), ("day_of_month", "abc"),
    ("send_hour", "24"), ("send_hour", "-1"), ("due_in_days", "91"),
    ("action", "email"),
])
def test_clean_schedule_rejects_bad_values(field, value):
    values = {"day_of_month": "1", "send_hour": "7", "action": "draft", "due_in_days": "7"}
    values[field] = value
    with pytest.raises(ValidationException):
        billing_schedule.clean_schedule(enabled=True, **values)


# ---------------------------------------------------------------------------
# The run (database)
# ---------------------------------------------------------------------------

MARCH_1_9AM = datetime(2027, 3, 1, 9, tzinfo=UTC)


async def test_schedule_off_creates_nothing(db, test_tenant, test_admin, test_class):
    _set(test_tenant, schedule={"enabled": False})
    await db.commit()
    await _learner(db, test_tenant, test_class, "Tendai")
    await _fee(db, test_tenant)
    assert await billing_schedule.run_for_school(db, now=MARCH_1_9AM) is None
    assert await _invoices(db, test_tenant.id) == []


async def test_before_the_hour_in_school_time_creates_nothing(db, test_tenant, test_admin,
                                                              test_class):
    _set(test_tenant, schedule={"day_of_month": 1, "send_hour": 8}, tz="Africa/Harare")
    await db.commit()
    await _learner(db, test_tenant, test_class, "Tendai")
    await _fee(db, test_tenant)
    # 05:30 UTC = 07:30 in Harare.
    assert await billing_schedule.run_for_school(
        db, now=datetime(2027, 3, 1, 5, 30, tzinfo=UTC)) is None
    assert await _invoices(db, test_tenant.id) == []
    # 06:00 UTC = 08:00 in Harare.
    record = await billing_schedule.run_for_school(
        db, now=datetime(2027, 3, 1, 6, tzinfo=UTC))
    assert record["created"] == 1 and record["period"] == "2027-03"


async def test_run_day_creates_drafts(db, test_tenant, test_admin, test_class):
    _set(test_tenant, schedule={"action": "draft", "due_in_days": 10})
    await db.commit()
    a = await _learner(db, test_tenant, test_class, "Tendai")
    b = await _learner(db, test_tenant, test_class, "Rudo")
    await _fee(db, test_tenant, amount="3000")
    record = await billing_schedule.run_for_school(db, now=MARCH_1_9AM)
    invoices = await _invoices(db, test_tenant.id)
    assert {i.student_id for i in invoices} == {a.id, b.id}
    for inv in invoices:
        assert inv.status == "DRAFT" and inv.sent_at is None
        assert inv.total_amount == Decimal("3000.00")
        assert inv.billing_period_start == date(2027, 3, 1)
        assert inv.billing_period_end == date(2027, 3, 31)
        assert inv.due_date == date(2027, 3, 11)
        assert inv.created_by == test_admin.id
    assert record["created"] == 2 and record["already_billed"] == 0
    assert record["action"] == "draft" and record["error"] is None
    await db.refresh(test_tenant)
    assert billing_schedule.get_last_run(test_tenant)["created"] == 2


async def test_run_day_sends_when_set_to_send(db, test_tenant, test_admin, test_class):
    _set(test_tenant, schedule={"action": "send"})
    await db.commit()
    await _learner(db, test_tenant, test_class, "Tendai")
    await _fee(db, test_tenant)
    record = await billing_schedule.run_for_school(db, now=MARCH_1_9AM)
    [inv] = await _invoices(db, test_tenant.id)
    assert inv.status == "SENT" and inv.sent_at is not None
    assert record["without_parent"] == 1  # no parent registered: counted


async def test_job_twice_makes_one_invoice_per_learner_per_fee(db, test_tenant, test_admin,
                                                               test_class):
    _set(test_tenant, schedule={})
    await db.commit()
    await _learner(db, test_tenant, test_class, "Tendai")
    await _fee(db, test_tenant, "Tuition")
    await _fee(db, test_tenant, "Transport", "500")
    await billing_schedule.run_for_school(db, now=MARCH_1_9AM)
    # The record stops a second try; with the record wiped, the period
    # guard still refuses a second charge.
    assert await billing_schedule.run_for_school(db, now=MARCH_1_9AM + timedelta(hours=1)) is None
    settings = dict(test_tenant.settings)
    settings["billing"] = {k: v for k, v in settings["billing"].items() if k != "schedule_last_run"}
    test_tenant.settings = settings
    await db.commit()
    again = await billing_schedule.run_for_school(db, now=MARCH_1_9AM + timedelta(hours=2))
    assert again["created"] == 0 and again["already_billed"] == 2
    assert len(await _invoices(db, test_tenant.id)) == 1
    assert len(await _fee_lines(db, test_tenant.id)) == 2
    # Next month bills again.
    april = await billing_schedule.run_for_school(db, now=datetime(2027, 4, 1, 9, tzinfo=UTC))
    assert april["created"] == 1


async def test_manual_run_then_job_same_month_no_duplicates(db, test_tenant, test_admin,
                                                            test_class):
    _set(test_tenant, schedule={})
    await db.commit()
    a = await _learner(db, test_tenant, test_class, "Tendai")
    b = await _learner(db, test_tenant, test_class, "Rudo")
    fee = await _fee(db, test_tenant)
    await get_billing_service().generate_invoices(db, GenerateInvoicesRequest(
        class_id=test_class.id, student_ids=[a.id], fee_item_ids=[fee.id],
        billing_period_start=date(2027, 3, 1), billing_period_end=date(2027, 3, 31),
        due_date=date(2027, 3, 7), send=False,
    ))
    await db.commit()
    record = await billing_schedule.run_for_school(db, now=MARCH_1_9AM)
    assert record["created"] == 1 and record["already_billed"] == 1
    invoices = await _invoices(db, test_tenant.id)
    assert sorted(str(i.student_id) for i in invoices) == sorted([str(a.id), str(b.id)])


async def test_mid_month_joiner_pays_pro_rata(db, test_tenant, test_admin, test_class):
    _set(test_tenant, schedule={}, prorate=True)
    await db.commit()
    full = await _learner(db, test_tenant, test_class, "Tendai", enrolled=date(2027, 1, 10))
    joiner = await _learner(db, test_tenant, test_class, "Rudo", enrolled=date(2027, 3, 16))
    later = await _learner(db, test_tenant, test_class, "Farai", enrolled=date(2027, 4, 2))
    await _fee(db, test_tenant, amount="3100")
    await billing_schedule.run_for_school(db, now=MARCH_1_9AM)
    by_student = {i.student_id: i for i in await _invoices(db, test_tenant.id)}
    assert by_student[full.id].total_amount == Decimal("3100.00")
    # 16 of March's 31 days.
    assert by_student[joiner.id].total_amount == Decimal("1600.00")
    assert later.id not in by_student  # starts next month: billed then


async def test_learner_added_after_the_run_is_invoiced_pro_rata(db, test_tenant, test_admin,
                                                                test_class):
    """The month's run happened; a learner who joins later that month is
    picked up by the next hourly tick, pro rata."""
    _set(test_tenant, schedule={"day_of_month": 1, "send_hour": 0}, prorate=True)
    await db.commit()
    now = datetime.now(UTC)
    await _learner(db, test_tenant, test_class, "Tendai")
    await _fee(db, test_tenant, amount="3100")
    first = await billing_schedule.run_for_school(db, now=now)
    assert first["created"] == 1
    # Nobody new: the tick does nothing.
    assert await billing_schedule.run_for_school(db, now=datetime.now(UTC)) is None

    local = now.astimezone(billing_schedule.school_tz(test_tenant))
    days = calendar.monthrange(local.year, local.month)[1]
    joined = date(local.year, local.month, min(15, days))
    joiner = await _learner(db, test_tenant, test_class, "Rudo", enrolled=joined)
    record = await billing_schedule.run_for_school(db, now=datetime.now(UTC))
    assert record["added_later"] == 1 and record["created"] == 1
    inv = next(i for i in await _invoices(db, test_tenant.id) if i.student_id == joiner.id)
    remaining = days - joined.day + 1
    expected = (Decimal("3100") * remaining / days).quantize(Decimal("0.01"))
    assert inv.total_amount == expected
    # And not again.
    assert await billing_schedule.run_for_school(db, now=datetime.now(UTC)) is None


async def test_termly_fee_billed_once_per_term(db, test_tenant, test_admin, test_class,
                                               monkeypatch):
    from app.services import calendar_service

    term2 = calendar_service.Term(number=2, name="Term 2", start=date(2027, 4, 13),
                                  end=date(2027, 7, 2))
    cal = calendar_service.Calendar(country_code="ZA", year=2027, terms=(term2,), holidays=())

    async def fake_calendar(db_, cc, year):
        return cal if year == 2027 else None

    monkeypatch.setattr(calendar_service, "get_calendar", fake_calendar)
    _set(test_tenant, schedule={})
    await db.commit()
    await _learner(db, test_tenant, test_class, "Tendai")
    await _fee(db, test_tenant, "Term levy", "900", frequency="TERMLY")
    march = await billing_schedule.run_for_school(db, now=MARCH_1_9AM)
    assert march["created"] == 0  # holiday month: no term to bill
    april = await billing_schedule.run_for_school(db, now=datetime(2027, 4, 1, 9, tzinfo=UTC))
    may = await billing_schedule.run_for_school(db, now=datetime(2027, 5, 1, 9, tzinfo=UTC))
    assert april["created"] == 1 and may["created"] == 0
    assert may["already_billed"] == 0  # a term's later months aren't "already billed" noise
    [line] = await _fee_lines(db, test_tenant.id)
    assert line.period_key == "T2-2027" and "Term 2 2027" in line.description


async def test_weekly_and_once_off_fees_are_left_to_the_wizard(db, test_tenant, test_admin,
                                                               test_class):
    _set(test_tenant, schedule={})
    await db.commit()
    await _learner(db, test_tenant, test_class, "Tendai")
    await _fee(db, test_tenant, "Registration", "500", frequency="ONCE_OFF")
    await _fee(db, test_tenant, "Snacks", "50", frequency="WEEKLY")
    await _fee(db, test_tenant, "Annual levy", "1200", frequency="ANNUALLY")
    await billing_schedule.run_for_school(db, now=MARCH_1_9AM)
    lines = await _fee_lines(db, test_tenant.id)
    assert [l.period_key for l in lines] == ["Y2027"]


async def test_tenant_isolation(db, test_tenant, test_admin, test_class):
    """Running one school never bills another school's learners or uses
    its fees, and the run record lands on the right school."""
    other = await _school(db, "Other", schedule=None)
    other_learner = Student(id=uuid.uuid4(), tenant_id=other.id, first_name="Other",
                            last_name="School", is_active=True)
    db.add(other_learner)
    db.add(BillingFeeItem(id=uuid.uuid4(), tenant_id=other.id, name="Theirs", description="",
                          amount=Decimal("999"), frequency="MONTHLY", applies_to="ALL",
                          is_active=True, display_order=0))
    _set(test_tenant, schedule={})
    await db.commit()
    await _learner(db, test_tenant, test_class, "Tendai")
    await _fee(db, test_tenant, amount="3000")
    try:
        await billing_schedule.run_for_school(db, now=MARCH_1_9AM)
        [inv] = await _invoices(db, test_tenant.id)
        assert inv.total_amount == Decimal("3000.00")
        assert await _invoices(db, other.id) == []
        await db.refresh(other)
        assert billing_schedule.get_last_run(other) is None
    finally:
        await _drop(db, other)


# ---------------------------------------------------------------------------
# The job (through for_each_tenant: no user, one school failing)
# ---------------------------------------------------------------------------

async def _school(db, name, schedule=None) -> Tenant:
    tid = uuid.uuid4()
    t = Tenant(id=tid, name=f"{name} {tid.hex[:6]}", slug=f"rec-{tid.hex[:8]}",
               email=f"rec-{tid.hex[:8]}@example.com", education_type="PRIMARY_SCHOOL",
               settings={"features": {"billing": True}}, is_active=True,
               onboarding_completed=True)
    if schedule is not None:
        _set(t, schedule=schedule)
    db.add(t)
    db.add(User(id=uuid.uuid4(), tenant_id=tid, email=f"bursar-{tid.hex[:8]}@test.local",
                password_hash=hash_password("x"), first_name="Bursar", last_name=name,
                role=Role.SCHOOL_ADMIN.value, is_active=True, language="en"))
    await db.commit()
    return t


async def _drop(db, tenant):
    await db.execute(delete(Tenant).where(Tenant.id == tenant.id))
    await db.commit()


async def _as_worker():
    """Run the job as the worker would: no school or user in context."""
    tokens = (_tenant_id.set(None), _current_user_id.set(None), _current_user_role.set(None))
    try:
        return await job_definitions.billing_recurring({})
    finally:
        _tenant_id.reset(tokens[0])
        _current_user_id.reset(tokens[1])
        _current_user_role.reset(tokens[2])


async def test_job_runs_per_school_and_a_failing_school_does_not_stop_others(
        db, test_tenant, monkeypatch):
    good = await _school(db, "Good", schedule={"day_of_month": 1, "send_hour": 0})
    bad = await _school(db, "Bad", schedule={"day_of_month": 1, "send_hour": 0})
    for t in (good, bad):
        db.add(Student(id=uuid.uuid4(), tenant_id=t.id, first_name="Learner",
                       last_name=t.name, is_active=True))
        db.add(BillingFeeItem(id=uuid.uuid4(), tenant_id=t.id, name="Tuition", description="",
                              amount=Decimal("1000"), frequency="MONTHLY", applies_to="ALL",
                              is_active=True, display_order=0))
    await db.commit()

    real_runs = billing_schedule._billing_runs

    async def failing_for_bad(session, tenant, due):
        if tenant.id == bad.id:
            raise RuntimeError("calendar broke")
        return await real_runs(session, tenant, due)

    monkeypatch.setattr(billing_schedule, "_billing_runs", failing_for_bad)
    try:
        results = await _as_worker()
        assert results[str(bad.id)] == "failed"
        assert results[str(good.id)]["created"] == 1
        assert len(await _invoices(db, good.id)) == 1
        assert await _invoices(db, bad.id) == []
        await db.refresh(bad)
        last = billing_schedule.get_last_run(bad)
        assert last["error"] and "calendar broke" in last["error"] and last["created"] == 0
        # The test school (schedule off) was left alone.
        assert str(test_tenant.id) not in results
        # Next tick: the good school is done, the failed one tries again.
        monkeypatch.setattr(billing_schedule, "_billing_runs", real_runs)
        again = await _as_worker()
        assert str(good.id) not in again
        assert again[str(bad.id)]["created"] == 1 and again[str(bad.id)]["error"] is None
    finally:
        for t in (good, bad):
            await db.execute(delete(BillingInvoice).where(BillingInvoice.tenant_id == t.id))
            await db.commit()
            await _drop(db, t)


def test_job_is_registered_hourly():
    from app.jobs import get_job

    job = get_job("billing_recurring")
    assert job.scheduled and job.hour is None and job.minute == {5}


# ---------------------------------------------------------------------------
# Bill next month (owner-approved option)
# ---------------------------------------------------------------------------

NEXT = {"enabled": True, "day_of_month": 25, "send_hour": 7, "bill_for": "next_month"}
THIS_25 = {**NEXT, "bill_for": "this_month"}
THIS_1 = {**NEXT, "day_of_month": 1, "bill_for": "this_month"}


def test_clean_schedule_bill_for():
    base = {"day_of_month": "25", "send_hour": "6", "action": "draft", "due_in_days": "7"}
    assert billing_schedule.clean_schedule(enabled=True, bill_for="Next_Month", **base)[
        "bill_for"] == "next_month"
    with pytest.raises(ValidationException):
        billing_schedule.clean_schedule(enabled=True, bill_for="last_month", **base)


def test_next_month_is_due_on_the_run_day_for_the_following_month():
    assert _due(NEXT, datetime(2027, 2, 24, 23, tzinfo=UTC)) is None
    due = _due(NEXT, datetime(2027, 2, 25, 7, tzinfo=UTC))
    assert due.mode == "run" and due.period == "2027-03" and due.gap is None
    # Already billed March: later ticks only catch up learners for March.
    assert _due(NEXT, datetime(2027, 2, 26, 9, tzinfo=UTC),
                last={"period": "2027-03"}).mode == "catch_up"
    # In March before the 25th: March is done, April not yet due.
    assert _due(NEXT, datetime(2027, 3, 10, 9, tzinfo=UTC), last={"period": "2027-03"}) is None


def test_next_month_year_boundary():
    due = _due(NEXT, datetime(2027, 12, 25, 8, tzinfo=UTC), last={"period": "2027-12"})
    assert due.mode == "run" and due.period == "2028-01" and due.gap is None


def test_switching_this_to_next_never_bills_a_month_twice():
    # March billed as "this month" on 1 March; switched to next month.
    due = _due(NEXT, datetime(2027, 3, 25, 8, tzinfo=UTC), last={"period": "2027-03"})
    assert [m.period for m in due.months()] == ["2027-04"]


def test_switching_this_to_next_late_fills_the_gap_month():
    # March billed as "this month"; switched to next month only in April:
    # April would be skipped silently, so the 25 April run bills April + May.
    due = _due(NEXT, datetime(2027, 4, 25, 8, tzinfo=UTC), last={"period": "2027-03"})
    assert [m.period for m in due.months()] == ["2027-04", "2027-05"]


def test_switching_next_back_to_this_never_rebills():
    # April billed on 25 March ("next month"); switched back to this month.
    assert _due(THIS_25, datetime(2027, 3, 26, 9, tzinfo=UTC), last={"period": "2027-04"}) is None
    assert _due(THIS_1, datetime(2027, 4, 1, 9, tzinfo=UTC),
                last={"period": "2027-04"}).mode == "catch_up"
    due = _due(THIS_1, datetime(2027, 5, 1, 9, tzinfo=UTC), last={"period": "2027-04"})
    assert due.mode == "run" and due.period == "2027-05" and due.gap is None


def test_failed_run_keeps_the_billed_month_so_the_retry_repeats_it():
    due = _due(NEXT, datetime(2027, 4, 25, 9, tzinfo=UTC),
               last={"period": "2027-03", "failed_period": "2027-05", "error": "boom"})
    assert [m.period for m in due.months()] == ["2027-04", "2027-05"]


async def _periods(db, tenant_id) -> list[str]:
    return sorted(line.period_key for line in await _fee_lines(db, tenant_id))


async def test_next_month_run_bills_the_coming_month(db, test_tenant, test_admin, test_class):
    _set(test_tenant, schedule=NEXT, prorate=True)
    await db.commit()
    full = await _learner(db, test_tenant, test_class, "Tendai", enrolled=date(2027, 1, 10))
    joiner = await _learner(db, test_tenant, test_class, "Rudo", enrolled=date(2027, 3, 16))
    later = await _learner(db, test_tenant, test_class, "Farai", enrolled=date(2027, 4, 2))
    await _fee(db, test_tenant, amount="3100")
    record = await billing_schedule.run_for_school(db, now=datetime(2027, 2, 25, 8, tzinfo=UTC))
    assert record["period"] == "2027-03" and record["months"] == ["2027-03"]
    by_student = {i.student_id: i for i in await _invoices(db, test_tenant.id)}
    assert by_student[full.id].billing_period_start == date(2027, 3, 1)
    assert by_student[full.id].billing_period_end == date(2027, 3, 31)
    assert by_student[full.id].due_date == date(2027, 3, 4)  # 25 Feb + 7 days
    assert by_student[full.id].total_amount == Decimal("3100.00")
    assert by_student[joiner.id].total_amount == Decimal("1600.00")  # pro rata in March
    assert later.id not in by_student
    assert await _periods(db, test_tenant.id) == ["M2027-03", "M2027-03"]


async def test_db_switch_this_to_next_same_month(db, test_tenant, test_admin, test_class):
    _set(test_tenant, schedule=THIS_1)
    await db.commit()
    await _learner(db, test_tenant, test_class, "Tendai")
    await _fee(db, test_tenant)
    await billing_schedule.run_for_school(db, now=datetime(2027, 3, 1, 9, tzinfo=UTC))
    _set(test_tenant, schedule=NEXT)
    await db.commit()
    record = await billing_schedule.run_for_school(db, now=datetime(2027, 3, 25, 9, tzinfo=UTC))
    assert record["months"] == ["2027-04"] and record["created"] == 1
    assert await _periods(db, test_tenant.id) == ["M2027-03", "M2027-04"]


async def test_db_switch_this_to_next_late_bills_the_gap(db, test_tenant, test_admin,
                                                       test_class):
    _set(test_tenant, schedule=THIS_1)
    await db.commit()
    await _learner(db, test_tenant, test_class, "Tendai")
    await _fee(db, test_tenant)
    await billing_schedule.run_for_school(db, now=datetime(2027, 3, 1, 9, tzinfo=UTC))
    _set(test_tenant, schedule=NEXT)
    await db.commit()
    record = await billing_schedule.run_for_school(db, now=datetime(2027, 4, 25, 9, tzinfo=UTC))
    assert record["months"] == ["2027-04", "2027-05"] and record["created"] == 2
    assert record["period"] == "2027-05"
    assert await _periods(db, test_tenant.id) == ["M2027-03", "M2027-04", "M2027-05"]


async def test_db_switch_next_back_to_this(db, test_tenant, test_admin, test_class):
    _set(test_tenant, schedule=NEXT)
    await db.commit()
    await _learner(db, test_tenant, test_class, "Tendai")
    await _fee(db, test_tenant)
    await billing_schedule.run_for_school(db, now=datetime(2027, 3, 25, 9, tzinfo=UTC))
    _set(test_tenant, schedule=THIS_1)
    await db.commit()
    assert await billing_schedule.run_for_school(
        db, now=datetime(2027, 4, 1, 9, tzinfo=UTC)) is None
    assert await _periods(db, test_tenant.id) == ["M2027-04"]
    may = await billing_schedule.run_for_school(db, now=datetime(2027, 5, 1, 9, tzinfo=UTC))
    assert may["months"] == ["2027-05"]
    assert await _periods(db, test_tenant.id) == ["M2027-04", "M2027-05"]


async def test_db_next_month_over_the_year_end(db, test_tenant, test_admin, test_class):
    _set(test_tenant, schedule=NEXT)
    await db.commit()
    await _learner(db, test_tenant, test_class, "Tendai")
    await _fee(db, test_tenant)
    await _fee(db, test_tenant, "Annual levy", "1200", frequency="ANNUALLY")
    record = await billing_schedule.run_for_school(db, now=datetime(2027, 12, 25, 9, tzinfo=UTC))
    assert record["period"] == "2028-01"
    assert await _periods(db, test_tenant.id) == ["M2028-01", "Y2028"]
    [inv] = await _invoices(db, test_tenant.id)
    assert inv.billing_period_start == date(2028, 1, 1)


async def test_next_month_bills_a_term_starting_next_month(db, test_tenant, test_admin,
                                                         test_class, monkeypatch):
    from app.services import calendar_service

    term2 = calendar_service.Term(number=2, name="Term 2", start=date(2027, 4, 13),
                                  end=date(2027, 7, 2))
    cal = calendar_service.Calendar(country_code="ZA", year=2027, terms=(term2,), holidays=())

    async def fake_calendar(db_, cc, year):
        return cal if year == 2027 else None

    monkeypatch.setattr(calendar_service, "get_calendar", fake_calendar)
    _set(test_tenant, schedule=NEXT)
    await db.commit()
    await _learner(db, test_tenant, test_class, "Tendai")
    await _fee(db, test_tenant, "Term levy", "900", frequency="TERMLY")
    record = await billing_schedule.run_for_school(db, now=datetime(2027, 3, 25, 9, tzinfo=UTC))
    assert record["period"] == "2027-04" and record["created"] == 1
    assert await _periods(db, test_tenant.id) == ["T2-2027"]
