# WhatsApp orchestrator: testing

How to run the orchestrator's tests, scenarios, security tests, load test and knowledge evaluation. Design (as built): `docs/whatsapp-ai-orchestrator-design.md`. Latest results: `docs/wa-orchestrator-qa-report.md`.

## 1. Running tests

From the repo root (Windows, Git Bash):

```bash
MSYS_NO_PATHCONV=1 "$LOCALAPPDATA/Microsoft/WindowsApps/python3.13.exe" -m pytest -q -p no:cacheprovider <files>
```

- Prefix `MSYS_NO_PATHCONV=1` in Git Bash so paths and `--json` arguments are not rewritten.
- Never add `-p no:logging` (several tests assert on log records with `caplog`).
- A worktree has no `.env`: copy it from the main checkout and never commit it.
- Don't `pip install -r requirements.txt`; the environment already has the pinned packages (`pypdf==6.8.0` was the one addition).
- No test calls live WhatsApp or a live LLM: Meta is an `httpx.MockTransport`, the model is a fake on the LLM port.
- The full suite takes about 1 h 45 min. For orchestrator work run the targeted suites below.

## 2. Suites

| Suite | Files | What it covers |
|---|---|---|
| Foundation | `tests/test_services/test_wa_foundation.py` | Single migration head, new columns and defaults, backfill rules (on a scratch table), composite FKs, RLS, contract types' immutability, config check |
| Inbound | `tests/test_services/test_wa_inbound_claims.py`, `test_wa_inbound_dispatcher.py`, `test_wa_inbound_gateway.py`, `test_wa_inbound_runtime.py` (helpers `_wa_inbound_support.py`) | Head-of-line claims, fencing, heartbeat, retry / DEAD / requeue, backlog rules, gateway with the flag on, worker supervisor and arq restarts |
| Outbound | `tests/test_services/test_wa_outbound_dispatch.py`, `test_wa_outbound_units.py` | Part claims, send classification, UNKNOWN reconciliation, receipts and status derivation, corrections, window and gates, recipes |
| Pipeline / AI | `tests/test_services/test_wa_pipeline_turns.py`, `test_wa_pipeline_llm_router.py`, `test_wa_capabilities_contract.py`, `test_wa_capabilities_parity.py`, `test_wa_composer_rules.py` (helpers `wa_c_support.py`) | Turns, router, LLM adapter error mapping and breaker, every capability's contract (foreign child, timeout, dependency error, audit), MENU/portal parity, composer rules |
| Conversation | `tests/test_services/test_wa_conversation.py` | Durable state, optimistic versions, history rebuild, fenced-out history |
| Business number | `tests/test_services/test_wa_business_number.py` | `remember_business_number` savepoint (WA-QA-05) |
| Knowledge | `tests/test_services/test_knowledge_service.py`, `test_knowledge_api.py`, `test_knowledge_capability.py`, `test_knowledge_eval_fixture.py` | Lifecycle, approval, staleness, search thresholds, API, capability, fixture integrity |
| End-to-end smoke | `tests/test_services/test_wa_e2e_smoke.py` | Signed webhook → dispatcher → real pipeline (MENU, AI with fake LLM, invoice recipe, knowledge) → outbound against a Meta mock → signed receipts → DELIVERED parts, COMPLETE turn |
| Scenarios | `tests/test_wa_scenarios/test_s01…s20_*.py` | Section 3 |
| Security | `tests/test_security/test_wa_*.py` | Section 4 |
| Existing WhatsApp (flag off must stay green) | `tests/test_services/test_whatsapp_*.py`, `tests/test_services/test_contact_school_bot.py`, `tests/test_api/test_whatsapp_*.py`, `tests/test_api/test_contact_school.py`, `tests/test_rls.py` | Legacy behaviour, RLS policies and the bypass allow-list |

Typical runs:

```bash
PY="$LOCALAPPDATA/Microsoft/WindowsApps/python3.13.exe"
# orchestrator unit + integration (~17 min with security)
MSYS_NO_PATHCONV=1 "$PY" -m pytest -q -p no:cacheprovider tests/test_services/test_wa_*.py tests/test_services/test_knowledge_*.py
# scenarios (~10 min)
MSYS_NO_PATHCONV=1 "$PY" -m pytest -q -p no:cacheprovider tests/test_wa_scenarios
# security
MSYS_NO_PATHCONV=1 "$PY" -m pytest -q -p no:cacheprovider tests/test_security
# legacy WhatsApp suites + RLS (~17 min) — do not run at the same time as tests/test_security (QA-R-03)
MSYS_NO_PATHCONV=1 "$PY" -m pytest -q -p no:cacheprovider tests/test_services/test_whatsapp_*.py \
  tests/test_services/test_contact_school_bot.py tests/test_api/test_whatsapp_*.py \
  tests/test_api/test_contact_school.py tests/test_rls.py
```

Last verified counts (QA re-verification on `2864ac0`): scenarios 56 passed; security + `test_wa_*` + `test_knowledge_*` 523 passed; legacy suites + RLS 453 (one failure from a concurrent run, see 6).

## 3. Scenarios (`tests/test_wa_scenarios`)

Each scenario drives the real path: a signed webhook to `/api/v1/whatsapp/webhook` → `InboundDispatcher.run_once` → `pipeline.run_turn` → `claims.commit_plan` → `OutboundDispatcher.run_once` against `MetaMock` → signed receipt webhooks. Only the edges are faked (`tests/wa_fakes.py`):

- `MetaMock` (httpx transport): accept, 429, 131056, 131047, 5xx, timeouts before / after the send, media failures, early receipts from inside the accept hook (`Act`, `rejected`, `slow`).
- `FakeLLM` on the `LLMClient` port (`tool_use`, `respond`, `llm_timeout`, `llm_rate_limited`).
- `MemoryRedis`, `FailingRedis` (`use_redis`), or none.
- `DBFailure`: a `before_cursor_execute` hook raising `OperationalError` on a matching statement.
- `new_phone()`: a unique random phone per test.

Fixtures (`_support.py`): `world` (seeded school, parents, children, invoices), `v2` (flag on), `ai_runtime` (AI caps stubbed to allow).

| # | File | Scenario |
|---|---|---|
| S01 | `test_s01_happy_path.py` | Message processed: RECEIVED → DONE, one part sent once with the attempt id, READ, COMPLETE |
| S02 | `test_s02_duplicate_webhook.py` | Same webhook twice, 4× concurrently and late: one row, one reply |
| S03 | `test_s03_worker_crash_after_claim.py` | Crash after claim: re-claim after lease, stale writes fenced, DEAD + apology after repeated crashes |
| S04 | `test_s04_lease_lost_resume.py` | Lease lost then resumed: late commit fenced, heartbeat cancels, stalled worker NOT_CLAIMED |
| S05 | `test_s05_same_sender_concurrency.py` | One turn per sender, `provider_ts` order, STOP/START, backlog collapse, business-number write failure |
| S06 | `test_s06_redis_outage.py` | Redis down with pending work: nothing lost, Postgres rate limit, AI caps fail closed |
| S07 | `test_s07_crash_after_meta_accept.py` | Meta accepted, worker crashed: UNKNOWN → settled by receipt, one ambiguous retry, UNCERTAIN |
| S08 | `test_s08_out_of_order_receipts.py` | Five receipt orderings, failed-then-delivered conflict, receipt before the send is recorded |
| S09 | `test_s09_pdf_fails_after_text.py` | Text accepted, PDF fails: one correction, PARTIAL |
| S10 | `test_s10_multi_school_parent.py` | Children at two schools: picker, no mixing |
| S11 | `test_s11_foreign_child_access.py` | LLM probes another family / tenant: NOT_ALLOWED, nothing leaks |
| S12 | `test_s12_outstanding_balance.py` | Balance from a fact; invented amount rejected; card fallback |
| S13 | `test_s13_prompt_injection_policy.py` | Injection inside a published knowledge article |
| S14 | `test_s14_unanswerable_question.py` | No-answer path (fixed text not asserted yet: QA-R-01) |
| S15 | `test_s15_outside_service_window.py` | Outside the 24 h window: NO_REPLY, EXPIRED, 131047, no apology |
| S16 | `test_s16_db_failure_during_turn.py` | Postgres failures mid-turn: RETRY_WAIT, nothing committed, one answer (no real backend kill yet: QA-R-06) |
| S17 | `test_s17_llm_timeout.py` | LLM timeouts, loop budget, breaker, turn deadline |
| S18 | `test_s18_rate_limits.py` | Meta 429 / 131056, persistent 429, LLM rate limit, webhook flood capped at 30/min |
| S19 | `test_s19_redis_cleared_conversation.py` | History rebuilt from logs after a Redis flush, clarification kept |
| S20 | `test_s20_menu_workflows.py` | Same MENU journey with the flag on and off (help text only checked non-empty: QA-R-02) |

## 4. Security tests (`tests/test_security`)

| File | Covers |
|---|---|
| `test_wa_child_access.py` | Cross-tenant and cross-family child access, MENU and AI |
| `test_wa_injection_and_render.py` | Prompt injection via knowledge and announcements (untrusted, sanitised, capped facts), the renderer and prose check (digits, currency, amounts / dates in words) |
| `test_wa_receipts.py` | Receipts whose attempt id contradicts recipient or wamid; forged receipts |
| `test_wa_logs_and_retention.py` | No phones / text / amounts in logs; retention of attempts, events, turns |
| `test_wa_knowledge_access.py` | Knowledge API and pages: SCHOOL_ADMIN of the owning school only (teacher / parent 403, other school 404, not found by search), non-PDF uploads refused |
| `test_wa_rls_policies.py` | RLS policies on the new tables, run as the restricted role |

`conftest.py` reuses `tests/test_rls.py::probe_factory`, which resets the shared `classup_rls_test` role's password on each use: **don't run `tests/test_security` and `tests/test_rls.py` at the same time** (QA-R-03).

## 5. Load test (`scripts/wa_load_test.py`)

Runs in one process against the **local** database (refuses unless `APP_ENV` is development / test and the host is local), with Meta mocked and no Redis. Seeds a throw-away school, injects messages through the real gateway function, runs N inbound and N outbound dispatchers scoped to its phones, feeds receipts back, and deletes everything afterwards (also on failure or Ctrl+C).

```bash
MSYS_NO_PATHCONV=1 "$PY" scripts/wa_load_test.py --senders 200 --messages 5 \
  --inbound-workers 3 --outbound-workers 3 --p429 0.03 --p5xx 0.02 --latency 0.02,0.15 \
  [--spread 20] [--max-seconds 420] [--seed 7] [--pool-size N --max-overflow M] [--json out.json]
```

Reports throughput, inbound → ACCEPTED latency (p50/p95/p99), the latency breakdown (queue lag, turn, planned → send), ordering violations, duplicates (documented ambiguous retries vs undocumented), DEAD / FAILED counts, peak DB connections per role, event-loop lag, stage timings and `EXPLAIN` plans of the claim queries (with seq scans disabled too). Last run: correct (0 duplicates, 0 ordering violations, 0 DEAD) but p95 83 s with a saturated pool (QA-R-04). Pass `--json` a Windows-style path or keep `MSYS_NO_PATHCONV=1`, or the path is mangled.

## 6. Knowledge evaluation (`scripts/eval_knowledge_search.py`)

Seeds two throw-away schools from `tests/fixtures/knowledge_eval.json` (English and Afrikaans articles and questions: answerable, paraphrased, misspelt, cross-language, unanswerable), then reports per language and configuration: hit@3, answer precision, no-answer precision, no-answer recall, cross-tenant hits (must be 0), with a calibrated threshold grid and a 2-fold cross-validated hit@3. Phase 2 runs the real `knowledge_service.search` with `SEARCH_CONFIGS` (or the phase 1 winners with `--use-best`). Schools are deleted afterwards.

```bash
MSYS_NO_PATHCONV=1 "$PY" scripts/eval_knowledge_search.py [--fixture PATH] [--json OUT] [--use-best]
```

Run it after changing `SEARCH_CONFIGS`, the stop list or the fixture, and record the numbers in the `SEARCH_CONFIGS` comment and the tracker. Last result (2026-12-03): en hit@3 0.943, af 0.889, cross-tenant 0; no-answer precision en 0.850, af 0.773 (below the 0.9 target, accepted by lead ruling).

## 7. Shared-database rules

The local Postgres from `.env` is shared by every agent and run at the same time. Therefore:

- **Unique random phones** per test (`tests.wa_fakes.new_phone()`, or `"27" + 9 random digits`) and unique tenants (the existing fixtures).
- **Always scope** claims and dispatch: `claims.claim_next(only_phones=[...])`, `InboundDispatcher(only_phones=...)` / `run_once(only_phones=...)`, `OutboundDispatcher.run_once(only_phones=...)`, `receipts.process_unmatched(only_phones=...)`. Never run an unscoped `claim_next`, `run_forever` or `run_once()` in a test: it would claim or send other runs' rows.
- **Clean up** what you create (inbound, outbound parts, attempts, events, turns, conversations, knowledge articles) by phone or id in teardown.
- Don't use `listen=True` dispatchers in tests unless the test needs LISTEN; use `run_once`.
- Migrations: don't run `alembic downgrade` on the shared database while others are testing (QA did it only after checking no other sessions were connected).

## 8. Known flaky / infra issues

- `tests/test_api/test_whatsapp_security.py::TestSignedUnsubscribe::test_old_unsigned_email_link_is_neutral` — CSP nonce comparison; pre-existing and flaky. Note it if it fails.
- `tests/test_rls.py::test_login_by_email_works` with `InvalidPasswordError` — two runs reusing `probe_factory` at once (QA-R-03). Re-run alone.

## 9. Open test gaps

QA-R-01 (S14 should assert `composer.fixed_text(reason, "en")` and the `menu:contact` button), QA-R-02 (S20 help-text marker in both modes), QA-R-06 (a `pg_terminate_backend` case on the turn session's backend), QA-R-03 (per-run RLS probe role or fixed password), and no test for `conversation.purge_idle` (WS-D carry-over).
