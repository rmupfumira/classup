"""Scenario 3: a worker crashes after claiming an inbound message.

A "crash" is a claim taken with ``claims.claim_next`` and then abandoned
(no heartbeat, no commit: the process is gone).

Expected: while the dead worker's lease is live nobody else may take the
message (nor any later message from that sender); once the lease
expires another worker re-claims it (``claim_version`` advances, a new
``claim_id``), answers it exactly once, and the dead claim can no longer
write. A message that kills its worker on every attempt ends DEAD after
``INBOUND_MAX_ATTEMPTS`` with a dead letter and one apology, and stops
blocking the sender.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.models.whatsapp_bot_turn import TurnOutcome
from app.services.wa_bot import claims, timing
from app.services.wa_bot.plan import Plan, TurnRecord
from tests.test_services._wa_inbound_support import dead_letters_for
from tests.test_wa_scenarios._support import (
    drain_outbound,
    expire_inbound_lease,
    inbound,
    parts_for,
    run_inbound,
    send_inbound,
    turns_for,
)


async def test_crashed_claim_is_recovered_after_the_lease(world, v2):
    school = await world.school()
    first = await send_inbound(school.phone, text="hello",
                               ts=datetime.now(UTC) - timedelta(seconds=5))
    second = await send_inbound(school.phone, list_id="menu:help")

    [crashed] = await claims.claim_next(limit=5, only_phones=[school.phone])
    assert crashed.inbound_id == first and crashed.attempt == 1
    # The lease is live: nothing for this sender can be claimed.
    assert await run_inbound([school.phone]) == 0
    assert (await inbound(second)).status == "RECEIVED"

    await expire_inbound_lease(first)
    # Recovery: the head is re-claimed (attempt 2). "hello" is superseded
    # by the newer menu tap (backlog rule) — handled, not lost.
    assert await run_inbound([school.phone], rounds=3) >= 2
    row1, row2 = await inbound(first), await inbound(second)
    assert row1.status in ("DONE", "SKIPPED") and row1.attempts == 2
    assert row1.claim_version == crashed.claim_version + 1
    assert row1.claim_id != crashed.claim_id
    assert row2.status == "DONE"

    # The crashed worker comes back: every write it tries is fenced out.
    late = Plan(parts=(claims.apology_part(),), turn=TurnRecord(outcome=TurnOutcome.REPLIED_AI),
                conversation=None, tenant_id=None, user_id=None, to_phone=school.phone)
    assert await claims.commit_plan(crashed, late) is False
    assert await claims.heartbeat(crashed) is False
    assert await claims.mark_retry(crashed, "INTERNAL") is False

    await drain_outbound(school)
    # One answer in total (to the newest message, opened with the
    # catch-up apology because "hello" was collapsed), never the crashed plan.
    texts = school.meta.texts_to(school.phone)
    assert texts[0] == "Sorry for the slow reply." and len(texts) == 2
    assert "couldn't answer" not in " ".join(texts)
    assert not [p for p in await parts_for(first) if p.kind == "apology"]


async def test_crash_on_every_attempt_ends_dead_with_one_apology(world, v2):
    school = await world.school()
    inbound_id = await send_inbound(school.phone, text="hello")
    for attempt in range(1, timing.INBOUND_MAX_ATTEMPTS + 1):
        [claim] = await claims.claim_next(limit=5, only_phones=[school.phone])
        assert claim.attempt == attempt
        await expire_inbound_lease(inbound_id)

    # The next worker sees attempts used up: DEAD, not a 4th turn.
    assert await run_inbound([school.phone]) == 1
    row = await inbound(inbound_id)
    assert row.status == "DEAD" and row.processed_at is not None
    assert len(await dead_letters_for(inbound_id)) == 1
    [turn] = await turns_for(inbound_id)
    assert turn.outcome == "FAILED"

    await drain_outbound(school)
    parts = await parts_for(inbound_id)
    assert [p.kind for p in parts] == ["apology"]
    # The parent hears that we could not answer, once.
    assert [p.state for p in parts] == ["ACCEPTED"], [(p.state, p.failure_reason) for p in parts]
    assert len(school.meta.accepted_to(school.phone)) == 1

    # The sender is no longer blocked.
    nxt = await send_inbound(school.phone, text="hello")
    assert await run_inbound([school.phone]) == 1
    assert (await inbound(nxt)).status == "DONE"
