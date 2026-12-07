"""Parent notices for payment arrangements: agreed, cancelled, broken.

Real database; email and WhatsApp faked (the outbox fan-out fakes plus a
capturing email ``send`` that renders the real template), so nothing
reaches a provider. Covers: one notice per event per parent per channel
across reruns and parallel ``mark_plans``; staff notes and cancel reasons
never in any message; email opt-out, "invoices" preference and the
WhatsApp gate; the re-check just before sending; the email's instalment
table; the school's own wording; teacher 403; parents of other learners
and other schools not told; a failure to queue never blocks the change.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select, update
from sqlalchemy.orm.attributes import flag_modified

from app.database import async_session_factory
from app.models import BillingInvoice, NotificationOutbox, Tenant, User
from app.models.notification import Notification
from app.services import billing_plan_service as plans
from app.services import payment_plan_notices as notices
from tests.test_services.test_billing_payment_plans import (
    TODAY,
    create,
    mark,
    pay,
    stored_status,
)
from tests.test_services.test_billing_reminders import (
    add_invoice,
    as_job,
    client,
    providers,  # noqa: F401  (fixture)
)
from tests.test_services.test_outbox_fanout import drain, drop_school, make_school

API = "/api/v1/billing"
NOTE = "SECRET-STAFF-NOTE-7781"
REASON = "PRIVATE-CANCEL-REASON-4410"
AGREED_KIND, ENDED_KIND = "payment_plan_agreed", "payment_plan_ended"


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


@pytest.fixture
def mail(monkeypatch, providers):  # noqa: F811
    """Every email send, with the real template rendered to HTML."""
    from app.services.email_service import EmailService

    sent: list[dict] = []

    async def send(self, to, subject, template_name, context, **kw):
        sent.append({"to": to, "subject": subject, "template": template_name,
                     "html": self._render_template(template_name, context)})
        return f"msg-{len(sent)}"

    monkeypatch.setattr(EmailService, "send", send)
    return sent


async def rows(db, tenant_id, kind=None) -> list[NotificationOutbox]:
    await db.commit()
    q = select(NotificationOutbox).where(NotificationOutbox.tenant_id == tenant_id)
    if kind:
        q = q.where(NotificationOutbox.kind == kind)
    out = list((await db.execute(q.execution_options(populate_existing=True))).scalars())
    await db.commit()
    return out


async def notes_in_app(db, tenant_id, ntype=None) -> list[Notification]:
    await db.commit()
    q = select(Notification).where(Notification.tenant_id == tenant_id)
    if ntype:
        q = q.where(Notification.notification_type == ntype)
    out = list((await db.execute(q)).scalars())
    await db.commit()
    return out


async def agree(db, s, kid=0, balance="900.00", count=3, start=None, **extra):
    await add_invoice(db, s, kid, balance=balance)
    start = start or TODAY + timedelta(days=2)
    r = await create(s, kid, start_date=start.isoformat(), instalment_count=count,
                     notes=NOTE, **extra)
    assert r.status_code == 200, r.text
    return uuid.UUID(r.json()["data"]["id"]), start


async def cancel(s, plan_id, user=None):
    async with client(user or s["admin"]) as c:
        return await c.post(f"{API}/payment-plans/{plan_id}/cancel", json={"reason": REASON})


def everything_said(mail, providers, in_app, outbox_rows) -> str:  # noqa: F811
    parts = [m["subject"] + m["html"] for m in mail]
    parts += [str(w) for w in providers.wa]
    parts += [n.title + n.body for n in in_app]
    parts += [str(r.payload) for r in outbox_rows]
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

def test_instalments_phrase_reads_naturally():
    assert notices.instalments_phrase(3, "MONTHLY") == "3 monthly instalments"
    assert notices.instalments_phrase(2, "FORTNIGHTLY") == "2 fortnightly instalments"
    assert notices.instalments_phrase(4, "WEEKLY") == "4 weekly instalments"
    assert notices.instalments_phrase(4, "CUSTOM") == "4 instalments on agreed dates"
    assert notices.instalments_phrase(1, "MONTHLY") == "1 instalment"


def test_notification_links_to_the_childs_statement():
    sid = uuid.uuid4()
    n = Notification(reference_type="fee_statement", reference_id=sid,
                     notification_type="PAYMENT_PLAN_ENDED")
    assert n.reference_url == f"/billing/statement?child_id={sid}"
    assert n.category == "fees"


# ---------------------------------------------------------------------------
# Agreed
# ---------------------------------------------------------------------------

async def test_agreed_notice_goes_once_per_channel_with_the_instalment_table(db, school, providers, mail):
    s = school
    plan_id, start = await agree(db, s, 0, balance="900.00", count=3)
    parent = s["parents"][0]

    [note] = await notes_in_app(db, s["tenant_id"], "PAYMENT_PLAN_AGREED")
    assert note.user_id == parent.id and note.student_id == s["kids"][0].id
    dates = plans.schedule_dates(start, 3, "MONTHLY")
    assert note.body == (f"Payment arrangement agreed for Kid00: R900.00 in 3 monthly instalments, "
                         f"first R300.00 on {notices.fmt_date(start)}.")
    assert note.title == "Payment arrangement for Kid00 Moyo"
    assert note.reference_url == f"/billing/statement?child_id={s['kids'][0].id}"

    queued = await rows(db, s["tenant_id"], AGREED_KIND)
    assert {(r.channel, r.recipient_user_id) for r in queued} == {
        ("EMAIL", parent.id), ("WHATSAPP", parent.id)}
    assert any(t == s["tenant_id"] for t, _ in providers.kicked)   # kicked after the commit

    await drain(s["tenant_id"])
    await drain(s["tenant_id"])   # a second sweep sends nothing new
    [email] = [m for m in mail if m["template"] == "payment_plan_notice.html"]
    assert email["to"] == parent.email
    assert email["subject"] == "Payment arrangement for Kid00 Moyo"
    html = email["html"]
    for d in dates:
        assert notices.fmt_date(d) in html
    assert html.count("of 3</td>") == 3            # one row per instalment
    assert "Total" in html and "900.00" in html
    assert f"/billing/statement?child_id={s['kids'][0].id}" in html
    assert "Dear Pam00" in html
    wa = [w for w in providers.wa if w[1] == parent.whatsapp_phone]
    assert len(wa) == 1 and wa[0][0] == "announcement"
    assert "Payment arrangement agreed for Kid00" in wa[0][2] and len(wa[0][2]) <= 120
    assert {r.status for r in await rows(db, s["tenant_id"], AGREED_KIND)} == {"SENT"}

    # Staff notes never reach the family.
    said = everything_said(mail, providers, await notes_in_app(db, s["tenant_id"]),
                           await rows(db, s["tenant_id"]))
    assert NOTE not in said


async def test_parents_of_other_learners_are_not_told(db, school, providers, mail):
    s = school
    await agree(db, s, 1)
    told = {n.user_id for n in await notes_in_app(db, s["tenant_id"], "PAYMENT_PLAN_AGREED")}
    assert told == {s["parents"][1].id}
    assert {r.recipient_user_id for r in await rows(db, s["tenant_id"])} == {s["parents"][1].id}
    await drain(s["tenant_id"])
    assert {m["to"] for m in mail} == {s["parents"][1].email}


async def test_every_linked_parent_is_told(db, school, providers, mail):
    """A second parent linked to the same learner gets their own notices."""
    from app.models.student import ParentStudent

    s = school
    second = s["parents"][2]
    db.add(ParentStudent(id=uuid.uuid4(), parent_id=second.id, student_id=s["kids"][0].id,
                         relationship_type="GUARDIAN", is_primary=False))
    await db.commit()
    await agree(db, s, 0)
    told = {n.user_id for n in await notes_in_app(db, s["tenant_id"], "PAYMENT_PLAN_AGREED")}
    assert told == {s["parents"][0].id, second.id}
    assert len(await rows(db, s["tenant_id"], AGREED_KIND)) == 4   # 2 parents x 2 channels


async def test_school_wording_is_used(db, school, providers, mail):
    s = school
    tenant = await db.get(Tenant, s["tenant_id"])
    settings = dict(tenant.settings or {})
    settings["billing"] = {"message_templates": {"payment_plan_agreed": {
        "subject": "Our agreement about {{student_name}}'s fees",
        "body": "Hello {{guardian_name}}, {{instalments_summary}} from {{first_instalment_date}}."}}}
    tenant.settings = settings
    flag_modified(tenant, "settings")
    await db.commit()
    _, start = await agree(db, s, 0, count=2)
    await drain(s["tenant_id"])
    [email] = mail
    assert email["subject"] == "Our agreement about Kid00 Moyo's fees"
    assert f"Hello Pam00, 2 monthly instalments from {notices.fmt_date(start)}." in email["html"]
    [note] = await notes_in_app(db, s["tenant_id"], "PAYMENT_PLAN_AGREED")
    assert note.title == "Our agreement about Kid00 Moyo's fees"


# ---------------------------------------------------------------------------
# Cancelled
# ---------------------------------------------------------------------------

async def test_cancelled_notice_never_carries_the_reason_or_notes(db, school, providers, mail):
    s = school
    plan_id, _ = await agree(db, s, 0)
    await drain(s["tenant_id"])
    r = await cancel(s, plan_id)
    assert r.status_code == 200, r.text
    assert (await cancel(s, plan_id)).status_code in (400, 422)   # twice: refused, nothing sent

    [note] = await notes_in_app(db, s["tenant_id"], "PAYMENT_PLAN_ENDED")
    assert note.body.startswith("The payment arrangement for Kid00 has ended.")
    assert "due as normal again" in note.body
    ended = await rows(db, s["tenant_id"], ENDED_KIND)
    assert {(r.channel, r.recipient_user_id) for r in ended} == {
        ("EMAIL", s["parents"][0].id), ("WHATSAPP", s["parents"][0].id)}
    assert ended[0].payload["actor"] == "user"
    assert ended[0].payload["actor_user_id"] == str(s["admin"].id)

    await drain(s["tenant_id"])
    emails = [m for m in mail if "has ended" in m["subject"]]
    assert len(emails) == 1
    assert "The invoices are now due as normal again" in emails[0]["html"]
    assert "R900.00" in emails[0]["html"]                       # still owed, live
    wa = [w for w in providers.wa if "has ended" in w[2]]
    assert len(wa) == 1 and len(wa[0][2]) <= 120

    said = everything_said(mail, providers, await notes_in_app(db, s["tenant_id"]),
                           await rows(db, s["tenant_id"]))
    assert REASON not in said and NOTE not in said


async def test_agreed_notice_dropped_when_cancelled_before_it_went_out(db, school, providers, mail):
    s = school
    plan_id, _ = await agree(db, s, 0)
    assert (await cancel(s, plan_id)).status_code == 200
    await drain(s["tenant_id"])
    agreed = await rows(db, s["tenant_id"], AGREED_KIND)
    assert {r.status for r in agreed} == {"SKIPPED"}
    assert all("cancelled before" in (r.last_error or "") for r in agreed)
    assert {r.status for r in await rows(db, s["tenant_id"], ENDED_KIND)} == {"SENT"}
    assert [m["subject"] for m in mail] == ["Payment arrangement for Kid00 Moyo has ended"]


# ---------------------------------------------------------------------------
# Broken
# ---------------------------------------------------------------------------

async def mark_parallel(s, day, n=4):
    async def one():
        with as_job(s["tenant_id"]):
            async with async_session_factory() as session:
                out = await plans.mark_plans(session, today=day)
                await asyncio.sleep(0.05)       # hold the locks a moment
                await session.commit()
                return out
    return await asyncio.gather(*(one() for _ in range(n)))


async def test_broken_notice_once_across_reruns_and_parallel_workers(db, school, providers, mail):
    s = school
    p0, start = await agree(db, s, 0)
    p1, _ = await agree(db, s, 1, start=start)
    await drain(s["tenant_id"])
    mail.clear()
    providers.wa.clear()
    broken_day = start + timedelta(days=7)

    results = await mark_parallel(s, broken_day)
    assert sum(r.get("broken", 0) for r in results) == 2
    assert await mark(s, broken_day) == {}                       # rerun: nothing
    assert await mark(s, broken_day + timedelta(days=1)) == {}
    assert await stored_status(db, p0) == "BROKEN" and await stored_status(db, p1) == "BROKEN"

    ended_in_app = await notes_in_app(db, s["tenant_id"], "PAYMENT_PLAN_ENDED")
    assert sorted(n.user_id for n in ended_in_app) == sorted([s["parents"][0].id, s["parents"][1].id])
    assert all("wasn't paid in time" in n.body and "contact the school office" in n.body
               for n in ended_in_app)
    ended = await rows(db, s["tenant_id"], ENDED_KIND)
    assert len(ended) == 4                                        # 2 parents x 2 channels
    assert all(r.payload["actor"] == "system" and r.payload["actor_user_id"] is None for r in ended)

    await drain(s["tenant_id"])
    await drain(s["tenant_id"])
    emails = [m for m in mail if "has ended" in m["subject"]]
    assert sorted(m["to"] for m in emails) == sorted([s["parents"][0].email, s["parents"][1].email])
    assert all("was not paid in time" in m["html"] for m in emails)
    assert len([w for w in providers.wa if "has ended" in w[2]]) == 2

    # Cancelling a broken arrangement tells the family nothing new.
    assert (await cancel(s, p0)).status_code == 200
    assert len(await notes_in_app(db, s["tenant_id"], "PAYMENT_PLAN_ENDED")) == 2
    assert len(await rows(db, s["tenant_id"], ENDED_KIND)) == 4


async def test_broken_notice_dropped_when_paid_in_full_before_it_went_out(db, school, providers, mail):
    s = school
    plan_id, start = await agree(db, s, 0, balance="300.00", count=1)
    await drain(s["tenant_id"])
    assert await mark(s, start + timedelta(days=7)) == {"broken": 1}
    await db.commit()
    inv = (await db.execute(select(BillingInvoice).where(
        BillingInvoice.student_id == s["kids"][0].id))).scalar_one()
    await db.commit()
    await pay(s, inv, "300.00")
    await drain(s["tenant_id"])
    ended = await rows(db, s["tenant_id"], ENDED_KIND)
    assert ended and {r.status for r in ended} == {"SKIPPED"}
    assert all("paid in full" in (r.last_error or "") for r in ended)


# ---------------------------------------------------------------------------
# Preferences and gates
# ---------------------------------------------------------------------------

async def test_opt_outs_and_whatsapp_gate_are_honoured(db, school, providers, mail):
    s = school
    p0, p1, p2 = s["parents"]
    await db.execute(update(User).where(User.id == p0.id).values(email_opted_in=False))
    await db.execute(update(User).where(User.id == p1.id).values(whatsapp_opted_in=False))
    await db.execute(update(User).where(User.id == p2.id).values(
        notification_prefs={"invoices": {"email": False, "whatsapp": True}}))
    await db.commit()
    for kid in (0, 1, 2):
        await agree(db, s, kid)
    await drain(s["tenant_id"])
    assert {m["to"] for m in mail} == {p1.email}
    assert {w[1] for w in providers.wa} == {p0.whatsapp_phone, p2.whatsapp_phone}
    skipped = {(r.channel, r.recipient_user_id) for r in await rows(db, s["tenant_id"], AGREED_KIND)
               if r.status == "SKIPPED"}
    assert skipped == {("EMAIL", p0.id), ("WHATSAPP", p1.id), ("EMAIL", p2.id)}
    # In-app is the record and always written.
    assert len(await notes_in_app(db, s["tenant_id"], "PAYMENT_PLAN_AGREED")) == 3


# ---------------------------------------------------------------------------
# Who can trigger, isolation, robustness
# ---------------------------------------------------------------------------

async def test_teacher_cannot_trigger_notices(db, school, providers, mail):
    s = school
    await add_invoice(db, s, 0, balance="900.00")
    async with client(s["teacher"]) as c:
        r = await c.post(f"{API}/students/{s['kids'][0].id}/payment-plans",
                         json={"start_date": (TODAY + timedelta(days=2)).isoformat(),
                               "instalment_count": 2})
        assert r.status_code == 403
    plan_id, _ = await agree(db, s, 1)
    before = len(await notes_in_app(db, s["tenant_id"]))
    assert (await cancel(s, plan_id, user=s["teacher"])).status_code == 403
    assert len(await notes_in_app(db, s["tenant_id"])) == before
    assert not await rows(db, s["tenant_id"], ENDED_KIND)
    assert await stored_status(db, plan_id) == "ACTIVE"


async def test_tenant_isolation(db, school, other_school, providers, mail):
    a, b = school, other_school
    plan_id, start = await agree(db, a, 0)
    await mark(a, start + timedelta(days=7))
    await mark(b, start + timedelta(days=7))
    assert not await notes_in_app(db, b["tenant_id"])
    assert not await rows(db, b["tenant_id"])
    await drain(b["tenant_id"])
    assert mail == []
    # School B's admin can't cancel school A's arrangement (and so tells no one).
    assert (await cancel(b, plan_id)).status_code == 404
    await drain(a["tenant_id"])
    assert {m["to"] for m in mail} == {a["parents"][0].email}


async def test_a_notice_failure_never_blocks_the_arrangement(db, school, providers, mail, monkeypatch):
    s = school

    async def boom(*_a, **_k):
        raise RuntimeError("notice writer broke")

    boom.__name__ = "queue_agreed"
    monkeypatch.setattr(notices, "queue_agreed", boom)
    plan_id, _ = await agree(db, s, 0)
    assert await stored_status(db, plan_id) == "ACTIVE"
    assert not await rows(db, s["tenant_id"], AGREED_KIND)


async def test_fee_message_keys_are_on_the_settings_page(db, school):
    from app.services import fee_messages

    keys = [k for k, _t, _w in fee_messages.TEMPLATE_KEYS]
    for key in ("payment_plan_agreed", "payment_plan_cancelled", "payment_plan_broken"):
        assert key in keys and key in fee_messages.DEFAULT_TEMPLATES
        assert not fee_messages.unknown_placeholders(
            fee_messages.DEFAULT_TEMPLATES[key]["subject"] + fee_messages.DEFAULT_TEMPLATES[key]["body"])
    async with client(school["admin"]) as c:
        page = await c.get("/settings/fee-messages", headers={"Accept": "text/html"})
    assert page.status_code == 200
    assert "Payment arrangement agreed" in page.text and "Payment arrangement missed" in page.text
