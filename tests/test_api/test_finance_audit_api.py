"""Financial audit through the real app (school-finance phase 8).

A money write made over HTTP leaves exactly one audit row: the service's
row with before / after, not a second generic row from the audit
middleware. A write that fails still gets the middleware's generic row;
reads leave none; a school sees only its own rows; teachers can't read
the log.
"""

import uuid
from datetime import date, timedelta

import pytest
from sqlalchemy import select

from app.models import AuditLog, Student
from app.services import audit_service
from tests.test_api.test_fee_setup_api import _billing_on, _client

API = "/api/v1/billing"


@pytest.fixture(autouse=True)
def _standard_audit():
    """The generic middleware row is written at the STANDARD level."""
    import time

    audit_service._config_cache["value"] = {"enabled": True, "level": "STANDARD",
                                            "retention_days": 90}
    audit_service._config_cache["expires"] = time.monotonic() + 600
    yield
    audit_service.invalidate_config_cache()


@pytest.fixture(autouse=True)
def _no_sends(monkeypatch):
    """No real email or WhatsApp from receipts / invoices."""
    from app.services import notification_outbox_service as outbox

    async def _nothing(*_a, **_k):
        return None
    monkeypatch.setattr(outbox, "kick_pending", _nothing)


async def _rows(db, tenant_id) -> list[AuditLog]:
    stmt = (select(AuditLog).where(AuditLog.tenant_id == tenant_id)
            .order_by(AuditLog.created_at)
            .execution_options(populate_existing=True))
    return list((await db.execute(stmt)).scalars())


async def _learner(db, tenant, klass) -> Student:
    s = Student(id=uuid.uuid4(), tenant_id=tenant.id, first_name="Tariro",
                last_name="Ncube", class_id=klass.id, is_active=True)
    db.add(s)
    await db.commit()
    return s


async def _invoice(c, student) -> dict:
    r = await c.post(f"{API}/invoices", json={
        "student_id": str(student.id),
        "due_date": (date.today() + timedelta(days=14)).isoformat(),
        "items": [{"description": "Tuition", "unit_amount": "1500.00"}],
    })
    assert r.status_code == 200, r.text
    return r.json()["data"]


async def test_payment_over_http_leaves_one_row(db, test_tenant, test_admin, test_class):
    await _billing_on(db, test_tenant)
    s = await _learner(db, test_tenant, test_class)
    async with _client(test_admin) as c:
        inv = await _invoice(c, s)
        before = len(await _rows(db, test_tenant.id))
        r = await c.post(f"{API}/payments", json={
            "invoice_id": inv["id"], "amount": "500.00",
            "payment_date": date.today().isoformat(), "payment_method": "CASH",
        })
        assert r.status_code == 200, r.text

    rows = (await _rows(db, test_tenant.id))[before:]
    assert [r.action for r in rows] == ["billing.payments.record"]
    row = rows[0]
    assert row.user_id == test_admin.id
    assert row.details["after"]["amount"] == "500.00"
    assert row.details["student_name"] == "Tariro Ncube"
    # The invoice itself was one row too, not two.
    created = [r for r in await _rows(db, test_tenant.id)
               if r.resource_id == inv["id"] and r.action.startswith("billing.invoices.")]
    assert [r.action for r in created] == ["billing.invoices.create"]


async def test_reads_leave_no_rows(db, test_tenant, test_admin):
    await _billing_on(db, test_tenant)
    before = len(await _rows(db, test_tenant.id))
    async with _client(test_admin) as c:
        for path in (f"{API}/invoices", f"{API}/payments", f"{API}/summary",
                     "/api/v1/audit/events", "/settings/audit"):
            r = await c.get(path)
            assert r.status_code == 200, (path, r.status_code)
    assert len(await _rows(db, test_tenant.id)) == before


async def test_failed_write_gets_the_generic_row(db, test_tenant, test_admin):
    await _billing_on(db, test_tenant)
    before = len(await _rows(db, test_tenant.id))
    async with _client(test_admin) as c:
        r = await c.post(f"{API}/payments", json={
            "invoice_id": str(uuid.uuid4()), "amount": "10.00",
            "payment_date": date.today().isoformat(),
        })
        assert r.status_code == 404, r.text
    rows = (await _rows(db, test_tenant.id))[before:]
    assert len(rows) == 1
    assert rows[0].status_code == 404 and rows[0].path == f"{API}/payments"
    assert "before" not in (rows[0].details or {})


async def test_settings_forms_leave_one_finance_row_each(db, test_tenant, test_admin):
    await _billing_on(db, test_tenant)
    before = len(await _rows(db, test_tenant.id))
    async with _client(test_admin) as c:
        r = await c.post("/settings/billing/schedule", data={
            "schedule_enabled": "on", "schedule_day_of_month": "25", "schedule_send_hour": "6",
            "schedule_action": "send", "schedule_due_in_days": "10"})
        assert r.status_code == 302
        r = await c.post("/settings/billing", data={
            "billing_currency": "USD", "billing_overdue_reminder_interval_days": "7"})
        assert r.status_code == 302
        r = await c.post("/settings/fee-messages", data={
            "subject_invoice_issued": "Fees for {learner_name}"})
        assert r.status_code == 302, r.text

    rows = (await _rows(db, test_tenant.id))[before:]
    assert [r.action for r in rows] == [
        "billing.settings.schedule", "billing.settings.general", "billing.settings.fee_messages"]
    sched, general, messages = rows
    assert sched.details["after"]["day_of_month"] == 25
    assert general.details["after"]["billing_currency"] == "USD"
    assert messages.details["after"]["invoice_issued.subject"] == "Fees for {learner_name}"
    # Only what changed is listed.
    assert set(messages.details["after"]) == {"invoice_issued.subject"}


@pytest.fixture
async def other_tenant(db):
    from sqlalchemy import delete

    from app.models import Tenant

    tid = uuid.uuid4()
    t = Tenant(id=tid, name=f"Other School {tid.hex[:6]}", slug=f"other-{tid.hex[:8]}",
               email=f"admin@other-{tid.hex[:8]}.test", education_type="PRIMARY_SCHOOL",
               settings={"features": {"billing": True}}, is_active=True,
               onboarding_completed=True)
    db.add(t)
    await db.commit()
    yield t
    await db.execute(delete(AuditLog).where(AuditLog.tenant_id == tid))
    await db.execute(delete(Tenant).where(Tenant.id == tid))
    await db.commit()


async def test_school_sees_only_its_own_rows(db, test_tenant, test_admin, test_class,
                                             other_tenant):
    from app.services import finance_audit
    from app.utils.tenant_context import _tenant_id

    # A money change at the other school, written under its own context.
    token = _tenant_id.set(other_tenant.id)
    try:
        assert await finance_audit.record(
            db, "billing.fee_items.create", resource_type="billing_fee_item",
            resource_id=uuid.uuid4(), summary="OTHER SCHOOL fee added",
            after={"name": "OTHER SCHOOL FEE"}, system=True)
        await db.commit()
    finally:
        _tenant_id.reset(token)

    await _billing_on(db, test_tenant)
    s = await _learner(db, test_tenant, test_class)
    async with _client(test_admin) as c:
        await _invoice(c, s)
        r = await c.get("/api/v1/audit/events", params={"action_prefix": "billing."})
        assert r.status_code == 200
    mine = r.json()["data"]
    assert any(e["action"] == "billing.invoices.create" for e in mine)
    assert all(e["tenant_id"] == str(test_tenant.id) for e in mine)
    assert "OTHER SCHOOL" not in r.text


async def test_teacher_cannot_read_the_log(db, test_tenant, test_teacher):
    await _billing_on(db, test_tenant)
    async with _client(test_teacher) as c:
        r = await c.get("/api/v1/audit/events")
        assert r.status_code == 403
        r = await c.get("/settings/audit", follow_redirects=False)
        assert r.status_code == 302 and r.headers["location"] == "/dashboard"


async def test_audit_page_carries_the_school_words(db, test_tenant, test_admin):
    await _billing_on(db, test_tenant)
    async with _client(test_admin) as c:
        page = (await c.get("/settings/audit")).text
    assert 'id="audit-words"' in page
    assert "Payment recorded" in page
    assert "Show what changed" in page
