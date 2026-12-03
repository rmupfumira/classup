"""T9 security: delivery receipts cannot be forged or misdirected.

- The webhook refuses unsigned / wrongly signed bodies (403), and drops
  receipts for another business number (``metadata.phone_number_id``)
  before anything is stored.
- ``biz_opaque_callback_data`` is an echo, not proof: a receipt naming
  family A's attempt but sent to family B's number, or carrying another
  message's wamid, never settles, delivers or fails A's part.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from app.config import settings
from app.database import async_session_factory
from app.models import WhatsAppDeliveryEvent
from app.services.wa_bot.outbound import receipts
from app.services.whatsapp_service import WhatsAppConfig, WhatsAppService
from tests.test_services.test_wa_outbound_dispatch import (
    World,
    attempts_of,
    parts_of,
    text_world,
)

APP_SECRET = "meta-app-secret-t9"
NUMBER_ID = "1555000"


@pytest_asyncio.fixture
async def world():
    w = World()
    try:
        yield w
    finally:
        async with async_session_factory() as s:
            await s.execute(delete(WhatsAppDeliveryEvent).where(
                WhatsAppDeliveryEvent.meta_message_id.like(f"wamid.spoof.{w.meta.tag}%")))
            await s.commit()
        await w.cleanup()


def _status(wamid: str, status: str, *, recipient: str | None, attempt_id=None,
            number_id: str = NUMBER_ID) -> dict:
    st = {"id": wamid, "status": status, "timestamp": str(int(datetime.now(UTC).timestamp()))}
    if recipient is not None:
        st["recipient_id"] = recipient
    if attempt_id is not None:
        st["biz_opaque_callback_data"] = str(attempt_id)
    if status == "failed":
        st["errors"] = [{"code": 131026, "title": "Message undeliverable"}]
    return {"object": "whatsapp_business_account", "entry": [{"id": "waba", "changes": [{
        "field": "messages", "value": {"messaging_product": "whatsapp",
                                       "metadata": {"phone_number_id": number_id},
                                       "statuses": [st]}}]}]}


async def _two_families(world: World, *, a_script=None):
    """A and B each with one sent text part. ``a_script`` makes A's send
    ambiguous (UNKNOWN, no wamid yet)."""
    a = await text_world(world)
    b = await text_world(world)
    if a_script:
        world.meta.script = list(a_script)
    await world.run(world.dispatcher(), a[1])
    await world.run(world.dispatcher(), b[1])
    return a, b


async def _settle(world: World, *phones: str) -> None:
    later = datetime.now(UTC) + timedelta(seconds=120)        # past the failed-settle delay
    await receipts.process_unmatched(only_phones=list(phones), now=later)


async def test_receipt_to_another_number_cannot_touch_a_part(world):
    (_, phone_a, _, inbound_a, [pid_a]), (_, phone_b, _, _, _) = await _two_families(world)
    [attempt] = await attempts_of(pid_a)
    [before] = await parts_of(inbound_a)
    assert before.state == "ACCEPTED" and before.delivery_status == "NONE"

    for status in ("failed", "read"):
        await receipts.ingest_status_payload(_status(
            f"wamid.spoof.{world.meta.tag}.{status}", status, recipient=phone_b,
            attempt_id=attempt.attempt_id))
    await _settle(world, phone_a, phone_b)
    [after] = await parts_of(inbound_a)
    assert after.delivery_status == "NONE" and after.status_conflict is False
    assert after.meta_message_id == before.meta_message_id
    # Kept for diagnosis, but not tied to A's attempt or part.
    async with async_session_factory() as s:
        rows = (await s.execute(select(WhatsAppDeliveryEvent).where(
            WhatsAppDeliveryEvent.meta_message_id.like(f"wamid.spoof.{world.meta.tag}%")
        ))).scalars().all()
    assert len(rows) == 2 and all(r.attempt_id is None and r.part_id is None for r in rows)


async def test_receipt_with_a_different_wamid_cannot_touch_a_part(world):
    (_, phone_a, _, inbound_a, [pid_a]), _ = await _two_families(world)
    [attempt] = await attempts_of(pid_a)
    assert attempt.meta_message_id
    await receipts.ingest_status_payload(_status(
        f"wamid.spoof.{world.meta.tag}.x", "read", recipient=phone_a,
        attempt_id=attempt.attempt_id))
    await _settle(world, phone_a)
    [after] = await parts_of(inbound_a)
    assert after.delivery_status == "NONE"


async def test_stored_spoofed_attempt_id_is_not_trusted_when_matching(world):
    """Defence in depth for rows stored before ingest checked them."""
    (_, phone_a, _, inbound_a, [pid_a]), _ = await _two_families(world)
    [attempt] = await attempts_of(pid_a)
    async with async_session_factory() as s:
        s.add(WhatsAppDeliveryEvent(
            id=uuid.uuid4(), meta_message_id=f"wamid.spoof.{world.meta.tag}.old",
            attempt_id=attempt.attempt_id, status="read",
            meta_timestamp=datetime.now(UTC), received_at=datetime.now(UTC)))
        await s.commit()
    await _settle(world, phone_a)
    [after] = await parts_of(inbound_a)
    assert after.delivery_status == "NONE"


async def test_ambiguous_part_is_not_settled_by_a_receipt_for_another_number(world):
    (_, phone_a, _, inbound_a, [pid_a]), (_, phone_b, *_rest) = await _two_families(
        world, a_script=[(503, 2)])
    [part] = await parts_of(inbound_a)
    [attempt] = await attempts_of(pid_a)
    assert part.state == "UNKNOWN" and attempt.meta_message_id is None

    await receipts.ingest_status_payload(_status(
        f"wamid.spoof.{world.meta.tag}.u", "delivered", recipient=phone_b,
        attempt_id=attempt.attempt_id))
    await _settle(world, phone_a, phone_b)
    [part] = await parts_of(inbound_a)
    assert part.state == "UNKNOWN" and part.meta_message_id is None

    # Control: the genuine receipt (A's number) settles it.
    await receipts.ingest_status_payload(_status(
        f"wamid.spoof.{world.meta.tag}.ok", "delivered", recipient=phone_a,
        attempt_id=attempt.attempt_id))
    await _settle(world, phone_a)
    [part] = await parts_of(inbound_a)
    assert part.state == "ACCEPTED" and part.delivery_status == "DELIVERED"


# ---------------------------------------------------------------------------
# Webhook gateway
# ---------------------------------------------------------------------------


@pytest.fixture
def gateway(monkeypatch):
    monkeypatch.setattr(settings, "wa_pipeline_v2", True)
    svc = WhatsAppService(WhatsAppConfig(
        phone_number_id=NUMBER_ID, business_account_id="9", access_token="t",
        verify_token="v", app_secret=APP_SECRET))

    async def _get(_db):
        return svc

    with patch("app.api.v1.whatsapp.get_whatsapp_service_from_db", new=_get):
        yield


async def _post(body: dict, *, secret: str | None = APP_SECRET) -> httpx.Response:
    from app.main import app

    raw = json.dumps(body).encode()
    headers = {}
    if secret is not None:
        headers["X-Hub-Signature-256"] = "sha256=" + hmac.new(
            secret.encode(), raw, hashlib.sha256).hexdigest()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://testserver") as client:
        return await client.post("/api/v1/whatsapp/webhook", content=raw, headers=headers)


async def _events(wamid: str) -> list:
    async with async_session_factory() as s:
        return list((await s.execute(select(WhatsAppDeliveryEvent).where(
            WhatsAppDeliveryEvent.meta_message_id == wamid))).scalars().all())


async def test_gateway_refuses_unsigned_and_forged_receipts(world, gateway):
    (_, phone_a, _, inbound_a, _), _ = await _two_families(world)
    [part] = await parts_of(inbound_a)
    body = _status(part.meta_message_id, "read", recipient=phone_a)
    assert (await _post(body, secret=None)).status_code == 403
    assert (await _post(body, secret="not-the-app-secret")).status_code == 403
    assert await _events(part.meta_message_id) == []


async def test_gateway_drops_receipts_for_another_business_number(world, gateway):
    (_, phone_a, _, inbound_a, _), _ = await _two_families(world)
    [part] = await parts_of(inbound_a)
    body = _status(part.meta_message_id, "read", recipient=phone_a, number_id="777000777")
    assert (await _post(body)).status_code == 200
    assert await _events(part.meta_message_id) == []
    # Control: the same receipt for our number is stored.
    assert (await _post(_status(part.meta_message_id, "read", recipient=phone_a))).status_code == 200
    assert len(await _events(part.meta_message_id)) == 1
