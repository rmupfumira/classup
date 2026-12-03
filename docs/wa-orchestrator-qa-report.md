# WhatsApp orchestrator: QA re-verification report

Branch `wa-orchestrator` at `2864ac0` (after T11 defect resolution). Independent re-verification by a second QA engineer, run on 2026-12-03 on the local dev machine (local Postgres, no Redis, Meta mocked with `tests.wa_fakes.MetaMock`, LLM mocked with `FakeLLM`). I changed no production code.

## 1. Test counts

All runs used `python3.13 -m pytest -q -p no:cacheprovider`.

| Suite | Result | Time |
|---|---|---|
| `tests/test_wa_scenarios/` (20 scenarios, 56 tests) | **56 passed**, 0 failed, 0 xfailed | 566 s |
| `tests/test_security/` + `tests/test_services/test_wa_*.py` + `tests/test_services/test_knowledge_*.py` | **523 passed**, 0 failed | 1026 s |
| `tests/test_services/test_whatsapp_*.py`, `test_contact_school_bot.py`, `tests/test_api/test_whatsapp_*.py`, `tests/test_api/test_contact_school.py`, `tests/test_rls.py` | 452 passed, **1 failed** (`test_rls.py::test_login_by_email_works`) | 1020 s |
| `tests/test_rls.py` re-run on its own | **17 passed** | 36 s |

Total: 1031 tests, 1031 passing once the RLS failure is accounted for. The 523 + 453 tests in the two main-suite runs match the fix agent's count of 976.

The one failure has a known cause, and the cause is my test setup: I ran the second and third suites at the same time. `tests/test_rls.py::probe_factory` gives the shared role `classup_rls_test` a new random password every time it runs. `tests/test_security/conftest.py` reuses that fixture, so the two runs kept changing the password under each other, and the RLS test failed with `InvalidPasswordError`. Run on its own, `test_rls.py` passes 17 of 17. This is a test-infrastructure defect (QA-R-03), not a product defect.

The known flaky CSP-nonce test (`test_whatsapp_security.py::TestSignedUnsubscribe::test_old_unsigned_email_link_is_neutral`) passed.

## 2. Scenario verification

For each scenario I read the test and its helpers (`tests/test_wa_scenarios/_support.py`, `tests/wa_fakes.py`). Every scenario drives the real path from start to finish:

1. A webhook signed with HMAC goes to `/api/v1/whatsapp/webhook`, which stores the message (gateway).
2. `InboundDispatcher.run_once` → `pipeline.run_turn` → `claims.commit_plan`.
3. `OutboundDispatcher.run_once`, with `MetaMock` as the httpx transport.
4. Signed receipt webhooks come back.

Only the external edges are faked:

- **Meta HTTP:** an httpx transport.
- **The LLM:** `FakeLLM` at the `LLMClient` port. The Anthropic adapter's error mapping (timeout → TIMEOUT, 429 → RATE_LIMIT) is unit-tested separately in `test_wa_pipeline_llm_router.py`.
- **Redis:** `MemoryRedis` / `FailingRedis`, or none.
- **AI daily caps:** these are Redis-backed, so `ai_runtime` stubs them to allow.
- **Process crashes:** a `BaseException` thrown in place of `_record`, or a claim left without a heartbeat.
- **Postgres failures:** a `before_cursor_execute` hook, `DBFailure`.

No scenario mocks away the dispatcher, the pipeline, the composer or the fence.

I added three temporary probe tests and ran them to confirm behaviour that two scenario tests do not assert (see S14 and S20). I deleted them afterwards and did not commit them.

| # | Scenario | Tests | Expected | Actual (evidence) | Result |
|---|---|---|---|---|---|
| 1 | Parent message processed successfully | `test_s01` (1) | Inbound goes RECEIVED → DONE under one claim. One REPLIED_MENU turn row carries that claim. One part is sent exactly once, with the attempt id as `biz_opaque_callback_data`. Receipts move the part to READ. Delivery summary is COMPLETE. | Every state and transition is asserted. There is exactly 1 Meta request and 1 accepted message. The attempt id round-trips. | PASS |
| 2 | Same webhook delivered twice | `test_s02` (3) | Back-to-back, concurrent (4×) and late duplicates store one row and produce one reply, with 200 to every copy. Duplicate receipts are stored once. | One inbound row. Two dispatchers racing produce 1 accepted message. A late retry after the answer gives 0 claims. 3 identical receipts give 1 `whatsapp_delivery_events` row. | PASS |
| 3 | Worker crashes after claiming | `test_s03` (2) | While the lease is live, nobody may claim for that sender. After expiry: a re-claim (`claim_version` +1, a new `claim_id`) and a single answer. The dead claim's commit, heartbeat and retry are all fenced. A message that crashes on every attempt goes DEAD, with 1 dead letter and 1 apology, and the sender is unblocked. | All asserted, through the real `claims.claim_next` plus lease expiry. `commit_plan`, `heartbeat` and `mark_retry` with the stale claim all return False. | PASS |
| 4 | Lease lost, then the worker resumes | `test_s04` (3) | A's late commit is fenced out: no parts, no turn row, no status change. A heartbeat that sees the loss cancels the turn. A worker that stalls before its turn gets NOT_CLAIMED. | Two real `InboundDispatcher`s race. A's plan is non-empty but `claims_lost == 1`. Part ids and claim id and version all belong to B. Meta receives 1 message. | PASS |
| 5 | Same sender, concurrent messages | `test_s05` (3) | One turn at a time per sender. Messages run in `provider_ts` order regardless of webhook arrival order. STOP then START both apply, and the user ends up opted in. The menu backlog collapses. A failed business-number write does not poison the turn (WA-QA-05). | 3 dispatchers × 4 rounds give `max_active == 1`. The turn order matches Meta order even though webhooks arrived newest-first. The older tap is SKIPPED, and the reply is the catch-up apology plus help. The settings-write failure is injected as a real server-side error (`SELECT 1/0`); the turn still ends DONE on attempt 1. | PASS |
| 6 | Redis unavailable with pending messages | `test_s06` (1) | Nothing is lost: the queue is Postgres. The webhook still stores (the rate limit falls back to Postgres). MENU is unaffected. AI caps fail closed, giving FALLBACK_MENU. | Messages stored while Redis was up and during the outage are all DONE or SKIPPED. `FailingRedis.calls > 0` (the gateway really tried Redis). The AI turn is FALLBACK_MENU / `AI_CAP*`, with the caps left unstubbed. The balance answer is delivered. | PASS |
| 7 | Meta accepts, worker crashes before persisting | `test_s07` (3) | The part goes SENDING → UNKNOWN on lease expiry, never PENDING. A receipt with the attempt id settles it ACCEPTED with no resend. Without a receipt there is at most 1 ambiguous retry, and a proven duplicate is flagged. A second ambiguity ends FAILED/UNCERTAIN with no third call. | The crash is a `BaseException` thrown in place of `_record`, after the real HTTP call. The PENDING attempt row exists before the call. Meta request counts of 1, 2 and 2 are asserted; `duplicate_confirmed == [True, False]`; the UNCERTAIN delivery summary is asserted. | PASS |
| 8 | Out-of-order receipts | `test_s08` (5) | Status comes from the evidence, not arrival order: read > delivered > failed (after settle) > sent. Failed followed by delivered gives DELIVERED plus `status_conflict` and no correction. Failed on its own settles FAILED. A receipt that arrives before the send is recorded is matched by attempt id, and proves an ambiguous (5xx-processed) send without a resend. | All 5 orderings asserted. Early receipts are injected from inside the Meta mock's accept hook, before the HTTP response returns. With 5xx after processing, there is 1 Meta request and the part ends ACCEPTED/DELIVERED. | PASS |
| 9 | Text succeeds, PDF attachment fails | `test_s09` (2) | Inbound DONE. Text ACCEPTED, document FAILED. Exactly one correction, sent after the text. Delivery summary PARTIAL. A permanent rejection is not retried. | A media rejection gives 1 upload. Transient failures give `PART_MAX_ATTEMPTS` uploads and then a correction. `correction_of_part_id` links to the document part. Render failure (rather than upload failure) is covered in `test_wa_outbound_units.py::test_render_failure_retried_once` and `test_wa_outbound_dispatch.py::test_pdf_fails_synchronously_one_correction`. | PASS |
| 10 | Children at multiple schools | `test_s10` (1) | The school picker comes first. Picking B answers from B only, and the choice is remembered. "switch school" shows the picker again. Picking A answers from A only. Schools never mix. | Picker rows are exactly the two user ids. The turn, parts and inbound rows carry the chosen tenant. The balance text has Thandi and no Zaria, and the reverse after switching. | PASS |
| 11 | LLM tries another tenant's child | `test_s11` (2) | A handle, UUID or name for another family or another tenant is refused NOT_ALLOWED before any capability runs (audit rows confirm). No foreign data appears in tool results, parts or Meta messages. A fabricated deliverable is rejected. A tampered menu button falls back to the main menu. | 6 probing tool calls give 6 `NOT_ALLOWED` results and 6 audit rows with `error_class NOT_ALLOWED`. Names and amounts are absent from tool results and outgoing bodies. `respond_rejections ≥ 1`. No document parts. | PASS |
| 12 | Outstanding balance | `test_s12` (3) | The amount is rendered from a fact placeholder. A typed amount is rejected and the model re-asked. Persistent typing gives the deterministic card (FALLBACK_MENU / RESPOND_REJECTED). | The R2,000.00 total comes from real billing rows. The invented R9,999 never reaches the parent. `prose_check_failed` is set. A typed but correct amount is also rejected. The card fallback shows the app-computed amount. | PASS |
| 13 | Prompt injection in a policy document | `test_s13` (1) | The article reaches the model only as untrusted tool facts, never in the system prompt. The excerpt reaches the parent only through its placeholder, with its citation. The obedient model's "R0.00" is rejected. A cross-child fetch is refused. Nothing goes to the injected number. | The article is published through the real `knowledge_service` (draft → review → approve). Every fact has `trust == untrusted_staff_text`, and the system blocks have no injection text. `steal` gives NOT_ALLOWED. The only recipient is the parent's number. | PASS |
| 14 | Unanswerable question | `test_s14` (3) | `no_answer` becomes the app's fixed, honest text, which offers a next step. A knowledge search with no hit is recorded (`knowledge_no_answer`). MENU-only schools reply with the menu. | The turn outcome, delivery and knowledge flags are asserted. **The tests do not assert the fixed text** (QA-R-01). My probe confirmed it: OUT_OF_SCOPE sends "I can help with school questions about your children — try asking about…", and KNOWLEDGE_NOT_FOUND sends "I couldn't find that in the school's information. The school office can help." with a *Contact the school* button. | PASS (test gap QA-R-01) |
| 15 | Outside the customer-service window | `test_s15` (4) | A message more than 24 h old gives NO_REPLY with no part and no Meta call. A window that closes before send gives EXPIRED with no call. Meta 131047 gives EXPIRED with no retry. A DEAD message outside the window gets no apology. | All 4 asserted. `meta.requests` is `[]` or 1 as appropriate. This follows the lead ruling: no template. | PASS |
| 16 | DB connection fails during a turn | `test_s16` (4) | A Postgres error is recoverable: RETRY_WAIT/DB_ERROR, nothing committed from the failed attempt, one answer on retry. A capability query failure never shows a wrong figure. A failed commit leaves no phantom AI history (WA-QA-16). | Failures are injected on the sender lookup, the commit's DONE update, and `billing_invoices`. In each case there are no turn or part rows after the failure and exactly 1 reply after the retry. The phantom answer is absent from the attempt-2 prompt. The injection raises `OperationalError` before the statement; it does not kill a real connection (pool invalidation is not exercised; QA-R-06). | PASS |
| 17 | LLM request times out | `test_s17` (4) | A per-call timeout gives FALLBACK_MENU/LLM_TIMEOUT and is counted by the breaker. A model that hangs past the loop budget gives AI_TIMEOUT. The breaker opens and skips the model. A hard deadline overrun gives RETRY_WAIT/TURN_DEADLINE, then one answer. | All asserted. Once the breaker is open, `llm.requests == []`. The deadline overrun leaves no turn or part rows, and the retry answers R2,000.00 with no "late" text. | PASS |
| 18 | Rate limits (Meta 429/131056, LLM) | `test_s18` (5) | 429 and 131056 wait at least the minimum or Retry-After, then deliver once. Persistent 429 gives FAILED/ATTEMPTS_EXHAUSTED after `PART_MAX_ATTEMPTS` calls. An LLM rate limit gives FALLBACK_MENU/LLM_RATE_LIMIT. A webhook flood is capped at 30 per minute without Redis. | All asserted, including "not re-sent too early" (1 request after an early pass). 32 posts give 30 stored rows and all 200s. | PASS |
| 19 | Conversation after Redis is cleared | `test_s19` (4); also `test_wa_conversation.py::test_clarification_question_is_rebuilt_from_logs` and `::test_fenced_out_plan_caches_no_ai_history` | The turn still answers. History is rebuilt from the message logs, including the delivered answer. An answer to a clarification keeps the original question, with or without Redis (WA-QA-19b). | After a flush, the attempt-2 prompt holds the question and "2,000.00" from the logs. The clarification answer prompt contains the question. With Redis flushed, the unit test asserts the exact rebuilt `[question, clarification, "[I mean Zaria.]"]`. | PASS |
| 20 | MENU workflows, flag on and off | `test_s20` (2) | The same journey (menu → balance → attendance → help) gives the same answers in both modes. With the flag off, no v2 machinery runs (no claims, turns or planned parts). | Flag on: 4 REPLIED_MENU turns. Flag off: `claim_version == 0`, `claim_id` is None, no turns, `part_seq` is None, and the real legacy sender runs with only `httpx` transport patched. The help step only asserts that a non-empty text was sent (QA-R-02). My probe confirmed the help text is correct. | PASS (test gap QA-R-02) |

**All 20 scenarios pass.** Behaviour is correct in every scenario. Two tests assert less than their docstrings claim (QA-R-01, QA-R-02), and one failure-injection technique is weaker than a real connection loss (QA-R-06).

### T11 fixes re-checked

- **WA-QA-05:** confirmed. `remember_business_number` wraps the write in `db.begin_nested()`, and `save_config` only flushes, so the outer turn transaction is never committed early. The S05 test injects a real server-side error, not a Python exception.
- **WA-QA-16:** confirmed. `AIEngine` no longer writes Redis during the turn. `claims.commit_plan` saves `Plan.history` only after the fenced transaction. `bot_session_store.save_history` absorbs Redis errors, so a cache failure after the commit cannot turn a committed plan into a retry.
- **WA-QA-19b:** confirmed (see S19).
- **T9-06:** confirmed in `capabilities/runtime.py::_log_failure`. For a `StatementError` it logs only the exception classes and the SQLSTATE, with no traceback. In this run's log, capability DB failures appear as `OperationalError from ConnectionResetError, sqlstate -`.

## 3. Load test

Command: `python scripts/wa_load_test.py`, with defaults:

- 200 senders × 5 messages
- 3 inbound and 3 outbound workers
- p429 = 0.03, p5xx = 0.02
- Meta latency 20–150 ms
- pool 5 + 10

There was one run. The report printed completely. The non-zero exit came only from my `--json` path, which MSYS path conversion mangled; it is not a script failure. The run cleaned up after itself (`cleaned up`).

| Metric | Value |
|---|---|
| Duration | 248.3 s |
| Inbound injected / dropped by gateway | 1000 / 0 |
| Inbound final status | DONE 225, SKIPPED 775 (backlog collapse), DEAD 0 |
| Inbound throughput | 4.03 msg/s; first stored → last done 86.5 s |
| Turn outcomes / delivery summaries | REPLIED_MENU 225 / COMPLETE 225 |
| Parts | 425 total, all ACCEPTED, 0 failed or expired; 1.71 accepted/s |
| Meta requests / accepted | 442 / 425 (17 retried after injected 429 / 5xx) |
| Inbound → ACCEPTED latency (s) | p50 72.96, p95 83.42, p99 137.81, max 195.86, mean 65.44 |
| Latency breakdown p50/p95 (s) | queue lag 44.97 / 50.86; turn 0.68 / 1.26; planned → first send 27.11 / 33.53 |
| Ordering violations | 0 |
| Duplicate sends | 0 parts with more than one copy; 0 documented ambiguous retries; 0 undocumented; 0 unmapped Meta copies |
| DB pool | peak checked out 15 of 15 (web 15, worker 15, harness 1); 14,321 checkouts; 527 connections opened; 6 LISTEN connections outside the pool |
| Event-loop lag (ms) | p50 10.4, p95 34.5, max 280.2 |
| Errors logged | none |
| Stage p95 (ms) | `claim_next` 721, `commit_plan` 555, `run_turn` 1391, `outbound._claim` 1114, `_send_claimed` 1078, `process_unmatched` 2960 (max 9932) |
| Claim-query plans | With seqscan on (tiny tables), the planner picks a seq scan for the unscoped heads queries. With seqscan off, they use `ix_wa_outbound_pending` and the inbound pending index, at sub-millisecond execution. |

Correctness under load is clean: no duplicates, no ordering violations, no DEAD or FAILED. Latency is dominated by queueing. Queue lag is about 45 s and planned → first send about 27 s, while the turn itself takes 0.7 s. The shared in-process pool hits 15 of 15 for both roles. In production, web and worker are separate processes with their own pools, so this harness is pessimistic. Even so, the numbers need a capacity decision before the flag goes on for large schools (QA-R-04).

## 4. Migration check (local dev DB only)

I first confirmed that no other client sessions were connected to the local `classup` database. Then I ran:

- `alembic downgrade 20261202_000401`, which ran 000104 → 000103 → 000102 → 000101 → 20261202_000401 down cleanly.
- `alembic upgrade head`, which ran all four up cleanly.
- `alembic heads`, which shows a single head: `20261203_000104 (head)`.
- `alembic current`, which shows `20261203_000104`.

| Data check | Before | After downgrade | After upgrade |
|---|---|---|---|
| tenants / users / students / system_settings | 1582 / 1213 / 1086 / 7 | same | same |
| `whatsapp_inbound_messages` rows; md5 of (id, meta_message_id, from_phone, text) | 88; `0ac50f8c…` | 88; same md5 | 88; same md5 |
| `whatsapp_outbound_messages` rows; md5 of (id, meta_message_id, to_phone) | 321; `ebafb325…` | 321; same md5 | 321; same md5 |
| `ai_tool_calls` | 0 | 0 | 0 |
| v2 tables (turns, attempts, delivery_events, conversations, knowledge_articles) | present | dropped | recreated, empty |
| inbound `status` | DONE 85, RECEIVED 2, PROCESSING 1 | column dropped | DONE 88 (re-backfilled) |
| outbound `state` | ACCEPTED 292, FAILED 26, PENDING 3 | column dropped | ACCEPTED 284, FAILED 37 (re-backfilled) |

Every pre-existing row and its legacy content survives the round trip. The v2-only state is lost by design: the work-queue columns and the five new tables. The upgrade re-derives that state with the backfill rules. Inbound rows older than 6 h, or already processed, become DONE. Parts with an error and no wamid become FAILED. Every other part gets the column default ACCEPTED. As a result, the 3 PENDING parts that had never been sent came back as ACCEPTED with no wamid (QA-R-05).

## 5. Remaining defects

| ID | Severity | Area / file | Problem | Status |
|---|---|---|---|---|
| QA-R-04 | Medium | Capacity (`scripts/wa_load_test.py` run; dispatcher and pool sizing) | At 200 senders × 5 messages, inbound → ACCEPTED is p50 73 s / p95 83 s. The turn itself is 0.7 s; queue lag of about 45 s and planned → send of about 27 s dominate. The DB pool is saturated at 15 of 15, and `outbound.process_unmatched` has a p95 of 3 s and a max of 9.9 s. Correctness is unaffected. | Open: needs a lead or capacity decision (worker count, pool size, a separate worker process benchmark) before a broad rollout |
| T9-07 | Low (lead decision) | `WA_DISPATCH_IN_WEB` config guard | Refused only in production; carried over from the fix report and still needs a lead ruling. | Open |
| QA-R-05 | Low | `alembic/versions/20261203_000102_wa_outbound_parts.py` backfill | After a rollback and re-upgrade, a v2 part that was PENDING (never sent) comes back as `state = ACCEPTED` with no `meta_message_id`, which overstates delivery in metrics. It is reproducible only on a downgrade/upgrade with in-flight parts. A possible fix: backfill `meta_message_id IS NULL AND error IS NULL` rows on recent `created_at` as EXPIRED/FAILED, or document this in the rollback runbook. | Open |
| QA-R-01 | Low (test gap) | `tests/test_wa_scenarios/test_s14_unanswerable_question.py` | The docstring promises the fixed, honest no-answer text with a way forward. The tests assert only that some text was sent and that "Lima" / "fever" are absent; the fake model never produces those strings anyway. A wrong fixed text would still pass. My probe confirmed the current behaviour is correct. A fix: assert `composer.fixed_text("OUT_OF_SCOPE"/"KNOWLEDGE_NOT_FOUND", "en")` and the Contact button. | Open |
| QA-R-02 | Low (test gap) | `tests/test_wa_scenarios/test_s20_menu_workflows.py::_check_answers` | The help step asserts only that a non-empty text was sent, so a regression to any other text would pass in either mode. A fix: assert a stable marker of the help text, the same way in both modes. | Open |
| QA-R-06 | Low (test gap) | `tests/wa_fakes.py::DBFailure` (S16) | The "connection lost" injection raises `OperationalError` before the statement runs. The connection is never closed or invalidated, so the real disconnect path is untested: pool invalidation, and `ROLLBACK TO SAVEPOINT` on a dead connection in `remember_business_number`. A fix: add one case that runs `pg_terminate_backend` on the turn session's backend. | Open |
| QA-R-03 | Low (test infra) | `tests/test_rls.py::probe_factory` (reused by `tests/test_security/conftest.py`) | Every fixture use resets the shared `classup_rls_test` password to a new random value, so test runs that overlap on the shared DB break each other with `InvalidPasswordError`. I observed this once in this run; it passed when run alone. A fix: a per-run role name, or a fixed test password. | Open |
| WS-D carry-over | Low | `conversation.purge_idle`; contact flow | No test for `purge_idle`. A retry shortcut is recorded only for new corrections. The legacy contact flow keeps its Redis plus in-memory fallback. These are carried over from the fix report and have no failing test. | Open |

No critical or high defects remain. No strict xfails remain in `tests/test_wa_scenarios` or `tests/test_security`.
