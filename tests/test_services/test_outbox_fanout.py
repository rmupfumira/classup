"""Wave B: announcements, event invitations and generated invoices go to
parents through the notification outbox, not one send at a time inside
the admin's request (docs/perf/caching-and-data-access-2026-12-05.md).

Real database; providers faked. Each test:
  * counts SQL statements for the request (bounded, flat in audience size),
  * asserts zero email / WhatsApp calls while the request runs,
  * runs the outbox job and asserts exactly one send per parent and channel,
  * runs the job again and asserts nothing is sent twice.
"""

from __future__ import annotations

import contextlib
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, event, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import async_session_factory, engine
from app.models import (
    BillingFeeItem,
    BillingInvoice,
    NotificationOutbox,
    SchoolClass,
    Student,
    Tenant,
    User,
)
from app.models.notification import Notification
from app.models.school_class import TeacherClass
from app.models.student import ParentStudent
from app.models.user import Role
from app.utils.security import create_access_token, hash_password
from app.utils.tenant_context import _current_user_id, _current_user_role, _tenant_id


# ---------------------------------------------------------------------------
# A school with one class and N children, one parent each
# ---------------------------------------------------------------------------

_HASH: list[str] = []


def _password_hash() -> str:
    if not _HASH:  # bcrypt is slow; nobody logs in with these
        _HASH.append(hash_password("x"))
    return _HASH[0]


async def make_school(db: AsyncSession, n: int) -> dict:
    tid = uuid.uuid4()
    slug = f"fan-{tid.hex[:8]}"
    db.add(Tenant(
        id=tid, name="Fanout Primary", slug=slug, email=f"office@{slug}.test",
        education_type="PRIMARY_SCHOOL", is_active=True, onboarding_completed=True,
        settings={"features": {"billing": True, "whatsapp_enabled": True},
                  "timezone": "Africa/Harare", "billing_currency": "ZAR"},
    ))
    await db.flush()
    # Its own plan with billing, rather than whichever plan another test
    # left behind for trial auto-enrolment.
    from app.models.subscription import SubscriptionPlan, TenantSubscription

    plan = SubscriptionPlan(id=uuid.uuid4(), name=f"Fanout {tid.hex[:6]}",
                            price_monthly=Decimal("100.00"), price_annually=Decimal("1000.00"),
                            currency="ZAR", trial_days=14, is_active=False,
                            features={"billing": True, "whatsapp_enabled": True})
    db.add(plan)
    await db.flush()
    db.add(TenantSubscription(id=uuid.uuid4(), tenant_id=tid, plan_id=plan.id, status="ACTIVE",
                              billing_frequency="MONTHLY",
                              current_period_start=date.today() - timedelta(days=1),
                              current_period_end=date.today() + timedelta(days=30)))
    await db.flush()

    def user(role, first):
        return User(id=uuid.uuid4(), tenant_id=tid,
                    email=f"{first.lower()}-{uuid.uuid4().hex[:6]}@{slug}.test",
                    password_hash=_password_hash(), first_name=first, last_name="Test",
                    role=role, is_active=True, language="en")

    admin = user(Role.SCHOOL_ADMIN.value, "Ada")
    teacher = user(Role.TEACHER.value, "Tess")
    cls = SchoolClass(id=uuid.uuid4(), tenant_id=tid, name="Lions", is_active=True)
    db.add_all([admin, teacher, cls])
    await db.flush()
    db.add(TeacherClass(id=uuid.uuid4(), teacher_id=teacher.id, class_id=cls.id, is_primary=True))
    kids, parents = [], []
    for i in range(n):
        kid = Student(id=uuid.uuid4(), tenant_id=tid, first_name=f"Kid{i:02d}", last_name="Moyo",
                      class_id=cls.id, is_active=True)
        parent = user(Role.PARENT.value, f"Pam{i:02d}")
        parent.whatsapp_phone = f"+26377{uuid.uuid4().int % 10**7:07d}"
        parent.whatsapp_opted_in = True
        kids.append(kid)
        parents.append(parent)
    db.add_all(kids + parents)
    await db.flush()
    db.add_all([ParentStudent(id=uuid.uuid4(), parent_id=p.id, student_id=k.id,
                              relationship_type="PARENT", is_primary=True)
                for k, p in zip(kids, parents)])
    fees = [
        BillingFeeItem(id=uuid.uuid4(), tenant_id=tid, name="Tuition", amount=Decimal("3500.00"),
                       frequency="MONTHLY", applies_to="ALL", is_active=True, display_order=0),
        BillingFeeItem(id=uuid.uuid4(), tenant_id=tid, name="Stationery", amount=Decimal("250.50"),
                       frequency="ONCE_OFF", applies_to="ALL", is_active=True, display_order=1),
    ]
    db.add_all(fees)
    await db.commit()
    return {"tenant_id": tid, "admin": admin, "teacher": teacher, "cls": cls,
            "kids": kids, "parents": parents, "fees": fees}


async def drop_school(db: AsyncSession, s: dict) -> None:
    await db.rollback()
    await db.execute(delete(Tenant).where(Tenant.id == s["tenant_id"]))
    await db.commit()


@contextlib.contextmanager
def acting(user: User):
    tokens = (_tenant_id.set(user.tenant_id), _current_user_id.set(user.id),
              _current_user_role.set(user.role))
    try:
        yield
    finally:
        _tenant_id.reset(tokens[0])
        _current_user_id.reset(tokens[1])
        _current_user_role.reset(tokens[2])


@contextlib.contextmanager
def count_statements():
    box = SimpleNamespace(n=0, sql=[])

    def counter(_conn, _cursor, statement, *_a, **_k):
        box.n += 1
        box.sql.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", counter)
    try:
        yield box
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", counter)


# ---------------------------------------------------------------------------
# Fake providers: every email / WhatsApp path the old inline code and the
# outbox use. Nothing reaches a real provider.
# ---------------------------------------------------------------------------

class Providers:
    def __init__(self):
        self.email: list[tuple] = []
        self.wa: list[tuple] = []
        self.kicked: list = []

    @property
    def sends(self) -> int:
        return len(self.email) + len(self.wa)


def install_fakes(monkeypatch) -> Providers:
    from app.services import notification_outbox_service as outbox
    from app.services.email_service import EmailService

    p = Providers()

    async def send(self, to, subject, template_name, context, **kw):
        p.email.append(("send", to, subject, template_name, kw.get("raise_errors")))
        return f"msg-{len(p.email)}"

    async def send_event_invitation(self, to, **kw):
        p.email.append(("event", to, kw.get("method"), kw.get("ics_bytes"), kw.get("rsvp_yes_url"),
                        kw.get("raise_errors")))
        return f"msg-{len(p.email)}"

    async def send_invoice_notification(self, to, **kw):
        p.email.append(("invoice", to, kw.get("invoice_number"), kw.get("total_amount"),
                        bool(kw.get("attachments")), kw.get("raise_errors")))
        return f"msg-{len(p.email)}"

    monkeypatch.setattr(EmailService, "send", send)
    monkeypatch.setattr(EmailService, "send_event_invitation", send_event_invitation)
    monkeypatch.setattr(EmailService, "send_invoice_notification", send_invoice_notification)

    class FakeWA:
        is_configured = True
        last_send_retryable = False
        last_send_error = None
        bespoke_ok = True  # False: Meta rejects the bespoke templates

        def _ok(self, what):
            p.wa.append(what)
            return {"messages": [{"id": f"wamid.{len(p.wa)}"}]}

        async def send_announcement(self, phone, school, subject, language="en"):
            return self._ok(("announcement", phone, subject))

        async def send_event_invited(self, phone, **kw):
            if not self.bespoke_ok:
                self.last_send_error = "HTTP 400: template not approved"
                return None
            return self._ok(("event_invited", phone, kw.get("event_id")))

        async def send_invoice_sent(self, phone, **kw):
            if not self.bespoke_ok:
                self.last_send_error = "HTTP 400: template not approved"
                return None
            return self._ok(("invoice_sent", phone, kw.get("invoice_number")))

    wa = FakeWA()
    p.wa_svc = wa

    async def wa_from_db(db):
        return wa

    async def gate(db, user, event=None):
        return bool(user and user.whatsapp_phone and user.whatsapp_opted_in)

    async def record_outbound(db, **kw):
        return None

    async def no_pdf(db, invoice, tenant):
        return (f"{invoice.invoice_number}.pdf", b"%PDF-1.4 fake")

    async def fake_kick(db):
        p.kicked.extend(db.info.pop(outbox._KICK_KEY, set()))

    monkeypatch.setattr("app.services.whatsapp_service.get_whatsapp_service_from_db", wa_from_db)
    monkeypatch.setattr("app.services.parent_notifier.get_whatsapp_service_from_db", wa_from_db)
    monkeypatch.setattr("app.services.parent_notifier._can_notify_whatsapp", gate)
    monkeypatch.setattr("app.services.whatsapp_log.record_outbound", record_outbound)
    monkeypatch.setattr("app.services.document_pdf.invoice_document", no_pdf)
    monkeypatch.setattr(outbox, "kick_pending", fake_kick)
    return p


async def drain(tenant_id) -> dict:
    from app.services import notification_outbox_service as outbox

    return {ch: await outbox.dispatch_until_idle(tenant_id, ch) for ch in ("EMAIL", "WHATSAPP")}


async def api_post(user: User, path: str, **kw) -> httpx.Response:
    from app.main import app

    token = create_access_token(user.id, user.tenant_id, user.role, f"{user.first_name} {user.last_name}")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        cookies={"access_token": token}, headers={"Accept": "application/json"},
    ) as client:
        return await client.post(path, **kw)


# ---------------------------------------------------------------------------
# The three requests, measured (shared with the before/after measurement)
# ---------------------------------------------------------------------------

async def measure_announcement(s: dict, p: Providers, severity: str = "URGENT"):
    from app.services.announcement_service import get_announcement_service

    with acting(s["admin"]):
        async with async_session_factory() as session:
            with count_statements() as c:
                ann = await get_announcement_service().create_announcement(session, {
                    "title": "Water outage", "body": "School closes at 11:00 today.",
                    "level": "SCHOOL", "severity": severity,
                })
                sends = p.sends
    return ann, c, sends


async def measure_event(s: dict, p: Providers):
    with count_statements() as c:
        r = await api_post(s["admin"], "/api/v1/events", json={
            "title": "Sports day", "scope": "SCHOOL", "event_type": "SPORTS",
            "starts_at": (datetime.now(timezone.utc) + timedelta(days=7)).isoformat(),
            "location": "Main field", "rsvp_required": True,
        })
        sends = p.sends
    assert r.status_code == 200, r.text
    return r.json()["data"], c, sends


async def measure_invoices(s: dict, p: Providers, kids=None):
    from app.schemas.billing import GenerateInvoicesRequest
    from app.services import notification_outbox_service as outbox
    from app.services.billing_service import get_billing_service

    kids = s["kids"] if kids is None else kids
    with acting(s["admin"]):
        async with async_session_factory() as session:
            with count_statements() as c:
                invoices = await get_billing_service().generate_invoices(session, GenerateInvoicesRequest(
                    class_id=s["cls"].id, student_ids=[k.id for k in kids],
                    fee_item_ids=[f.id for f in s["fees"]],
                    due_date=date(2027, 1, 31),
                ))
                await session.commit()
                await outbox.kick_pending(session)
                sends = p.sends
            snapshot = [invoice_snapshot(inv) for inv in invoices]
    return snapshot, c, sends


def invoice_snapshot(inv: BillingInvoice) -> dict:
    """Everything about a generated invoice except ids and timestamps."""
    return {
        "number": inv.invoice_number, "student": str(inv.student_id),
        "subtotal": str(inv.subtotal), "total": str(inv.total_amount),
        "paid": str(inv.amount_paid), "balance": str(inv.balance), "status": inv.status,
        "due": inv.due_date.isoformat(), "sent": inv.sent_at is not None,
        "items": [(i.description, i.quantity, str(i.unit_amount), str(i.total_amount))
                  for i in sorted(inv.items, key=lambda i: i.description)],
    }


async def outbox_rows(db, tenant_id) -> list[NotificationOutbox]:
    await db.commit()
    rows = list((await db.execute(
        select(NotificationOutbox).where(NotificationOutbox.tenant_id == tenant_id)
        .execution_options(populate_existing=True)
    )).scalars())
    await db.commit()
    return rows


async def notifications(db, tenant_id, ntype) -> list[Notification]:
    await db.commit()
    rows = list((await db.execute(
        select(Notification).where(Notification.tenant_id == tenant_id,
                                   Notification.notification_type == ntype)
    )).scalars())
    await db.commit()
    return rows


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def providers(monkeypatch):
    return install_fakes(monkeypatch)


@pytest_asyncio.fixture
async def school50(db):
    s = await make_school(db, 50)
    try:
        yield s
    finally:
        await drop_school(db, s)


@pytest_asyncio.fixture
async def school3(db):
    s = await make_school(db, 3)
    try:
        yield s
    finally:
        await drop_school(db, s)


@pytest_asyncio.fixture
async def school30(db):
    s = await make_school(db, 30)
    try:
        yield s
    finally:
        await drop_school(db, s)


# ---------------------------------------------------------------------------
# B1 Announcements
# ---------------------------------------------------------------------------

async def test_urgent_announcement_queues_sends_and_stays_bounded(db, school50, providers):
    s = school50
    ann, c, sends_in_request = await measure_announcement(s, providers)

    assert sends_in_request == 0
    assert c.n <= 10, f"{c.n} statements:\n" + "\n".join(c.sql)
    # In-app: every active user except the creator (50 parents + teacher).
    rows = await notifications(db, s["tenant_id"], "ANNOUNCEMENT_URGENT")
    assert len(rows) == 51
    assert {r.title for r in rows} == {"[URGENT] Water outage"}
    # Outbox: one email + one WhatsApp per parent, committed and kicked.
    out = await outbox_rows(db, s["tenant_id"])
    assert len(out) == 100 and {r.kind for r in out} == {"announcement"}
    assert {(r.channel, r.recipient_user_id) for r in out} == {
        (ch, p.id) for p in s["parents"] for ch in ("EMAIL", "WHATSAPP")}
    assert {ch for _t, ch in providers.kicked} == {"EMAIL", "WHATSAPP"}

    counts = await drain(s["tenant_id"])
    assert counts["EMAIL"].get("SENT") == 50 and counts["WHATSAPP"].get("SENT") == 50
    assert sorted(e[1] for e in providers.email) == sorted(p.email for p in s["parents"])
    assert all(e[0] == "send" and e[2] == "[URGENT] Water outage"
               and e[3] == "announcement_alert.html" and e[4] is True for e in providers.email)
    assert sorted(w[1] for w in providers.wa) == sorted(p.whatsapp_phone for p in s["parents"])
    assert all(w == ("announcement", w[1], "Water outage") for w in providers.wa)

    # Idempotent: a second run (or a retried job) sends nothing more.
    again = await drain(s["tenant_id"])
    assert again == {"EMAIL": {"claimed": 0}, "WHATSAPP": {"claimed": 0}}
    assert len(providers.email) == 50 and len(providers.wa) == 50


async def test_info_announcement_stays_in_app(db, school50, providers):
    s = school50
    _ann, _c, sends = await measure_announcement(s, providers, severity="INFO")
    assert sends == 0
    assert len(await notifications(db, s["tenant_id"], "ANNOUNCEMENT")) == 51
    assert await outbox_rows(db, s["tenant_id"]) == []


async def test_info_announcement_goes_external_when_school_opts_in(db, school50, providers):
    s = school50
    tenant = await db.get(Tenant, s["tenant_id"])
    tenant.settings = {**tenant.settings, "announcements": {"send_external_on_low_severity": True}}
    await db.commit()
    await measure_announcement(s, providers, severity="INFO")
    assert len(await outbox_rows(db, s["tenant_id"])) == 100


async def test_announcement_email_opt_out_is_respected_at_send_time(db, school50, providers):
    s = school50
    await measure_announcement(s, providers)
    quiet = s["parents"][0]
    u = await db.get(User, quiet.id)
    u.notification_prefs = {"announcements": {"email": False}}
    await db.commit()
    counts = await drain(s["tenant_id"])
    assert counts["EMAIL"].get("SENT") == 49 and counts["EMAIL"].get("SKIPPED") == 1
    assert quiet.email not in [e[1] for e in providers.email]


# ---------------------------------------------------------------------------
# B2 Events
# ---------------------------------------------------------------------------

async def test_school_event_sends_nothing_in_request_and_once_per_parent_after(db, school50, providers):
    from app.services import event_service as es

    s = school50
    data, c, sends_in_request = await measure_event(s, providers)
    assert sends_in_request == 0
    assert c.n <= 25, f"{c.n} statements:\n" + "\n".join(c.sql)
    assert len(await notifications(db, s["tenant_id"], "EVENT_INVITED")) == 50
    assert {ch for _t, ch in providers.kicked} == {"EMAIL", "WHATSAPP"}

    counts = await drain(s["tenant_id"])
    assert counts["EMAIL"].get("SENT") == 50 and counts["WHATSAPP"].get("SENT") == 50
    assert sorted(e[1] for e in providers.email) == sorted(p.email for p in s["parents"])
    event_id = uuid.UUID(data["id"])
    by_email = {p.email: p for p in s["parents"]}
    for kind, to, method, ics, yes_url, raise_errors in providers.email:
        assert kind == "event" and method == "REQUEST" and raise_errors is True
        text = ics.decode("utf-8")
        assert "METHOD:REQUEST" in text and f"UID:classup-event-{event_id}@classup.co.za" in text
        parent = by_email[to]
        sig = es.sign_rsvp_token(event_id, parent.id, "YES")
        assert yes_url.endswith(f"/events/{event_id}/rsvp?r=YES&u={parent.id}&sig={sig}")
    assert {w[2] for w in providers.wa} == {str(event_id)}

    assert await drain(s["tenant_id"]) == {"EMAIL": {"claimed": 0}, "WHATSAPP": {"claimed": 0}}
    assert len(providers.email) == 50 and len(providers.wa) == 50


async def test_event_update_and_cancel_each_send_a_new_calendar_version(db, school30, providers):
    s = school30
    data, _c, _sends = await measure_event(s, providers)
    event_id = data["id"]
    await drain(s["tenant_id"])
    providers.email.clear()
    providers.wa.clear()

    from app.main import app

    token = create_access_token(s["admin"].id, s["tenant_id"], s["admin"].role, "Ada Test")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                                 cookies={"access_token": token},
                                 headers={"Accept": "application/json"}) as client:
        r = await client.put(f"/api/v1/events/{event_id}", json={"location": "Hall"})
        assert r.status_code == 200, r.text
        assert providers.sends == 0
        await drain(s["tenant_id"])
        assert len(providers.email) == 30
        assert all("LOCATION:Hall" in e[3].decode() for e in providers.email)
        providers.email.clear()

        r = await client.post(f"/api/v1/events/{event_id}/cancel")
        assert r.status_code == 200, r.text
        assert providers.sends - len(providers.wa) == 0
        await drain(s["tenant_id"])
    assert len(providers.email) == 30
    assert all(e[2] == "CANCEL" and "METHOD:CANCEL" in e[3].decode()
               and "STATUS:CANCELLED" in e[3].decode() for e in providers.email)
    # Three versions: create, update, cancel (one row per parent each).
    rows = await outbox_rows(db, s["tenant_id"])
    assert len([r for r in rows if r.channel == "EMAIL"]) == 90


# ---------------------------------------------------------------------------
# B3 Invoice generation
# ---------------------------------------------------------------------------

async def test_invoice_generation_is_flat_and_queues_emails(db, school30, providers):
    s = school30
    year = date.today().year
    snap10, c10, sends10 = await measure_invoices(s, providers, kids=s["kids"][:10])
    snap30, c30, sends30 = await measure_invoices(s, providers, kids=s["kids"][10:])
    assert sends10 == 0 and sends30 == 0
    # 10 then 20 students: the statement count must not grow per student.
    assert c30.n <= c10.n + 1, f"10 students: {c10.n}, 20 students: {c30.n}\n" + "\n".join(c30.sql)
    # 20 + the run's one financial audit row (savepoint, who did it, insert,
    # release): a fixed cost, not per student.
    assert c30.n <= 24

    # Numbers, totals and statuses exactly as before.
    snaps = snap10 + snap30
    assert [x["number"] for x in snaps] == [f"INV-{year}-{i:04d}" for i in range(1, 31)]
    for x, kid in zip(snaps, s["kids"]):
        assert x == {
            "number": x["number"], "student": str(kid.id),
            "subtotal": "3750.50", "total": "3750.50", "paid": "0.00", "balance": "3750.50",
            "status": "SENT", "due": "2027-01-31", "sent": True,
            "items": [("Stationery", 1, "250.50", "250.50"), ("Tuition", 1, "3500.00", "3500.00")],
        }

    # In-app rows exactly as before: one per parent per invoice.
    rows = await notifications(db, s["tenant_id"], "INVOICE_SENT")
    assert len(rows) == 30
    first = next(r for r in rows if r.title == f"Invoice: INV-{year}-0001")
    assert first.body == "An invoice for Kid00 Moyo has been issued. Amount: 3750.50"
    assert first.student_id == s["kids"][0].id and first.reference_type == "invoice"

    counts = await drain(s["tenant_id"])
    assert counts["EMAIL"].get("SENT") == 30 and counts["WHATSAPP"].get("SENT") == 30
    by_to = {e[1]: e for e in providers.email}
    for i, (kid, parent) in enumerate(zip(s["kids"], s["parents"]), start=1):
        kind, _to, number, total, has_pdf, raise_errors = by_to[parent.email]
        assert (kind, number, total, has_pdf, raise_errors) == (
            "invoice", f"INV-{year}-{i:04d}", "3750.50", True, True)
    assert await drain(s["tenant_id"]) == {"EMAIL": {"claimed": 0}, "WHATSAPP": {"claimed": 0}}
    assert len(providers.email) == 30 and len(providers.wa) == 30


async def test_students_without_parents_still_get_invoices(db, school30, providers):
    s = school30
    await db.execute(delete(ParentStudent).where(ParentStudent.student_id == s["kids"][0].id))
    await db.commit()
    from app.schemas.billing import GenerateInvoicesRequest
    from app.services.billing_service import get_billing_service

    with acting(s["admin"]):
        async with async_session_factory() as session:
            invoices = await get_billing_service().generate_invoices(session, GenerateInvoicesRequest(
                class_id=s["cls"].id, student_ids=[k.id for k in s["kids"][:3]],
                fee_item_ids=[f.id for f in s["fees"]], due_date=date(2027, 1, 31)))
            await session.commit()
    assert len(invoices) == 3
    assert invoices[0]._students_without_parents == 1
    rows = await outbox_rows(db, s["tenant_id"])
    assert {r.recipient_user_id for r in rows} == {s["parents"][1].id, s["parents"][2].id}


async def test_invoice_generation_api_commits_then_kicks(db, school30, providers):
    s = school30
    r = await api_post(s["admin"], "/api/v1/billing/invoices/generate", json={
        "class_id": str(s["cls"].id), "student_ids": [str(k.id) for k in s["kids"][:5]],
        "fee_item_ids": [str(f.id) for f in s["fees"]], "due_date": "2027-01-31"})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["invoices_created"] == 5
    assert providers.sends == 0
    assert {ch for _t, ch in providers.kicked} == {"EMAIL", "WHATSAPP"}
    assert len(await outbox_rows(db, s["tenant_id"])) == 10


# ---------------------------------------------------------------------------
# Delivery details kept from the in-request code
# ---------------------------------------------------------------------------

async def test_bespoke_whatsapp_template_falls_back_to_announcement(db, school3, providers):
    s = school3
    providers.wa_svc.bespoke_ok = False
    await measure_event(s, providers)
    await measure_invoices(s, providers)
    counts = await drain(s["tenant_id"])
    assert counts["WHATSAPP"].get("SENT") == 6
    assert {w[0] for w in providers.wa} == {"announcement"}
    subjects = sorted(w[2] for w in providers.wa)
    assert all(x.startswith("Event: Sports day") for x in subjects[:3])
    assert all(x.startswith("Invoice INV-") for x in subjects[3:])


async def test_event_email_ignores_announcement_email_opt_out(db, school3, providers):
    """Event invitations were emailed to the whole audience before the
    outbox (no per-event email preference); that is unchanged."""
    s = school3
    u = await db.get(User, s["parents"][0].id)
    u.email_opted_in = False
    await db.commit()
    await measure_event(s, providers)
    counts = await drain(s["tenant_id"])
    assert counts["EMAIL"].get("SENT") == 3


async def test_invoice_deleted_before_the_job_runs_is_skipped(db, school3, providers):
    s = school3
    await measure_invoices(s, providers, kids=s["kids"][:1])
    inv = (await db.execute(select(BillingInvoice).where(
        BillingInvoice.tenant_id == s["tenant_id"]))).scalar_one()
    inv.deleted_at = datetime.now(timezone.utc)
    await db.commit()
    counts = await drain(s["tenant_id"])
    assert counts["EMAIL"] == {"claimed": 1, "SKIPPED": 1}
    assert providers.email == []
