"""Scenario 10: a parent has children associated with multiple schools.

One phone number is verified for two parent accounts, one per school
(users are per tenant). School A's child is Zaria; school B's is Thandi.

Expected: the first message gets the school picker (never an arbitrary
school); picking B answers from B only (B's child, B's tenant on the turn
and the parts); the choice is remembered for later taps; "switch school"
brings the picker back and picking A answers from A only. No reply ever
mixes the two schools' children.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import update

from app.database import async_session_factory
from app.models import Student, User
from tests import wa_fakes as wf
from tests.test_wa_scenarios._support import (
    drain_outbound,
    inbound,
    parts_for,
    run_inbound,
    send_inbound,
    turns_for,
)


async def _share_phone(a, b) -> None:
    async with async_session_factory() as session:
        await session.execute(update(User).where(User.id == b.fam.parent.id).values(
            whatsapp_phone=f"+{a.phone}", whatsapp_verified_at=datetime.now(UTC),
            whatsapp_opted_in=True))
        await session.execute(update(Student).where(Student.id == b.fam.children[0].id)
                              .values(first_name="Thandi"))
        await session.commit()


async def _turn(school, **kw):
    inbound_id = await send_inbound(school.phone, **kw)
    assert await run_inbound([school.phone]) == 1
    await drain_outbound(school)
    row = await inbound(inbound_id)
    assert row.status == "DONE"
    [turn] = await turns_for(inbound_id)
    return row, turn, await parts_for(inbound_id), school.meta.accepted_to(school.phone)[-1]


async def test_school_picker_isolates_each_school(world, v2):
    a = await world.school()
    b = await world.school()
    await _share_phone(a, b)
    a_user, b_user = a.fam.parent.id, b.fam.parent.id

    _, turn, parts, sent = await _turn(a, text="hello")
    assert turn.route == "picker" and turn.outcome == "REPLIED_FLOW"
    rows = sent.body["interactive"]["action"]["sections"][0]["rows"]
    assert {r["id"] for r in rows} == {f"school:{a_user}", f"school:{b_user}"}

    row, turn, parts, sent = await _turn(a, list_id=f"school:{b_user}")
    assert (row.matched_user_id, row.tenant_id) == (b_user, b.tenant_id)
    assert turn.tenant_id == b.tenant_id and turn.user_id == b_user
    assert all(p.tenant_id == b.tenant_id and p.target_user_id == b_user for p in parts)

    row, turn, parts, sent = await _turn(a, list_id="menu:balance")   # remembered choice
    assert turn.tenant_id == b.tenant_id
    text = wf.message_text(sent.body)
    assert "Thandi" in text and "Zaria" not in text

    _, turn, _, sent = await _turn(a, text="switch school")
    assert turn.route == "picker"

    row, turn, parts, sent = await _turn(a, list_id=f"school:{a_user}")
    assert turn.tenant_id == a.tenant_id
    _, turn, parts, sent = await _turn(a, list_id="menu:balance")
    text = wf.message_text(sent.body)
    assert "Zaria" in text and "Thandi" not in text
    assert turn.tenant_id == a.tenant_id and all(p.tenant_id == a.tenant_id for p in parts)
