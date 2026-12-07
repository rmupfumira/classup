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


# ---------------------------------------------------------------------------
# Switching school (visible, forgiving, AI backstop, one reply per turn)
# ---------------------------------------------------------------------------

async def _name_schools(a, b) -> None:
    from app.models import Tenant

    async with async_session_factory() as session:
        await session.execute(update(Tenant).where(Tenant.id == a.tenant_id)
                              .values(name="Greenfield Primary School"))
        await session.execute(update(Tenant).where(Tenant.id == b.tenant_id)
                              .values(name="Baobab College"))
        await session.commit()


def _rows(body: dict) -> list[dict]:
    return [r for s in body["interactive"]["action"]["sections"] for r in s["rows"]]


async def test_switching_is_visible_and_forgiving(world, v2):
    a = await world.school()
    b = await world.school()
    await _share_phone(a, b)
    await _name_schools(a, b)
    b_user = b.fam.parent.id

    # A pick opens the school's menu: the school named, Switch school offered.
    _, turn, parts, sent = await _turn(a, list_id=f"school:{b_user}")
    assert len(parts) == 1 and turn.tenant_id == b.tenant_id
    assert ("You're talking about *Baobab College*. Tap *Switch school* anytime."
            in wf.message_text(sent.body))
    rows = _rows(sent.body)
    assert "menu:switch_school" in {r["id"] for r in rows} and len(rows) <= 10

    # The screenshot: "Switch" → one Yes / No question, no AI.
    _, turn, parts, sent = await _turn(a, text="Switch")
    assert turn.route == "picker" and len(parts) == 1
    assert "Switch to another school?" in wf.message_text(sent.body)
    assert [x["reply"]["id"] for x in sent.body["interactive"]["action"]["buttons"]] == \
        ["switch:yes", "switch:no"]
    _, turn, _, sent = await _turn(a, button_id="switch:yes")
    assert turn.route == "picker" and {r["id"] for r in _rows(sent.body)} == {
        f"school:{a.fam.parent.id}", f"school:{b_user}"}

    # "There other school" → the picker in one bubble.
    _, turn, parts, _ = await _turn(a, text="There other school")
    assert turn.route == "picker" and len(parts) == 1

    # Naming a school (with a typo) switches straight to it.
    _, turn, parts, sent = await _turn(a, text="change to greenfeild")
    assert turn.tenant_id == a.tenant_id and len(parts) == 1
    assert "You're talking about *Greenfield Primary School*" in wf.message_text(sent.body)

    # A real question stays with the current school.
    _, turn, _, _ = await _turn(a, list_id="menu:balance")
    assert turn.tenant_id == a.tenant_id


async def test_single_school_parent_is_told_there_is_one(world, v2):
    a = await world.school()
    _, turn, parts, sent = await _turn(a, text="switch school")
    assert turn.route == "switch_school" and len(parts) == 1
    assert wf.message_text(sent.body).startswith("Your number is only linked to")


async def test_free_text_clarification_is_one_reply(world, v2, ai_runtime):
    """The double reply: prose plus the same clarification question was
    planned as two parts. Now one interactive message with quick buttons."""
    a = await world.school(ai=True)
    llm = wf.FakeLLM([wf.respond(
        message="Sorry, I'm not sure what you mean 🤔 Could you tell me a bit more?",
        needs_clarification={"kind": "FREE_TEXT",
                             "question": "Could you clarify what you'd like to ask or switch to?"},
    )])
    inbound_id = await send_inbound(a.phone, text="There other thing")
    assert await run_inbound([a.phone], llm=llm) == 1
    await drain_outbound(a)
    parts = await parts_for(inbound_id)
    assert len(parts) == 1
    [sent] = a.meta.accepted_to(a.phone)
    assert sent.body["type"] == "interactive"
    ids = [x["reply"]["id"] for x in sent.body["interactive"]["action"]["buttons"]]
    assert ids[0] == "menu:main" and "menu:switch_school" not in ids


async def test_ai_backstop_switches_school(world, v2, ai_runtime):
    a = await world.school(ai=True)
    b = await world.school(ai=True)
    await _share_phone(a, b)
    await _name_schools(a, b)
    await _turn(a, list_id=f"school:{a.fam.parent.id}")

    llm = wf.FakeLLM([wf.llm_result(wf.tool_use("switch_school", {"school": "Baobab"}))])
    inbound_id = await send_inbound(a.phone, text="Can you show me Thandi at Baobab instead")
    assert await run_inbound([a.phone], llm=llm) == 1
    await drain_outbound(a)
    system = llm.requests[0]["system_blocks"][0]
    assert "Baobab College" in system and "Greenfield Primary School" in system
    assert str(b.fam.parent.id) not in llm.all_text()
    parts = await parts_for(inbound_id)
    assert len(parts) == 1
    assert "You're talking about *Baobab College*" in wf.message_text(
        a.meta.accepted_to(a.phone)[-1].body)

    _, turn, _, sent = await _turn(a, list_id="menu:balance")
    assert turn.tenant_id == b.tenant_id
    assert "Thandi" in wf.message_text(sent.body)
