"""Durable outbound delivery for the WhatsApp orchestrator (design §15).

Modules (import them directly; this package imports nothing so the plan
commit can load ``parts`` without the dispatcher):

- ``parts``       — ``insert_planned_parts`` (called by the fenced plan
                    commit) and the turn ``delivery_summary``;
- ``dispatcher``  — ``OutboundDispatcher``: part claims, send-time
                    re-checks, attempts before calls, outcome handling;
- ``attempts``    — attempt rows and the pure state-transition rules;
- ``receipts``    — ``ingest_status_payload``, ``process_unmatched``,
                    ``derive_delivery_status``;
- ``recipes``     — render documents/photos at send time, re-authorised;
- ``window``      — the 24-hour customer-service window;
- ``gates``       — send-time recipient checks (opt-in, verified, school);
- ``corrections`` — idempotent correction parts and the Phase 0
                    ``legacy_correction_reply``.

Part send states: PENDING → SENDING → ACCEPTED | RETRY_WAIT | UNKNOWN |
FAILED | CANCELLED | EXPIRED. Delivery status (from receipts) is a
separate column. Exactly-once is not claimed: a duplicate is possible only
after an ambiguous outcome with no receipt, at most once per part.
"""
