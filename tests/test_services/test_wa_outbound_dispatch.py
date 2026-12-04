"""Orchestrator delivery against the database (design §15, Phase 2 acceptance).

Meta is an ``httpx.MockTransport`` with a programmable script; nothing
reaches Meta. Every test uses its own random phone number, passes
``only_phones`` to every dispatcher / receipt call, and removes what it
created (the test database is shared by concurrent agents).

Covered: each send outcome through the dispatcher; accepted-then-crash
recovered by a receipt with no second POST; an ambiguous outcome with no
receipt retried at most once; a late receipt after the retry flags the
duplicate; text OK + PDF failing (synchronously and asynchronously,
reported twice, processed concurrently) → exactly one correction; STOP
between plan and send → CANCELLED; window closed → EXPIRED with nothing
sent; recipe re-authorisation failure → CANCELLED; per-sender ordering;
media id reuse; the turn delivery summary.
"""

from __future__ import annotations

import asyncio
import json
import random
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update
from sqlalchemy import text as sql_text

from app.database import async_session_factory
from app.models import (
    BillingInvoice,
    ParentStudent,
    Student,
    SubscriptionPlan,
    Tenant,
    TenantSubscription,
    User,
    WhatsAppBotTurn,
    WhatsAppDeliveryEvent,
    WhatsAppInboundMessage,
    WhatsAppOutboundAttempt,
    WhatsAppOutboundMessage,
)
from app.models.user import Role
from app.models.whatsapp_bot_turn import TurnOutcome
from app.services.wa_bot._frozen import freeze
from app.services.wa_bot.outbound import corrections, receipts
from app.services.wa_bot.outbound.dispatcher import OutboundDispatcher
from app.services.wa_bot.outbound.parts import insert_planned_parts
from app.services.wa_bot.outbound.window import window_closes_at
from app.services.wa_bot.plan import (
    Plan,
    PlannedPart,
    TurnRecord,
    invoice_pdf_recipe,
    report_pdf_recipe,
)
from app.services.whatsapp_service import WhatsAppConfig, WhatsAppService
from app.utils.security import hash_password

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class FakeMeta:
    """Programmable Meta Cloud API. ``script`` drives ``/messages`` (one
    item per request; default: accept), ``media_script`` drives ``/media``."""

    def __init__(self) -> None:
        self.tag = uuid.uuid4().hex[:10]
        self.script: list = []
        self.media_script: list = []
        self.messages: list[dict] = []
        self.uploads = 0

    def wamid(self, n: int) -> str:
        return f"wamid.{self.tag}.{n}"

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/media"):
            self.uploads += 1
            item = self.media_script.pop(0) if self.media_script else 200
            if isinstance(item, type) and issubclass(item, Exception):
                raise item("media", request=request)
            if item == 200:
                return httpx.Response(200, json={"id": f"media-{self.tag}-{self.uploads}"})
            return httpx.Response(item, json={"error": {"code": 131053}})
        body = json.loads(request.content)
        self.messages.append(body)
        item = self.script.pop(0) if self.script else "ok"
        if isinstance(item, type) and issubclass(item, Exception):
            raise item("meta", request=request)
        if item == "ok":
            return httpx.Response(200, json={"messages": [{"id": self.wamid(len(self.messages))}]})
        status, code = item
        return httpx.Response(status, json={"error": {"code": code, "message": "x"}})

    @property
    def opaque_ids(self) -> list[str]:
        return [m.get("biz_opaque_callback_data") for m in self.messages]


class Clock:
    def __init__(self) -> None:
        self.now = datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)

    def past_real(self, seconds: float) -> None:
        """``seconds`` after the real time (receipts are stamped with it)."""
        self.now = max(self.now, datetime.now(UTC)) + timedelta(seconds=seconds)


def status_body(wamid: str, status: str, *, attempt_id=None, ts: int | None = None,
                code: int | None = None) -> dict:
    st = {"id": wamid, "status": status, "timestamp": str(ts or int(datetime.now(UTC).timestamp()))}
    if attempt_id is not None:
        st["biz_opaque_callback_data"] = str(attempt_id)
    if code is not None:
        st["errors"] = [{"code": code, "title": "Message failed"}]
    return {"object": "whatsapp_business_account",
            "entry": [{"changes": [{"value": {"statuses": [st]}}]}]}


# ---------------------------------------------------------------------------
# World: a school with WhatsApp, a verified parent, a child, an inbound
# ---------------------------------------------------------------------------

class World:
    def __init__(self) -> None:
        self.tenant_ids: list[uuid.UUID] = []
        self.plan_ids: list[uuid.UUID] = []
        self.phones: list[str] = []
        self.meta = FakeMeta()
        self.clock = Clock()

    def phone(self) -> str:
        p = "27" + str(random.randint(10**8, 10**9 - 1))
        self.phones.append(p)
        return p

    async def school(self) -> dict:
        tid, plan_id = uuid.uuid4(), uuid.uuid4()
        async with async_session_factory() as s:
            s.add(Tenant(
                id=tid, name=f"WA out {tid.hex[:6]}", slug=f"waout-{tid.hex[:10]}",
                email=f"a@waout-{tid.hex[:8]}.test", education_type="PRIMARY_SCHOOL",
                settings={"features": {"whatsapp_enabled": True, "billing": True}},
                is_active=True, onboarding_completed=True,
            ))
            s.add(SubscriptionPlan(
                id=plan_id, name=f"WA out {tid.hex[:6]}", price_monthly=Decimal("1.00"),
                trial_days=0, is_active=False, features={"whatsapp_enabled": True},
            ))
            await s.flush()
            s.add(TenantSubscription(
                id=uuid.uuid4(), tenant_id=tid, plan_id=plan_id, status="ACTIVE",
                current_period_start=date.today(),
                current_period_end=date.today() + timedelta(days=30),
            ))
            await s.commit()
        self.tenant_ids.append(tid)
        self.plan_ids.append(plan_id)
        return {"tenant_id": tid}

    async def parent(self, school: dict, phone: str, **kw) -> uuid.UUID:
        uid, sid = uuid.uuid4(), uuid.uuid4()
        async with async_session_factory() as s:
            s.add(User(
                id=uid, tenant_id=school["tenant_id"], email=f"p-{uid.hex[:8]}@waout.test",
                password_hash=hash_password("x"), first_name="Thandi", last_name="Nkosi",
                role=Role.PARENT.value, is_active=True, phone="+" + phone,
                whatsapp_phone="+" + phone, whatsapp_opted_in=True,
                whatsapp_verified_at=datetime.now(UTC), language=kw.get("language", "en"),
            ))
            s.add(Student(id=sid, tenant_id=school["tenant_id"], first_name="Lindi",
                          last_name="Nkosi", is_active=True))
            await s.flush()
            s.add(ParentStudent(parent_id=uid, student_id=sid, relationship_type="PARENT",
                                is_primary=True))
            await s.commit()
        school.setdefault("parents", {})[uid] = sid
        return uid

    async def invoice(self, school: dict, parent_id: uuid.UUID) -> uuid.UUID:
        iid = uuid.uuid4()
        async with async_session_factory() as s:
            s.add(BillingInvoice(
                id=iid, tenant_id=school["tenant_id"], student_id=school["parents"][parent_id],
                invoice_number=f"INV-2026-{random.randint(1000, 9999)}",
                due_date=date.today() + timedelta(days=7), subtotal=Decimal("500.00"),
                total_amount=Decimal("500.00"), amount_paid=Decimal("0.00"),
                balance=Decimal("500.00"), status="SENT", created_by=parent_id,
            ))
            await s.commit()
        return iid

    async def inbound(self, phone: str, *, age_s: float = 5) -> uuid.UUID:
        iid = uuid.uuid4()
        at = datetime.now(UTC) - timedelta(seconds=age_s)
        async with async_session_factory() as s:
            s.add(WhatsAppInboundMessage(
                id=iid, from_phone=phone, message_type="text", text="hi",
                meta_message_id=f"wamid.in.{uuid.uuid4().hex}", status="DONE",
                provider_ts=at, created_at=at, processed_at=at,
            ))
            await s.commit()
        return iid

    async def plan(self, inbound_id: uuid.UUID, phone: str, parts: list[PlannedPart], *,
                   tenant_id=None, user_id=None) -> list[uuid.UUID]:
        plan = Plan(parts=tuple(parts), turn=TurnRecord(outcome=TurnOutcome.REPLIED_AI),
                    conversation=None, tenant_id=tenant_id, user_id=user_id, to_phone=phone)
        async with async_session_factory() as s:
            s.add(WhatsAppBotTurn(
                id=uuid.uuid4(), inbound_message_id=inbound_id, claim_id=uuid.uuid4(),
                tenant_id=tenant_id, user_id=user_id, outcome=plan.turn.outcome.value,
                delivery_summary=plan.delivery_summary.value,
            ))
            closes = await window_closes_at(s, phone)
            ids = await insert_planned_parts(s, inbound_id, 1, plan, closes)
            await s.commit()
        return ids

    def dispatcher(self, *, handler=None, **kw) -> OutboundDispatcher:
        meta = self.meta
        transport_handler = handler or meta.handler

        async def _svc(_session):
            svc = WhatsAppService(WhatsAppConfig(
                phone_number_id="1555000", business_account_id="9", access_token="t",
                verify_token="v", app_secret="s",
            ))
            svc.http_transport = httpx.MockTransport(transport_handler)
            return svc

        return OutboundDispatcher(service_factory=_svc, clock=self.clock,
                                  rng=random.Random(7), listen=False, **kw)

    async def run(self, disp: OutboundDispatcher, phone: str, passes: int = 1) -> None:
        for _ in range(passes):
            await disp.run_once(only_phones=[phone])

    async def cleanup(self) -> None:
        async with async_session_factory() as s:
            for p in self.phones:
                part_ids = select(WhatsAppOutboundMessage.id).where(
                    WhatsAppOutboundMessage.to_phone == p)
                attempt_ids = select(WhatsAppOutboundAttempt.attempt_id).where(
                    WhatsAppOutboundAttempt.part_id.in_(part_ids))
                await s.execute(delete(WhatsAppDeliveryEvent).where(
                    WhatsAppDeliveryEvent.part_id.in_(part_ids)
                    | WhatsAppDeliveryEvent.attempt_id.in_(attempt_ids)))
                inbound_ids = select(WhatsAppInboundMessage.id).where(
                    WhatsAppInboundMessage.from_phone == p)
                await s.execute(delete(WhatsAppBotTurn).where(
                    WhatsAppBotTurn.inbound_message_id.in_(inbound_ids)))
                await s.execute(delete(WhatsAppOutboundMessage).where(
                    WhatsAppOutboundMessage.to_phone == p))
                await s.execute(delete(WhatsAppInboundMessage).where(
                    WhatsAppInboundMessage.from_phone == p))
            await s.execute(delete(WhatsAppDeliveryEvent).where(
                WhatsAppDeliveryEvent.meta_message_id.like(f"wamid.{self.meta.tag}.%")))
            for tid in self.tenant_ids:
                await s.execute(sql_text("DELETE FROM tenants WHERE id = :t"), {"t": tid})
            for pid in self.plan_ids:
                await s.execute(delete(SubscriptionPlan).where(SubscriptionPlan.id == pid))
            await s.commit()


@pytest_asyncio.fixture
async def world():
    w = World()
    try:
        yield w
    finally:
        await w.cleanup()


def text_part(body: str = "Lindi owes R500.", suffix: str = "p0") -> PlannedPart:
    return PlannedPart(kind="text", body=body, payload=freeze({}), dedupe_suffix=suffix)


async def parts_of(inbound_id: uuid.UUID) -> list[WhatsAppOutboundMessage]:
    async with async_session_factory() as s:
        return list((await s.execute(
            select(WhatsAppOutboundMessage)
            .where(WhatsAppOutboundMessage.inbound_message_id == inbound_id)
            .order_by(WhatsAppOutboundMessage.part_seq)
        )).scalars().all())


async def attempts_of(part_id: uuid.UUID) -> list[WhatsAppOutboundAttempt]:
    async with async_session_factory() as s:
        return list((await s.execute(
            select(WhatsAppOutboundAttempt)
            .where(WhatsAppOutboundAttempt.part_id == part_id)
            .order_by(WhatsAppOutboundAttempt.attempt_no)
        )).scalars().all())


async def summary_of(inbound_id: uuid.UUID) -> str:
    async with async_session_factory() as s:
        return (await s.execute(
            select(WhatsAppBotTurn.delivery_summary)
            .where(WhatsAppBotTurn.inbound_message_id == inbound_id)
        )).scalar_one()


async def text_world(world: World, *parts: PlannedPart):
    school = await world.school()
    phone = world.phone()
    parent = await world.parent(school, phone)
    inbound = await world.inbound(phone)
    ids = await world.plan(inbound, phone, list(parts or [text_part()]),
                           tenant_id=school["tenant_id"], user_id=parent)
    return school, phone, parent, inbound, ids


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------

async def test_plan_inserts_pending_parts_once(world):
    school, phone, parent, inbound, ids = await text_world(
        world, text_part("one", "p0"), text_part("two", "p1"))
    assert len(ids) == 2
    # Committing the same plan again creates nothing new (dedupe keys).
    plan = Plan(parts=(text_part("one", "p0"), text_part("two", "p1")),
                turn=TurnRecord(outcome=TurnOutcome.REPLIED_AI), conversation=None,
                tenant_id=school["tenant_id"], user_id=parent, to_phone="+" + phone)
    async with async_session_factory() as s:
        again = await insert_planned_parts(s, inbound, 1, plan, None)
        await s.commit()
    assert again == ids
    parts = await parts_of(inbound)
    assert [(p.state, p.part_seq, p.dedupe_key) for p in parts] == [
        ("PENDING", 0, f"in:{inbound}:p0"), ("PENDING", 1, f"in:{inbound}:p1")]
    assert parts[0].to_phone == phone and parts[0].payload["_gate"]["opted_in"] is True
    assert parts[0].deliver_before <= datetime.now(UTC) + timedelta(hours=6)
    assert await summary_of(inbound) == "PENDING"


# ---------------------------------------------------------------------------
# Outcomes through the dispatcher
# ---------------------------------------------------------------------------

async def test_accepted_text_and_interactive(world):
    buttons = PlannedPart(kind="interactive_buttons", body="Pick one",
                          payload=freeze({"buttons": [{"id": "a", "title": "A"}]}),
                          dedupe_suffix="p1")
    _, phone, _, inbound, ids = await text_world(world, text_part(), buttons)
    disp = world.dispatcher()
    await world.run(disp, phone, passes=3)
    parts = await parts_of(inbound)
    assert [p.state for p in parts] == ["ACCEPTED", "ACCEPTED"]
    assert [m["type"] for m in world.meta.messages] == ["text", "interactive"]
    assert world.meta.messages[1]["interactive"]["action"]["buttons"][0]["reply"]["id"] == "a"
    for part, n in zip(parts, (1, 2), strict=True):
        [a] = await attempts_of(part.id)
        assert a.outcome == "ACCEPTED" and a.meta_message_id == world.meta.wamid(n)
        assert part.meta_message_id == world.meta.wamid(n)
        assert world.meta.opaque_ids[n - 1] == str(a.attempt_id)
    assert await summary_of(inbound) == "COMPLETE"


async def test_not_sent_is_retried_then_accepted(world):
    _, phone, _, inbound, [pid] = await text_world(world)
    world.meta.script = [httpx.ConnectError, (429, 130429)]
    disp = world.dispatcher()
    await world.run(disp, phone)
    [part] = await parts_of(inbound)
    assert part.state == "RETRY_WAIT" and part.next_attempt_at is not None
    world.clock.advance(60)
    await world.run(disp, phone)
    [part] = await parts_of(inbound)
    assert part.state == "RETRY_WAIT"
    world.clock.advance(60)
    await world.run(disp, phone)
    [part] = await parts_of(inbound)
    assert part.state == "ACCEPTED" and part.attempts == 3
    assert [a.outcome for a in await attempts_of(pid)] == ["NOT_SENT", "NOT_SENT", "ACCEPTED"]


async def test_not_sent_until_attempts_run_out(world):
    _, phone, _, inbound, [pid] = await text_world(world)
    world.meta.script = [httpx.ConnectError] * 3
    disp = world.dispatcher()
    for _ in range(3):
        await world.run(disp, phone)
        world.clock.advance(60)
    [part] = await parts_of(inbound)
    assert (part.state, part.failure_reason) == ("FAILED", "ATTEMPTS_EXHAUSTED")
    assert len(world.meta.messages) == 3
    assert await summary_of(inbound) == "UNDELIVERED"


async def test_rejected_fails_without_retry(world):
    _, phone, _, inbound, [pid] = await text_world(world)
    world.meta.script = [(400, 131026)]
    disp = world.dispatcher()
    await world.run(disp, phone, passes=2)
    [part] = await parts_of(inbound)
    assert (part.state, part.failure_reason) == ("FAILED", "META_131026")
    [a] = await attempts_of(pid)
    assert (a.outcome, a.http_status, a.error_code) == ("REJECTED", 400, 131026)
    assert len(world.meta.messages) == 1
    assert await summary_of(inbound) == "UNDELIVERED"


async def test_meta_window_closed_expires(world):
    _, phone, _, inbound, _ = await text_world(world)
    world.meta.script = [(400, 131047)]
    await world.run(world.dispatcher(), phone)
    [part] = await parts_of(inbound)
    assert (part.state, part.failure_reason) == ("EXPIRED", "WINDOW_CLOSED")


async def test_ambiguous_goes_unknown_without_a_second_call(world):
    _, phone, _, inbound, [pid] = await text_world(world)
    world.meta.script = [httpx.ReadTimeout]
    disp = world.dispatcher()
    await world.run(disp, phone, passes=3)
    [part] = await parts_of(inbound)
    assert part.state == "UNKNOWN" and part.reconcile_until is not None
    assert len(world.meta.messages) == 1
    [a] = await attempts_of(pid)
    assert a.outcome == "AMBIGUOUS"
    assert await summary_of(inbound) == "PENDING"


async def test_unknown_settled_by_a_receipt(world):
    _, phone, _, inbound, [pid] = await text_world(world)
    world.meta.script = [(503, 2)]
    disp = world.dispatcher()
    await world.run(disp, phone)
    [a] = await attempts_of(pid)
    assert await receipts.ingest_status_payload(
        status_body("wamid.late.1" + world.meta.tag, "delivered", attempt_id=a.attempt_id)) == 1
    await world.run(disp, phone)
    [part] = await parts_of(inbound)
    assert part.state == "ACCEPTED" and part.delivery_status == "DELIVERED"
    assert part.meta_message_id == "wamid.late.1" + world.meta.tag
    assert len(world.meta.messages) == 1
    assert await summary_of(inbound) == "COMPLETE"


# ---------------------------------------------------------------------------
# §6.4 accepted, then the worker crashed before persisting
# ---------------------------------------------------------------------------

async def test_accepted_then_crash_is_recovered_by_the_receipt(world):
    _, phone, _, inbound, [pid] = await text_world(world)
    disp = world.dispatcher()

    async def crash(*args, **kwargs):
        raise RuntimeError("worker died before committing the outcome")

    disp._record = crash
    await world.run(disp, phone)
    [part] = await parts_of(inbound)
    [a] = await attempts_of(pid)
    assert part.state == "SENDING" and part.meta_message_id is None
    assert a.outcome == "PENDING", "the attempt row was committed before the call"
    assert world.meta.opaque_ids == [str(a.attempt_id)]

    restarted = world.dispatcher()
    world.clock.advance(46)  # past the 45 s text lease
    await world.run(restarted, phone)
    [part] = await parts_of(inbound)
    assert part.state == "UNKNOWN"

    await receipts.ingest_status_payload(
        status_body(world.meta.wamid(1), "sent", attempt_id=a.attempt_id))
    await world.run(restarted, phone, passes=2)
    [part] = await parts_of(inbound)
    [a] = await attempts_of(pid)
    assert part.state == "ACCEPTED" and part.meta_message_id == world.meta.wamid(1)
    assert a.outcome == "ACCEPTED" and a.meta_message_id == world.meta.wamid(1)
    assert len(world.meta.messages) == 1, "no second POST"
    assert await summary_of(inbound) == "COMPLETE"


async def test_lease_lost_before_any_call_is_released(world):
    _, phone, _, inbound, [pid] = await text_world(world)
    async with async_session_factory() as s:
        await s.execute(update(WhatsAppOutboundMessage).where(WhatsAppOutboundMessage.id == pid)
                        .values(state="SENDING", claim_id=uuid.uuid4(),
                                lease_until=world.clock.now - timedelta(seconds=1)))
        await s.commit()
    disp = world.dispatcher()
    await world.run(disp, phone)
    [part] = await parts_of(inbound)
    # Recovered as not sent; the lost claim used up an attempt.
    assert part.state == "RETRY_WAIT" and part.attempts == 1
    assert world.meta.messages == []
    world.clock.advance(10)
    await world.run(disp, phone)
    [part] = await parts_of(inbound)
    assert part.state == "ACCEPTED" and part.attempts == 2
    assert len(world.meta.messages) == 1
    assert [(a.outcome, a.error_class) for a in await attempts_of(pid)][0] == (
        "NOT_SENT", "PRECALL_LEASE_EXPIRED")


async def _expire_claim(part_id: uuid.UUID, now: datetime) -> None:
    async with async_session_factory() as s:
        await s.execute(update(WhatsAppOutboundMessage)
                        .where(WhatsAppOutboundMessage.id == part_id)
                        .values(state="SENDING", claim_id=uuid.uuid4(), next_attempt_at=None,
                                lease_until=now - timedelta(seconds=1)))
        await s.commit()


async def test_lease_lost_before_the_call_every_time_fails_and_frees_the_queue(world):
    # A part whose worker dies before the call (e.g. OOM while rendering)
    # must not hold its recipient's queue until it goes stale.
    _, phone, _, inbound, [first, second] = await text_world(
        world, text_part("one", "p0"), text_part("two", "p1"))
    disp = world.dispatcher()
    for _ in range(3):
        await _expire_claim(first, world.clock.now)
        await disp._recover_expired([phone], world.clock.now)
        world.clock.advance(40)
    one, two = await parts_of(inbound)
    assert (one.state, one.failure_reason, one.attempts) == ("FAILED", "ATTEMPTS_EXHAUSTED", 3)
    assert world.meta.messages == []
    await world.run(disp, phone)
    assert [m["text"]["body"] for m in world.meta.messages] == ["two"]


async def test_precall_overrun_uses_attempts_then_corrects(world, monkeypatch):
    from app.services.wa_bot.outbound import recipes

    _, phone, _, inbound, [text_id, doc_id] = await _invoice_world(world)

    async def hang(*_a, **_k):
        await asyncio.sleep(30)

    monkeypatch.setattr(recipes, "render", hang)
    disp = world.dispatcher()
    real_budget = disp._precall_budget
    disp._precall_budget = lambda claim: 3.0 if claim.kind == "document" else real_budget(claim)
    await world.run(disp, phone, passes=2)       # text sent, doc times out
    _, doc = await parts_of(inbound)
    assert (doc.state, doc.attempts) == ("RETRY_WAIT", 1)
    for _ in range(2):
        world.clock.advance(40)
        await world.run(disp, phone)
    text_p, doc, corr = await parts_of(inbound)
    assert (doc.state, doc.failure_reason) == ("FAILED", "ATTEMPTS_EXHAUSTED")
    assert [a.error_class for a in await attempts_of(doc_id)] == ["PRECALL_TIMEOUT"] * 3
    assert world.meta.uploads == 0
    await world.run(disp, phone)
    text_p, doc, corr = await parts_of(inbound)
    assert corr.kind == "correction" and corr.state == "ACCEPTED"
    assert [m["type"] for m in world.meta.messages] == ["text", "text"]


async def test_precall_exception_uses_an_attempt(world, monkeypatch):
    from app.services.wa_bot.outbound import gates as gates_mod

    _, phone, _, inbound, [pid] = await text_world(world)

    async def broken(*_a, **_k):
        raise RuntimeError("bad row")

    monkeypatch.setattr(gates_mod, "evaluate", broken)
    disp = world.dispatcher()
    await world.run(disp, phone)
    [part] = await parts_of(inbound)
    assert (part.state, part.attempts) == ("RETRY_WAIT", 1)
    [a] = await attempts_of(pid)
    assert (a.outcome, a.error_class) == ("NOT_SENT", "PRECALL_ERROR")
    assert world.meta.messages == []


async def test_slow_preparation_does_not_cancel_the_call(world):
    # The pre-call deadline covers preparation only: a call that starts
    # near it is not cancelled mid-request.
    _, phone, _, inbound, [pid] = await text_world(world)
    meta = world.meta

    async def slow(request):
        await asyncio.sleep(3.0)
        return meta.handler(request)

    disp = world.dispatcher(handler=slow)
    disp._precall_budget = lambda claim: 2.0
    await world.run(disp, phone)
    [part] = await parts_of(inbound)
    assert part.state == "ACCEPTED" and part.meta_message_id == meta.wamid(1)
    [a] = await attempts_of(pid)
    assert a.outcome == "ACCEPTED"


async def test_call_overrunning_its_bound_is_recorded_ambiguous(world, monkeypatch):
    from app.services.wa_bot.outbound import dispatcher as dispatcher_mod

    _, phone, _, inbound, [pid] = await text_world(world)
    meta = world.meta

    async def hang(request):
        await asyncio.sleep(5)
        return meta.handler(request)

    monkeypatch.setattr(dispatcher_mod, "SEND_HTTP_TIMEOUT_S",
                        0.3 - dispatcher_mod.PRE_CALL_MARGIN_S)
    disp = world.dispatcher(handler=hang)
    await world.run(disp, phone)
    [part] = await parts_of(inbound)
    assert part.state == "UNKNOWN" and part.reconcile_until is not None
    [a] = await attempts_of(pid)
    assert (a.outcome, a.error_class) == ("AMBIGUOUS", "CALL_TIMEOUT")


# ---------------------------------------------------------------------------
# §6.5 ambiguous with no receipt: one retry at most
# ---------------------------------------------------------------------------

async def test_ambiguous_without_receipt_is_retried_once_at_most(world):
    _, phone, _, inbound, [pid] = await text_world(world)
    world.meta.script = [httpx.ReadTimeout, httpx.WriteTimeout]
    disp = world.dispatcher()
    await world.run(disp, phone)
    world.clock.advance(121)
    await world.run(disp, phone)               # window passed -> RETRY_WAIT
    world.clock.advance(10)
    await world.run(disp, phone)               # second (ambiguous) call
    world.clock.advance(121)
    await world.run(disp, phone, passes=3)     # no second retry
    [part] = await parts_of(inbound)
    assert (part.state, part.failure_reason) == ("FAILED", "UNCERTAIN")
    assert len(world.meta.messages) == 2
    assert [a.outcome for a in await attempts_of(pid)] == ["AMBIGUOUS", "AMBIGUOUS"]
    assert await summary_of(inbound) == "UNCERTAIN"


async def test_not_duplicate_tolerant_is_never_retried_after_ambiguity(world):
    part = PlannedPart(kind="text", body="pay now", payload=freeze({}), dedupe_suffix="p0",
                       duplicate_tolerant=False)
    _, phone, _, inbound, _ = await text_world(world, part)
    world.meta.script = [httpx.ReadTimeout]
    disp = world.dispatcher()
    await world.run(disp, phone)
    world.clock.advance(121)
    await world.run(disp, phone, passes=2)
    [p] = await parts_of(inbound)
    assert (p.state, p.failure_reason) == ("FAILED", "UNCERTAIN")
    assert len(world.meta.messages) == 1


async def test_late_receipt_after_retry_flags_the_duplicate(world):
    _, phone, _, inbound, [pid] = await text_world(world)
    world.meta.script = [httpx.ReadTimeout, "ok"]
    disp = world.dispatcher()
    await world.run(disp, phone)
    world.clock.advance(121)
    await world.run(disp, phone)
    world.clock.advance(10)
    await world.run(disp, phone)
    [part] = await parts_of(inbound)
    assert part.state == "ACCEPTED" and part.meta_message_id == world.meta.wamid(2)
    first, second = await attempts_of(pid)
    # The first copy did arrive after all.
    await receipts.ingest_status_payload(
        status_body(f"wamid.{world.meta.tag}.first", "delivered", attempt_id=first.attempt_id))
    await world.run(disp, phone)
    first, second = await attempts_of(pid)
    assert first.outcome == "ACCEPTED" and first.duplicate_confirmed is True
    assert second.duplicate_confirmed is False
    [part] = await parts_of(inbound)
    assert part.state == "ACCEPTED" and len(world.meta.messages) == 2


# ---------------------------------------------------------------------------
# §6.6 text OK, PDF fails → exactly one correction
# ---------------------------------------------------------------------------

async def _invoice_world(world: World, *, language: str = "en"):
    school = await world.school()
    phone = world.phone()
    parent = await world.parent(school, phone, language=language)
    invoice = await world.invoice(school, parent)
    inbound = await world.inbound(phone)
    doc = PlannedPart(
        kind="document", body=None, dedupe_suffix="p1",
        payload=invoice_pdf_recipe(student_id=school["parents"][parent], invoice_id=invoice,
                                   parent_id=parent, tenant_id=school["tenant_id"]),
    )
    ids = await world.plan(inbound, phone, [text_part("Here is Lindi's invoice."), doc],
                           tenant_id=school["tenant_id"], user_id=parent)
    return school, phone, parent, inbound, ids


async def test_pdf_fails_synchronously_one_correction(world):
    _, phone, _, inbound, [text_id, doc_id] = await _invoice_world(world)
    world.meta.script = ["ok", (400, 131053)]
    disp = world.dispatcher()
    await world.run(disp, phone, passes=4)
    text_p, doc_p, corr = await parts_of(inbound)
    assert text_p.state == "ACCEPTED"
    assert (doc_p.state, doc_p.failure_reason) == ("FAILED", "META_131053")
    assert corr.kind == "correction" and corr.correction_of_part_id == doc_id
    assert corr.dedupe_key == f"correction:{doc_id}" and corr.state == "ACCEPTED"
    assert "invoice PDF" in corr.body_text
    assert [m["type"] for m in world.meta.messages] == ["text", "document", "text"]
    assert world.meta.messages[1]["document"]["id"].startswith("media-")
    assert world.meta.uploads == 1
    assert await summary_of(inbound) == "PARTIAL"
    # Reported again: still one correction.
    async with async_session_factory() as s:
        doc = await s.get(WhatsAppOutboundMessage, doc_id)
        assert await corrections.maybe_correct(s, doc, now=world.clock.now) == corr.id
        await s.commit()
    assert len(await parts_of(inbound)) == 3


async def test_pdf_fails_asynchronously_reported_twice_concurrently(world):
    _, phone, _, inbound, [text_id, doc_id] = await _invoice_world(world, language="af")
    disp = world.dispatcher()
    await world.run(disp, phone, passes=3)
    text_p, doc_p = await parts_of(inbound)
    assert (text_p.state, doc_p.state) == ("ACCEPTED", "ACCEPTED")
    assert await summary_of(inbound) == "COMPLETE"
    wamid = doc_p.meta_message_id
    base = int(datetime.now(UTC).timestamp())
    await receipts.ingest_status_payload(status_body(wamid, "failed", ts=base, code=131026))
    await receipts.ingest_status_payload(status_body(wamid, "failed", ts=base + 1, code=131026))
    # Duplicate webhook delivery is stored once.
    assert await receipts.ingest_status_payload(
        status_body(wamid, "failed", ts=base, code=131026)) == 0
    # Inside the settle delay nothing happens.
    await world.run(disp, phone)
    assert len(await parts_of(inbound)) == 2
    world.clock.past_real(61)
    # Two workers process the two failure reports at the same time.
    matched = await asyncio.gather(
        receipts.process_unmatched([phone], now=world.clock.now),
        receipts.process_unmatched([phone], now=world.clock.now),
    )
    assert sum(matched) == 2
    parts = await parts_of(inbound)
    assert [p.kind for p in parts] == ["text", "document", "correction"]
    assert parts[1].delivery_status == "FAILED" and parts[1].status_conflict is False
    # Reported yet again, concurrently: still one correction.
    await asyncio.gather(*(correct_again(doc_id, world.clock.now) for _ in range(3)))
    await world.run(disp, phone, passes=2)
    parts = await parts_of(inbound)
    assert [p.kind for p in parts] == ["text", "document", "correction"]
    corr = parts[2]
    assert corr.state == "ACCEPTED" and "faktuur-PDF" in corr.body_text
    assert corr.dedupe_key == f"correction:{doc_id}"
    assert await summary_of(inbound) == "PARTIAL"


async def correct_again(part_id: uuid.UUID, now: datetime) -> None:
    async with async_session_factory() as s:
        part = await s.get(WhatsAppOutboundMessage, part_id)
        await corrections.maybe_correct(s, part, now=now)
        await s.commit()


async def test_positive_evidence_outranks_failed(world):
    _, phone, _, inbound, [pid] = await text_world(world)
    disp = world.dispatcher()
    await world.run(disp, phone)
    [part] = await parts_of(inbound)
    base = int(datetime.now(UTC).timestamp())
    for st, dt in (("read", 9), ("delivered", 5), ("failed", 3)):
        await receipts.ingest_status_payload(status_body(part.meta_message_id, st, ts=base + dt))
    world.clock.past_real(61)
    await world.run(disp, phone, passes=2)
    [part] = await parts_of(inbound)
    assert part.delivery_status == "READ" and part.status_conflict is True
    async with async_session_factory() as s:
        n = (await s.execute(select(WhatsAppDeliveryEvent).where(
            WhatsAppDeliveryEvent.part_id == pid))).scalars().all()
    assert len(n) == 3


async def test_media_id_is_reused_across_attempts(world):
    _, phone, _, inbound, [text_id, doc_id] = await _invoice_world(world)
    world.meta.script = ["ok", (429, None), "ok"]
    disp = world.dispatcher()
    await world.run(disp, phone, passes=2)
    world.clock.advance(60)
    await world.run(disp, phone, passes=2)
    _, doc_p = await parts_of(inbound)
    assert doc_p.state == "ACCEPTED"
    assert world.meta.uploads == 1
    docs = [m for m in world.meta.messages if m["type"] == "document"]
    assert len(docs) == 2 and docs[0]["document"]["id"] == docs[1]["document"]["id"]
    assert docs[0]["document"]["filename"].endswith(".pdf")
    a1, a2 = await attempts_of(doc_id)
    assert a1.media_id == a2.media_id is not None


# ---------------------------------------------------------------------------
# Send-time re-checks
# ---------------------------------------------------------------------------

async def test_stop_between_plan_and_send_cancels(world):
    _, phone, parent, inbound, _ = await _invoice_world(world)
    async with async_session_factory() as s:
        await s.execute(update(User).where(User.id == parent).values(whatsapp_opted_in=False))
        await s.commit()
    await world.run(world.dispatcher(), phone, passes=3)
    parts = await parts_of(inbound)
    assert [(p.state, p.failure_reason) for p in parts] == [
        ("CANCELLED", "OPTED_OUT"), ("CANCELLED", "OPTED_OUT")]
    assert world.meta.messages == [] and world.meta.uploads == 0
    assert await summary_of(inbound) == "UNDELIVERED"


async def test_reply_planned_for_an_opted_out_parent_is_still_sent(world):
    # The STOP confirmation is planned after the opt-out committed.
    school = await world.school()
    phone = world.phone()
    parent = await world.parent(school, phone)
    async with async_session_factory() as s:
        await s.execute(update(User).where(User.id == parent).values(whatsapp_opted_in=False))
        await s.commit()
    inbound = await world.inbound(phone)
    await world.plan(inbound, phone, [text_part("You've been unsubscribed.")],
                     tenant_id=school["tenant_id"], user_id=parent)
    await world.run(world.dispatcher(), phone)
    [part] = await parts_of(inbound)
    assert part.state == "ACCEPTED" and len(world.meta.messages) == 1


async def test_unverified_since_planning_cancels(world):
    _, phone, parent, inbound, _ = await text_world(world)
    async with async_session_factory() as s:
        await s.execute(update(User).where(User.id == parent)
                        .values(whatsapp_phone="+27999999999"))
        await s.commit()
    await world.run(world.dispatcher(), phone)
    [part] = await parts_of(inbound)
    assert (part.state, part.failure_reason) == ("CANCELLED", "NOT_VERIFIED")


async def test_school_blocked_since_planning_cancels(world):
    school, phone, _, inbound, _ = await text_world(world)
    async with async_session_factory() as s:
        await s.execute(update(TenantSubscription)
                        .where(TenantSubscription.tenant_id == school["tenant_id"])
                        .values(status="SUSPENDED"))
        await s.commit()
    # The school's gate snapshot from planning is kept up to
    # tenant_gate.TTL_S (accepted staleness, design §12.5); once it has
    # expired the suspension is seen at send time.
    from app.services.wa_bot import tenant_gate
    tenant_gate.clear(school["tenant_id"])
    await world.run(world.dispatcher(), phone)
    [part] = await parts_of(inbound)
    assert (part.state, part.failure_reason) == ("CANCELLED", "TENANT_BLOCKED")
    assert world.meta.messages == []


async def test_window_closed_expires_and_sends_nothing(world):
    school = await world.school()
    phone = world.phone()
    parent = await world.parent(school, phone)
    inbound = await world.inbound(phone, age_s=24 * 3600 + 60)
    await world.plan(inbound, phone, [text_part(), text_part("more", "p1")],
                     tenant_id=school["tenant_id"], user_id=parent)
    await world.run(world.dispatcher(), phone, passes=3)
    parts = await parts_of(inbound)
    assert [(p.state, p.failure_reason) for p in parts] == [
        ("EXPIRED", "WINDOW_CLOSED"), ("EXPIRED", "WINDOW_CLOSED")]
    assert world.meta.messages == []
    assert await summary_of(inbound) == "UNDELIVERED"


async def test_stale_part_expires(world):
    _, phone, _, inbound, [pid] = await text_world(world)
    async with async_session_factory() as s:
        await s.execute(update(WhatsAppOutboundMessage).where(WhatsAppOutboundMessage.id == pid)
                        .values(deliver_before=world.clock.now - timedelta(seconds=1)))
        await s.commit()
    await world.run(world.dispatcher(), phone)
    [part] = await parts_of(inbound)
    assert (part.state, part.failure_reason) == ("EXPIRED", "STALE")
    assert world.meta.messages == []


async def test_recipe_reauthorisation_failure_cancels(world):
    school, phone, parent, inbound, [text_id, doc_id] = await _invoice_world(world)
    async with async_session_factory() as s:
        await s.execute(delete(ParentStudent).where(ParentStudent.parent_id == parent))
        await s.commit()
    await world.run(world.dispatcher(), phone, passes=3)
    text_p, doc_p = await parts_of(inbound)
    assert text_p.state == "ACCEPTED"
    assert (doc_p.state, doc_p.failure_reason) == ("CANCELLED", "RECIPE_NOT_ALLOWED")
    assert [m["type"] for m in world.meta.messages] == ["text"]
    assert world.meta.uploads == 0
    assert await summary_of(inbound) == "PARTIAL"


async def test_missing_record_fails_and_is_corrected(world):
    school = await world.school()
    phone = world.phone()
    parent = await world.parent(school, phone)
    inbound = await world.inbound(phone)
    doc = PlannedPart(kind="document", body=None, dedupe_suffix="p1",
                      payload=report_pdf_recipe(student_id=school["parents"][parent],
                                                report_id=uuid.uuid4(), parent_id=parent,
                                                tenant_id=school["tenant_id"]))
    await world.plan(inbound, phone, [text_part("Here is the report."), doc],
                     tenant_id=school["tenant_id"], user_id=parent)
    await world.run(world.dispatcher(), phone, passes=4)
    text_p, doc_p, corr = await parts_of(inbound)
    assert (doc_p.state, doc_p.failure_reason) == ("FAILED", "NOT_FOUND")
    assert corr.state == "ACCEPTED" and "report PDF" in corr.body_text


# ---------------------------------------------------------------------------
# Per-sender ordering
# ---------------------------------------------------------------------------

async def test_parts_go_out_in_order_per_sender(world):
    school = await world.school()
    phone = world.phone()
    parent = await world.parent(school, phone)
    first = await world.inbound(phone, age_s=20)
    await world.plan(first, phone, [text_part("A0", "p0"), text_part("A1", "p1")],
                     tenant_id=school["tenant_id"], user_id=parent)
    second = await world.inbound(phone, age_s=10)
    await world.plan(second, phone, [text_part("B0", "p0")],
                     tenant_id=school["tenant_id"], user_id=parent)
    world.meta.script = [(429, None)]   # A0 has to wait
    disp = world.dispatcher()
    n = await disp.run_once(only_phones=[phone])
    assert n == 1, "one claim per sender per pass"
    await world.run(disp, phone, passes=2)
    assert [m["text"]["body"] for m in world.meta.messages] == ["A0"], \
        "nothing overtakes a part waiting to retry"
    world.clock.advance(60)
    await world.run(disp, phone, passes=4)
    assert [m["text"]["body"] for m in world.meta.messages] == ["A0", "A0", "A1", "B0"]


async def test_unknown_head_blocks_later_parts_until_settled(world):
    _, phone, _, inbound, ids = await text_world(
        world, text_part("one", "p0"), text_part("two", "p1"))
    world.meta.script = [httpx.ReadTimeout]
    disp = world.dispatcher()
    await world.run(disp, phone, passes=3)
    assert [m["text"]["body"] for m in world.meta.messages] == ["one"]
    [a] = await attempts_of(ids[0])
    await receipts.ingest_status_payload(
        status_body(f"wamid.{world.meta.tag}.x", "sent", attempt_id=a.attempt_id))
    await world.run(disp, phone, passes=2)
    assert [m["text"]["body"] for m in world.meta.messages] == ["one", "two"]


async def test_only_phones_scoping(world):
    _, phone, _, inbound, _ = await text_world(world)
    other = world.phone()
    disp = world.dispatcher()
    assert await disp.run_once(only_phones=[other]) == 0
    assert await disp.run_once(only_phones=[]) == 0
    [part] = await parts_of(inbound)
    assert part.state == "PENDING"


async def test_legacy_row_gets_delivery_status_by_wamid(world):
    phone = world.phone()
    wamid = f"wamid.{world.meta.tag}.legacy"
    async with async_session_factory() as s:
        s.add(WhatsAppOutboundMessage(id=uuid.uuid4(), to_phone=phone, message_type="template",
                                      template_name="attendance_alert", meta_message_id=wamid))
        await s.commit()
    await receipts.ingest_status_payload(status_body(wamid, "read"))
    assert await receipts.process_unmatched([phone]) == 1
    async with async_session_factory() as s:
        row = (await s.execute(select(WhatsAppOutboundMessage).where(
            WhatsAppOutboundMessage.meta_message_id == wamid))).scalar_one()
    assert row.delivery_status == "READ" and row.state == "ACCEPTED"


# ---------------------------------------------------------------------------
# Recipes are bound to the part's own recipient
# ---------------------------------------------------------------------------

async def test_recipe_for_another_parent_is_never_sent(world):
    school = await world.school()
    phone = world.phone()
    owner = await world.parent(school, world.phone())      # the invoice's family
    recipient = await world.parent(school, phone)          # verified for this number
    invoice = await world.invoice(school, owner)
    inbound = await world.inbound(phone)
    doc = PlannedPart(kind="document", body=None, dedupe_suffix="p0",
                      payload=invoice_pdf_recipe(student_id=school["parents"][owner],
                                                 invoice_id=invoice, parent_id=owner,
                                                 tenant_id=school["tenant_id"]))
    await world.plan(inbound, phone, [doc], tenant_id=school["tenant_id"], user_id=recipient)
    await world.run(world.dispatcher(), phone, passes=2)
    [part] = await parts_of(inbound)
    assert (part.state, part.failure_reason) == ("CANCELLED", "RECIPE_NOT_ALLOWED")
    assert world.meta.messages == [] and world.meta.uploads == 0


async def test_media_part_without_a_recipient_user_is_never_sent(world):
    school = await world.school()
    phone = world.phone()
    owner = await world.parent(school, world.phone())
    invoice = await world.invoice(school, owner)
    inbound = await world.inbound(phone)
    doc = PlannedPart(kind="document", body=None, dedupe_suffix="p1",
                      payload=invoice_pdf_recipe(student_id=school["parents"][owner],
                                                 invoice_id=invoice, parent_id=owner,
                                                 tenant_id=school["tenant_id"]))
    await world.plan(inbound, phone, [text_part("Here you go."), doc],
                     tenant_id=school["tenant_id"], user_id=None)
    await world.run(world.dispatcher(), phone, passes=3)
    text_p, doc_p = (await parts_of(inbound))[:2]
    assert text_p.state == "ACCEPTED"
    assert (doc_p.state, doc_p.failure_reason) == ("CANCELLED", "NO_RECIPIENT")
    assert world.meta.uploads == 0
    assert [m["type"] for m in world.meta.messages] == ["text"]


# ---------------------------------------------------------------------------
# Corrections: folding past the cap, queue position
# ---------------------------------------------------------------------------

async def test_third_failed_attachment_is_folded_into_the_last_correction(world):
    school = await world.school()
    phone = world.phone()
    parent = await world.parent(school, phone)
    student = school["parents"][parent]
    inv1 = await world.invoice(school, parent)
    inv2 = await world.invoice(school, parent)
    inbound = await world.inbound(phone)

    def invoice_doc(iid, suffix):
        return PlannedPart(kind="document", body=None, dedupe_suffix=suffix,
                           payload=invoice_pdf_recipe(student_id=student, invoice_id=iid,
                                                      parent_id=parent,
                                                      tenant_id=school["tenant_id"]))

    report = PlannedPart(kind="document", body=None, dedupe_suffix="p2",
                         payload=report_pdf_recipe(student_id=student, report_id=uuid.uuid4(),
                                                   parent_id=parent,
                                                   tenant_id=school["tenant_id"]))
    ids = await world.plan(inbound, phone,
                           [text_part("Here are the documents."), invoice_doc(inv1, "p1"),
                            report, invoice_doc(inv2, "p3")],
                           tenant_id=school["tenant_id"], user_id=parent)
    world.meta.script = ["ok", (400, 131053), (400, 131053)]
    await world.run(world.dispatcher(), phone, passes=8)
    parts = await parts_of(inbound)
    assert [p.state for p in parts[:4]] == ["ACCEPTED", "FAILED", "FAILED", "FAILED"]
    corrs = [p for p in parts if p.kind == "correction"]
    assert len(corrs) == 2
    first, last = corrs
    assert first.correction_of_part_id == ids[1] and "invoice PDF" in first.body_text
    assert last.correction_of_part_id == ids[2]
    assert "report PDF" in last.body_text and "invoice PDF" in last.body_text
    assert str(ids[3]) in last.payload["folded_part_ids"]
    assert [c.state for c in corrs] == ["ACCEPTED", "ACCEPTED"]
    # Reported again: nothing new, same correction.
    async with async_session_factory() as s:
        third = await s.get(WhatsAppOutboundMessage, ids[3])
        assert await corrections.maybe_correct(s, third, now=world.clock.now) == last.id
        await s.commit()
    assert len(await parts_of(inbound)) == 6
    bodies = [m["text"]["body"] for m in world.meta.messages if m["type"] == "text"]
    assert bodies[-2:] == [first.body_text, last.body_text]


async def test_correction_goes_before_a_later_inbounds_reply(world):
    _, phone, parent, inbound, [text_id, doc_id] = await _invoice_world(world)
    async with async_session_factory() as s:
        tenant_id = (await s.get(User, parent)).tenant_id
    later = await world.inbound(phone, age_s=1)
    await world.plan(later, phone, [text_part("Anything else?", "p0")],
                     tenant_id=tenant_id, user_id=parent)
    world.meta.script = ["ok", (400, 131053)]
    await world.run(world.dispatcher(), phone, passes=5)
    texts = [m["text"]["body"] for m in world.meta.messages if m["type"] == "text"]
    assert texts[0] == "Here is Lindi's invoice."
    assert "invoice PDF" in texts[1]
    assert texts[2] == "Anything else?"


async def test_one_failing_receipt_does_not_stop_the_pass(world, monkeypatch):
    _, phone, _, inbound, [pid] = await text_world(world)
    disp = world.dispatcher()
    await world.run(disp, phone)
    [part] = await parts_of(inbound)
    base = int(datetime.now(UTC).timestamp())
    await receipts.ingest_status_payload(status_body(part.meta_message_id, "sent", ts=base))
    await receipts.ingest_status_payload(status_body(part.meta_message_id, "delivered",
                                                     ts=base + 1))
    real = receipts._match_event
    calls = {"n": 0}

    async def flaky(session, event_id, phones, now):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("deadlock detected")
        return await real(session, event_id, phones, now)

    monkeypatch.setattr(receipts, "_match_event", flaky)
    assert await receipts.process_unmatched([phone], now=world.clock.now) == 1
    # The failed one is backed off, then matched.
    assert await receipts.process_unmatched([phone], now=world.clock.now) == 0
    assert await receipts.process_unmatched(
        [phone], now=world.clock.now + timedelta(seconds=6)) == 1
    [part] = await parts_of(inbound)
    assert part.delivery_status == "DELIVERED"
