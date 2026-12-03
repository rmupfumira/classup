"""Shared helpers for the ``test_wa_inbound_*`` suites (WS-A).

The test database is shared with other agents: every test uses its own
random phone numbers, scopes every claim with ``only_phones`` and deletes
the platform rows it made (inbound, outbound parts, turns, dead letters,
tool calls) by phone or id.

``outbound_stub`` is a no-op kept for the tests that request it; WS-B's
real ``outbound.parts`` / ``outbound.window`` modules are always used.
"""

from __future__ import annotations

import json
import random
import uuid
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy import select, text

from app.database import get_db_context
from app.models import WhatsAppInboundMessage, WhatsAppOutboundMessage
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



@pytest.fixture(name="outbound_stub")
def outbound_stub():
    """Kept for the tests that request it: WS-B's real ``outbound.parts`` /
    ``outbound.window`` are always used now that they are integrated."""
    return "real"


def dumps(obj) -> str:
    return json.dumps(obj)
