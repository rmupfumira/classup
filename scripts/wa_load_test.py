"""Local load test for the WhatsApp orchestrator pipeline (``WA_PIPELINE_V2``).

Runs entirely in this process against the local dev database, with Meta
mocked (``tests.wa_fakes.MetaMock``: latency, some 429s and 5xx) and no
Redis (the Postgres-only path):

1. Seeds a throw-away school (plan + subscription, a class) with
   ``--senders`` verified, opted-in parents, one child each, one open
   invoice each.
2. Injects ``--messages`` inbound messages per sender through the real
   gateway function (``ingest_inbound_message``: dedupe, rate limit,
   insert + NOTIFY): the first message of every sender in one burst (a
   backlog), the rest trickled in while the dispatchers run. The mix is
   MENU traffic: greetings and menu taps (balance, attendance, help).
3. Runs ``--inbound-workers`` ``InboundDispatcher`` and
   ``--outbound-workers`` ``OutboundDispatcher`` instances concurrently,
   scoped to the seeded phones (the database is shared). Meta's
   delivery receipts ("sent", "delivered") come back through the real
   ``receipts.ingest_status_payload``.
4. Waits until every message and part is terminal, then reports:
   throughput, inbound→ACCEPTED latency (p50/p95/p99), per-sender ordering
   violations, duplicate sends (and how many are documented ambiguous
   retries), DEAD / FAILED counts, peak DB connections checked out, and
   ``EXPLAIN (ANALYZE)`` plans for the claim queries taken while the
   backlog was pending.
5. Deletes everything it created (also on failure or Ctrl+C).

The app's engine is replaced by a pooled one sized like production
(``DATABASE_POOL_SIZE`` + ``DATABASE_MAX_OVERFLOW``) so pool pressure is
visible; the LISTEN connections are separate (one per inbound worker).

Usage::

    python scripts/wa_load_test.py [--senders 200] [--messages 5]
        [--inbound-workers 1] [--outbound-workers 1] [--turn-concurrency 8]
        [--send-concurrency 10] [--pool-size 20] [--max-overflow 10] [--p429 0.03]
        [--p5xx 0.02] [--latency 0.02,0.15] [--max-seconds 420] [--json OUT]

Never run it against production: it refuses unless ``APP_ENV`` is
development / test and the database host is local.
"""

from __future__ import annotations

import argparse
import asyncio
import contextvars
import json
import logging
import random
import statistics
import sys
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import event, text  # noqa: E402
from sqlalchemy.ext.asyncio import create_async_engine  # noqa: E402

import app.database as app_database  # noqa: E402
from app.config import settings  # noqa: E402

logger = logging.getLogger("wa_load_test")

TERMINAL_INBOUND = ("DONE", "SKIPPED", "DEAD")
OPEN_PARTS = ("PENDING", "SENDING", "RETRY_WAIT", "UNKNOWN")


# ---------------------------------------------------------------------------
# Safety and setup
# ---------------------------------------------------------------------------

def _refuse_unsafe() -> None:
    from sqlalchemy.engine import make_url

    host = (make_url(settings.async_database_url).host or "").lower()
    if settings.app_env not in ("development", "test") or host not in (
            "localhost", "127.0.0.1", "::1", ""):
        raise SystemExit(f"refusing to run: app_env={settings.app_env!r}, db host={host!r} "
                         "(local development database only)")


def _bypass():
    """Platform-level access for this script's own rows (the throw-away
    school, its users and its WhatsApp rows): one reviewed bypass reason."""
    from app.utils.rls import rls_bypass

    return rls_bypass("script: WhatsApp load test (throw-away school and its WhatsApp rows)")


@dataclass
class PoolStats:
    """Connections checked out, in total and per role: ``web`` (the
    simulated webhook traffic: gateway inserts and receipt ingestion, which
    run in the web process in production) and ``worker`` (the dispatchers)."""

    checked_out: int = 0
    peak: int = 0
    checkouts: int = 0
    connects: int = 0
    by_role: dict = field(default_factory=lambda: {"web": 0, "worker": 0, "harness": 0})
    peak_by_role: dict = field(default_factory=lambda: {"web": 0, "worker": 0, "harness": 0})


# Which side of the system a coroutine plays (inherited by the tasks it starts).
ROLE: contextvars.ContextVar[str] = contextvars.ContextVar("wa_load_role", default="worker")


def _new_engine(pool_size: int | None = None, max_overflow: int | None = None):
    from app.utils import rls

    eng = create_async_engine(
        settings.async_database_url,
        echo=False,
        pool_size=settings.database_pool_size if pool_size is None else pool_size,
        max_overflow=settings.database_max_overflow if max_overflow is None else max_overflow,
        pool_timeout=settings.database_pool_timeout,
        pool_pre_ping=True,
        connect_args={"server_settings": app_database.server_settings(settings, True)},
    )
    rls.install(eng)
    return eng


def _install_pooled_engine(stats: PoolStats, *, separate_web_pool: bool = True):
    """Swap the app's engine for a pooled one sized like production and
    count checkouts (peak = most connections in use at once).

    With ``separate_web_pool`` (the default) the simulated webhook traffic
    (role ``web``: gateway inserts, receipt ingestion) gets an engine of
    its own, as the web service has its own pool in production; the
    worker's pool then measures the dispatchers alone."""
    eng = _new_engine()
    # The simulated web tier: two uvicorn workers' worth of connections, so
    # a 200-webhook burst is not throttled by the harness itself.
    web = _new_engine(pool_size=30, max_overflow=20) if separate_web_pool else None
    for pool in [eng.sync_engine.pool] + ([web.sync_engine.pool] if web else []):
        _count(pool, stats)

    old = app_database.engine
    app_database.engine = eng
    app_database.async_session_factory.configure(bind=eng)
    if web is not None:
        from sqlalchemy.ext.asyncio import AsyncSession

        class RoleSession(AsyncSession):
            """A session on the web engine for the ``web`` role."""

            def __init__(self, bind=None, **kw):
                super().__init__(bind=web if ROLE.get() == "web" else bind, **kw)

        _ORIGINAL_CLASS["cls"] = app_database.async_session_factory.class_
        app_database.async_session_factory.class_ = RoleSession
    return eng, old, web


_ORIGINAL_CLASS: dict = {}


def _count(pool, stats: PoolStats) -> None:

    @event.listens_for(pool, "checkout")
    def _out(_dbapi_conn, record, _proxy):
        role = ROLE.get()
        record.info["wa_load_role"] = role
        stats.checked_out += 1
        stats.checkouts += 1
        stats.peak = max(stats.peak, stats.checked_out)
        stats.by_role[role] += 1
        stats.peak_by_role[role] = max(stats.peak_by_role[role], stats.by_role[role])

    @event.listens_for(pool, "checkin")
    def _in(_dbapi_conn, record):
        stats.checked_out -= 1
        role = record.info.pop("wa_load_role", None)
        if role is not None:
            stats.by_role[role] -= 1

    @event.listens_for(pool, "connect")
    def _connect(*_a):
        stats.connects += 1



def _no_redis() -> None:
    """The Postgres-only path (no Redis configured)."""
    from app.services import ai_telemetry, whatsapp_identity

    async def _none():
        return None

    settings.redis_url = None
    ai_telemetry._redis_client = _none
    whatsapp_identity._redis_client = _none


class StageTimer:
    """Wall time of the pipeline's stages (wrapped in place for this run;
    the wrapped functions are the real ones)."""

    def __init__(self) -> None:
        self.samples: dict[str, list[float]] = defaultdict(list)

    def wrap(self, owner, name: str, label: str | None = None) -> None:
        real = getattr(owner, name)
        label = label or name
        samples = self.samples[label]

        async def timed(*args, **kwargs):
            t0 = time.perf_counter()
            try:
                return await real(*args, **kwargs)
            finally:
                samples.append(time.perf_counter() - t0)

        setattr(owner, name, timed)

    def report(self) -> dict:
        out = {}
        for label, values in sorted(self.samples.items()):
            if values:
                out[label] = {"n": len(values), "p50_ms": _r(pct(values, 50) * 1000),
                              "p95_ms": _r(pct(values, 95) * 1000),
                              "max_ms": _r(max(values) * 1000),
                              "total_s": _r(sum(values))}
        return out


def install_stage_timers() -> StageTimer:
    from app.services.wa_bot import claims, pipeline
    from app.services.wa_bot.outbound import dispatcher as out_dispatcher
    from app.services.wa_bot.outbound import receipts

    timer = StageTimer()
    # The dispatcher module calls these through ``claims.`` / ``pipeline.``.
    for name in ("claim_next", "claim_candidates", "claim_sender", "commit_plan",
                 "mark_skipped", "mark_retry", "heartbeat"):
        timer.wrap(claims, name, f"inbound.{name}")
    timer.wrap(pipeline, "run_turn", "inbound.run_turn")
    timer.wrap(pipeline, "is_supersedable", "inbound.is_supersedable")
    timer.wrap(receipts, "process_unmatched", "outbound.process_unmatched")
    cls = out_dispatcher.OutboundDispatcher
    for name in ("_recover_expired", "_reconcile_unknown", "_claim", "_send_claimed"):
        timer.wrap(cls, name, f"outbound.{name}")
    return timer


class _ErrorCounter(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)
        self.by_logger: Counter = Counter()
        self.samples: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.by_logger[record.name] += 1
        if len(self.samples) < 10:
            self.samples.append(f"{record.name}: {record.getMessage()[:200]}")


# ---------------------------------------------------------------------------
# Seed / cleanup
# ---------------------------------------------------------------------------

@dataclass
class Seed:
    tenant_id: uuid.UUID
    plan_id: uuid.UUID
    phones: list[str]


async def seed(n: int) -> Seed:
    from app.models import (
        BillingInvoice,
        ParentStudent,
        SchoolClass,
        Student,
        SubscriptionPlan,
        Tenant,
        TenantSubscription,
        User,
    )
    from app.utils.security import hash_password

    tid, plan_id = uuid.uuid4(), uuid.uuid4()
    slug = f"waload-{tid.hex[:10]}"
    pw = hash_password(uuid.uuid4().hex)
    now = datetime.now(UTC)
    today = date.today()
    used: set[str] = set()
    phones: list[str] = []
    while len(phones) < n:
        p = "2799" + "".join(random.choice("0123456789") for _ in range(7))
        if p not in used:
            used.add(p)
            phones.append(p)
    with _bypass():
        async with app_database.async_session_factory() as s:
            s.add(Tenant(id=tid, name=f"WA Load {tid.hex[:6]}", slug=slug,
                         email=f"office@{slug}.test", education_type="PRIMARY_SCHOOL",
                         settings={"features": {"whatsapp_enabled": True, "billing": True},
                                   "timezone": "Africa/Johannesburg"},
                         is_active=True, onboarding_completed=True))
            s.add(SubscriptionPlan(id=plan_id, name=f"WA Load {plan_id.hex[:8]}",
                                   price_monthly=Decimal("1.00"), trial_days=0, is_active=False,
                                   features={"whatsapp_enabled": True, "billing": True}))
            await s.flush()
            s.add(TenantSubscription(id=uuid.uuid4(), tenant_id=tid, plan_id=plan_id,
                                     status="ACTIVE", current_period_start=today,
                                     current_period_end=today + timedelta(days=30)))
            admin = User(id=uuid.uuid4(), tenant_id=tid, email=f"admin@{slug}.test",
                         password_hash=pw, first_name="Load", last_name="Admin",
                         role="SCHOOL_ADMIN", is_active=True)
            klass = SchoolClass(id=uuid.uuid4(), tenant_id=tid, name="Grade 4", is_active=True)
            s.add_all([admin, klass])
            await s.flush()
            for i, phone in enumerate(phones):
                parent = User(id=uuid.uuid4(), tenant_id=tid, email=f"p{i}@{slug}.test",
                              password_hash=pw, first_name=f"Parent{i}", last_name="Load",
                              role="PARENT", is_active=True, whatsapp_phone=f"+{phone}",
                              whatsapp_opted_in=True, whatsapp_verified_at=now)
                child = Student(id=uuid.uuid4(), tenant_id=tid, first_name=f"Kid{i}",
                                last_name="Load", class_id=klass.id, is_active=True)
                s.add_all([parent, child])
                await s.flush()
                s.add(ParentStudent(id=uuid.uuid4(), parent_id=parent.id, student_id=child.id,
                                    relationship_type="PARENT", is_primary=True))
                s.add(BillingInvoice(
                    id=uuid.uuid4(), tenant_id=tid, student_id=child.id,
                    invoice_number=f"INV-{today.year}-L{i:05d}{tid.hex[:4]}",
                    billing_period_start=today - timedelta(days=30), billing_period_end=today,
                    due_date=today + timedelta(days=10), subtotal=Decimal("750.00"),
                    total_amount=Decimal("750.00"), amount_paid=Decimal("0.00"),
                    balance=Decimal("750.00"), status="SENT", created_by=admin.id, sent_at=now))
            await s.commit()
    return Seed(tid, plan_id, phones)


async def cleanup(sd: Seed, meta_tag: str) -> None:

    with _bypass():
        async with app_database.async_session_factory() as s:
            ids = [str(r[0]) for r in (await s.execute(text(
                "SELECT id FROM whatsapp_inbound_messages WHERE from_phone = ANY(:p)"),
                {"p": sd.phones})).all()]
            if ids:
                await s.execute(text(
                    "DELETE FROM job_dead_letters WHERE job_name = 'whatsapp_inbound_requeue' "
                    "AND kwargs ->> 'inbound_id' = ANY(:ids)"), {"ids": ids})
                await s.execute(text(
                    "DELETE FROM whatsapp_bot_turns WHERE inbound_message_id::text = ANY(:ids)"),
                    {"ids": ids})
            await s.execute(text("DELETE FROM ai_tool_calls WHERE tenant_id = :t"),
                            {"t": sd.tenant_id})
            await s.execute(text(
                "DELETE FROM whatsapp_delivery_events WHERE meta_message_id LIKE :w"),
                {"w": f"wamid.{meta_tag}.%"})
            await s.execute(text(
                "DELETE FROM whatsapp_outbound_messages WHERE to_phone = ANY(:p)"),
                {"p": sd.phones})
            await s.execute(text(
                "DELETE FROM whatsapp_inbound_messages WHERE from_phone = ANY(:p)"),
                {"p": sd.phones})
            await s.execute(text("DELETE FROM tenants WHERE id = :t"), {"t": sd.tenant_id})
            await s.execute(text("DELETE FROM subscription_plans WHERE id = :p"),
                            {"p": sd.plan_id})
            await s.commit()


# ---------------------------------------------------------------------------
# Traffic
# ---------------------------------------------------------------------------

MIX = (
    ("text", "hello"),
    ("list", "menu:balance"),
    ("list", "menu:attendance"),
    ("list", "menu:help"),
    ("text", "menu"),
    ("list", "menu:main"),
)


@dataclass
class Injected:
    inbound_id: uuid.UUID
    phone: str
    seq: int                 # per-sender order (Meta timestamp order)
    at: float                # monotonic time the gateway stored it


@dataclass
class Traffic:
    items: dict[uuid.UUID, Injected] = field(default_factory=dict)
    dropped: int = 0


def _message(phone: str, kind: str, value: str, ts: int) -> tuple[dict, dict]:
    from tests import wa_fakes as wf

    if kind == "text":
        m = wf.inbound_message(phone, text=value, ts=ts)
    else:
        m = wf.inbound_message(phone, list_id=value, ts=ts)
    body = wf.inbound_body(m)
    from app.services.whatsapp_service import WhatsAppService

    [parsed] = WhatsAppService.parse_webhook_message(body)
    return parsed, body


async def inject(traffic: Traffic, phone: str, seq: int, ts: int, rng: random.Random) -> None:
    from app.api.v1.whatsapp import ingest_inbound_message

    ROLE.set("web")       # the gateway runs in the web process (own task)
    kind, value = rng.choice(MIX)
    msg, body = _message(phone, kind, value, ts)
    inbound_id = await ingest_inbound_message(msg, body)
    if inbound_id is None:
        traffic.dropped += 1
        return
    traffic.items[inbound_id] = Injected(inbound_id, phone, seq, time.monotonic())


async def trickle(traffic: Traffic, phones: list[str], messages: int, base_ts: int,
                  rng: random.Random, spread_s: float) -> None:
    """Messages 2..M of every sender, spaced randomly over ``spread_s``."""
    async def one_sender(phone: str) -> None:
        t = 0.0
        for seq in range(1, messages):
            gap = rng.uniform(0.2, 2 * spread_s / max(1, messages - 1))
            await asyncio.sleep(gap)
            t += gap
            await inject(traffic, phone, seq, base_ts + seq * 2, rng)

    await asyncio.gather(*(one_sender(p) for p in phones))


# ---------------------------------------------------------------------------
# Meta + receipts
# ---------------------------------------------------------------------------

def make_meta(args, rng: random.Random):
    from tests import wa_fakes as wf

    def chooser(_body: dict):
        r = rng.random()
        if r < args.p429:
            return wf.RATE_429 if rng.random() < 0.5 else wf.PAIR_RATE_131056
        if r < args.p429 + args.p5xx:
            # Half the 5xx happened after Meta created the message.
            return wf.SERVER_5XX_PROCESSED if rng.random() < 0.5 else wf.SERVER_5XX
        return wf.OK

    lo, hi = (float(x) for x in args.latency.split(","))
    meta = wf.MetaMock(latency_s=(lo, hi), chooser=chooser, rng=rng)
    pending: set[asyncio.Task] = set()

    async def receipts_later(rec) -> None:
        from app.services.wa_bot.outbound import receipts

        ROLE.set("web")   # Meta's receipt webhooks arrive at the web process
        await asyncio.sleep(rng.uniform(0.2, 1.5))
        for status in ("sent", "delivered"):
            body = wf.status_body(wf.Receipt(rec.wamid, status, attempt_id=rec.attempt_id,
                                             recipient=rec.to.lstrip("+")))
            with _bypass():
                await receipts.ingest_status_payload(body)

    async def on_accept(rec) -> None:
        task = asyncio.create_task(receipts_later(rec))
        pending.add(task)
        task.add_done_callback(pending.discard)

    meta.on_accept.append(on_accept)
    return meta, pending


# ---------------------------------------------------------------------------
# Dispatchers
# ---------------------------------------------------------------------------

async def harness(coro):
    """Run the load test's own bookkeeping queries in a task of their own,
    counted as ``harness`` (not as dispatcher connections)."""
    async def _run():
        ROLE.set("harness")
        return await coro
    return await asyncio.create_task(_run())


async def loop_lag(samples: list[float], stop: asyncio.Event) -> None:
    """How late a 50 ms sleep wakes up: the event loop's own saturation.
    Every dispatcher shares this one loop here (in production each worker
    process has its own), so high lag means the numbers are bounded by
    this harness's CPU, not by the database."""
    while not stop.is_set():
        t0 = time.perf_counter()
        await asyncio.sleep(0.05)
        samples.append(max(0.0, time.perf_counter() - t0 - 0.05))


async def progress(phones: list[str]) -> tuple[int, int, int]:

    with _bypass():
        async with app_database.async_session_factory() as s:
            open_in = (await s.execute(text(
                "SELECT count(*) FROM whatsapp_inbound_messages WHERE from_phone = ANY(:p) "
                "AND status NOT IN ('DONE','SKIPPED','DEAD')"), {"p": phones})).scalar_one()
            open_parts = (await s.execute(text(
                "SELECT count(*) FROM whatsapp_outbound_messages WHERE to_phone = ANY(:p) "
                "AND state = ANY(:o)"), {"p": phones, "o": list(OPEN_PARTS)})).scalar_one()
            total = (await s.execute(text(
                "SELECT count(*) FROM whatsapp_inbound_messages WHERE from_phone = ANY(:p)"),
                {"p": phones})).scalar_one()
    return int(open_in), int(open_parts), int(total)


# ---------------------------------------------------------------------------
# EXPLAIN
# ---------------------------------------------------------------------------

async def explain_claims(phones: list[str]) -> dict[str, str]:
    from sqlalchemy import bindparam

    from app.models.whatsapp_outbound import PART_OPEN_STATES
    from app.services.wa_bot import claims

    plans: dict[str, str] = {}
    out_sql = """
        SELECT id, to_phone FROM (
            SELECT DISTINCT ON (to_phone) id, to_phone, state, next_attempt_at, created_at
              FROM whatsapp_outbound_messages
             WHERE state = ANY(:open) {f}
             ORDER BY to_phone, created_at, part_seq NULLS FIRST, id
        ) heads
         WHERE state = 'PENDING' OR (state = 'RETRY_WAIT' AND next_attempt_at <= :now)
         ORDER BY created_at LIMIT :limit"""
    head_out = """SELECT id FROM whatsapp_outbound_messages
                   WHERE to_phone = :phone AND state = ANY(:open)
                   ORDER BY created_at, part_seq NULLS FIRST, id LIMIT 1"""
    queries = {
        "inbound claim_next candidates (unscoped, production)": (
            text(claims._CANDIDATES_SQL.format(phone_filter="")), {"limit": 20}),
        "inbound claim_next candidates (only_phones)": (
            text(claims._CANDIDATES_SQL.format(phone_filter="AND from_phone IN :phones"))
            .bindparams(bindparam("phones", expanding=True)),
            {"phones": phones, "limit": 20}),
        "inbound head of one sender": (text(claims._HEAD_SQL), {"phone": phones[0]}),
        "outbound pending heads (unscoped, production)": (
            text(out_sql.format(f="")),
            {"open": list(PART_OPEN_STATES), "now": datetime.now(UTC), "limit": 20}),
        "outbound head of one recipient": (
            text(head_out), {"phone": phones[0], "open": list(PART_OPEN_STATES)}),
    }
    with _bypass():
        async with app_database.async_session_factory() as s:
            for name, (stmt, params) in queries.items():
                rows = (await s.execute(_explain(stmt), params)).scalars().all()
                plans[name] = "\n".join(rows)
            # On a small local table the planner rightly prefers a seq
            # scan; with seq scans disabled the plan shows whether the
            # partial indexes can serve each query once the table is large.
            await s.execute(text("SET LOCAL enable_seqscan = off"))
            for name, (stmt, params) in queries.items():
                rows = (await s.execute(_explain(stmt), params)).scalars().all()
                plans[f"{name} [enable_seqscan=off]"] = "\n".join(rows)
            await s.rollback()
    return plans


def _explain(stmt):
    """``EXPLAIN (ANALYZE, BUFFERS)`` around a text() statement, keeping
    its bind parameters (expanding ones included)."""
    from sqlalchemy import TextClause

    if not isinstance(stmt, TextClause):
        raise TypeError("expected a text() statement")
    wrapped = text("EXPLAIN (ANALYZE, BUFFERS, COSTS OFF) " + stmt.text)
    expanding = [b for b in stmt._bindparams.values() if b.expanding]
    return wrapped.bindparams(*expanding) if expanding else wrapped


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------

def pct(values: list[float], p: float) -> float | None:
    if not values:
        return None
    values = sorted(values)
    k = max(0, min(len(values) - 1, round(p / 100 * (len(values) - 1))))
    return values[k]


async def collect(sd: Seed, traffic: Traffic, meta, started: float, finished: float,
                  pool: PoolStats, errors: _ErrorCounter, listen_conns: int) -> dict:

    with _bypass():
        async with app_database.async_session_factory() as s:
            inbound_status = dict((await s.execute(text(
                "SELECT status, count(*) FROM whatsapp_inbound_messages "
                "WHERE from_phone = ANY(:p) GROUP BY status"), {"p": sd.phones})).all())
            part_rows = (await s.execute(text(
                "SELECT id, inbound_message_id, to_phone, part_seq, kind, state, "
                "failure_reason, correction_of_part_id FROM whatsapp_outbound_messages "
                "WHERE to_phone = ANY(:p)"), {"p": sd.phones})).mappings().all()
            attempt_rows = (await s.execute(text(
                "SELECT a.attempt_id, a.part_id, a.outcome, a.duplicate_confirmed "
                "FROM whatsapp_outbound_attempts a JOIN whatsapp_outbound_messages m "
                "ON m.id = a.part_id WHERE m.to_phone = ANY(:p)"), {"p": sd.phones})
            ).mappings().all()
            outcomes = dict((await s.execute(text(
                "SELECT t.outcome, count(*) FROM whatsapp_bot_turns t JOIN "
                "whatsapp_inbound_messages i ON i.id = t.inbound_message_id "
                "WHERE i.from_phone = ANY(:p) GROUP BY t.outcome"), {"p": sd.phones})).all())
            summaries = dict((await s.execute(text(
                "SELECT t.delivery_summary, count(*) FROM whatsapp_bot_turns t JOIN "
                "whatsapp_inbound_messages i ON i.id = t.inbound_message_id "
                "WHERE i.from_phone = ANY(:p) GROUP BY t.delivery_summary"),
                {"p": sd.phones})).all())
            turn_timing = (await s.execute(text(
                "SELECT t.queue_lag_ms, t.total_ms FROM whatsapp_bot_turns t JOIN "
                "whatsapp_inbound_messages i ON i.id = t.inbound_message_id "
                "WHERE i.from_phone = ANY(:p)"), {"p": sd.phones})).all()
            send_wait = (await s.execute(text(
                "SELECT extract(epoch FROM (min(a.started_at) - m.created_at)) "
                "FROM whatsapp_outbound_attempts a JOIN whatsapp_outbound_messages m "
                "ON m.id = a.part_id WHERE m.to_phone = ANY(:p) GROUP BY m.id, m.created_at"),
                {"p": sd.phones})).scalars().all()
            done_at = (await s.execute(text(
                "SELECT max(processed_at) - min(created_at) FROM whatsapp_inbound_messages "
                "WHERE from_phone = ANY(:p)"), {"p": sd.phones})).scalar_one()

    parts = {r["id"]: r for r in part_rows}
    attempt_part = {str(r["attempt_id"]): r["part_id"] for r in attempt_rows}
    ambiguous_parts = {r["part_id"] for r in attempt_rows if r["outcome"] == "AMBIGUOUS"}

    # Meta-side copies per part, first accept time per part.
    copies: Counter = Counter()
    first_accept: dict[uuid.UUID, float] = {}
    accepted_seq: dict[str, list[tuple[float, uuid.UUID]]] = defaultdict(list)
    unmapped = 0
    for rec in meta.accepted:
        pid = attempt_part.get(str(rec.attempt_id))
        if pid is None:
            unmapped += 1
            continue
        copies[pid] += 1
        if pid not in first_accept:
            first_accept[pid] = rec.at
            accepted_seq[rec.to.lstrip("+")].append((rec.at, pid))

    duplicates = {pid: n for pid, n in copies.items() if n > 1}
    documented = sum(1 for pid in duplicates if pid in ambiguous_parts)

    # Per-sender ordering: answers (not corrections/apologies) must reach
    # Meta in (inbound order, part_seq) order.
    order_violations = 0
    for phone, seq in accepted_seq.items():
        keys = []
        for _at, pid in sorted(seq):
            p = parts[pid]
            if p["correction_of_part_id"] is not None or p["kind"] in ("correction", "apology"):
                continue
            inj = traffic.items.get(p["inbound_message_id"])
            if inj is None:
                continue
            keys.append((inj.seq, p["part_seq"] or 0))
        order_violations += sum(1 for a, b in zip(keys, keys[1:], strict=False) if b < a)

    # Inbound → first part ACCEPTED by Meta.
    first_by_inbound: dict[uuid.UUID, float] = {}
    first_part: dict[uuid.UUID, uuid.UUID] = {}
    for pid, at in first_accept.items():
        iid = parts[pid]["inbound_message_id"]
        if iid is not None and at <= first_by_inbound.get(iid, at):
            first_by_inbound[iid] = at
            first_part[iid] = pid
    latencies = [first_by_inbound[i] - inj.at for i, inj in traffic.items.items()
                 if i in first_by_inbound]
    # Split by whether the first accepted part needed more than one send
    # attempt (Meta mock 429 / 5xx: part retry backoff 5-30 s, UNKNOWN
    # reconciliation 120 s), to separate pipeline latency from the
    # injected faults.
    attempts_per_part = Counter(r["part_id"] for r in attempt_rows)
    clean = [first_by_inbound[i] - inj.at for i, inj in traffic.items.items()
             if i in first_by_inbound and attempts_per_part[first_part[i]] <= 1]
    retried = [first_by_inbound[i] - inj.at for i, inj in traffic.items.items()
               if i in first_by_inbound and attempts_per_part[first_part[i]] > 1]

    part_states = Counter(r["state"] for r in part_rows)
    failed_reasons = Counter(f"{r['state']}:{r['failure_reason']}" for r in part_rows
                             if r["state"] in ("FAILED", "EXPIRED", "CANCELLED"))
    duration = finished - started
    stored = len(traffic.items)
    return {
        "config": {},
        "duration_s": round(duration, 2),
        "inbound": {
            "injected": stored, "dropped_by_gateway": traffic.dropped,
            "status": inbound_status,
            "dead": inbound_status.get("DEAD", 0),
            "throughput_per_s": round(stored / duration, 2) if duration else None,
            "first_stored_to_last_done": str(done_at),
        },
        "turn_outcomes": outcomes,
        "delivery_summaries": summaries,
        "parts": {
            "total": len(part_rows), "states": dict(part_states),
            "failed_or_expired": dict(failed_reasons),
            "accepted_per_s": round(part_states.get("ACCEPTED", 0) / duration, 2)
            if duration else None,
        },
        "latency_inbound_to_accepted_s": {
            "n": len(latencies),
            "p50": _r(pct(latencies, 50)), "p95": _r(pct(latencies, 95)),
            "p99": _r(pct(latencies, 99)), "max": _r(max(latencies) if latencies else None),
            "mean": _r(statistics.fmean(latencies) if latencies else None),
            "p90": _r(pct(latencies, 90)),
        },
        "latency_split_by_first_part_attempts_s": {
            "first_attempt_ok": {"n": len(clean), "p50": _r(pct(clean, 50)),
                                 "p90": _r(pct(clean, 90)), "p95": _r(pct(clean, 95)),
                                 "max": _r(max(clean) if clean else None)},
            "retried": {"n": len(retried), "p50": _r(pct(retried, 50)),
                        "p95": _r(pct(retried, 95)),
                        "max": _r(max(retried) if retried else None)},
        },
        "latency_breakdown_s": {
            "queue_lag (stored -> claimed) p50/p95": [
                _r(_ms(pct([r[0] for r in turn_timing if r[0] is not None], 50))),
                _r(_ms(pct([r[0] for r in turn_timing if r[0] is not None], 95)))],
            "turn (claimed -> planned) p50/p95": [
                _r(_ms(pct([r[1] for r in turn_timing if r[1] is not None], 50))),
                _r(_ms(pct([r[1] for r in turn_timing if r[1] is not None], 95)))],
            "part planned -> first send attempt p50/p95": [
                _r(pct([float(x) for x in send_wait if x is not None], 50)),
                _r(pct([float(x) for x in send_wait if x is not None], 95))],
        },
        "ordering_violations": order_violations,
        "duplicate_sends": {
            "parts_with_more_than_one_copy": len(duplicates),
            "documented_ambiguous_retries": documented,
            "undocumented": len(duplicates) - documented,
            "meta_copies_not_mapped_to_an_attempt": unmapped,
        },
        "meta": {"requests": len(meta.requests), "accepted": len(meta.accepted)},
        "db_pool": {"note": "peak_by_role.worker = the worker pool (dispatchers); web has its "
                            "own pool unless --shared-pool",
                    "pool_size": settings.database_pool_size,
                    "max_overflow": settings.database_max_overflow,
                    "peak_checked_out": pool.peak, "peak_by_role": pool.peak_by_role,
                    "checkouts": pool.checkouts,
                    "connections_opened": pool.connects,
                    "listen_connections_outside_pool": listen_conns},
        "errors_logged": dict(errors.by_logger),
        "error_samples": errors.samples,
    }


def _r(v):
    return None if v is None else round(v, 3)


def _ms_s(v):
    return None if v is None else v * 1000.0


def _ms(v):
    return None if v is None else v / 1000.0


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

async def run(args) -> dict:
    from app.services.wa_bot.inbound_dispatcher import InboundDispatcher
    from app.services.wa_bot.outbound.dispatcher import OutboundDispatcher
    from tests import wa_fakes as wf

    _refuse_unsafe()
    settings.wa_pipeline_v2 = True
    _no_redis()
    stats = PoolStats()
    if args.pool_size is not None:
        settings.database_pool_size = args.pool_size
    if args.max_overflow is not None:
        settings.database_max_overflow = args.max_overflow
    eng, old_engine, web_engine = _install_pooled_engine(
        stats, separate_web_pool=not args.shared_pool)
    errors = _ErrorCounter()
    logging.getLogger().addHandler(errors)
    rng = random.Random(args.seed)
    meta, receipt_tasks = make_meta(args, rng)
    stages = install_stage_timers()

    sd = await seed(args.senders)
    print(f"seeded {len(sd.phones)} senders in tenant {sd.tenant_id}", flush=True)
    traffic = Traffic()
    stop = asyncio.Event()
    tasks: list[asyncio.Task] = []
    report: dict = {}
    try:
        base_ts = int(time.time()) - 60
        started = time.monotonic()
        cpu_started = time.process_time()
        # Burst: every sender's first message (a backlog), then EXPLAIN.
        await asyncio.gather(*(inject(traffic, p, 0, base_ts, rng) for p in sd.phones))
        plans = await harness(explain_claims(sd.phones))

        inbound = [InboundDispatcher(only_phones=sd.phones, listen=True,
                                     concurrency=args.turn_concurrency)
                   for _ in range(args.inbound_workers)]
        outbound = [OutboundDispatcher(service_factory=wf.service_factory(meta), listen=True,
                                       concurrency=args.send_concurrency,
                                       only_phones=sd.phones)
                    for _ in range(args.outbound_workers)]
        tasks += [asyncio.create_task(d.run_forever()) for d in inbound]
        tasks += [asyncio.create_task(d.run_forever()) for d in outbound]
        lag: list[float] = []
        tasks.append(asyncio.create_task(loop_lag(lag, stop)))
        trickler = asyncio.create_task(
            trickle(traffic, sd.phones, args.messages, base_ts, rng, args.spread))

        sampled_outbound = False
        deadline = started + args.max_seconds
        while True:
            await asyncio.sleep(1.0)
            open_in, open_parts, total = await harness(progress(sd.phones))
            if not sampled_outbound and open_parts > 20:
                plans.update({f"{k} [parts pending]": v for k, v in
                              (await harness(explain_claims(sd.phones))).items()
                              if k.startswith("outbound")})
                sampled_outbound = True
            print(f"t={time.monotonic() - started:6.1f}s inbound open={open_in:4d} "
                  f"parts open={open_parts:4d} stored={total:5d} meta={len(meta.accepted):5d} "
                  f"pool peak={stats.peak}", flush=True)
            if trickler.done() and open_in == 0 and open_parts == 0 and not receipt_tasks:
                break
            if time.monotonic() > deadline:
                print("max-seconds reached; reporting what finished", flush=True)
                break
        finished = time.monotonic()
        cpu_s = time.process_time() - cpu_started
        await trickler
        # Let the last receipts be matched.
        for d in outbound:
            await d.run_once(only_phones=sd.phones)
        report = await harness(collect(
            sd, traffic, meta, started, finished, stats, errors,
            listen_conns=args.inbound_workers + args.outbound_workers))
        report["explain"] = plans
        report["stages"] = stages.report()

        # CPU of this one process over the busy period: near 1.0 means the
        # single event loop (web + worker + harness together) is the limit.
        report["process_cpu"] = {"cpu_s": _r(cpu_s), "busy_wall_s": _r(finished - started),
                                 "cpu_per_wall": _r(cpu_s / max(0.001, finished - started))}
        report["event_loop_lag_ms"] = {"p50": _r(_ms_s(pct(lag, 50))), "p95": _r(_ms_s(pct(lag, 95))),
                                       "max": _r(_ms_s(max(lag) if lag else None))}
        report["config"] = {k: v for k, v in vars(args).items() if k != "json"}
        report["dispatchers"] = {
            "inbound_turns_done": sum(d.turns_done for d in inbound),
            "inbound_claims_lost": sum(d.claims_lost for d in inbound),
        }
    finally:
        stop.set()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for t in list(receipt_tasks):
            t.cancel()
        await cleanup(sd, meta.tag)
        print("cleaned up", flush=True)
        app_database.engine = old_engine
        app_database.async_session_factory.configure(bind=old_engine)
        if "cls" in _ORIGINAL_CLASS:
            app_database.async_session_factory.class_ = _ORIGINAL_CLASS.pop("cls")
        await eng.dispose()
        if web_engine is not None:
            await web_engine.dispose()
    return report


def main() -> None:
    from app.services.wa_bot.timing import SEND_CONCURRENCY, TURN_CONCURRENCY

    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--senders", type=int, default=200)
    parser.add_argument("--messages", type=int, default=5)
    # One worker process runs one of each (the production shape, D-2).
    parser.add_argument("--inbound-workers", type=int, default=1)
    parser.add_argument("--outbound-workers", type=int, default=1)
    parser.add_argument("--turn-concurrency", type=int, default=TURN_CONCURRENCY,
                        help="turns at once per inbound dispatcher (WA_TURN_CONCURRENCY)")
    parser.add_argument("--send-concurrency", type=int, default=SEND_CONCURRENCY,
                        help="sends at once per outbound dispatcher (WA_SEND_CONCURRENCY)")
    parser.add_argument("--p429", type=float, default=0.03)
    parser.add_argument("--p5xx", type=float, default=0.02)
    parser.add_argument("--latency", default="0.02,0.15", help="Meta latency range lo,hi (s)")
    parser.add_argument("--spread", type=float, default=20.0,
                        help="seconds over which each sender's later messages arrive")
    parser.add_argument("--max-seconds", type=float, default=420.0)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--pool-size", type=int, help="override DATABASE_POOL_SIZE for this run")
    parser.add_argument("--max-overflow", type=int,
                        help="override DATABASE_MAX_OVERFLOW for this run")
    parser.add_argument("--shared-pool", action="store_true",
                        help="webhook traffic shares the worker's pool (before 2026-12-04)")
    parser.add_argument("--json", help="write the report here")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    for name in ("sqlalchemy", "sqlalchemy.engine", "sqlalchemy.engine.Engine", "httpx"):
        logging.getLogger(name).setLevel(logging.WARNING)
    report = asyncio.run(run(args))
    out = json.dumps(report, indent=2, default=str)
    print(out)
    if args.json:
        Path(args.json).write_text(out, encoding="utf-8")


if __name__ == "__main__":
    main()
