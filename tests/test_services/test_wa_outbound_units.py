"""Orchestrator delivery: pure rules and the single-request Meta client.

No database, no network: Meta is an ``httpx.MockTransport``.

- every send-outcome class (design §15.4) from ``send_once``, one request each;
- media upload outcomes;
- receipt parsing;
- part transitions after a send, a receipt window, a render failure;
- ``derive_delivery_status`` over every permutation of event orders (§15.6);
- the turn delivery summary;
- correction texts (en/af, folded) and the Phase 0 legacy correction;
- send-time gate rules.
"""

from __future__ import annotations

import itertools
import json
import random
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.models.whatsapp_bot_turn import DeliverySummary
from app.models.whatsapp_outbound import PartState
from app.services.wa_bot.outbound import attempts as att
from app.services.wa_bot.outbound import gates
from app.services.wa_bot.outbound.corrections import correction_text, legacy_correction_reply
from app.services.wa_bot.outbound.parts import PartSummaryInput, derive_delivery_summary
from app.services.wa_bot.outbound.receipts import derive_delivery_status
from app.services.wa_bot.timing import PART_MAX_ATTEMPTS, RECEIPT_SETTLE_S, UNKNOWN_RECONCILE_S
from app.services.whatsapp_service import (
    SEND_ACCEPTED,
    SEND_AMBIGUOUS,
    SEND_NOT_SENT,
    SEND_REJECTED,
    SendOutcome,
    WhatsAppConfig,
    WhatsAppService,
    parse_status_events,
)

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


def _svc(handler) -> tuple[WhatsAppService, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def _wrapped(request: httpx.Request):
        seen.append(request)
        return handler(request)

    svc = WhatsAppService(WhatsAppConfig(
        phone_number_id="1555000", business_account_id="9", access_token="t",
        verify_token="v", app_secret="s",
    ))
    svc.http_transport = httpx.MockTransport(_wrapped)
    return svc, seen


def _error(status: int, code: int | None = None, headers: dict | None = None):
    body = {"error": {"code": code, "message": "x"}} if code is not None else {"error": {}}
    return lambda request: httpx.Response(status, json=body, headers=headers or {})


def _raise(exc_type):
    def handler(request):
        raise exc_type("boom", request=request)
    return handler


# ---------------------------------------------------------------------------
# send_once: one request, classified
# ---------------------------------------------------------------------------

class TestSendOnce:
    async def test_accepted_carries_the_attempt_id(self):
        svc, seen = _svc(lambda r: httpx.Response(200, json={"messages": [{"id": "wamid.A"}]}))
        attempt_id = str(uuid.uuid4())
        out = await svc.send_once(svc.text_payload("+27820000000", "hi"),
                                  biz_opaque_callback_data=attempt_id)
        assert out.outcome == SEND_ACCEPTED and out.meta_message_id == "wamid.A"
        assert len(seen) == 1
        body = json.loads(seen[0].content)
        assert body["biz_opaque_callback_data"] == attempt_id
        assert body["to"] == "27820000000" and body["text"]["body"] == "hi"

    @pytest.mark.parametrize("handler,expected,error_class", [
        (lambda r: httpx.Response(200, json={"messages": []}), SEND_AMBIGUOUS, "NO_WAMID"),
        (lambda r: httpx.Response(200, text="not json"), SEND_AMBIGUOUS, "NO_WAMID"),
        (_error(500), SEND_AMBIGUOUS, "HTTP_500"),
        (_error(503, 2), SEND_AMBIGUOUS, "HTTP_503"),
        (_error(429), SEND_NOT_SENT, "RATE_LIMITED"),
        (_error(400, 130429), SEND_NOT_SENT, "RATE_LIMITED"),
        (_error(400, 131056), SEND_NOT_SENT, "RATE_LIMITED"),
        (_error(401, 190), SEND_NOT_SENT, "AUTH"),
        (_error(400, 131026), SEND_REJECTED, "META_131026"),
        (_error(400, 131051), SEND_REJECTED, "META_131051"),
        (_error(400, 100), SEND_REJECTED, "META_100"),
        (_error(404), SEND_REJECTED, "HTTP_404"),
        (_raise(httpx.ConnectError), SEND_NOT_SENT, "ConnectError"),
        (_raise(httpx.ConnectTimeout), SEND_NOT_SENT, "ConnectTimeout"),
        (_raise(httpx.PoolTimeout), SEND_NOT_SENT, "PoolTimeout"),
        (_raise(httpx.ReadTimeout), SEND_AMBIGUOUS, "ReadTimeout"),
        (_raise(httpx.WriteTimeout), SEND_AMBIGUOUS, "WriteTimeout"),
        (_raise(httpx.RemoteProtocolError), SEND_AMBIGUOUS, "RemoteProtocolError"),
        (_raise(httpx.ReadError), SEND_AMBIGUOUS, "ReadError"),
    ])
    async def test_every_outcome_class_is_one_request(self, handler, expected, error_class):
        svc, seen = _svc(handler)
        out = await svc.send_once(svc.text_payload("+27820000000", "hi"),
                                  biz_opaque_callback_data=str(uuid.uuid4()))
        assert (out.outcome, out.error_class) == (expected, error_class)
        assert len(seen) == 1, "send_once never retries"

    async def test_window_closed_code(self):
        svc, _ = _svc(_error(400, 131047))
        out = await svc.send_once(svc.text_payload("+27820000000", "hi"),
                                  biz_opaque_callback_data=None)
        assert out.outcome == SEND_REJECTED and out.window_closed and out.error_code == 131047

    async def test_rate_limit_delay_honours_retry_after_with_a_floor(self):
        svc, _ = _svc(_error(429, headers={"Retry-After": "20"}))
        out = await svc.send_once(svc.text_payload("1", "hi"), biz_opaque_callback_data=None)
        assert out.retry_after_s == 20
        svc, _ = _svc(_error(429, headers={"Retry-After": "1"}))
        out = await svc.send_once(svc.text_payload("1", "hi"), biz_opaque_callback_data=None)
        assert out.retry_after_s == 6

    async def test_not_configured_sends_nothing(self):
        svc, seen = _svc(lambda r: httpx.Response(200))
        svc.access_token = ""
        out = await svc.send_once(svc.text_payload("1", "hi"), biz_opaque_callback_data=None)
        assert out.outcome == SEND_NOT_SENT and out.error_class == "NOT_CONFIGURED"
        assert seen == []


class TestUploadOnce:
    async def test_ok(self):
        svc, seen = _svc(lambda r: httpx.Response(200, json={"id": "media-1"}))
        out = await svc.upload_media_once(b"%PDF-1", "application/pdf", "a.pdf")
        assert out.media_id == "media-1" and len(seen) == 1
        assert seen[0].url.path.endswith("/media")

    @pytest.mark.parametrize("handler,permanent", [
        (_error(400, 131053), True),
        (_error(500), False),
        (_error(429), False),
        (_raise(httpx.ReadTimeout), False),
    ])
    async def test_failures(self, handler, permanent):
        svc, _ = _svc(handler)
        out = await svc.upload_media_once(b"%PDF-1", "application/pdf", "a.pdf")
        assert out.media_id is None and out.permanent is permanent

    async def test_refused_locally(self):
        svc, seen = _svc(lambda r: httpx.Response(200, json={"id": "x"}))
        out = await svc.upload_media_once(b"x", "application/x-msdownload", "a.exe")
        assert out.media_id is None and out.permanent and seen == []


def test_parse_status_events():
    attempt_id = uuid.uuid4()
    body = {"entry": [{"changes": [{"value": {"statuses": [
        {"id": "wamid.1", "status": "delivered", "timestamp": "1700000000",
         "recipient_id": "2782", "biz_opaque_callback_data": str(attempt_id)},
        {"id": "wamid.2", "status": "FAILED", "timestamp": "bad",
         "biz_opaque_callback_data": "not-a-uuid",
         "errors": [{"code": 131026, "title": "Message undeliverable"}]},
        {"status": "sent"},                       # no id: dropped
    ]}}]}]}
    events = parse_status_events(body)
    assert len(events) == 2
    first, second = events
    assert first["attempt_id"] == attempt_id and first["status"] == "delivered"
    assert first["meta_timestamp"] == datetime.fromtimestamp(1700000000, tz=UTC)
    assert second["attempt_id"] is None and second["status"] == "failed"
    assert second["meta_timestamp"] is None
    assert (second["error_code"], second["error_title"]) == (131026, "Message undeliverable")
    assert parse_status_events({"entry": "junk"}) == []


# ---------------------------------------------------------------------------
# Part transitions
# ---------------------------------------------------------------------------

class TestTransitions:
    later = NOW + timedelta(hours=6)

    def test_accepted(self):
        tr = att.after_send(SendOutcome(SEND_ACCEPTED, meta_message_id="w"), attempts=1,
                            deliver_before=self.later, now=NOW)
        assert tr.state == PartState.ACCEPTED.value

    def test_ambiguous_waits_for_a_receipt(self):
        tr = att.after_send(SendOutcome(SEND_AMBIGUOUS), attempts=1,
                            deliver_before=self.later, now=NOW)
        assert tr.state == PartState.UNKNOWN.value
        assert tr.reconcile_until == NOW + timedelta(seconds=UNKNOWN_RECONCILE_S)

    def test_not_sent_retries_then_gives_up(self):
        rng = random.Random(3)
        tr = att.after_send(SendOutcome(SEND_NOT_SENT, retry_after_s=6), attempts=1,
                            deliver_before=self.later, now=NOW, rng=rng)
        assert tr.state == PartState.RETRY_WAIT.value
        assert tr.next_attempt_at >= NOW + timedelta(seconds=6)
        tr = att.after_send(SendOutcome(SEND_NOT_SENT), attempts=PART_MAX_ATTEMPTS,
                            deliver_before=self.later, now=NOW)
        assert (tr.state, tr.failure_reason) == (PartState.FAILED.value, "ATTEMPTS_EXHAUSTED")

    def test_not_sent_past_deliver_before_expires(self):
        tr = att.after_send(SendOutcome(SEND_NOT_SENT, retry_after_s=60), attempts=1,
                            deliver_before=NOW + timedelta(seconds=10), now=NOW)
        assert (tr.state, tr.failure_reason) == (PartState.EXPIRED.value, "STALE")

    def test_rejected(self):
        tr = att.after_send(SendOutcome(SEND_REJECTED, error_class="META_131026"), attempts=1,
                            deliver_before=self.later, now=NOW)
        assert (tr.state, tr.failure_reason) == (PartState.FAILED.value, "META_131026")
        tr = att.after_send(SendOutcome(SEND_REJECTED, window_closed=True), attempts=1,
                            deliver_before=self.later, now=NOW)
        assert (tr.state, tr.failure_reason) == (PartState.EXPIRED.value, "WINDOW_CLOSED")

    @pytest.mark.parametrize("tolerant,ambiguous,attempts,before,expected", [
        (True, 1, 1, True, PartState.RETRY_WAIT.value),
        (True, 2, 2, True, PartState.FAILED.value),        # only one ambiguous retry
        (False, 1, 1, True, PartState.FAILED.value),       # not duplicate-tolerant
        (True, 1, PART_MAX_ATTEMPTS, True, PartState.FAILED.value),
        (True, 1, 1, False, PartState.FAILED.value),       # past deliver_before
    ])
    def test_receipt_window_passed(self, tolerant, ambiguous, attempts, before, expected):
        tr = att.after_reconcile_window(
            duplicate_tolerant=tolerant, ambiguous_count=ambiguous, attempts=attempts,
            deliver_before=self.later if before else NOW - timedelta(seconds=1), now=NOW,
        )
        assert tr.state == expected
        if expected == PartState.FAILED.value:
            assert tr.failure_reason == "UNCERTAIN"

    def test_render_failure_retried_once(self):
        tr = att.after_render_failure(render_failures=1, attempts=1,
                                      deliver_before=self.later, now=NOW)
        assert tr.state == PartState.RETRY_WAIT.value
        tr = att.after_render_failure(render_failures=2, attempts=2,
                                      deliver_before=self.later, now=NOW)
        assert (tr.state, tr.failure_reason) == (PartState.FAILED.value, "RENDER_FAILED")

    def test_upload_failure(self):
        assert att.after_upload_failure(permanent=True, attempts=1, deliver_before=self.later,
                                        now=NOW).state == PartState.FAILED.value
        assert att.after_upload_failure(permanent=False, attempts=1, deliver_before=self.later,
                                        now=NOW).state == PartState.RETRY_WAIT.value

    def test_precall_failure_uses_attempts_then_fails(self):
        rng = random.Random(3)
        for n in range(1, PART_MAX_ATTEMPTS):
            tr = att.after_precall_failure(attempts=n, deliver_before=self.later, now=NOW,
                                           rng=rng)
            assert tr.state == PartState.RETRY_WAIT.value
            assert NOW <= tr.next_attempt_at <= NOW + timedelta(seconds=30)
        tr = att.after_precall_failure(attempts=PART_MAX_ATTEMPTS, deliver_before=self.later,
                                       now=NOW)
        assert (tr.state, tr.failure_reason) == (PartState.FAILED.value, "ATTEMPTS_EXHAUSTED")
        tr = att.after_precall_failure(attempts=1, deliver_before=NOW, now=NOW)
        assert (tr.state, tr.failure_reason) == (PartState.EXPIRED.value, "STALE")


def test_recipe_must_belong_to_the_recipient():
    from app.services.wa_bot.errors import CapabilityError, ErrorCode
    from app.services.wa_bot.outbound.recipes import RecipeRef, check_recipient

    parent, other, school = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    ref = RecipeRef("invoice_pdf", uuid.uuid4(), parent, school, uuid.uuid4())
    check_recipient(ref, user_id=parent, tenant_id=school)
    for user_id, tenant_id in ((other, school), (None, school), (parent, uuid.uuid4()),
                               (parent, None)):
        with pytest.raises(CapabilityError) as exc:
            check_recipient(ref, user_id=user_id, tenant_id=tenant_id)
        assert exc.value.code is ErrorCode.NOT_ALLOWED


def test_unmatched_receipt_backoff():
    from app.services.wa_bot.outbound.receipts import _MatchBackoff

    b = _MatchBackoff(first_s=5, max_s=20)
    ev = uuid.uuid4()
    assert b.due(ev, NOW)
    delays = []
    t = NOW
    for _ in range(4):
        b.missed(ev, t)
        nxt = next(s for s in range(0, 100) if b.due(ev, t + timedelta(seconds=s)))
        delays.append(nxt)
        t += timedelta(seconds=nxt)
    assert delays == [5, 10, 20, 20]
    b.forget(ev)
    assert b.due(ev, NOW) and len(b) == 0
    b.missed(ev, NOW)
    b.prune(NOW + timedelta(hours=1))
    assert len(b) == 0


# ---------------------------------------------------------------------------
# Delivery status derivation (property test over every order)
# ---------------------------------------------------------------------------

def _expected(statuses: list[str], settled: bool) -> tuple[str, bool]:
    s = set(statuses)
    conflict = "failed" in s and bool(s & {"delivered", "read"})
    if "read" in s:
        return "READ", conflict
    if "delivered" in s:
        return "DELIVERED", conflict
    if "failed" in s and settled:
        return "FAILED", conflict
    if "sent" in s:
        return "SENT", conflict
    return "NONE", conflict


_ALPHABET = ["sent", "delivered", "read", "failed", "failed", "deleted"]


@pytest.mark.parametrize("size", range(0, len(_ALPHABET) + 1))
def test_derive_delivery_status_is_order_independent(size):
    old = NOW - timedelta(seconds=RECEIPT_SETTLE_S + 1)
    fresh = NOW - timedelta(seconds=1)
    for combo in itertools.combinations(range(len(_ALPHABET)), size):
        statuses = [_ALPHABET[i] for i in combo]
        for received in (old, fresh):
            results = set()
            for perm in itertools.permutations(statuses):
                events = [{"status": st, "received_at": received} for st in perm]
                results.add(derive_delivery_status(events, now=NOW))
                # Without a clock every failed event counts as settled.
                assert derive_delivery_status(events) == _expected(list(perm), True)
            assert results == {_expected(statuses, received is old)}, statuses


def test_derive_accepts_objects_and_verbatim_case():
    class Ev:
        def __init__(self, status):
            self.status = status
            self.received_at = NOW - timedelta(hours=1)

    assert derive_delivery_status([Ev("FAILED"), Ev("Read")], now=NOW) == ("READ", True)
    assert derive_delivery_status([Ev("failed")], now=NOW) == ("FAILED", False)


# ---------------------------------------------------------------------------
# Turn delivery summary
# ---------------------------------------------------------------------------

def _p(kind, state, delivery="NONE", reason=None):
    return PartSummaryInput(kind=kind, state=state, delivery_status=delivery, failure_reason=reason)


@pytest.mark.parametrize("parts,expected", [
    ([], DeliverySummary.NONE),
    ([_p("text", "PENDING")], DeliverySummary.PENDING),
    ([_p("text", "ACCEPTED"), _p("document", "UNKNOWN")], DeliverySummary.PENDING),
    ([_p("text", "ACCEPTED"), _p("document", "ACCEPTED", "DELIVERED")], DeliverySummary.COMPLETE),
    ([_p("text", "ACCEPTED"), _p("document", "FAILED", reason="META_131053")],
     DeliverySummary.PARTIAL),
    ([_p("text", "ACCEPTED"), _p("document", "ACCEPTED", "FAILED")], DeliverySummary.PARTIAL),
    ([_p("text", "FAILED", reason="META_100")], DeliverySummary.UNDELIVERED),
    ([_p("text", "EXPIRED", reason="WINDOW_CLOSED")], DeliverySummary.UNDELIVERED),
    ([_p("text", "CANCELLED", reason="OPTED_OUT")], DeliverySummary.UNDELIVERED),
    ([_p("text", "FAILED", reason="UNCERTAIN")], DeliverySummary.UNCERTAIN),
    ([_p("text", "ACCEPTED"), _p("document", "FAILED", reason="UNCERTAIN")],
     DeliverySummary.UNCERTAIN),
    ([_p("text", "FAILED", reason="UNCERTAIN", delivery="DELIVERED")], DeliverySummary.COMPLETE),
    # A correction is not part of the answer.
    ([_p("text", "ACCEPTED"), _p("document", "FAILED", reason="X"),
      _p("correction", "ACCEPTED")], DeliverySummary.PARTIAL),
])
def test_delivery_summary(parts, expected):
    assert derive_delivery_summary(parts) is expected


# ---------------------------------------------------------------------------
# Corrections text
# ---------------------------------------------------------------------------

def test_correction_text_en_af_and_folded():
    en = correction_text(["invoice_pdf"], "en")
    assert en == ("I couldn't send the invoice PDF just now. Reply *invoice* to try again, "
                  "or open it at classup.co.za/billing.")
    af = correction_text(["invoice_pdf"], "af-ZA")
    assert "faktuur-PDF" in af and "*invoice*" in af
    folded = correction_text(["report_pdf", "photo", "photo"], "en")
    assert "the report PDF and the photo" in folded and "*report*" in folded
    assert "the document" in correction_text(["something"], "zu")


def test_legacy_correction_reply():
    from app.services.whatsapp_menu_bot import TextReply

    reply = legacy_correction_reply("document", "en")
    assert isinstance(reply, TextReply) and "the document" in reply.body
    assert "die prent" in legacy_correction_reply("image", "af").body


# ---------------------------------------------------------------------------
# Gates
# ---------------------------------------------------------------------------

ALL = gates.GateState(True, True, True, True)


def test_gate_rules():
    stopped = gates.GateState(True, False, True, True)
    assert gates.send_block_reason(ALL, stopped, strict=False) == "OPTED_OUT"
    # Planned for an opted-out parent (STOP confirmation, resume hint): sent.
    assert gates.send_block_reason(stopped, stopped, strict=False) is None
    # Media always needs every gate now.
    assert gates.send_block_reason(stopped, stopped, strict=True) == "OPTED_OUT"
    unverified = gates.GateState(True, True, False, True)
    assert gates.send_block_reason(ALL, unverified, strict=False) == "NOT_VERIFIED"
    blocked = gates.GateState(True, True, True, False)
    assert gates.send_block_reason(ALL, blocked, strict=False) == "TENANT_BLOCKED"
    assert gates.send_block_reason(None, blocked, strict=False) == "TENANT_BLOCKED"
    assert gates.send_block_reason(ALL, None, strict=True) == "NO_RECIPIENT"
    assert gates.send_block_reason(None, None, strict=False) is None
    assert gates.GateState.from_json(ALL.as_json()) == ALL
    assert gates.GateState.from_json({"opted_in": True}) is None
