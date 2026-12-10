"""WhatsApp orchestrator foundation: schema, migrations and contract code.

Covers docs/wa-orchestrator-contracts.md §1 (schema), §2 (contract code)
and the config check:

- the migration chain has one head and the database is on it;
- new columns exist with their defaults; the inbound backfill rules (run
  on a scratch copy of the table, never on the shared one);
- composite foreign keys refuse cross-tenant conversation rows, and a
  deleted child only nulls ``active_child_id``;
- RLS on the new tenant tables; knowledge / delivery-event uniqueness;
- TurnContext and the plan/fact types are deeply immutable;
- the capability registry refuses duplicate names;
- WA_DISPATCH_IN_WEB is refused in production; timing constants.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import random
import typing
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType

import pytest
import pytest_asyncio
from pydantic import BaseModel
from sqlalchemy import delete, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, UnsafeConfigError, check_wa_flags
from app.models import (
    KnowledgeArticle,
    Student,
    Tenant,
    User,
    WhatsAppConversation,
    WhatsAppDeliveryEvent,
    WhatsAppInboundMessage,
    WhatsAppOutboundAttempt,
    WhatsAppOutboundMessage,
)
from app.models.user import Role
from app.services.wa_bot import timing
from app.services.wa_bot._frozen import freeze, thaw
from app.services.wa_bot.capabilities import registry
from app.services.wa_bot.context import (
    ChildRef,
    PendingKind,
    PendingState,
    TurnContext,
    WindowState,
    child_handle,
)
from app.services.wa_bot.errors import (
    BUSINESS_CODES,
    FAILURE_CODES,
    CapabilityError,
    ErrorCode,
    model_message,
)
from app.services.wa_bot.facts import Fact, FactKind, FactTable, Money, placeholders
from app.services.wa_bot.plan import (
    ConversationUpdate,
    HistoryUpdate,
    Plan,
    PlannedPart,
    TurnOutcome,
    TurnRecord,
    invoice_pdf_recipe,
    part_dedupe_key,
    photo_recipe,
)
from app.services.whatsapp_bot import BotMode

ROOT = Path(__file__).resolve().parents[2]
HEAD = "20261210_000201"


def _phone() -> str:
    return "27" + "".join(random.choice("0123456789") for _ in range(9))


def _migration(name: str):
    path = ROOT / "alembic" / "versions" / name
    spec = importlib.util.spec_from_file_location(f"m_{path.stem}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest_asyncio.fixture
async def two_schools(db: AsyncSession):
    """Two tenants, each with a parent and a student."""
    made: dict[str, dict] = {}
    for key in ("a", "b"):
        tid = uuid.uuid4()
        slug = f"wa-found-{key}-{tid.hex[:8]}"
        db.add(Tenant(id=tid, name=f"WA Foundation {key}", slug=slug, email=f"a@{slug}.test",
                      education_type="PRIMARY_SCHOOL", settings={}, is_active=True,
                      onboarding_completed=True))
        await db.flush()
        parent = User(id=uuid.uuid4(), tenant_id=tid,
                      email=f"p-{tid.hex[:8]}@wa-found.test", password_hash="x",
                      first_name="Pat", last_name=key.upper(), role=Role.PARENT.value,
                      is_active=True)
        student = Student(id=uuid.uuid4(), tenant_id=tid, first_name=key.upper(),
                          last_name="Learner", is_active=True)
        db.add_all([parent, student])
        made[key] = {"tenant_id": tid, "parent_id": parent.id, "student_id": student.id}
    await db.commit()
    try:
        yield made
    finally:
        await db.rollback()
        for key in ("a", "b"):
            await db.execute(delete(Tenant).where(Tenant.id == made[key]["tenant_id"]))
        await db.commit()


# ---------------------------------------------------------------------------
# Migrations
# ---------------------------------------------------------------------------

def test_single_migration_head():
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini")))
    assert script.get_heads() == [HEAD]
    chain = [script.get_revision(r) for r in (
        "20261203_000101", "20261203_000102", "20261203_000103", "20261203_000104",
        "20261205_000101", "20261205_000201", "20261205_000301", "20261205_000401",
        "20261206_000101", "20261206_000201", "20261206_000301", "20261208_000101",
        "20261210_000101", "20261210_000201")]
    assert chain[0].down_revision == "20261202_000401"
    for prev, nxt in zip(chain, chain[1:]):
        assert nxt.down_revision == prev.revision


@pytest.mark.asyncio
async def test_database_is_on_head(db: AsyncSession):
    assert (await db.execute(text("SELECT version_num FROM alembic_version"))).scalar() == HEAD


@pytest.mark.asyncio
async def test_new_columns_have_defaults(db: AsyncSession):
    phone = _phone()
    inbound = WhatsAppInboundMessage(from_phone=phone, message_type="text",
                                     meta_message_id=f"wamid.found{uuid.uuid4().hex}")
    db.add(inbound)
    await db.flush()
    # Raw insert: only the server defaults apply.
    out_id = uuid.uuid4()
    await db.execute(text(
        "INSERT INTO whatsapp_outbound_messages (id, to_phone, message_type, created_at) "
        "VALUES (:i, :p, 'text', now())"), {"i": out_id, "p": phone})
    try:
        row = (await db.execute(text(
            "SELECT status, claim_version, attempts, claim_id, provider_ts "
            "FROM whatsapp_inbound_messages WHERE id = :i"), {"i": inbound.id})).one()
        assert (row.status, row.claim_version, row.attempts) == ("RECEIVED", 0, 0)
        assert row.claim_id is None
        out = (await db.execute(text(
            "SELECT state, delivery_status, status_conflict, duplicate_tolerant, attempts, "
            "dedupe_key FROM whatsapp_outbound_messages WHERE id = :i"), {"i": out_id})).one()
        assert (out.state, out.delivery_status) == ("ACCEPTED", "NONE")
        assert out.status_conflict is False and out.duplicate_tolerant is True
        assert out.attempts == 0 and out.dedupe_key is None
        cols = set((await db.execute(text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'ai_tool_calls'"))).scalars())
        assert {"claim_id", "duration_ms", "source", "error_class"} <= cols
    finally:
        await db.rollback()


@pytest.mark.asyncio
async def test_inbound_backfill_rules(db: AsyncSession):
    """Run the migration's backfill SQL on a temp copy of the table."""
    mig = _migration("20261203_000101_wa_inbound_work_queue.py")
    await db.execute(text(
        "CREATE TEMP TABLE wa_backfill_probe "
        "(LIKE whatsapp_inbound_messages INCLUDING DEFAULTS) ON COMMIT DROP"))
    now = datetime.now(UTC)
    old = now - timedelta(hours=7)
    recent = now - timedelta(minutes=5)

    def envelope(mid: str, ts: str) -> str:
        import json
        return json.dumps({"entry": [{"changes": [{"value": {"messages": [
            {"id": "wamid.other", "timestamp": "1600000000"},
            {"id": mid, "timestamp": ts}]}}]}]})

    rows = {
        "done": dict(processed_at=recent, err=None, created=recent, raw=None),
        "skipped": dict(processed_at=recent, err=mig.SUPERSEDED, created=recent, raw=None),
        "stale": dict(processed_at=None, err=None, created=old, raw=None),
        "fresh": dict(processed_at=None, err=None, created=recent,
                      raw=envelope("wamid.fresh", "1700000000")),
        "chunk": dict(processed_at=None, err=None, created=recent,
                      raw='{"id": "wamid.chunk", "timestamp": "1700000500"}'),
        "garbage_ts": dict(processed_at=None, err=None, created=recent,
                           raw=envelope("wamid.garbage_ts", "not-a-number")),
    }
    for key, r in rows.items():
        await db.execute(text(
            "INSERT INTO wa_backfill_probe (id, from_phone, message_type, meta_message_id, "
            "raw_payload, processed_at, auto_reply_error, created_at) "
            "VALUES (:id, :p, 'text', :mid, CAST(:raw AS jsonb), :pa, :err, :c)"),
            {"id": uuid.uuid4(), "p": _phone(), "mid": f"wamid.{key}", "raw": r["raw"],
             "pa": r["processed_at"], "err": r["err"], "c": r["created"]})
    await db.execute(text(mig.status_backfill_sql("wa_backfill_probe")),
                     {"superseded": mig.SUPERSEDED})
    await db.execute(text(mig.provider_ts_backfill_sql("wa_backfill_probe")))
    got = {
        r.meta_message_id.removeprefix("wamid."): r
        for r in (await db.execute(text(
            "SELECT meta_message_id, status, last_error_class, processed_at, provider_ts, "
            "created_at FROM wa_backfill_probe"))).all()
    }
    await db.rollback()

    assert got["done"].status == "DONE"
    assert got["skipped"].status == "SKIPPED"
    assert got["stale"].status == "DONE" and got["stale"].last_error_class == "STALE"
    assert got["stale"].processed_at is not None
    assert got["fresh"].status == "RECEIVED" and got["fresh"].processed_at is None
    assert got["fresh"].last_error_class is None
    assert got["fresh"].provider_ts == datetime.fromtimestamp(1700000000, UTC)
    assert got["chunk"].provider_ts == datetime.fromtimestamp(1700000500, UTC)
    assert got["garbage_ts"].provider_ts == got["garbage_ts"].created_at
    assert got["done"].provider_ts == got["done"].created_at


# ---------------------------------------------------------------------------
# Composite foreign keys (tenant-safe conversation rows)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_conversation_rejects_child_from_other_tenant(db: AsyncSession, two_schools):
    a, b = two_schools["a"], two_schools["b"]
    db.add(WhatsAppConversation(tenant_id=a["tenant_id"], user_id=a["parent_id"],
                                active_child_id=b["student_id"]))
    with pytest.raises(IntegrityError, match="fk_wa_conv_child"):
        await db.flush()
    await db.rollback()


@pytest.mark.asyncio
async def test_conversation_rejects_user_from_other_tenant(db: AsyncSession, two_schools):
    a, b = two_schools["a"], two_schools["b"]
    db.add(WhatsAppConversation(tenant_id=a["tenant_id"], user_id=b["parent_id"]))
    with pytest.raises(IntegrityError, match="fk_wa_conv_user"):
        await db.flush()
    await db.rollback()


@pytest.mark.asyncio
async def test_conversation_child_delete_only_nulls_child(db: AsyncSession, two_schools):
    a = two_schools["a"]
    conv = WhatsAppConversation(tenant_id=a["tenant_id"], user_id=a["parent_id"],
                                active_child_id=a["student_id"])
    db.add(conv)
    await db.commit()
    conv_id = conv.id
    # One row per (tenant, user).
    db.add(WhatsAppConversation(tenant_id=a["tenant_id"], user_id=a["parent_id"]))
    with pytest.raises(IntegrityError, match="uq_wa_conv_tenant_user"):
        await db.flush()
    await db.rollback()

    await db.execute(delete(Student).where(Student.id == a["student_id"]))
    await db.commit()
    row = (await db.execute(text(
        "SELECT tenant_id, user_id, active_child_id FROM whatsapp_conversations "
        "WHERE id = :i"), {"i": conv_id})).one()
    assert row.active_child_id is None
    assert (row.tenant_id, row.user_id) == (a["tenant_id"], a["parent_id"])

    await db.execute(delete(User).where(User.id == a["parent_id"]))
    await db.commit()
    gone = (await db.execute(text(
        "SELECT count(*) FROM whatsapp_conversations WHERE id = :i"), {"i": conv_id})).scalar()
    assert gone == 0


# ---------------------------------------------------------------------------
# RLS and constraints on the new tables
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("table", [
    "whatsapp_conversations", "knowledge_articles", "whatsapp_bot_turns",
    "knowledge_documents", "knowledge_document_versions", "knowledge_sections",
    "knowledge_chunks", "knowledge_events",
])
async def test_new_tenant_tables_have_rls(db: AsyncSession, table):
    row = (await db.execute(text(
        "SELECT c.relrowsecurity, p.qual, p.with_check FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "LEFT JOIN pg_policies p ON p.schemaname = 'public' AND p.tablename = c.relname "
        "     AND p.policyname = 'tenant_isolation' "
        "WHERE n.nspname = 'public' AND c.relname = :t"), {"t": table})).one()
    assert row.relrowsecurity is True
    assert row.qual and "app.tenant_id" in row.qual and "app.bypass_rls" in row.qual
    assert row.with_check == row.qual


@pytest.mark.asyncio
async def test_knowledge_one_published_version(db: AsyncSession, two_schools):
    a = two_schools["a"]
    key = uuid.uuid4()

    def article(version: int, status: str, body: str = "Gates open at 07:00.") -> KnowledgeArticle:
        return KnowledgeArticle(
            tenant_id=a["tenant_id"], article_key=key, version=version, status=status,
            title="Gate times", body=body, language="en", effective_from=date.today(),
            review_due_at=date.today() + timedelta(days=365), authored_by=a["parent_id"])

    db.add_all([article(1, "PUBLISHED"), article(2, "DRAFT")])
    await db.commit()
    db.add(article(3, "PUBLISHED"))
    with pytest.raises(IntegrityError, match="uq_knowledge_one_published"):
        await db.flush()
    await db.rollback()
    db.add(article(4, "DRAFT", body="x" * 8001))
    with pytest.raises(IntegrityError, match="ck_knowledge_body_length"):
        await db.flush()
    await db.rollback()
    found = (await db.execute(select(KnowledgeArticle.version).where(
        KnowledgeArticle.article_key == key).order_by(KnowledgeArticle.version))).scalars().all()
    assert found == [1, 2]


@pytest.mark.asyncio
async def test_delivery_event_dedupe_and_attempt_rows(db: AsyncSession):
    phone = _phone()
    part = WhatsAppOutboundMessage(to_phone=phone, message_type="text", state="PENDING",
                                   kind="text", dedupe_key=f"in:{uuid.uuid4()}:p0")
    db.add(part)
    await db.flush()
    attempt = WhatsAppOutboundAttempt(part_id=part.id, attempt_no=1)
    db.add(attempt)
    await db.flush()
    assert attempt.outcome == "PENDING" and attempt.attempt_id is not None
    db.add(WhatsAppOutboundAttempt(part_id=part.id, attempt_no=1))
    with pytest.raises(IntegrityError, match="uq_wa_attempt_part_no"):
        await db.flush()
    await db.rollback()

    wamid = f"wamid.found{uuid.uuid4().hex}"
    try:
        db.add(WhatsAppDeliveryEvent(meta_message_id=wamid, status="delivered"))
        await db.commit()
        # Same receipt again (no timestamp) is a duplicate: NULLS NOT DISTINCT.
        db.add(WhatsAppDeliveryEvent(meta_message_id=wamid, status="delivered"))
        with pytest.raises(IntegrityError, match="uq_wa_delivery_event"):
            await db.flush()
        await db.rollback()
    finally:
        await db.rollback()
        await db.execute(delete(WhatsAppDeliveryEvent).where(
            WhatsAppDeliveryEvent.meta_message_id == wamid))
        await db.commit()


# ---------------------------------------------------------------------------
# TurnContext immutability
# ---------------------------------------------------------------------------

FORBIDDEN = {dict, list, set}


def _forbidden_in(tp) -> list:
    origin = typing.get_origin(tp)
    if tp in FORBIDDEN or origin in FORBIDDEN:
        return [tp]
    bad = []
    for arg in typing.get_args(tp):
        if arg is Ellipsis:
            continue
        bad += _forbidden_in(arg)
    return bad


@pytest.mark.parametrize("cls", [TurnContext, ChildRef, PendingState, WindowState,
                                 PlannedPart, TurnRecord, ConversationUpdate, HistoryUpdate,
                                 Plan, Fact, FactTable])
def test_contract_types_are_frozen_with_no_mutable_fields(cls):
    import app.services.wa_bot.context as ctx_mod

    assert cls.__dataclass_params__.frozen
    assert hasattr(cls, "__slots__")
    hints = typing.get_type_hints(cls, globalns=vars(ctx_mod) | {"BotMode": BotMode},
                                  localns=vars(__import__(cls.__module__, fromlist=["x"])))
    for f in dataclasses.fields(cls):
        assert not _forbidden_in(hints[f.name]), f"{cls.__name__}.{f.name}: {hints[f.name]}"


def _ctx(**kw) -> TurnContext:
    tid = kw.pop("tenant_id", uuid.uuid4())
    kids = (ChildRef("c1", uuid.uuid4(), tid, "Sipho", "Grade 2"),
            ChildRef("c2", uuid.uuid4(), tid, "Lerato", None))
    now = datetime.now(UTC)
    base = dict(
        inbound_id=uuid.uuid4(), claim_id=uuid.uuid4(), claim_version=1, tenant_id=tid,
        user_id=uuid.uuid4(), role="PARENT", locale="en", mode=BotMode.AI,
        features=frozenset({"billing", "attendance_tracking"}), children=kids,
        active_child="c1", pending=None,
        window=WindowState(last_inbound_at=now, closes_at=now + timedelta(hours=24)),
        terminology=(("student", "learner"),),
    )
    base.update(kw)
    return TurnContext(**base)


def test_turn_context_mutation_raises():
    ctx = _ctx()
    with pytest.raises(dataclasses.FrozenInstanceError):
        ctx.active_child = "c2"  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        ctx.children[0].first_name = "X"  # type: ignore[misc]
    with pytest.raises(AttributeError):
        ctx.features.add("x")  # type: ignore[attr-defined]
    with pytest.raises(TypeError):
        ctx.children[0] = ctx.children[1]  # type: ignore[index]
    with pytest.raises((AttributeError, TypeError)):
        ctx.extra = 1  # type: ignore[attr-defined]  # slots: no new attributes
    moved = ctx.with_active_child("c2")
    assert moved.active_child == "c2" and ctx.active_child == "c1"


def test_turn_context_refuses_mutable_values_and_foreign_children():
    with pytest.raises(TypeError):
        _ctx(features={"billing"})
    with pytest.raises(TypeError):
        _ctx(children=[])
    with pytest.raises(TypeError):
        _ctx(terminology=[("student", "learner")])
    with pytest.raises(ValueError, match="another tenant"):
        _ctx(children=(ChildRef("c1", uuid.uuid4(), uuid.uuid4(), "X"),), active_child=None)
    with pytest.raises(ValueError, match="active_child"):
        _ctx(active_child="c9")
    with pytest.raises(ValueError, match="duplicate"):
        tid = uuid.uuid4()
        _ctx(tenant_id=tid, children=(ChildRef("c1", uuid.uuid4(), tid, "A"),
                                      ChildRef("c1", uuid.uuid4(), tid, "B")))


def test_turn_context_child_lookup():
    ctx = _ctx()
    assert ctx.child("c2").first_name == "Lerato"
    assert ctx.child("c3") is None
    assert ctx.child_by_student(ctx.children[0].student_id) is ctx.children[0]
    assert ctx.handles == ("c1", "c2") and child_handle(0) == "c1"
    assert ctx.term("student", "student") == "learner"
    assert ctx.window.is_open(datetime.now(UTC))
    now = datetime.now(UTC)
    pending = PendingState(kind=PendingKind.CHILD_CHOICE, options=("c1", "c2"),
                           question="Which child?", created_at=now,
                           expires_at=now + timedelta(minutes=10))
    assert dataclasses.replace(ctx, pending=pending).pending.options == ("c1", "c2")
    with pytest.raises(TypeError):
        PendingState(kind=PendingKind.CHILD_CHOICE, options=["c1"], question=None,  # type: ignore[arg-type]
                     created_at=now, expires_at=now)


# ---------------------------------------------------------------------------
# Plan, facts, errors
# ---------------------------------------------------------------------------

def test_planned_parts_and_plan_validation():
    inbound = uuid.uuid4()
    ids = dict(student_id=uuid.uuid4(), parent_id=uuid.uuid4(), tenant_id=uuid.uuid4())
    text_part = PlannedPart(kind="text", body="Hello", payload=freeze({}), dedupe_suffix="p0")
    doc = PlannedPart(kind="document", body=None,
                      payload=invoice_pdf_recipe(invoice_id=uuid.uuid4(), **ids),
                      dedupe_suffix="p1")
    assert doc.is_media and doc.dedupe_key(inbound) == f"in:{inbound}:p1"
    assert doc.payload_json()["recipe"] == "invoice_pdf"
    with pytest.raises(TypeError):
        doc.payload["recipe"] = "x"  # type: ignore[index]
    with pytest.raises(TypeError, match="MappingProxyType"):
        PlannedPart(kind="text", body="x", payload={}, dedupe_suffix="p0")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="cannot be sent"):
        PlannedPart(kind="document", body=None,
                    payload=photo_recipe(file_entity_id=uuid.uuid4(), **ids), dedupe_suffix="p2")
    with pytest.raises(ValueError, match="unknown recipe"):
        PlannedPart(kind="image", body=None, payload=freeze({"recipe": "x"}), dedupe_suffix="p2")
    with pytest.raises(ValueError):
        part_dedupe_key(inbound, "bad suffix with spaces")

    turn = TurnRecord(outcome=TurnOutcome.REPLIED_AI, mode="AI", intents=("fee_balance",))
    plan = Plan(parts=(text_part, doc), turn=turn, conversation=None, tenant_id=None,
                user_id=None, to_phone=_phone())
    assert plan.delivery_summary.value == "PENDING"
    assert turn.columns()["intents"] == ["fee_balance"]
    with pytest.raises(ValueError, match="unique"):
        Plan(parts=(text_part, text_part), turn=turn, conversation=None, tenant_id=None,
             user_id=None, to_phone="27")
    with pytest.raises(ValueError, match="NO_REPLY"):
        Plan(parts=(text_part,), turn=TurnRecord(outcome=TurnOutcome.NO_REPLY),
             conversation=None, tenant_id=None, user_id=None, to_phone="27")
    tid, uid = uuid.uuid4(), uuid.uuid4()
    upd = ConversationUpdate(tenant_id=tid, user_id=uid, conversation_id=None,
                             expected_version=0, active_child_id=None)
    with pytest.raises(ValueError, match="another tenant"):
        Plan(parts=(), turn=TurnRecord(outcome=TurnOutcome.NO_REPLY), conversation=upd,
             tenant_id=uuid.uuid4(), user_id=uid, to_phone="27")


def test_history_update_validation():
    uid = uuid.uuid4()
    turn = TurnRecord(outcome=TurnOutcome.REPLIED_AI)
    text_part = PlannedPart(kind="text", body="Hi", payload=freeze({}), dedupe_suffix="p0")
    msgs = (freeze({"role": "user", "content": "q"}),
            freeze({"role": "assistant", "content": "a"}))
    hist = HistoryUpdate(user_id=uid, messages=msgs)
    assert hist.as_list() == [{"role": "user", "content": "q"},
                              {"role": "assistant", "content": "a"}]
    plan = Plan(parts=(text_part,), turn=turn, conversation=None, tenant_id=uuid.uuid4(),
                user_id=uid, to_phone="27", history=hist)
    assert plan.history is hist
    with pytest.raises(TypeError, match="MappingProxyType"):
        HistoryUpdate(user_id=uid, messages=({"role": "user", "content": "q"},))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="role"):
        HistoryUpdate(user_id=uid, messages=(freeze({"role": "system", "content": "x"}),))
    with pytest.raises(ValueError, match="non-empty"):
        HistoryUpdate(user_id=uid, messages=())
    with pytest.raises(ValueError, match="another user"):
        Plan(parts=(text_part,), turn=turn, conversation=None, tenant_id=None,
             user_id=uuid.uuid4(), to_phone="27", history=hist)
    with pytest.raises(ValueError, match="replies"):
        Plan(parts=(), turn=TurnRecord(outcome=TurnOutcome.NO_REPLY), conversation=None,
             tenant_id=None, user_id=uid, to_phone="27", history=hist)


def test_freeze_and_thaw_round_trip():
    data = {"buttons": [{"id": "b1", "title": "Yes"}], "n": Decimal("1.50"),
            "u": uuid.UUID(int=1)}
    frozen = freeze(data)
    assert isinstance(frozen, MappingProxyType)
    assert isinstance(frozen["buttons"], tuple)
    assert thaw(frozen) == {"buttons": [{"id": "b1", "title": "Yes"}], "n": "1.50",
                            "u": str(uuid.UUID(int=1))}
    data["buttons"].append("mutated")
    assert len(frozen["buttons"]) == 1  # deep copy


def test_fact_table_is_immutable_and_typed():
    table = FactTable()
    table2, f1 = table.add(FactKind.MONEY, "c1", Money(Decimal("120.00"), "ZAR"),
                           "R120.00", "fee_balance")
    table3, f2 = table2.add(FactKind.DATE, "c1", date(2026, 12, 31), "31 Dec", "fee_balance")
    assert (len(table), len(table2), len(table3)) == (0, 1, 2)
    assert (f1.id, f2.id) == ("f1", "f2") and "f2" in table3
    assert table3.for_child("c1") == (f1, f2)
    assert f1.model_view() == {"id": "f1", "kind": "MONEY", "child": "c1", "display": "R120.00"}
    assert placeholders("Balance {f1} due {f2}.") == ("f1", "f2")
    with pytest.raises(TypeError):
        table3.add(FactKind.MONEY, "c1", 120, "R120", "fee_balance")
    with pytest.raises(TypeError):
        table3.add(FactKind.DATE, None, datetime.now(UTC), "now", "x")
    with pytest.raises(TypeError):
        table3.add(FactKind.COUNT, None, True, "1", "x")
    with pytest.raises(dataclasses.FrozenInstanceError):
        f1.display = "R0"  # type: ignore[misc]


def test_error_taxonomy():
    assert {c.value for c in ErrorCode} == {
        "NO_DATA", "NOT_FOUND", "NOT_ALLOWED", "FEATURE_DISABLED", "INVALID_INPUT",
        "LIMIT_REACHED", "DEPENDENCY_UNAVAILABLE", "TIMEOUT", "RATE_LIMITED", "INTERNAL"}
    assert BUSINESS_CODES | FAILURE_CODES == frozenset(ErrorCode)
    assert not BUSINESS_CODES & FAILURE_CODES
    err = CapabilityError(ErrorCode.NOT_ALLOWED, "child not linked")
    assert err.is_business and err.code is ErrorCode.NOT_ALLOWED
    assert "child not linked" not in err.model_message
    assert model_message(ErrorCode.TIMEOUT) == model_message(ErrorCode.INTERNAL)
    assert not CapabilityError(ErrorCode.TIMEOUT).is_business
    with pytest.raises(TypeError):
        CapabilityError("NOT_ALLOWED")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Capability registry
# ---------------------------------------------------------------------------

class _Req(BaseModel):
    days: int = 7


class _Res(BaseModel):
    ok: bool = True


async def _handler(call):
    return _Res()


def test_registry_refuses_duplicate_names():
    name = "probe_" + uuid.uuid4().hex[:8]
    spec = registry.CapabilitySpec(name=name, kind=registry.CapabilityKind.READ,
                                   request_model=_Req, result_model=_Res, handler=_handler)
    try:
        registry.register(spec)
        assert registry.get(name) is spec
        assert spec in registry.all_specs()
        assert [s.name for s in registry.all_specs()] == sorted(
            s.name for s in registry.all_specs())
        with pytest.raises(registry.DuplicateCapabilityError):
            registry.register(dataclasses.replace(spec, timeout_s=2.0))
        assert registry.get(name).timeout_s == 5.0
    finally:
        registry.unregister(name)
    with pytest.raises(registry.UnknownCapabilityError):
        registry.get(name)
    with pytest.raises(TypeError):
        registry.CapabilitySpec(name="bad_models", kind=registry.CapabilityKind.READ,
                                request_model=dict, result_model=_Res, handler=_handler)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        registry.CapabilitySpec(name="Bad Name", kind=registry.CapabilityKind.READ,
                                request_model=_Req, result_model=_Res, handler=_handler)


# ---------------------------------------------------------------------------
# Config and timing
# ---------------------------------------------------------------------------

GOOD_APP = "f3a9c1e7b2d84f6a9e0c5b7d1a3f8e2c4b6d9a0e7f1c3b5d8a2e4f6c9b1d3a5e"
GOOD_JWT = "9e8d7c6b5a4f3e2d1c0b9a8f7e6d5c4b3a2f1e0d9c8b7a6f"
GOOD_SETTINGS_KEY = "AQIDBAUGBwgJCgsMDQ4PEBESExQVFhcYGRobHB0eHyA="


def _settings(monkeypatch, **kw) -> Settings:
    for name in ("APP_ENV", "APP_DEBUG", "APP_SECRET_KEY", "JWT_SECRET_KEY",
                 "RAILWAY_ENVIRONMENT", "DATABASE_URL", "SETTINGS_ENCRYPTION_KEY",
                 "SETTINGS_ENCRYPTION_OLD_KEYS", "WA_PIPELINE_V2", "WA_DISPATCH_IN_WEB"):
        monkeypatch.delenv(name, raising=False)
    kw.setdefault("database_url", "postgresql+asyncpg://u:p@localhost:5432/x")
    kw.setdefault("app_secret_key", GOOD_APP)
    kw.setdefault("jwt_secret_key", GOOD_JWT)
    kw.setdefault("settings_encryption_key", GOOD_SETTINGS_KEY)
    return Settings(_env_file=None, **kw)


def test_wa_flags_default_off(monkeypatch):
    s = _settings(monkeypatch)
    assert s.wa_pipeline_v2 is False and s.wa_dispatch_in_web is False


def test_dispatch_in_web_refused_in_production(monkeypatch):
    assert check_wa_flags("production", True)
    assert check_wa_flags("production", False) == []
    assert check_wa_flags("development", True) == []
    assert check_wa_flags("staging", True) == []
    with pytest.raises(UnsafeConfigError, match="WA_DISPATCH_IN_WEB"):
        _settings(monkeypatch, app_env="production", wa_dispatch_in_web=True)
    s = _settings(monkeypatch, app_env="production", wa_pipeline_v2=True)
    assert s.wa_pipeline_v2 and not s.wa_dispatch_in_web
    assert _settings(monkeypatch, wa_dispatch_in_web=True).wa_dispatch_in_web


def test_dispatch_in_web_env_var_is_read(monkeypatch):
    s = _settings(monkeypatch)
    monkeypatch.setenv("WA_PIPELINE_V2", "true")
    monkeypatch.setenv("WA_DISPATCH_IN_WEB", "1")
    s = Settings(_env_file=None, database_url="postgresql+asyncpg://u:p@localhost:5432/x",
                 app_secret_key=GOOD_APP, settings_encryption_key=GOOD_SETTINGS_KEY)
    assert s.wa_pipeline_v2 and s.wa_dispatch_in_web


def test_timing_constants_match_contract():
    expected = {
        "INBOUND_LEASE_S": 60, "HEARTBEAT_S": 15, "TURN_DEADLINE_S": 90,
        "DISPATCH_TASK_TIMEOUT_S": 120, "INBOUND_MAX_ATTEMPTS": 3,
        "INBOUND_RETRY_DELAYS_S": (30, 120), "PART_LEASE_TEXT_S": 45,
        "PART_LEASE_MEDIA_S": 120, "PRE_CALL_MARGIN_S": 10, "UNKNOWN_RECONCILE_S": 120,
        "PART_MAX_ATTEMPTS": 3, "PART_RETRY_DELAYS_S": (5, 30), "RECEIPT_SETTLE_S": 60,
        "POLL_INTERVAL_S": 5, "TURN_CONCURRENCY": 8, "SEND_CONCURRENCY": 10,
        "DRAIN_GRACE_S": 25, "CLAIM_BATCH": 20,
        "CATCH_UP_WINDOW_S": 3600, "STALE_REPLY_S": 6 * 3600, "WINDOW_S": 24 * 3600,
        "UNMATCHED_EVENT_RETRY_S": 600, "MAX_CORRECTIONS_PER_INBOUND": 2,
    }
    for name, value in expected.items():
        assert getattr(timing, name) == value, name
    assert timing.MAX_OWNERSHIP_S == 150


def test_retry_jitter_bounds():
    rng = random.Random(7)
    for _ in range(200):
        assert 24 <= timing.inbound_retry_delay(1, rng) <= 36
        assert 96 <= timing.inbound_retry_delay(2, rng) <= 144
        assert 0 <= timing.part_retry_delay(1, rng) <= 5
        assert 0 <= timing.part_retry_delay(2, rng) <= 30
        assert timing.part_retry_delay(1, rng, min_delay=6) >= 6
    with pytest.raises(ValueError):
        timing.inbound_retry_delay(0)
    assert timing.part_lease_s(True) == 120 and timing.part_lease_s(False) == 45
