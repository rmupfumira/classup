"""Scenario 2: the same webhook is delivered twice.

Expected: Meta's retries (back to back, concurrent, and after the first
copy was already answered) store one inbound row and produce one reply;
every copy gets a 200 so Meta stops retrying. Duplicate delivery
receipts are stored once.
"""

from __future__ import annotations

import asyncio
import uuid

from tests import wa_fakes as wf
from tests.test_wa_scenarios._support import (
    drain_outbound,
    inbounds_for,
    parts_for,
    run_inbound,
    sql,
)


async def test_sequential_and_late_duplicates_answer_once(world, v2):
    school = await world.school()
    body = wf.inbound_body(wf.inbound_message(school.phone, text="hello",
                                              msg_id=f"wamid.QADUP{uuid.uuid4().hex}"))
    assert (await wf.post_webhook(body)).status_code == 200
    assert (await wf.post_webhook(body)).status_code == 200
    assert len(await inbounds_for(school.phone)) == 1

    assert await run_inbound([school.phone]) == 1
    await drain_outbound(school)
    # Meta retries again after we answered (e.g. our 200 was lost).
    assert (await wf.post_webhook(body)).status_code == 200
    assert await run_inbound([school.phone]) == 0
    await drain_outbound(school)

    [row] = await inbounds_for(school.phone)
    assert row.status == "DONE"
    assert len(await parts_for(row.id)) == 1
    assert len(school.meta.accepted_to(school.phone)) == 1


async def test_concurrent_duplicates_store_one_row(world, v2):
    school = await world.school()
    body = wf.inbound_body(wf.inbound_message(school.phone, text="hello",
                                              msg_id=f"wamid.QADUP{uuid.uuid4().hex}"))
    responses = await asyncio.gather(*(wf.post_webhook(body) for _ in range(4)))
    assert [r.status_code for r in responses] == [200] * 4
    assert len(await inbounds_for(school.phone)) == 1

    await asyncio.gather(run_inbound([school.phone]), run_inbound([school.phone]))
    await drain_outbound(school)
    assert len(school.meta.accepted_to(school.phone)) == 1


async def test_duplicate_receipts_are_stored_once(world, v2):
    school = await world.school()
    body = wf.inbound_body(wf.inbound_message(school.phone, text="hello"))
    assert (await wf.post_webhook(body)).status_code == 200
    await run_inbound([school.phone])
    await drain_outbound(school)
    [sent] = school.meta.accepted_to(school.phone)
    receipt = wf.status_body(*wf.receipts_for([sent], "delivered", ts=1_900_000_000))
    for _ in range(3):
        assert (await wf.post_webhook(receipt)).status_code == 200
    rows = await sql("SELECT count(*) AS n FROM whatsapp_delivery_events "
                     "WHERE meta_message_id = :w", w=sent.wamid)
    assert rows[0]["n"] == 1
    await drain_outbound(school)
    [part] = await parts_for((await inbounds_for(school.phone))[0].id)
    assert part.delivery_status == "DELIVERED"
