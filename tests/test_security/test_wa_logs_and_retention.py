"""T9 security: no personal data in logs, and the new WhatsApp tables
are purged on the message-log retention clock.

- The SQLAlchemy engine hides bound parameters, so a database error's
  text (and a logged traceback, and Sentry) carries the SQL but never the
  values: parents' numbers, message text, amounts.
- A turn whose capability fails with a database error, and a turn that
  fails outright in the inbound dispatcher, log nothing of the sender's
  number, the message body or the amount involved.
- ``whatsapp_retention`` deletes send attempts, delivery receipts and
  turn rows older than the retention period, and nothing younger.
"""

from __future__ import annotations

import dataclasses
import logging
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, select, text

from app.database import async_session_factory, engine, engine_kwargs
from app.models import (
    WhatsAppBotTurn,
    WhatsAppDeliveryEvent,
    WhatsAppInboundMessage,
    WhatsAppOutboundAttempt,
    WhatsAppOutboundMessage,
)
from app.services.wa_bot.capabilities import catalogue, registry
from app.services.wa_bot.inbound_dispatcher import InboundDispatcher
from tests.test_security._wa_support import turn
from tests.test_services import wa_c_support as s
from tests.test_services._wa_inbound_support import cleanup as cleanup_phones
from tests.test_services._wa_inbound_support import insert_inbound, new_phone, row

SECRET_BODY = "Confidential note about Zaria 7351"
AMOUNT = "48213.77"
FAILING_SQL = text(
    "SELECT 1 / 0 WHERE CAST(:phone AS text) IS NOT NULL "
    "AND CAST(:body AS text) IS NOT NULL AND CAST(:amount AS text) IS NOT NULL"
)


def test_engine_hides_bound_parameters():
    assert engine_kwargs()["hide_parameters"] is True
    assert engine.sync_engine.hide_parameters is True


async def test_statement_error_text_has_no_parameters():
    phone = new_phone()
    with pytest.raises(Exception) as info:
        async with async_session_factory() as session:
            await session.execute(FAILING_SQL, {"phone": phone, "body": SECRET_BODY,
                                                "amount": AMOUNT})
    rendered = str(info.value)
    assert "SELECT 1 / 0" in rendered
    for secret in (phone, SECRET_BODY, AMOUNT):
        assert secret not in rendered


def _all_log_text(caplog) -> str:
    """Every captured record, message and formatted traceback."""
    formatter = logging.Formatter("%(name)s %(levelname)s %(message)s")
    return "\n".join(formatter.format(r) for r in caplog.records) + caplog.text


async def test_failing_capability_turn_logs_no_personal_data(db, fam_a, runtime, caplog,
                                                             monkeypatch):
    catalogue.load()
    spec = registry.get("fee_balance")

    async def broken(call):
        await call.session.execute(FAILING_SQL, {"phone": fam_a.phone, "body": SECRET_BODY,
                                                 "amount": AMOUNT})
        raise AssertionError("unreachable")

    monkeypatch.setitem(registry._REGISTRY, "fee_balance",
                        dataclasses.replace(spec, handler=broken))
    caplog.set_level(logging.DEBUG)
    llm = s.FakeLLM([
        s.result(s.tool_use("get_fee_balance", {"child": "c1"}, "t_b")),
        s.result(s.tool_use("respond", {"no_answer": {"reason": "NO_DATA"}})),
    ])
    claim, plan = await turn(fam_a, s.text_msg(SECRET_BODY), llm=llm)
    rows = await s.audit_rows(claim.claim_id)
    assert [r["error_class"] for r in rows] == ["INTERNAL"]      # it did fail
    logged = _all_log_text(caplog)
    # The cause is logged as its class and SQLSTATE (22012: division by zero).
    assert "DivisionByZeroError" in logged and "sqlstate 22012" in logged
    for secret in (fam_a.phone, SECRET_BODY, AMOUNT):
        assert secret not in logged


async def test_capability_driver_error_message_is_not_logged(db, fam_a, runtime, caplog,
                                                             monkeypatch):
    """T9-06: hide_parameters keeps bound values out of the SQL, but the
    driver's own message / DETAIL can quote a value (here the cast input).
    A capability's SQL failure logs only the classes and the SQLSTATE."""
    catalogue.load()
    spec = registry.get("fee_balance")

    async def broken(call):
        await call.session.execute(text("SELECT CAST(CAST(:v AS text) AS integer)"),
                                   {"v": SECRET_BODY})
        raise AssertionError("unreachable")

    monkeypatch.setitem(registry._REGISTRY, "fee_balance",
                        dataclasses.replace(spec, handler=broken))
    caplog.set_level(logging.DEBUG)
    llm = s.FakeLLM([
        s.result(s.tool_use("get_fee_balance", {"child": "c1"}, "t_b")),
        s.result(s.tool_use("respond", {"no_answer": {"reason": "NO_DATA"}})),
    ])
    claim, _plan = await turn(fam_a, s.text_msg("balance please"), llm=llm)
    rows = await s.audit_rows(claim.claim_id)
    assert [r["error_class"] for r in rows] == ["INTERNAL"]      # it did fail
    logged = _all_log_text(caplog)
    assert "sqlstate 22P02" in logged                              # invalid_text_representation
    assert SECRET_BODY not in logged and "7351" not in logged


async def test_failed_dispatcher_turn_logs_no_personal_data(caplog):
    phone = new_phone()
    inbound_id = await insert_inbound(phone, text_body=SECRET_BODY)

    async def failing_turn(claim):
        async with async_session_factory() as session:
            await session.execute(FAILING_SQL, {"phone": phone, "body": SECRET_BODY,
                                                "amount": AMOUNT})
        raise AssertionError("unreachable")

    caplog.set_level(logging.DEBUG)
    try:
        dispatcher = InboundDispatcher(turn_runner=failing_turn, listen=False)
        assert await dispatcher.run_once(only_phones=[phone]) == 1
        assert (await row(inbound_id)).status == "RETRY_WAIT"
        logged = _all_log_text(caplog)
        assert "turn failed" in logged
        for secret in (phone, SECRET_BODY, AMOUNT):
            assert secret not in logged
    finally:
        await cleanup_phones([phone])


# ---------------------------------------------------------------------------
# Retention
# ---------------------------------------------------------------------------


async def test_retention_purges_attempts_events_and_turns():
    from app.job_definitions import whatsapp_retention
    from app.services.whatsapp_log import retention_days

    phone = new_phone()
    days = retention_days()
    old = datetime.now(UTC) - timedelta(days=days + 2)
    fresh = datetime.now(UTC) - timedelta(days=1)
    ids: dict[str, list[uuid.UUID]] = {"old": [], "fresh": []}
    tag = uuid.uuid4().hex[:10]
    try:
        async with async_session_factory() as session:
            for label, at in (("old", old), ("fresh", fresh)):
                inbound_id, part_id, turn_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
                attempt_id, event_id = uuid.uuid4(), uuid.uuid4()
                session.add(WhatsAppInboundMessage(
                    id=inbound_id, from_phone=phone, message_type="text", text="hi",
                    meta_message_id=f"wamid.ret.{tag}.{label}", status="DONE",
                    created_at=at, provider_ts=at, processed_at=at))
                # The part is young in both cases: the attempt row is purged
                # on its own clock, not only through the part's cascade.
                session.add(WhatsAppOutboundMessage(
                    id=part_id, to_phone=phone, message_type="text", body_text="x",
                    inbound_message_id=inbound_id, created_at=fresh))
                await session.flush()
                session.add(WhatsAppOutboundAttempt(
                    id=attempt_id, part_id=part_id, attempt_no=1, attempt_id=uuid.uuid4(),
                    started_at=at, outcome="ACCEPTED"))
                session.add(WhatsAppDeliveryEvent(
                    id=event_id, meta_message_id=f"wamid.ret.{tag}.{label}.out",
                    status="delivered", meta_timestamp=at, received_at=at, part_id=part_id))
                session.add(WhatsAppBotTurn(
                    id=turn_id, inbound_message_id=None, claim_id=uuid.uuid4(),
                    outcome="REPLIED_MENU", created_at=at))
                ids[label] = [attempt_id, event_id, turn_id]
            await session.commit()

        stats = await whatsapp_retention({})
        assert stats["outbound_attempts"] >= 1
        assert stats["delivery_events"] >= 1 and stats["bot_turns"] >= 1

        async with async_session_factory() as session:
            async def present(model, pk):
                return (await session.execute(select(model.id).where(model.id == pk))).first()

            for label, expect in (("old", False), ("fresh", True)):
                attempt_id, event_id, turn_id = ids[label]
                assert bool(await present(WhatsAppOutboundAttempt, attempt_id)) is expect
                assert bool(await present(WhatsAppDeliveryEvent, event_id)) is expect
                assert bool(await present(WhatsAppBotTurn, turn_id)) is expect
    finally:
        async with async_session_factory() as session:
            for label in ("old", "fresh"):
                if ids[label]:
                    _, event_id, turn_id = ids[label]
                    await session.execute(delete(WhatsAppDeliveryEvent).where(
                        WhatsAppDeliveryEvent.id == event_id))
                    await session.execute(delete(WhatsAppBotTurn).where(
                        WhatsAppBotTurn.id == turn_id))
            await session.commit()
        await cleanup_phones([phone])
