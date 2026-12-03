"""Capability contract tests (WS-C, design §9): for every capability —
schema, foreign-child refusal (by handle and by UUID) → NOT_ALLOWED,
timeout → TIMEOUT, dependency error → DEPENDENCY_UNAVAILABLE, audit row
(claim id, duration, source, error class) — plus authorisation gates,
feature gates, per-turn limits, dedupe and the DELIVERABLE recipe shape.
"""

from __future__ import annotations

import asyncio
import dataclasses
import uuid

import pytest
import pytest_asyncio
from pydantic import BaseModel
from sqlalchemy.exc import OperationalError

from app.services.wa_bot import errors
from app.services.wa_bot.ai_adapter import AI_TOOLS, MAX_TOOL_CALLS, AIAdapter
from app.services.wa_bot.capabilities import catalogue, registry
from app.services.wa_bot.capabilities.registry import CapabilityKind
from app.services.wa_bot.capabilities.runtime import TurnLedger, execute, flush_audit
from app.services.wa_bot.context import ChildRef
from app.services.wa_bot.errors import ErrorCode
from app.services.wa_bot.plan import validate_recipe
from app.utils.rls import tenant_scope, without_bypass
from tests.test_services import wa_c_support as s

catalogue.load()

ALL = sorted(spec.name for spec in registry.all_specs() if spec.name != "knowledge_search")
CHILD_SCOPED = sorted(n for n in ALL if registry.get(n).child_scoped)

REQUESTS = {
    "contact_school": {"topic": "OTHER", "message": "Hello, a question about homework."},
    "attendance_history": {"days": 7},
}


@pytest_asyncio.fixture
async def fam(db):
    family = await s.make_family(db, n_children=2)
    try:
        yield family
    finally:
        await s.cleanup(family)


async def _run(fam, name, *, child=None, ctx=None, request=None, ledger=None):
    from app.database import get_db_context

    ctx = ctx or s.make_context(fam)
    ledger = ledger if ledger is not None else TurnLedger()
    with without_bypass(), tenant_scope(fam.tenant_id):
        async with get_db_context() as session:
            out = await execute(name, request if request is not None else REQUESTS.get(name, {}),
                                context=ctx, child=child, session=session, source="MENU",
                                ledger=ledger)
    return out, ledger, ctx


def _slow(spec, delay=1.0):
    async def handler(call):
        await asyncio.sleep(delay)
        return await spec.handler(call)
    return handler


def _broken(spec, counter):
    async def handler(call):
        counter.append(1)
        raise OperationalError("SELECT 1", {}, Exception("connection reset"))
    return handler


@pytest.fixture
def swap_spec():
    swapped = {}

    def _swap(name, **changes):
        spec = registry.get(name)
        swapped.setdefault(name, spec)
        registry._REGISTRY[name] = dataclasses.replace(spec, **changes)

    yield _swap
    for name, spec in swapped.items():
        registry._REGISTRY[name] = spec


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", ALL)
def test_spec_schema(name):
    spec = registry.get(name)
    assert issubclass(spec.request_model, BaseModel)
    schema = spec.request_model.model_json_schema()
    assert schema.get("additionalProperties") is False   # extra fields refused
    assert 0 < spec.timeout_s <= 60
    with pytest.raises(Exception):
        spec.request_model.model_validate({"unexpected": 1})


async def test_ai_tool_schemas_expose_child_handles_only(db, fam):
    ctx = s.make_context(fam)
    adapter = AIAdapter(ctx, session=None, ledger=TurnLedger())
    defs = {d["name"]: d for d in adapter.tool_definitions()}
    tool_caps = {t.tool_name: t.capability for t in AI_TOOLS}
    for name, d in defs.items():
        spec = registry.get(tool_caps[name])
        props = d["input_schema"]["properties"]
        if spec.child_scoped:
            assert props["child"]["enum"] == ["c1", "c2"]
            assert "child" in d["input_schema"]["required"]
        assert d["input_schema"]["additionalProperties"] is False
        dumped = str(d)
        for child in fam.children:
            assert str(child.id) not in dumped
        assert str(fam.tenant_id) not in dumped


async def test_feature_gated_tools_hidden_and_refused(db, fam):
    ctx = s.make_context(fam, features=frozenset({"whatsapp_enabled"}))
    adapter = AIAdapter(ctx, session=None, ledger=TurnLedger())
    assert "get_fee_balance" not in adapter.tool_names
    out, _, _ = await _run(fam, "fee_balance", child=ctx.children[0], ctx=ctx)
    assert out.error is ErrorCode.FEATURE_DISABLED


# ---------------------------------------------------------------------------
# Foreign children
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", CHILD_SCOPED)
async def test_foreign_child_in_context_refused(db, fam, name):
    """A context that (wrongly) carries another family's child: the live
    ownership check refuses it."""
    ctx = s.make_context(fam, children=[*fam.children, fam.other_child])
    foreign = ctx.child_by_student(fam.other_child.id)
    out, ledger, _ = await _run(fam, name, child=foreign, ctx=ctx)
    assert out.error is ErrorCode.NOT_ALLOWED
    assert out.facts == () and ledger.cards == {} and ledger.deliverables == {}


@pytest.mark.parametrize("name", CHILD_SCOPED)
async def test_child_not_in_context_refused(db, fam, name):
    ctx = s.make_context(fam)
    stranger = ChildRef(handle="c1", student_id=fam.other_child.id, tenant_id=fam.tenant_id,
                        first_name="Themba")
    out, _, _ = await _run(fam, name, child=stranger, ctx=ctx)
    assert out.error is ErrorCode.NOT_ALLOWED


@pytest.mark.parametrize("tool", sorted(
    t.tool_name for t in AI_TOOLS
    if t.capability in CHILD_SCOPED))
async def test_ai_foreign_handle_and_uuid_refused(db, fam, tool):
    from app.database import get_db_context

    ctx = s.make_context(fam)
    ledger = TurnLedger()
    extra = REQUESTS.get(next(t.capability for t in AI_TOOLS if t.tool_name == tool), {})
    with without_bypass(), tenant_scope(fam.tenant_id):
        async with get_db_context() as session:
            adapter = AIAdapter(ctx, session, ledger)
            by_handle = await adapter.call(tool, {"child": "c7", **extra})
            by_uuid = await adapter.call(tool, {"child": str(fam.other_child.id), **extra})
            own_uuid = await adapter.call(tool, {"child": str(fam.children[0].id), **extra})
    for res in (by_handle, by_uuid, own_uuid):
        assert res == {"ok": False, "error": "NOT_ALLOWED",
                       "message": errors.model_message(ErrorCode.NOT_ALLOWED)}
    assert ledger.outcomes == []          # no capability ran
    assert {r["outcome"] for r in ledger.audit_rows} == {"not_allowed"}


# ---------------------------------------------------------------------------
# Timeouts, dependency errors, audit
# ---------------------------------------------------------------------------

def _child_for(fam, name, ctx):
    return ctx.children[0] if registry.get(name).child_scoped else None


@pytest.mark.parametrize("name", ALL)
async def test_timeout_maps_to_timeout(db, fam, name, swap_spec):
    spec = registry.get(name)
    swap_spec(name, handler=_slow(spec), timeout_s=0.05)
    ctx = s.make_context(fam)
    out, ledger, _ = await _run(fam, name, child=_child_for(fam, name, ctx), ctx=ctx)
    assert out.error is ErrorCode.TIMEOUT
    assert ledger.audit_rows[-1]["error_class"] == "TIMEOUT"


@pytest.mark.parametrize("name", ALL)
async def test_dependency_error_retried_once_then_unavailable(db, fam, name, swap_spec):
    calls: list[int] = []
    swap_spec(name, handler=_broken(registry.get(name), calls))
    ctx = s.make_context(fam)
    out, ledger, _ = await _run(fam, name, child=_child_for(fam, name, ctx), ctx=ctx)
    assert out.error is ErrorCode.DEPENDENCY_UNAVAILABLE
    assert len(calls) == 2                 # one in-turn retry
    assert out.model_view()["message"] == errors.model_message(ErrorCode.DEPENDENCY_UNAVAILABLE)


@pytest.mark.parametrize("name", ALL)
async def test_success_and_audit_row(db, fam, name):
    ctx = s.make_context(fam)
    out, ledger, _ = await _run(fam, name, child=_child_for(fam, name, ctx), ctx=ctx)
    assert out.ok, out.error
    spec = registry.get(name)
    if spec.kind is CapabilityKind.DELIVERABLE:
        assert out.deliverable_ids
        for ref in out.deliverable_ids:
            recipe = ledger.deliverables[ref].recipe
            validate_recipe(recipe)
            assert recipe["parent_id"] == str(fam.parent.id)
            assert recipe["tenant_id"] == str(fam.tenant_id)
            assert uuid.UUID(recipe["student_id"]) in {c.id for c in fam.children}
    written = await flush_audit(ledger, fam.tenant_id)
    assert written == 1
    rows = await s.audit_rows(ctx.claim_id)
    assert len(rows) == 1
    row = rows[0]
    assert row["tool_name"] == name and row["outcome"] == "ok"
    assert row["source"] == "MENU" and row["error_class"] is None
    assert row["duration_ms"] is not None and row["duration_ms"] >= 0
    assert row["whatsapp_message_id"] == str(ctx.inbound_id)


async def test_audit_row_for_error_carries_error_class(db, fam):
    ctx = s.make_context(fam)
    out, ledger, _ = await _run(fam, "fee_balance", child=None, ctx=ctx)
    assert out.error is ErrorCode.INVALID_INPUT
    await flush_audit(ledger, fam.tenant_id)
    rows = await s.audit_rows(ctx.claim_id)
    assert rows[0]["error_class"] == "INVALID_INPUT" and rows[0]["outcome"] == "invalid_input"


# ---------------------------------------------------------------------------
# Authorisation of the parent
# ---------------------------------------------------------------------------

async def test_unverified_or_opted_out_parent_refused(db, fam):
    from app.models import User

    parent = await db.get(User, fam.parent.id)
    parent.whatsapp_opted_in = False
    await db.commit()
    ctx = s.make_context(fam)
    out, _, _ = await _run(fam, "fee_balance", child=ctx.children[0], ctx=ctx)
    assert out.error is ErrorCode.NOT_ALLOWED
    parent.whatsapp_opted_in = True
    parent.whatsapp_verified_at = None
    await db.commit()
    out, _, _ = await _run(fam, "announcements", ctx=ctx)
    assert out.error is ErrorCode.NOT_ALLOWED


async def test_invalid_input_rejected(db, fam):
    ctx = s.make_context(fam)
    out, _, _ = await _run(fam, "attendance_history", child=ctx.children[0], ctx=ctx,
                           request={"days": 400})
    assert out.error is ErrorCode.INVALID_INPUT


# ---------------------------------------------------------------------------
# Adapter limits and dedupe
# ---------------------------------------------------------------------------

async def test_adapter_dedupe_and_limits(db, fam):
    from app.database import get_db_context

    ctx = s.make_context(fam)
    ledger = TurnLedger()
    with without_bypass(), tenant_scope(fam.tenant_id):
        async with get_db_context() as session:
            adapter = AIAdapter(ctx, session, ledger)
            first = await adapter.call("get_fee_balance", {"child": "c1"})
            again = await adapter.call("get_fee_balance", {"child": "c1"})
            assert again == first and len(ledger.outcomes) == 1
            assert ledger.audit_rows[-1]["outcome"] == "deduped"
            # report_pdf: at most 2 per turn
            for handle in ("c1", "c2"):
                await adapter.call("prepare_report_pdf", {"child": handle})
            third = await adapter.call("prepare_report_pdf", {"child": "c1", "x": 1})
            assert third["error"] == "LIMIT_REACHED"
            while adapter.calls < MAX_TOOL_CALLS:
                await adapter.call("get_announcements", {"limit": 1 + adapter.calls % 9})
            capped = await adapter.call("get_school_events", {})
            assert capped["error"] == "LIMIT_REACHED"


async def test_model_view_has_fact_ids_not_values(db, fam):
    ctx = s.make_context(fam)
    out, ledger, _ = await _run(fam, "fee_balance", child=ctx.children[0], ctx=ctx)
    view = out.model_view()
    assert view["ok"] and view["card"] == "balance:c1"
    for fact in view["facts"]:
        assert set(fact) >= {"id", "kind", "child", "display", "label"}
        assert "value" not in fact
    assert str(fam.children[0].id) not in str(view)


async def test_announcement_text_is_untrusted(db, fam):
    out, _, _ = await _run(fam, "announcements", request={"limit": 5})
    kinds = {f["kind"] for f in out.model_view()["facts"] if f.get("trust")}
    assert kinds == {"UNTRUSTED_TEXT"}


async def test_dependency_retry_respects_deadline(db, fam, swap_spec):
    import time

    from app.database import get_db_context

    calls: list[int] = []
    swap_spec("announcements", handler=_broken(registry.get("announcements"), calls))
    ctx = s.make_context(fam)
    with without_bypass(), tenant_scope(fam.tenant_id):
        async with get_db_context() as session:
            out = await execute("announcements", {}, context=ctx, child=None, session=session,
                                source="AI", ledger=TurnLedger(), deadline=time.monotonic() + 1)
    assert out.error is ErrorCode.DEPENDENCY_UNAVAILABLE and len(calls) == 1
