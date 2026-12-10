"""Payment reminders (school-finance phase 4).

Real database; email and WhatsApp faked (the same fakes the outbox
fan-out tests use). Covers: each step once per channel across repeated
runs and outbox retries, school-timezone dates, send hour, paid /
cancelled / draft skipped, holds, opt-outs, the old overdue setting
migrated, the invoice message timeline, tenant isolation, the API and
pages, single invoice sends and receipts through the outbox, and the
migration up/down.
"""

from __future__ import annotations

import contextlib
import importlib.util
import subprocess
import sys
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text, update
from sqlalchemy.orm.attributes import flag_modified

from app.database import async_session_factory
from app.models import BillingInvoice, NotificationOutbox, Tenant, User
from app.models.billing_reminder import BillingReminderHold, BillingReminderLog
from app.models.notification import Notification
from app.models.student import ParentStudent
from app.services import billing_reminder_service as reminders
from app.utils.security import create_access_token
from app.utils.tenant_context import _current_user_id, _current_user_role, _tenant_id
from tests.test_services.test_outbox_fanout import (
    acting,
    drain,
    drop_school,
    install_fakes,
    make_school,
)

ROOT = Path(__file__).resolve().parents[2]
DUE = date(2027, 1, 20)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

@pytest.fixture
def providers(monkeypatch):
    p = install_fakes(monkeypatch)
    wa = p.wa_svc
    wa.fail_all = False

    async def send_invoice_overdue(phone, **kw):
        if wa.fail_all or not wa.bespoke_ok:
            wa.last_send_error = "HTTP 400: template not approved"
            return None
        return wa._ok(("invoice_overdue", phone, kw.get("formatted_balance")))

    async def send_payment_received(phone, **kw):
        return wa._ok(("payment_received", phone, kw.get("formatted_amount")))

    original_announcement = wa.send_announcement

    async def send_announcement(phone, school, subject, language="en"):
        if wa.fail_all:
            wa.last_send_error = "HTTP 400: recipient not on WhatsApp"
            return None
        return await original_announcement(phone, school, subject, language)

    wa.send_invoice_overdue = send_invoice_overdue
    wa.send_payment_received = send_payment_received
    wa.send_announcement = send_announcement
    return p


@pytest_asyncio.fixture
async def school(db):
    s = await make_school(db, 3)
    try:
        yield s
    finally:
        await drop_school(db, s)


@pytest_asyncio.fixture
async def other_school(db):
    s = await make_school(db, 1)
    try:
        yield s
    finally:
        await drop_school(db, s)


async def set_policy(db, s, steps, *, send_hour=8, enabled=True, tz=None, legacy=None):
    tenant = await db.get(Tenant, s["tenant_id"])
    settings = dict(tenant.settings or {})
    billing = dict(settings.get("billing") or {})
    if steps is None:
        billing.pop("reminders", None)
    else:
        billing["reminders"] = {"enabled": enabled, "send_hour": send_hour,
                                "steps": [{"offset_days": o, "channels": list(ch)} for o, ch in steps]}
    settings["billing"] = billing
    if tz:
        settings["timezone"] = tz
    if legacy is not None:
        settings.update(legacy)
    tenant.settings = settings
    flag_modified(tenant, "settings")
    await db.commit()


_numbers = iter(range(1, 10_000))


async def add_invoice(db, s, kid=0, *, due=DUE, status="SENT", balance="500.00") -> BillingInvoice:
    amount = Decimal(balance)
    inv = BillingInvoice(
        id=uuid.uuid4(), tenant_id=s["tenant_id"], student_id=s["kids"][kid].id,
        invoice_number=f"INV-2027-{next(_numbers):04d}", due_date=due,
        subtotal=amount, total_amount=amount, amount_paid=Decimal("0"), balance=amount,
        status=status, created_by=s["admin"].id,
        sent_at=None if status == "DRAFT" else datetime.now(timezone.utc),
    )
    db.add(inv)
    await db.commit()
    return inv


@contextlib.contextmanager
def as_job(tenant_id):
    tokens = (_tenant_id.set(tenant_id), _current_user_id.set(None), _current_user_role.set(None))
    try:
        yield
    finally:
        _tenant_id.reset(tokens[0])
        _current_user_id.reset(tokens[1])
        _current_user_role.reset(tokens[2])


async def run(s, local: datetime, tz="Africa/Harare"):
    """One reminder pass as the job would run it, at a school-local time."""
    from app.services import notification_outbox_service as outbox

    when = local.replace(tzinfo=ZoneInfo(tz))
    with as_job(s["tenant_id"]):
        async with async_session_factory() as session:
            stats = await reminders.run_due_reminders(session, s["tenant_id"], now=when)
            await session.commit()
            await outbox.kick_pending(session)
    return stats


def at(d: date, hour=9) -> datetime:
    return datetime(d.year, d.month, d.day, hour, 0)


async def log_rows(db, tenant_id):
    await db.commit()
    rows = list((await db.execute(select(BillingReminderLog).where(
        BillingReminderLog.tenant_id == tenant_id))).scalars())
    await db.commit()
    return rows


async def outbox_rows(db, tenant_id, kind=None):
    await db.commit()
    q = select(NotificationOutbox).where(NotificationOutbox.tenant_id == tenant_id)
    if kind:
        q = q.where(NotificationOutbox.kind == kind)
    rows = list((await db.execute(q.execution_options(populate_existing=True))).scalars())
    await db.commit()
    return rows


async def in_app(db, tenant_id, ntype):
    await db.commit()
    rows = list((await db.execute(select(Notification).where(
        Notification.tenant_id == tenant_id, Notification.notification_type == ntype))).scalars())
    await db.commit()
    return rows


def client(user: User) -> httpx.AsyncClient:
    from app.main import app

    token = create_access_token(user.id, user.tenant_id, user.role, f"{user.first_name} {user.last_name}")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                             cookies={"access_token": token}, headers={"Accept": "application/json"})


API = "/api/v1/billing"


# ---------------------------------------------------------------------------
# Pure rules
# ---------------------------------------------------------------------------

def test_due_step_rules():
    steps = [{"offset_days": o, "channels": ["EMAIL"]} for o in (-3, 0, 3, 7)]
    due = date(2027, 1, 20)
    assert reminders.due_step(steps, due, date(2027, 1, 16)) is None           # nothing yet
    assert reminders.due_step(steps, due, date(2027, 1, 17))["offset_days"] == -3
    assert reminders.due_step(steps, due, date(2027, 1, 20))["offset_days"] == 0
    assert reminders.due_step(steps, due, date(2027, 1, 22)) is None           # "due on the 20th" never late
    assert reminders.due_step(steps, due, date(2027, 1, 23))["offset_days"] == 3
    assert reminders.due_step(steps, due, date(2027, 3, 1))["offset_days"] == 7  # latest overdue step
    only_before = [{"offset_days": -3, "channels": ["EMAIL"]}]
    assert reminders.due_step(only_before, due, date(2027, 1, 19))["offset_days"] == -3  # 2 days late: ok
    assert reminders.due_step(only_before, due, date(2027, 1, 21)) is None


def test_policy_validation_and_words():
    from app.exceptions import ValidationException

    p = reminders.normalise_policy({"enabled": True, "send_hour": 9, "steps": [
        {"offset_days": 7, "channels": ["EMAIL", "SMS"]}, {"offset_days": -3, "channels": ["IN_APP"]},
        {"offset_days": 14, "channels": []}]})
    assert p["steps"] == [{"offset_days": -3, "channels": ["IN_APP"]},
                          {"offset_days": 7, "channels": ["EMAIL"]}]
    for bad in ({"enabled": True, "send_hour": 23, "steps": []},
                {"enabled": True, "send_hour": 8, "steps": []},
                {"enabled": True, "send_hour": 8, "steps": [{"offset_days": 400, "channels": ["EMAIL"]}]},
                {"enabled": True, "send_hour": 8, "steps": [{"offset_days": 3, "channels": ["EMAIL"]},
                                                            {"offset_days": 3, "channels": ["IN_APP"]}]}):
        with pytest.raises(ValidationException):
            reminders.normalise_policy(bad)
    assert reminders.describe_step(-1) == "1 day before the due date"
    assert reminders.describe_step(0) == "On the due date"
    assert reminders.describe_step(14) == "14 days after the due date"
    assert reminders.default_policy()["enabled"] is False


def test_old_overdue_setting_becomes_an_equivalent_policy():
    tenant = type("T", (), {"settings": {"billing_overdue_reminders_enabled": True,
                                         "billing_overdue_reminder_interval_days": 7}})()
    policy = reminders.get_policy(tenant)
    assert policy["enabled"] and policy.get("migrated_from_overdue_reminders")
    assert [s["offset_days"] for s in policy["steps"]] == [1, 8, 15, 22, 29, 36, 43, 50, 57, 64, 71, 78]
    assert all(s["channels"] == ["IN_APP", "EMAIL", "WHATSAPP"] for s in policy["steps"])
    off = type("T", (), {"settings": {"billing_overdue_reminders_enabled": False}})()
    assert reminders.get_policy(off)["enabled"] is False
    # The migration writes the same policy.
    spec = importlib.util.spec_from_file_location(
        "m000401", ROOT / "alembic/versions/20261205_000401_billing_reminders.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    for n in (1, 7, 30, "x", None):
        assert mod._legacy_policy(n) == reminders.policy_from_legacy(n)


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------

async def test_each_step_fires_once_per_channel_across_runs_and_retries(db, school, providers, monkeypatch):
    s = school
    await set_policy(db, s, [(-3, ("IN_APP", "EMAIL")), (3, ("IN_APP", "EMAIL", "WHATSAPP"))])
    inv = await add_invoice(db, s)

    # Three days before: friendly reminder in the app and by email.
    first = await run(s, at(DUE - timedelta(days=3)))
    assert first["invoices"] == 1 and first["in_app"] == 1 and first["email"] == 1
    assert await run(s, at(DUE - timedelta(days=3), 10)) is None      # next hour: nothing
    assert await run(s, at(DUE - timedelta(days=2))) is None          # next day: nothing
    assert len(await in_app(db, s["tenant_id"], "INVOICE_REMINDER")) == 1

    # The email provider is down for the first attempt: the outbox retries.
    from app.services.email_service import EmailService

    real_send = EmailService.send
    calls = {"n": 0}

    async def flaky(self, to, subject, template_name, context, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("SMTP down")
        return await real_send(self, to, subject, template_name, context, **kw)

    monkeypatch.setattr(EmailService, "send", flaky)
    await drain(s["tenant_id"])
    [row] = await outbox_rows(db, s["tenant_id"], "fee_reminder")
    assert row.status == "PENDING" and row.attempts == 1 and providers.email == []
    assert await run(s, at(DUE - timedelta(days=3), 11)) is None      # a re-run mid-retry adds nothing
    await db.execute(update(NotificationOutbox).where(NotificationOutbox.id == row.id)
                     .values(next_attempt_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
    await db.commit()
    await drain(s["tenant_id"])
    await drain(s["tenant_id"])
    [row] = await outbox_rows(db, s["tenant_id"], "fee_reminder")
    assert row.status == "SENT" and row.attempts == 2
    [email] = providers.email
    assert email[1] == s["parents"][0].email and email[3] == "invoice_overdue.html"
    assert email[2].startswith("Friendly reminder")                    # the school's friendly wording

    # Three days after: overdue reminder on all three channels, once.
    later = await run(s, at(DUE + timedelta(days=3)))
    assert later == {"invoices": 1, "in_app": 1, "email": 1, "whatsapp": 1}
    assert await run(s, at(DUE + timedelta(days=3), 15)) is None
    assert await run(s, at(DUE + timedelta(days=9))) is None
    await drain(s["tenant_id"])
    await drain(s["tenant_id"])
    assert len(providers.email) == 2
    assert [w[0] for w in providers.wa] == ["invoice_overdue"]
    logs = await log_rows(db, s["tenant_id"])
    assert sorted((r.step_key, r.channel) for r in logs) == [
        ("d+3", "EMAIL"), ("d+3", "IN_APP"), ("d+3", "WHATSAPP"), ("d-3", "EMAIL"), ("d-3", "IN_APP")]
    assert all(r.invoice_id == inv.id for r in logs)
    assert next(r for r in logs if r.channel == "EMAIL" and r.step_key == "d-3").outbox_id == row.id


async def test_steps_follow_the_school_timezone_and_send_hour(db, school, providers):
    s = school
    tz = "Pacific/Auckland"  # UTC+13 in January: its day starts while UTC is still on yesterday
    await set_policy(db, s, [(-3, ("EMAIL",)), (2, ("EMAIL",))], send_hour=8, tz=tz)
    await add_invoice(db, s)
    step_day = DUE - timedelta(days=3)
    assert await run(s, at(step_day, 7), tz) is None                 # before the send hour
    utc = at(step_day, 9).replace(tzinfo=ZoneInfo(tz)).astimezone(timezone.utc)
    assert utc.date() == step_day - timedelta(days=1)                 # UTC still says the day before
    assert (await run(s, at(step_day, 9), tz))["email"] == 1
    assert await run(s, at(DUE + timedelta(days=2), 22), tz) is None  # quiet in the evening
    stats = await run(s, at(DUE + timedelta(days=2), 8), tz)
    assert stats["email"] == 1
    rows = await outbox_rows(db, s["tenant_id"], "fee_reminder")
    assert sorted((r.payload["template_key"], r.payload["overdue"]) for r in rows) == [
        ("overdue_reminder", True), ("payment_reminder", False)]


async def test_paid_cancelled_and_draft_invoices_are_never_reminded(db, school, providers):
    s = school
    await set_policy(db, s, [(0, ("IN_APP", "EMAIL", "WHATSAPP")), (3, ("IN_APP", "EMAIL", "WHATSAPP"))])
    await add_invoice(db, s, 0, status="PAID", balance="0.00")
    await add_invoice(db, s, 1, status="CANCELLED")
    await add_invoice(db, s, 2, status="DRAFT")
    assert await run(s, at(DUE)) is None
    assert await run(s, at(DUE + timedelta(days=3))) is None
    assert await log_rows(db, s["tenant_id"]) == []
    assert await outbox_rows(db, s["tenant_id"]) == []


async def test_reminder_paid_before_it_goes_out_is_dropped(db, school, providers):
    s = school
    await set_policy(db, s, [(3, ("EMAIL", "WHATSAPP"))])
    inv = await add_invoice(db, s)
    await run(s, at(DUE + timedelta(days=3)))
    await db.execute(update(BillingInvoice).where(BillingInvoice.id == inv.id)
                     .values(status="PAID", balance=Decimal("0"), amount_paid=inv.total_amount))
    await db.commit()
    await drain(s["tenant_id"])
    assert providers.sends == 0
    rows = await outbox_rows(db, s["tenant_id"], "fee_reminder")
    assert {r.status for r in rows} == {"SKIPPED"}
    assert "Paid or cancelled" in rows[0].last_error


async def test_hold_pauses_reminders_until_the_date(db, school, providers):
    s = school
    await set_policy(db, s, [(3, ("IN_APP", "EMAIL"))])
    # Kid 1 is kid 0's sibling (same parent).
    db.add(ParentStudent(id=uuid.uuid4(), parent_id=s["parents"][0].id, student_id=s["kids"][1].id,
                         relationship_type="PARENT", is_primary=False))
    await db.commit()
    await add_invoice(db, s, 0)
    await add_invoice(db, s, 1)
    with acting(s["admin"]):
        async with async_session_factory() as session:
            holds = await reminders.create_hold(session, s["kids"][0].id, DUE + timedelta(days=5),
                                                "Agreed to pay on the 25th", include_siblings=True)
            await session.commit()
    assert {h.student_id for h in holds} == {s["kids"][0].id, s["kids"][1].id}

    assert (await run(s, at(DUE + timedelta(days=3)))) == {"held": 2}
    assert (await run(s, at(DUE + timedelta(days=5)))) == {"held": 2}   # the hold's last day
    resumed = await run(s, at(DUE + timedelta(days=6)))
    assert resumed["invoices"] == 2 and resumed["email"] == 3   # kid 1 has two parents

    from app.exceptions import ValidationException

    with acting(s["admin"]):
        async with async_session_factory() as session:
            with pytest.raises(ValidationException):
                await reminders.create_hold(session, s["kids"][2].id, date.today() - timedelta(days=1), "x")
            with pytest.raises(ValidationException):
                await reminders.create_hold(session, s["kids"][2].id, date.today() + timedelta(days=3), "  ")


async def test_email_opt_out_and_whatsapp_gate_are_honoured(db, school, providers):
    s = school
    await set_policy(db, s, [(3, ("EMAIL", "WHATSAPP"))])
    for i in (0, 1):
        await add_invoice(db, s, i)
    await db.execute(update(User).where(User.id == s["parents"][0].id).values(email_opted_in=False))
    await db.execute(update(User).where(User.id == s["parents"][1].id).values(whatsapp_opted_in=False))
    await db.commit()
    await run(s, at(DUE + timedelta(days=3)))
    await drain(s["tenant_id"])
    sent_to = {e[1] for e in providers.email}
    assert sent_to == {s["parents"][1].email}
    assert {w[1] for w in providers.wa} == {s["parents"][0].whatsapp_phone}
    rows = await outbox_rows(db, s["tenant_id"], "fee_reminder")
    skipped = {(r.channel, r.recipient_user_id) for r in rows if r.status == "SKIPPED"}
    assert skipped == {("EMAIL", s["parents"][0].id), ("WHATSAPP", s["parents"][1].id)}


async def test_old_overdue_setting_keeps_working_without_a_saved_policy(db, school, providers):
    s = school
    await set_policy(db, s, None, legacy={"billing_overdue_reminders_enabled": True,
                                          "billing_overdue_reminder_interval_days": 7})
    await add_invoice(db, s)
    assert (await run(s, at(DUE + timedelta(days=1))))["email"] == 1
    assert await run(s, at(DUE + timedelta(days=4))) is None
    assert (await run(s, at(DUE + timedelta(days=8))))["email"] == 1
    # Saving the policy page makes it the school's own (and keeps the old switch in step).
    with as_job(s["tenant_id"]):
        async with async_session_factory() as session:
            saved = await reminders.save_policy(session, {"enabled": False, "send_hour": 8, "steps": []})
            await session.commit()
    assert saved == {"enabled": False, "send_hour": 8, "steps": []}
    tenant = await db.get(Tenant, s["tenant_id"])
    await db.refresh(tenant)
    assert tenant.settings["billing_overdue_reminders_enabled"] is False
    assert await run(s, at(DUE + timedelta(days=15))) is None


async def test_timeline_shows_sent_failed_skipped_and_in_app(db, school, providers):
    s = school
    await set_policy(db, s, [(3, ("IN_APP", "EMAIL", "WHATSAPP"))])
    inv = await add_invoice(db, s)
    await db.execute(update(User).where(User.id == s["parents"][0].id).values(email_opted_in=True))
    await db.commit()
    await run(s, at(DUE + timedelta(days=3)))
    providers.wa_svc.fail_all = True
    await drain(s["tenant_id"])
    with acting(s["admin"]):
        async with async_session_factory() as session:
            invoice = await session.get(BillingInvoice, inv.id)
            entries = await reminders.invoice_timeline(session, invoice)
    by_channel = {e.channel: e for e in entries}
    assert by_channel["Email"].status == "Sent" and by_channel["Email"].tone == "ok"
    assert by_channel["WhatsApp"].status == "Could not be sent" and by_channel["WhatsApp"].tone == "fail"
    assert by_channel["In the app"].status == "Shown in the app"
    assert all(e.what.startswith("Overdue reminder") for e in entries)
    assert by_channel["Email"].what == "Overdue reminder (3 days after the due date)"
    assert by_channel["Email"].recipient == f"{s['parents'][0].first_name} Test"
    assert by_channel["Email"].when.utcoffset() == timedelta(hours=2)   # school time (Harare)

    # The invoice page shows it to the bursar.
    async with client(s["admin"]) as c:
        page = await c.get(f"/billing/invoices/{inv.id}", headers={"Accept": "text/html"})
        api = await c.get(f"{API}/invoices/{inv.id}/messages")
    assert page.status_code == 200 and "Messages sent" in page.text and "Could not be sent" in page.text
    assert api.status_code == 200 and len(api.json()["data"]) == 3


async def test_tenant_isolation(db, school, other_school, providers):
    a, b = school, other_school
    await set_policy(db, a, [(3, ("IN_APP", "EMAIL"))])
    await set_policy(db, b, [(3, ("IN_APP", "EMAIL"))])
    await add_invoice(db, a)
    inv_b = await add_invoice(db, b)
    await run(a, at(DUE + timedelta(days=3)))
    assert len(await log_rows(db, a["tenant_id"])) == 2
    assert await log_rows(db, b["tenant_id"]) == []
    assert await outbox_rows(db, b["tenant_id"]) == []
    # School A's admin can't see or pause school B's learner / invoice.
    async with client(a["admin"]) as c:
        assert (await c.get(f"{API}/invoices/{inv_b.id}/messages")).status_code == 404
        r = await c.post(f"{API}/students/{b['kids'][0].id}/reminder-holds",
                         json={"until_date": (date.today() + timedelta(days=5)).isoformat(), "reason": "x"})
        assert r.status_code == 404
        assert (await c.get(f"{API}/students/{b['kids'][0].id}/reminder-holds")).status_code == 404
    with acting(b["admin"]):
        async with async_session_factory() as session:
            await reminders.create_hold(session, b["kids"][0].id, date.today() + timedelta(days=5), "Plan")
            await session.commit()
            [hold] = await reminders.list_holds(session, b["kids"][0].id)
    async with client(a["admin"]) as c:
        assert (await c.delete(f"{API}/reminder-holds/{hold.id}")).status_code == 404


# ---------------------------------------------------------------------------
# API and pages
# ---------------------------------------------------------------------------

async def test_policy_api_round_trip_and_permissions(db, school, providers):
    s = school
    async with client(s["admin"]) as c:
        r = await c.get(f"{API}/reminder-policy")
        assert r.status_code == 200 and r.json()["data"]["enabled"] is False
        body = {"enabled": True, "send_hour": 7,
                "steps": [{"offset_days": 7, "channels": ["EMAIL", "WHATSAPP"]},
                          {"offset_days": -2, "channels": ["IN_APP"]}]}
        r = await c.put(f"{API}/reminder-policy", json=body)
        assert r.status_code == 200, r.text
        assert [x["offset_days"] for x in r.json()["data"]["steps"]] == [-2, 7]
        bad = await c.put(f"{API}/reminder-policy", json={**body, "send_hour": 23})
        assert bad.status_code in (400, 422)
        page = await c.get("/settings/payment-reminders", headers={"Accept": "text/html"})
        assert page.status_code == 200 and "Send payment reminders automatically" in page.text
        billing = await c.get("/settings/billing", headers={"Accept": "text/html"})
        assert "Set payment reminders" in billing.text and "They are <strong>on</strong>" in billing.text
    async with client(s["teacher"]) as c:
        assert (await c.get(f"{API}/reminder-policy")).status_code == 403
        assert (await c.put(f"{API}/reminder-policy", json=body)).status_code == 403


async def test_hold_api_and_learner_page(db, school, providers):
    s = school
    kid = s["kids"][0]
    until = date.today() + timedelta(days=10)
    async with client(s["admin"]) as c:
        page = await c.get(f"/billing/students/{kid.id}/fees", headers={"Accept": "text/html"})
        assert page.status_code == 200 and "Pause reminders until" in page.text
        r = await c.post(f"{API}/students/{kid.id}/reminder-holds",
                         json={"until_date": until.isoformat(), "reason": "Agreed date"})
        assert r.status_code == 200, r.text
        assert "Reminders paused until" in r.json()["message"]
        page = await c.get(f"/billing/students/{kid.id}/fees", headers={"Accept": "text/html"})
        assert f"Paused until {until.strftime('%d %b %Y')}" in page.text and "Agreed date" in page.text
        hold_id = r.json()["data"][0]["id"]
        assert (await c.delete(f"{API}/reminder-holds/{hold_id}")).status_code == 200
        assert (await c.delete(f"{API}/reminder-holds/{hold_id}")).status_code == 404
        rows = (await c.get(f"{API}/students/{kid.id}/reminder-holds")).json()["data"]
        assert len(rows) == 1 and rows[0]["deleted_at"] is not None
    async with client(s["teacher"]) as c:
        r = await c.post(f"{API}/students/{kid.id}/reminder-holds",
                         json={"until_date": until.isoformat(), "reason": "x"})
        assert r.status_code == 403
    await db.execute(delete(BillingReminderHold).where(BillingReminderHold.tenant_id == s["tenant_id"]))
    await db.commit()


async def test_single_invoice_send_and_resend_go_through_the_outbox(db, school, providers):
    s = school
    inv = await add_invoice(db, s, status="DRAFT")
    async with client(s["admin"]) as c:
        r = await c.post(f"{API}/invoices/{inv.id}/send")
        assert r.status_code == 200, r.text
        assert providers.sends == 0                                  # nothing in the request
        await drain(s["tenant_id"])
        assert [e[0] for e in providers.email] == ["invoice"] and [w[0] for w in providers.wa] == ["invoice_sent"]
        await c.post(f"{API}/invoices/{inv.id}/send")                # a deliberate resend
        await drain(s["tenant_id"])
    assert len(providers.email) == 2 and len(providers.wa) == 2
    rows = await outbox_rows(db, s["tenant_id"], "invoice_sent")
    assert len(rows) == 4 and {r.status for r in rows} == {"SENT"}
    assert len(await in_app(db, s["tenant_id"], "INVOICE_SENT")) == 2


async def test_payment_receipt_goes_through_the_outbox(db, school, providers):
    s = school
    inv = await add_invoice(db, s)
    await db.execute(update(User).where(User.id == s["parents"][0].id).values(email_opted_in=False))
    await db.commit()
    async with client(s["admin"]) as c:
        r = await c.post(f"{API}/payments", json={"invoice_id": str(inv.id), "amount": "200.00",
                                                 "payment_method": "EFT",
                                                 "payment_date": date.today().isoformat()})
        assert r.status_code == 200, r.text
    parent_emails = {p.email for p in s["parents"]}
    # Nothing to a parent in the request (the admins' own notice is separate).
    assert providers.wa == [] and not parent_emails & {e[1] for e in providers.email}
    await drain(s["tenant_id"])
    assert not parent_emails & {e[1] for e in providers.email}       # opted out of email
    assert [w[0] for w in providers.wa] == ["payment_received"]
    rows = await outbox_rows(db, s["tenant_id"], "payment_received")
    assert {(r.channel, r.status) for r in rows} == {("EMAIL", "SKIPPED"), ("WHATSAPP", "SENT")}
    assert rows[0].payload["remaining_balance"].endswith("300.00")
    # The parent's receipt; admins get their own "payment recorded" row
    # (push parity: they are emailed it too).
    got = await in_app(db, s["tenant_id"], "PAYMENT_RECEIVED")
    assert [n.user_id for n in got if n.user_id != s["admin"].id] == [s["parents"][0].id]
    with acting(s["admin"]):
        async with async_session_factory() as session:
            entries = await reminders.invoice_timeline(session, await session.get(BillingInvoice, inv.id))
    assert any(e.what.startswith("Payment received") and e.status == "Not sent" for e in entries)


# ---------------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------------

async def test_tables_have_row_level_security(db):
    rows = (await db.execute(text(
        "SELECT relname, relrowsecurity FROM pg_class "
        "WHERE relname IN ('billing_reminder_log', 'billing_reminder_holds')"))).all()
    assert dict(rows) == {"billing_reminder_log": True, "billing_reminder_holds": True}
    policies = (await db.execute(text(
        "SELECT tablename FROM pg_policies "
        "WHERE tablename IN ('billing_reminder_log', 'billing_reminder_holds')"))).scalars().all()
    assert set(policies) == {"billing_reminder_log", "billing_reminder_holds"}


def _alembic(*args) -> None:
    subprocess.run([sys.executable, "-m", "alembic", *args], cwd=ROOT, check=True,
                   capture_output=True, timeout=180)


async def test_migration_down_and_up_migrates_old_settings(db):
    await db.commit()
    from app.database import engine

    await engine.dispose()  # no pooled connection holds the tables
    tid = uuid.uuid4()
    try:
        _alembic("downgrade", "20261205_000301")
        async with async_session_factory() as session:
            gone = (await session.execute(text("SELECT to_regclass('billing_reminder_log')"))).scalar()
            assert gone is None
            session.add(Tenant(id=tid, name="Old Settings Primary", slug=f"old-{tid.hex[:8]}",
                               email=f"office@old-{tid.hex[:8]}.test", education_type="PRIMARY_SCHOOL",
                               is_active=True, settings={"billing_overdue_reminders_enabled": True,
                                                         "billing_overdue_reminder_interval_days": 30}))
            await session.commit()
        await engine.dispose()
    finally:
        _alembic("upgrade", "head")
    try:
        async with async_session_factory() as session:
            assert (await session.execute(text("SELECT to_regclass('billing_reminder_log')"))).scalar()
            tenant = await session.get(Tenant, tid)
            policy = tenant.settings["billing"]["reminders"]
            assert policy["enabled"] and [s["offset_days"] for s in policy["steps"]] == [1, 31, 61, 91]
            assert reminders.get_policy(tenant)["migrated_from_overdue_reminders"] is True
    finally:
        async with async_session_factory() as session:
            await session.execute(delete(Tenant).where(Tenant.id == tid))
            await session.commit()
