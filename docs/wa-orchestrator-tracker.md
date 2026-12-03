# WhatsApp Orchestrator: implementation tracker

Owner: team lead. Statuses: NOT_STARTED · IN_PROGRESS · BLOCKED · IN_REVIEW · COMPLETED (COMPLETED only after the team lead verifies).

| ID | Task | Agent | Depends on | Status | Files | Tests | Verification | Open issues |
|---|---|---|---|---|---|---|---|---|
| T0 | Baseline: full suite on 1823a65 (2299 passed, 169 deselected) | Lead | — | COMPLETED | — | full suite | 2299 passed | — |
| T1 | Contracts + ownership (docs/wa-orchestrator-contracts.md) | Lead | T0 | COMPLETED | docs | — | reviewed | — |
| T2 | Foundation: schema, migrations, contract code, config flags | Foundation | T1 | COMPLETED | 4 migrations 20261203_000101..104, 5 models, wa_bot contract code | test_wa_foundation.py (35) | lead: single head; up/down/up on local DB; commit_plan fence reviewed | ON DELETE SET NULL via raw DDL (documented) |
| T3 | WS-A inbound reliability + Phase 0 correlation/TTL | Reliability | T2 | COMPLETED | claims.py, inbound_dispatcher.py, inbound_steps.py, worker_runtime | test_wa_inbound_*.py | reviewed (A) + fixed (c8db41c); integrated | hide_parameters → T9 |
| T4 | WS-B outbound delivery + Phase 0 send classifier/correction | Delivery | T2 | COMPLETED | outbound/* , whatsapp_service.send_once | test_wa_outbound_*.py | reviewed (B) + fixed (52bcc89); integrated | unmatched-receipt backoff in memory (LOW); slow media render PRECALL_TIMEOUT (LOW) |
| T5 | WS-C pipeline, capabilities, facts, composer, LLM port | AI | T2 | COMPLETED | pipeline, guards, composer, cards, ai_adapter, engines, capabilities/* | test_wa_pipeline_*.py | reviewed (C) + fixed (9f020a2); integrated | STOP/START/LINK effects commit in-turn → T8 |
| T6 | WS-E knowledge | Knowledge | T2 | COMPLETED | branch wa-ws-e-knowledge | test_knowledge_*.py; scripts/eval_knowledge_search.py | eval 2026-12-03: en hit@3 0.943, af 0.889, cross-tenant 0 (pgvector not triggered) | **Phase 5 gate NOT met for no-answer precision read as correct declines / all declines: en 0.850, af 0.773 (target 0.9).** Read as recall (unanswerable questions declined) it passes: en 0.944, af 0.944. Lowering thresholds does not help: calibration already picks the rank/coverage pair with the best hit@3, and a wrong decline is an answerable question with no hit above threshold; the wrong declines are Afrikaans compounds and paraphrases, so closing the gap needs compound splitting / prefix matching for af or pgvector. Needs an owner decision: waive, or fund that work before the AI flag goes on for af schools. |
| T7 | Integration of T3–T6 | Integrator | T3–T6 | COMPLETED | merges 9380bd3..6c19f42 | test_wa_e2e_smoke.py (6) | integrator: 946 passed; lead re-run of all test_wa_*.py + test_knowledge_*.py: 461 passed, 0 failed (28m36s) | supersede now via pipeline.is_supersedable |
| T8 | WS-D conversation state | AI | T7 | NOT_STARTED | | | | |
| T9 | Security review + tests | Security | T7 | NOT_STARTED | | | | |
| T10 | QA: 20 scenarios, failure injection, load test | QA | T7 | NOT_STARTED | | | | |
| T11 | Defect resolution | owners | T9, T10 | NOT_STARTED | | | | |
| T12 | Docs: design (as built), CLAUDE.md, deploy, ops | Lead | T11 | NOT_STARTED | | | | |
| T13 | Final verification: full suite, migrations, load, report | Lead + QA | T12 | NOT_STARTED | | | | |

## Lead rulings (2026-12-03)
- Post-window apology: no new template. A part whose 24 h window closed ends EXPIRED and is reported in metrics; documented as a limitation (a new template needs Meta approval).
- Knowledge no-answer precision below 0.9 (en 0.850, af 0.773): ship behind the existing AI flag, documented limitation; compound splitting / pgvector is the next step.
- ai_tool_calls retention: kept for audit (no purge); new attempt/event/turn tables join the whatsapp_retention job (T9).
