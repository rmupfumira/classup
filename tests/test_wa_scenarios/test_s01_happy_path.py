"""Scenario 1: a parent sends a message and the worker processes it.

Expected: one inbound row RECEIVED → PROCESSING → DONE under one claim,
one turn row (REPLIED_MENU) carrying that claim, one PENDING part that the
outbound dispatcher sends exactly once (attempt row with the attempt id
as ``biz_opaque_callback_data``), ACCEPTED with Meta's wamid; receipts
sent → delivered → read move the part to READ and the turn summary is
COMPLETE throughout.
"""

from __future__ import annotations

from tests import wa_fakes as wf
from tests.test_wa_scenarios._support import (
    attempts_for,
    drain_outbound,
    inbound,
    parts_for,
    receipts,
    run_inbound,
    send_inbound,
    turns_for,
)


async def test_parent_message_round_trip(world, v2):
    school = await world.school()
    inbound_id = await send_inbound(school.phone, text="hello")
    row = await inbound(inbound_id)
    assert row.status == "RECEIVED" and row.attempts == 0 and row.provider_ts is not None

    assert await run_inbound([school.phone]) == 1
    row = await inbound(inbound_id)
    assert row.status == "DONE" and row.processed_at is not None and row.attempts == 1
    assert row.matched_user_id == school.fam.parent.id and row.tenant_id == school.tenant_id

    [turn] = await turns_for(inbound_id)
    assert turn.outcome == "REPLIED_MENU" and turn.claim_id == row.claim_id
    assert turn.queue_lag_ms is not None and turn.total_ms is not None
    assert turn.delivery_summary == "PENDING"

    [part] = await parts_for(inbound_id)
    assert (part.kind, part.state) == ("interactive_list", "PENDING")
    assert part.dedupe_key == f"in:{inbound_id}:p0"

    # A second inbound pass finds nothing (the message is finished).
    assert await run_inbound([school.phone]) == 0

    await drain_outbound(school)
    [part] = await parts_for(inbound_id)
    assert part.state == "ACCEPTED" and part.meta_message_id
    [sent] = school.meta.accepted_to(school.phone)
    assert sent.wamid == part.meta_message_id and sent.type == "interactive"
    [attempt] = await attempts_for(part.id)
    assert attempt.outcome == "ACCEPTED" and str(attempt.attempt_id) == sent.attempt_id
    assert (await turns_for(inbound_id))[0].delivery_summary == "COMPLETE"

    # Receipts (attempt id echoed back by Meta).
    for status in ("sent", "delivered", "read"):
        await receipts(*wf.receipts_for([sent], status))
        await drain_outbound(school)
    [part] = await parts_for(inbound_id)
    assert part.delivery_status == "READ" and not part.status_conflict
    assert (await turns_for(inbound_id))[0].delivery_summary == "COMPLETE"
    # Exactly one message reached the parent.
    assert len(school.meta.accepted) == 1 and len(school.meta.requests) == 1
