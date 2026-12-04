"""Scenario 20: existing MENU workflows keep working — flag on AND off.

The same parent journey (greeting → main menu; Balance; Attendance;
Help) runs through the v2 pipeline (``WA_PIPELINE_V2`` on: queue,
dispatchers, parts) and through the legacy path (flag off: webhook →
``whatsapp_inbound`` job, run in-process without Redis → direct sends).

Expected: the same answers in both modes — the main menu list, the
balance card for the only child with the app-computed R2,000.00, the
attendance card, the help text. With the flag off no v2 machinery is
used (no claims, no turn rows, no planned parts) and the legacy path
still records the inbound as answered.
"""

from __future__ import annotations

from app import jobs
from app.config import settings
from app.services.whatsapp_menu_bot import help_reply
from tests import wa_fakes as wf
from tests.test_wa_scenarios._support import (
    drain_outbound,
    inbound,
    parts_for,
    run_inbound,
    send_inbound,
    turns_for,
)

JOURNEY = [
    {"text": "hello"},
    {"list_id": "menu:balance"},
    {"list_id": "menu:attendance"},
    {"list_id": "menu:help"},
]


def _check_answers(meta: wf.MetaMock, phone: str) -> None:
    sent = meta.accepted_to(phone)
    assert len(sent) == 4, [a.type for a in sent]
    assert sent[0].type == "interactive" and sent[0].body["interactive"]["type"] == "list"
    ids = {r["id"] for s in sent[0].body["interactive"]["action"]["sections"] for r in s["rows"]}
    assert {"menu:balance", "menu:attendance", "menu:help"} <= ids
    balance = wf.message_text(sent[1].body)
    assert "Zaria" in balance and "2,000.00" in balance
    attendance = wf.message_text(sent[2].body)
    assert "Zaria" in attendance
    # QA-R-02: the help text itself, identical in both modes (the same
    # builder serves the legacy bot and the v2 MENU engine).
    help_text = wf.message_text(sent[3].body)
    assert sent[3].type == "text"
    assert help_text == help_reply().body
    assert help_text.startswith("*School portal on WhatsApp — what I can do*")
    assert "Reply *STOP* to stop these messages" in help_text


async def test_menu_journey_with_flag_on(world, v2):
    school = await world.school()
    for step in JOURNEY:
        inbound_id = await send_inbound(school.phone, **step)
        assert await run_inbound([school.phone]) == 1
        assert (await inbound(inbound_id)).status == "DONE"
        [turn] = await turns_for(inbound_id)
        assert turn.outcome == "REPLIED_MENU" and turn.mode == "MENU"
        # Answer modes are an AI-composer concern: MENU turns carry none.
        assert turn.answer_mode is None and turn.citations == []
        await drain_outbound(school)
    _check_answers(school.meta, school.phone)


async def test_menu_journey_with_flag_off(world, v2, monkeypatch):
    monkeypatch.setattr(settings, "wa_pipeline_v2", False)
    school = await world.school()
    wf.patch_legacy_http(monkeypatch, school.meta)
    for step in JOURNEY:
        inbound_id = await send_inbound(school.phone, **step)
        await jobs.drain_inline(timeout=60)
        row = await inbound(inbound_id)
        assert row.processed_at is not None and row.status == "DONE"
        assert row.claim_version == 0 and row.claim_id is None
        assert await turns_for(inbound_id) == []
        assert all(p.state == "ACCEPTED" and p.part_seq is None
                   for p in await parts_for(inbound_id))
    _check_answers(school.meta, school.phone)
