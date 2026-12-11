"""Finance automations: term invoices and balance notices
(automation_actions billing.invoice_term / billing.balance_notice)."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.orm.attributes import flag_modified

from app.models import NotificationOutbox, ParentStudent, Student, Tenant, User
from app.models.billing import BillingFeeItem, BillingInvoice, BillingInvoiceItem
from app.models.notification import Notification
from app.models.school_calendar import Automation, AutomationRun
from app.models.user import Role
from app.services import automation_engine as engine
from app.services import calendar_service
from app.services.billing_service import get_billing_service
from app.utils.security import hash_password

UTC = timezone.utc
TERMS = [
    {"number": 1, "year": 2027, "label": "Term 1", "start": "2027-01-20", "end": "2027-04-01"},
    {"number": 2, "year": 2027, "label": "Term 2", "start": "2027-04-20", "end": "2027-07-02"},
]


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    from app.services import notification_outbox_service as outbox

    async def nothing(db):
        db.info.pop(outbox._KICK_KEY, None)

    async def none(_db, _country, _year):
        return None
    monkeypatch.setattr(outbox, "kick_pending", nothing)
    monkeypatch.setattr(calendar_service, "get_calendar", none)


@pytest_asyncio.fixture
async def school(db, test_tenant: Tenant, test_admin: User, test_class) -> SimpleNamespace:
    ids = SimpleNamespace(id=test_tenant.id, admin=test_admin.id, klass=test_class.id)
    s = dict(test_tenant.settings or {})
    s["academic_terms"] = TERMS
    s["features"] = {**(s.get("features") or {}), "billing": True}
    s["billing_currency"] = "ZAR"
    test_tenant.settings = s
    flag_modified(test_tenant, "settings")
    fee = BillingFeeItem(id=uuid.uuid4(), tenant_id=ids.id, name="Term tuition", description="",
                         amount=Decimal("9000"), frequency="TERMLY", applies_to="ALL",
                         is_active=True, display_order=0)
    db.add(fee)
    ids.fee = fee.id
    ids.kids = []
    for first in ("Ama", "Ben"):
        sid = uuid.uuid4()
        db.add(Student(id=sid, tenant_id=ids.id, first_name=first, last_name="Dube",
                       class_id=ids.klass, is_active=True))
        ids.kids.append(sid)
    pid = uuid.uuid4()
    db.add(User(id=pid, tenant_id=ids.id, email=f"fam-{pid.hex[:6]}@f.test", password_hash=hash_password("x"),
                first_name="Fam", last_name="Dube", role=Role.PARENT.value, is_active=True,
                whatsapp_phone="+27820000001", whatsapp_opted_in=True))
    await db.flush()
    for sid in ids.kids:
        db.add(ParentStudent(id=uuid.uuid4(), parent_id=pid, student_id=sid,
                             relationship_type="PARENT", is_primary=True))
    ids.parent = pid
    await db.commit()
    return ids


async def _auto(db, school, action, params, event="term.ended", offset=-14) -> uuid.UUID:
    aid = uuid.uuid4()
    db.add(Automation(id=aid, tenant_id=school.id, name="Auto", trigger_event=event, offset_days=offset,
                      run_at_local="06:00", action=action, params=params, status="ACTIVE",
                      activated_at=datetime(2027, 1, 1, tzinfo=UTC),
                      created_by=school.admin, updated_by=school.admin))
    await db.commit()
    return aid


async def _go(db, school, aid, plan_at, run_at=None) -> AutomationRun:
    await engine.plan_school(db, school.id, plan_at)
    await db.commit()
    run = (await db.execute(select(AutomationRun).where(AutomationRun.automation_id == aid)
                            .order_by(AutomationRun.due_at))).scalars().first()
    due, run_id = run.due_at, run.id
    claimed = await engine.claim_school(db, school.id, run_at or due + timedelta(minutes=1))
    await db.commit()
    for rid, att in claimed:
        await engine.execute_run(rid, att, now=run_at or due + timedelta(minutes=1))
    db.expire_all()
    return (await db.execute(select(AutomationRun).where(AutomationRun.id == run_id))).scalar_one()


async def _invoices(db, tid):
    db.expire_all()
    return list((await db.execute(select(BillingInvoice).where(
        BillingInvoice.tenant_id == tid, BillingInvoice.deleted_at.is_(None)))).scalars())


INVOICE_NEXT = {"which": "next", "send": False, "due_days": 3, "fee_item_ids": []}


async def test_invoices_next_term_as_drafts_once(db, school):
    aid = await _auto(db, school, "billing.invoice_term", INVOICE_NEXT)
    # Term 1 ends 1 Apr → runs 18 Mar 06:00 for Term 2.
    run = await _go(db, school, aid, datetime(2027, 3, 1, tzinfo=UTC))
    assert run.status == "SUCCEEDED", run.error
    assert run.result["summary"] == "2 invoice(s) for Term 2 2027 created, as drafts to check"
    invs = await _invoices(db, school.id)
    assert {i.status for i in invs} == {"DRAFT"}
    assert {i.due_date for i in invs} == {date(2027, 4, 23)}
    assert {i.billing_period_start for i in invs} == {date(2027, 4, 20)}
    lines = (await db.execute(select(BillingInvoiceItem.period_key).where(
        BillingInvoiceItem.tenant_id == school.id, BillingInvoiceItem.line_type == "FEE"))).scalars().all()
    assert set(lines) == {"T2-2027"}
    # The automatic run is the system in the finance audit.
    from app.models import AuditLog
    audit = (await db.execute(select(AuditLog).where(
        AuditLog.tenant_id == school.id, AuditLog.action == "billing.invoices.generate"))).scalars().all()
    assert audit and all(a.user_role == "SYSTEM" for a in audit)


async def test_never_bills_a_term_twice(db, school):
    # The term was already billed by hand (or by the monthly schedule).
    from app.services.billing_schedule import _request

    from app.utils.tenant_context import _current_user_id
    tok = _current_user_id.set(school.admin)
    try:
        kids = list((await db.execute(select(Student).where(Student.id.in_(school.kids)))).scalars())
        await get_billing_service().generate_invoices(
            db, _request(kids, [school.fee], date(2027, 4, 20), date(2027, 7, 2), date(2027, 4, 30), False),
            created_by=school.admin)
        await db.commit()
    finally:
        _current_user_id.reset(tok)
    aid = await _auto(db, school, "billing.invoice_term", INVOICE_NEXT)
    run = await _go(db, school, aid, datetime(2027, 3, 1, tzinfo=UTC))
    assert run.status == "SUCCEEDED"
    assert run.result["summary"] == "Everyone was already invoiced for Term 2 2027"
    assert len(await _invoices(db, school.id)) == 2


async def test_deleted_drafts_can_be_billed_again(db, school):
    """Deleting the automation's drafts releases the term (it used to stay
    "already billed" for good), and a run that succeeded is not re-run."""
    from app.exceptions import ConflictException
    from app.services.billing_schedule import _request
    from app.utils.tenant_context import _current_user_id, _current_user_role

    aid = await _auto(db, school, "billing.invoice_term", INVOICE_NEXT)
    run = await _go(db, school, aid, datetime(2027, 3, 1, tzinfo=UTC))
    with pytest.raises(ConflictException):
        await engine.run_by_hand(db, run, school.admin)
    t1, t2 = _current_user_id.set(school.admin), _current_user_role.set("SCHOOL_ADMIN")
    try:
        for inv in await _invoices(db, school.id):
            await get_billing_service().delete_invoice(db, inv.id)
        await db.commit()
        assert await _invoices(db, school.id) == []
        kids = list((await db.execute(select(Student).where(Student.id.in_(school.kids)))).scalars())
        out = await get_billing_service().generate_invoices(
            db, _request(kids, [school.fee], date(2027, 4, 20), date(2027, 7, 2), date(2027, 4, 30), False),
            created_by=school.admin)
        await db.commit()
    finally:
        _current_user_id.reset(t1)
        _current_user_role.reset(t2)
    assert len(out) == 2 and out.skipped_duplicates == 0


async def test_sent_invoices_tell_families(db, school):
    aid = await _auto(db, school, "billing.invoice_term", {**INVOICE_NEXT, "send": True})
    run = await _go(db, school, aid, datetime(2027, 3, 1, tzinfo=UTC))
    assert "sent to families" in run.result["summary"]
    assert {i.status for i in await _invoices(db, school.id)} == {"SENT"}
    kinds = (await db.execute(select(NotificationOutbox.kind).where(
        NotificationOutbox.tenant_id == school.id))).scalars().all()
    assert "invoice_sent" in kinds


async def test_skips_when_next_term_is_not_on_the_calendar(db, school):
    aid = await _auto(db, school, "billing.invoice_term", INVOICE_NEXT)
    db.expire_all()
    # Only Term 2 is known now: its end has no following term.
    tenant = await db.get(Tenant, school.id)
    tenant.settings = {**tenant.settings, "academic_terms": [TERMS[1]]}
    flag_modified(tenant, "settings")
    await db.commit()
    run = await _go(db, school, aid, datetime(2027, 6, 10, tzinfo=UTC))
    assert run.status == "SKIPPED"
    assert run.result["summary"] == "The term to invoice isn't on the calendar yet"


async def test_billing_switched_off_skips(db, school):
    aid = await _auto(db, school, "billing.invoice_term", INVOICE_NEXT)
    db.expire_all()
    tenant = await db.get(Tenant, school.id)
    tenant.settings = {**tenant.settings, "features": {**tenant.settings["features"], "billing": False}}
    flag_modified(tenant, "settings")
    await db.commit()
    run = await _go(db, school, aid, datetime(2027, 3, 1, tzinfo=UTC))
    assert run.status == "SKIPPED"
    assert await _invoices(db, school.id) == []


NOTICE = {"title": "Fees before {title}", "body": "Still to pay: {children} (total {amount}).",
          "min_amount": "100"}


async def test_balance_notice_reaches_owing_families_once(db, school):
    inv = await _auto(db, school, "billing.invoice_term", {**INVOICE_NEXT, "which": "this", "send": True},
                      event="term.started", offset=-30)
    await _go(db, school, inv, datetime(2027, 3, 10, tzinfo=UTC))
    aid = await _auto(db, school, "billing.balance_notice", NOTICE, event="term.started", offset=-7)
    run = await _go(db, school, aid, datetime(2027, 4, 1, tzinfo=UTC))
    assert run.status == "SUCCEEDED", run.error
    assert run.result["summary"] == "Balance notice sent to 1 families (2 learners)"
    note = (await db.execute(select(Notification).where(
        Notification.user_id == school.parent, Notification.notification_type == "INVOICE_REMINDER"))).scalar_one()
    assert note.title == "Fees before Term 2 2027"
    assert "Ama" in note.body and "Ben" in note.body and "18" in note.body   # R 18 000 total
    rows = (await db.execute(select(NotificationOutbox).where(
        NotificationOutbox.tenant_id == school.id, NotificationOutbox.kind == "fee_notice"))).scalars().all()
    assert {r.channel for r in rows} == {"EMAIL", "WHATSAPP"}
    assert all(set(r.payload["student_ids"]) == {str(k) for k in school.kids} for r in rows)


async def test_balance_notice_skips_when_nobody_owes(db, school):
    aid = await _auto(db, school, "billing.balance_notice", NOTICE, event="term.started", offset=-7)
    run = await _go(db, school, aid, datetime(2027, 4, 1, tzinfo=UTC))
    assert run.status == "SKIPPED" and run.result["summary"] == "No family owes that much"


async def test_preview_counts_without_writing(db, school):
    from app.services import automation_service as svc

    out = await svc.preview(db, {"name": "x", "trigger_event": "term.ended", "offset_days": -14,
                                 "run_at_local": "06:00", "action": "billing.invoice_term",
                                 "params": INVOICE_NEXT})
    assert out["financial"] is True
    if out["dates"]:          # only dates from today on are listed
        assert out["effect"]["details"]["learners"] == 2
    assert await _invoices(db, school.id) == []


def test_bad_finance_params_are_refused():
    from app.services import automation_actions as a

    with pytest.raises(a.ParamsError):
        a.ACTIONS["billing.invoice_term"].check_params({"which": "last"})
    with pytest.raises(a.ParamsError):
        a.ACTIONS["billing.invoice_term"].check_params({"due_days": 200})
    with pytest.raises(a.ParamsError):
        a.ACTIONS["billing.balance_notice"].check_params({"title": "t", "body": "b", "min_amount": "-5"})
