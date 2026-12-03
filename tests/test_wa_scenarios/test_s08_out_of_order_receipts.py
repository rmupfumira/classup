"""Scenario 8: delivery callbacks arrive out of order.

Expected (design §15.6): the delivery status is derived from all of a
part's receipts, never from arrival order — read > delivered > failed
(after a 60 s settle) > sent; a late "sent" never downgrades; a "failed"
followed by positive evidence ends DELIVERED with ``status_conflict``
and triggers no correction; a "failed" that stays alone settles FAILED.
A receipt that beats the HTTP response (before the send is recorded)
is kept and matched afterwards by the attempt id; with an ambiguous
response it proves acceptance, so the part is not re-sent.
"""

from __future__ import annotations

from app.services.wa_bot import timing
from tests import wa_fakes as wf
from tests.test_wa_scenarios._support import (
    Clock,
    drain_outbound,
    parts_for,
    parts_for_phone,
    receipts,
    run_inbound,
    send_inbound,
    turns_for,
)


async def _sent_once(school, clock=None):
    inbound_id = await send_inbound(school.phone, text="hello")
    await run_inbound([school.phone])
    dispatcher = school.outbound(clock=clock) if clock else school.outbound()
    await drain_outbound(school, dispatcher=dispatcher)
    [sent] = school.meta.accepted_to(school.phone)
    return inbound_id, sent, dispatcher


async def test_read_before_delivered_before_sent(world, v2):
    school = await world.school()
    inbound_id, sent, dispatcher = await _sent_once(school)
    for status in ("read", "delivered", "sent"):
        await receipts(*wf.receipts_for([sent], status))
        await dispatcher.run_once(only_phones=[school.phone])
        [part] = await parts_for(inbound_id)
        assert part.delivery_status == "READ"
    assert not part.status_conflict


async def test_failed_then_delivered_positive_evidence_wins(world, v2):
    school = await world.school()
    clock = Clock()
    inbound_id, sent, dispatcher = await _sent_once(school, clock)
    await receipts(*wf.receipts_for([sent], "failed", error_code=131026))
    await dispatcher.run_once(only_phones=[school.phone])
    [part] = await parts_for(inbound_id)
    assert part.delivery_status != "FAILED"       # not acted on inside the settle delay
    await receipts(*wf.receipts_for([sent], "delivered"))
    clock.advance(timing.RECEIPT_SETTLE_S + 1)
    await dispatcher.run_once(only_phones=[school.phone])
    [part] = await parts_for(inbound_id)
    assert part.delivery_status == "DELIVERED" and part.status_conflict
    assert [p.kind for p in await parts_for_phone(school.phone)] == ["interactive_list"]
    assert (await turns_for(inbound_id))[0].delivery_summary == "COMPLETE"


async def test_failed_alone_settles_failed(world, v2):
    school = await world.school()
    clock = Clock()
    inbound_id, sent, dispatcher = await _sent_once(school, clock)
    await receipts(*wf.receipts_for([sent], "sent"))
    await receipts(*wf.receipts_for([sent], "failed", error_code=131026))
    clock.advance(timing.RECEIPT_SETTLE_S + 1)
    await dispatcher.run_once(only_phones=[school.phone])
    [part] = await parts_for(inbound_id)
    assert part.delivery_status == "FAILED" and not part.status_conflict
    assert (await turns_for(inbound_id))[0].delivery_summary == "UNDELIVERED"


async def test_receipt_before_the_send_is_recorded(world, v2):
    school = await world.school()

    async def beat_the_response(rec: wf.Accepted) -> None:
        # Meta's webhook for the message lands before its HTTP response.
        await receipts(*wf.receipts_for([rec], "sent"), *wf.receipts_for([rec], "delivered"))

    school.meta.on_accept.append(beat_the_response)
    inbound_id = await send_inbound(school.phone, text="hello")
    await run_inbound([school.phone])
    await drain_outbound(school)
    [part] = await parts_for(inbound_id)
    assert part.state == "ACCEPTED" and part.delivery_status == "DELIVERED"
    assert part.meta_message_id == school.meta.accepted[0].wamid


async def test_early_receipt_proves_an_ambiguous_send(world, v2):
    school = await world.school()
    clock = Clock()

    async def beat_the_response(rec: wf.Accepted) -> None:
        await receipts(*wf.receipts_for([rec], "delivered"))

    school.meta.on_accept.append(beat_the_response)
    school.meta.script = [wf.SERVER_5XX_PROCESSED]   # Meta created it, then 500
    inbound_id = await send_inbound(school.phone, text="hello")
    await run_inbound([school.phone])
    dispatcher = school.outbound(clock=clock)
    for _ in range(4):
        await dispatcher.run_once(only_phones=[school.phone])
        clock.advance(1)
    [part] = await parts_for(inbound_id)
    assert part.state == "ACCEPTED" and part.delivery_status == "DELIVERED"
    assert len(school.meta.requests) == 1          # never re-sent
