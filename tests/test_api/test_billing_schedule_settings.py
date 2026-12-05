"""Settings -> Billing: the "Send invoices automatically" card
(school-finance phase 3)."""

import uuid
from datetime import datetime, timezone

from app.models.user import Role, User
from app.utils.security import hash_password
from tests.test_api.test_fee_setup_api import _billing_on, _client


async def _post(user, data):
    async with _client(user) as c:
        return await c.post("/settings/billing/schedule", data=data)


async def test_card_shows_off_by_default(db, test_tenant, test_admin):
    await _billing_on(db, test_tenant)
    async with _client(test_admin) as c:
        page = (await c.get("/settings/billing")).text
    assert "Send invoices automatically" in page
    assert 'name="schedule_enabled"' in page and "checked" not in page.split(
        'id="schedule_enabled"')[1].split(">")[0]
    assert "Last run: not run yet." in page


async def test_save_schedule(db, test_tenant, test_admin):
    await _billing_on(db, test_tenant)
    resp = await _post(test_admin, {
        "schedule_enabled": "on", "schedule_day_of_month": "25", "schedule_send_hour": "6",
        "schedule_action": "send", "schedule_due_in_days": "10",
    })
    assert resp.status_code == 302
    await db.refresh(test_tenant)
    saved = test_tenant.settings["billing"]["schedule"]
    assert saved == {"enabled": True, "day_of_month": 25, "send_hour": 6, "action": "send",
                     "due_in_days": 10, "bill_for": "this_month", "enabled_by": str(test_admin.id)}
    # Saving the rest of the billing settings keeps the schedule.
    async with _client(test_admin) as c:
        await c.post("/settings/billing", data={
            "billing_currency": "USD", "billing_overdue_reminder_interval_days": "7"})
    await db.refresh(test_tenant)
    assert test_tenant.settings["billing"]["schedule"]["day_of_month"] == 25


async def test_bad_values_are_refused_with_a_plain_message(db, test_tenant, test_admin):
    await _billing_on(db, test_tenant)
    resp = await _post(test_admin, {
        "schedule_enabled": "on", "schedule_day_of_month": "31", "schedule_send_hour": "6",
        "schedule_action": "draft", "schedule_due_in_days": "7",
    })
    assert resp.status_code == 422
    assert "The day of the month must be from 1 to 28" in resp.text
    await db.refresh(test_tenant)
    assert "schedule" not in (test_tenant.settings.get("billing") or {})


async def test_last_run_shown(db, test_tenant, test_admin):
    from sqlalchemy.orm.attributes import flag_modified

    await _billing_on(db, test_tenant)
    settings = dict(test_tenant.settings)
    settings["billing"] = {**(settings.get("billing") or {}), "schedule_last_run": {
        "period": "2027-03", "ran_at": datetime(2027, 3, 1, 7, tzinfo=timezone.utc).isoformat(),
        "action": "draft", "created": 42, "already_billed": 3, "without_parent": 0,
        "added_later": 0, "error": None,
    }}
    test_tenant.settings = settings
    flag_modified(test_tenant, "settings")
    await db.commit()
    async with _client(test_admin) as c:
        page = (await c.get("/settings/billing")).text
    assert "Last run: 1 March (March 2027 fees)" in page
    assert "42 invoices created as drafts" in page and "3 fees already invoiced (skipped)" in page


async def test_teacher_cannot_save(db, test_tenant, test_admin):
    await _billing_on(db, test_tenant)
    teacher = User(id=uuid.uuid4(), tenant_id=test_tenant.id,
                   email=f"t-{uuid.uuid4().hex[:8]}@test.local", password_hash=hash_password("x"),
                   first_name="T", last_name="Teacher", role=Role.TEACHER.value, is_active=True,
                   language="en")
    db.add(teacher)
    await db.commit()
    resp = await _post(teacher, {"schedule_enabled": "on", "schedule_day_of_month": "1",
                                 "schedule_send_hour": "7", "schedule_action": "send",
                                 "schedule_due_in_days": "7"})
    assert resp.status_code in (302, 303, 403)
    await db.refresh(test_tenant)
    assert "schedule" not in (test_tenant.settings.get("billing") or {})


async def test_bill_next_month_option(db, test_tenant, test_admin):
    await _billing_on(db, test_tenant)
    async with _client(test_admin) as c:
        page = (await c.get("/settings/billing")).text
    assert "Which month&#39;s fees" in page or "Which month's fees" in page
    assert "the 25th for the coming month" in page
    # This month is the default.
    assert "checked" in page.split('id="schedule_bill_for_this"')[1].split(">")[0]
    resp = await _post(test_admin, {
        "schedule_enabled": "on", "schedule_day_of_month": "25", "schedule_send_hour": "6",
        "schedule_action": "draft", "schedule_due_in_days": "7",
        "schedule_bill_for": "next_month",
    })
    assert resp.status_code == 302
    await db.refresh(test_tenant)
    assert test_tenant.settings["billing"]["schedule"]["bill_for"] == "next_month"
    async with _client(test_admin) as c:
        page = (await c.get("/settings/billing")).text
    radio = page.split('id="schedule_bill_for_next"')[1].split(">")[0]
    assert "checked" in radio

    bad = await _post(test_admin, {
        "schedule_enabled": "on", "schedule_day_of_month": "25", "schedule_send_hour": "6",
        "schedule_action": "draft", "schedule_due_in_days": "7",
        "schedule_bill_for": "last_month",
    })
    assert bad.status_code == 422 and "this month or next month" in bad.text
    await db.refresh(test_tenant)
    assert test_tenant.settings["billing"]["schedule"]["bill_for"] == "next_month"


async def test_last_run_names_every_billed_month(db, test_tenant, test_admin):
    from sqlalchemy.orm.attributes import flag_modified

    await _billing_on(db, test_tenant)
    settings = dict(test_tenant.settings)
    settings["billing"] = {**(settings.get("billing") or {}), "schedule_last_run": {
        "period": "2027-05", "months": ["2027-04", "2027-05"],
        "ran_at": datetime(2027, 4, 25, 7, tzinfo=timezone.utc).isoformat(),
        "action": "send", "created": 84, "already_billed": 0, "without_parent": 0,
        "added_later": 0, "error": None,
    }}
    test_tenant.settings = settings
    flag_modified(test_tenant, "settings")
    await db.commit()
    async with _client(test_admin) as c:
        page = (await c.get("/settings/billing")).text
    assert "Last run: 25 April (April 2027 and May 2027 fees)" in page
    assert "84 invoices sent" in page
