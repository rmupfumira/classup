"""Shared helpers for the ``test_wa_inbound_*`` suites (WS-A).

The test database is shared with other agents: every test uses its own
random phone numbers, scopes every claim with ``only_phones`` and deletes
the platform rows it made (inbound, outbound parts, turns, dead letters,
tool calls) by phone or id.

``outbound_stub`` stands in for WS-B's ``outbound.parts`` / ``outbound.window``
modules ONLY when they are not importable (this branch is built in
parallel with WS-B). Production code always calls the contract functions.
"""

from __future__ import annotations

import importlib
import json
import random
import sys
import types
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.database import get_db_context
from app.models import WhatsAppInboundMessage, WhatsAppOutboundMessage
from app.services.wa_bot import timing
from app.services.wa_bot.plan import Plan
from app.utils.rls import rls_bypass

NUMBER_ID = "1555000"


def new_phone() -> str:
    return "27" + "".join(random.choice("0123456789") for _ in range(9))


def meta_body(phone: str, *, text_body: str | None = "hi", msg_id: str | None = None,
              ts: int | None = None, interactive_id: str | None = None,
              msg_type: str | None = None) -> dict:
    m: dict = {"from": phone, "id": msg_id or f"wamid.T{uuid.uuid4().hex}",
               "timestamp": str(ts if ts is not None else 1700000000)}
    if interactive_id is not None:
        m["type"] = "interactive"
        m["interactive"] = {"type": "button_reply",
                            "button_reply": {"id": interactive_id, "title": "x"}}
    elif msg_type == "image":
        m["type"] = "image"
        m["image"] = {"id": "media-1", "mime_type": "image/jpeg"}
    else:
        m["type"] = "text"
        m["text"] = {"body": text_body or ""}
    return {
        "object": "whatsapp_business_account",
        "entry": [{"id": "waba", "changes": [{"field": "messages", "value": {
            "messaging_product": "whatsapp",
            "metadata": {"phone_number_id": NUMBER_ID, "display_phone_number": "+27 21 555 0100"},
            "messages": [m],
        }}]}],
    }


async def insert_inbound(phone: str, *, text_body: str | None = "hi",
                         provider_ts: datetime | None = None,
                         created_at: datetime | None = None,
                         interactive_id: str | None = None, msg_type: str | None = None,
                         status: str = "RECEIVED", **cols) -> uuid.UUID:
    """Store a message as the gateway would (raw payload included, so the
    backlog rules can re-parse it)."""
    now = datetime.now(UTC)
    created_at = created_at or now
    provider_ts = provider_ts or created_at
    msg_id = f"wamid.T{uuid.uuid4().hex}"
    body = meta_body(phone, text_body=text_body, msg_id=msg_id,
                     ts=int(provider_ts.timestamp()), interactive_id=interactive_id,
                     msg_type=msg_type)
    row_id = uuid.uuid4()
    message_type = "interactive" if interactive_id else (msg_type or "text")
    with rls_bypass("test: insert inbound"):
        async with get_db_context() as db:
            db.add(WhatsAppInboundMessage(
                id=row_id, from_phone=phone, message_type=message_type,
                text=text_body if message_type == "text" else None,
                meta_message_id=msg_id, raw_payload=body,
                created_at=created_at, provider_ts=provider_ts, status=status, **cols,
            ))
    return row_id


async def row(inbound_id: uuid.UUID) -> WhatsAppInboundMessage:
    with rls_bypass("test: read inbound"):
        async with get_db_context() as db:
            return await db.get(WhatsAppInboundMessage, inbound_id)


async def execute(sql: str, **params) -> list:
    with rls_bypass("test: raw sql"):
        async with get_db_context() as db:
            result = await db.execute(text(sql), params)
            try:
                return list(result.mappings().all())
            except Exception:
                return []


async def expire_lease(inbound_id: uuid.UUID) -> None:
    await execute("UPDATE whatsapp_inbound_messages SET lease_until = now() - interval '1 second' "
                  "WHERE id = :id", id=inbound_id)


async def make_due(inbound_id: uuid.UUID) -> None:
    await execute("UPDATE whatsapp_inbound_messages SET next_attempt_at = now() - "
                  "interval '1 second' WHERE id = :id", id=inbound_id)


async def parts_for(inbound_id: uuid.UUID) -> list[WhatsAppOutboundMessage]:
    with rls_bypass("test: read parts"):
        async with get_db_context() as db:
            return list((await db.execute(
                select(WhatsAppOutboundMessage)
                .where(WhatsAppOutboundMessage.inbound_message_id == inbound_id)
                .order_by(WhatsAppOutboundMessage.part_seq)
            )).scalars().all())


async def turns_for(inbound_id: uuid.UUID) -> list:
    return await execute("SELECT * FROM whatsapp_bot_turns WHERE inbound_message_id = :id "
                         "ORDER BY created_at", id=inbound_id)


async def dead_letters_for(inbound_id: uuid.UUID) -> list:
    return await execute(
        "SELECT * FROM job_dead_letters WHERE job_name = 'whatsapp_inbound_requeue' "
        "AND kwargs ->> 'inbound_id' = :id", id=str(inbound_id))


async def cleanup(phones) -> None:
    phones = list(phones)
    if not phones:
        return
    with rls_bypass("test: cleanup"):
        async with get_db_context() as db:
            ids = [str(r[0]) for r in (await db.execute(text(
                "SELECT id FROM whatsapp_inbound_messages WHERE from_phone = ANY(:p)"),
                {"p": phones})).all()]
            if ids:
                await db.execute(text(
                    "DELETE FROM job_dead_letters WHERE job_name = 'whatsapp_inbound_requeue' "
                    "AND kwargs ->> 'inbound_id' = ANY(:ids)"), {"ids": ids})
                await db.execute(text(
                    "DELETE FROM ai_tool_calls WHERE whatsapp_message_id = ANY(:ids)"),
                    {"ids": ids})
                await db.execute(text(
                    "DELETE FROM whatsapp_bot_turns WHERE inbound_message_id::text = ANY(:ids)"),
                    {"ids": ids})
            await db.execute(text(
                "DELETE FROM whatsapp_outbound_messages WHERE to_phone = ANY(:p)"), {"p": phones})
            await db.execute(text(
                "DELETE FROM whatsapp_inbound_messages WHERE from_phone = ANY(:p)"),
                {"p": phones})


@pytest_asyncio.fixture(name="phones")
async def phones():
    """Fresh phones for one test; their rows are removed afterwards."""
    made: list[str] = []

    def _new() -> str:
        p = new_phone()
        made.append(p)
        return p

    try:
        yield _new
    finally:
        await cleanup(made)


# ---------------------------------------------------------------------------
# WS-B stand-ins (only when WS-B's modules are absent)
# ---------------------------------------------------------------------------

async def _stub_insert_planned_parts(session, inbound_id, claim_version, plan: Plan,
                                     window_closes_at) -> list[uuid.UUID]:
    ids = []
    for seq, part in enumerate(plan.parts):
        stmt = pg_insert(WhatsAppOutboundMessage).values(
            id=uuid.uuid4(), tenant_id=plan.tenant_id, target_user_id=plan.user_id,
            to_phone=plan.to_phone, message_type=part.kind, body_text=part.body,
            inbound_message_id=inbound_id, state="PENDING", part_seq=seq, kind=part.kind,
            dedupe_key=part.dedupe_key(inbound_id), payload=part.payload_json(),
            duplicate_tolerant=part.duplicate_tolerant, deliver_before=window_closes_at,
            planned_claim_version=claim_version, created_at=datetime.now(UTC),
        ).on_conflict_do_nothing(
            index_elements=["dedupe_key"], index_where=text("dedupe_key IS NOT NULL"),
        ).returning(WhatsAppOutboundMessage.id)
        new_id = (await session.execute(stmt)).scalar_one_or_none()
        if new_id is not None:
            ids.append(new_id)
    return ids


async def _stub_window_closes_at(session, phone):
    latest = (await session.execute(
        select(func.max(WhatsAppInboundMessage.provider_ts))
        .where(WhatsAppInboundMessage.from_phone == phone)
    )).scalar_one_or_none()
    return None if latest is None else latest + timedelta(seconds=timing.WINDOW_S)


@pytest.fixture(name="outbound_stub")
def outbound_stub(monkeypatch):
    """WS-B's parts/window modules, or test stand-ins if absent."""
    try:
        importlib.import_module("app.services.wa_bot.outbound.parts")
        importlib.import_module("app.services.wa_bot.outbound.window")
        return "real"
    except ModuleNotFoundError:
        pass
    pkg = types.ModuleType("app.services.wa_bot.outbound")
    pkg.__path__ = []
    parts = types.ModuleType("app.services.wa_bot.outbound.parts")
    parts.insert_planned_parts = _stub_insert_planned_parts
    window = types.ModuleType("app.services.wa_bot.outbound.window")
    window.window_closes_at = _stub_window_closes_at
    monkeypatch.setitem(sys.modules, "app.services.wa_bot.outbound", pkg)
    monkeypatch.setitem(sys.modules, "app.services.wa_bot.outbound.parts", parts)
    monkeypatch.setitem(sys.modules, "app.services.wa_bot.outbound.window", window)
    return "stub"


def dumps(obj) -> str:
    return json.dumps(obj)
