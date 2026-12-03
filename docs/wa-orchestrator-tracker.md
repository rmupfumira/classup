# WhatsApp Orchestrator: implementation tracker

Owner: team lead. Statuses: NOT_STARTED · IN_PROGRESS · BLOCKED · IN_REVIEW · COMPLETED (COMPLETED only after the team lead verifies).

| ID | Task | Agent | Depends on | Status | Files | Tests | Verification | Open issues |
|---|---|---|---|---|---|---|---|---|
| T0 | Baseline: full suite on 1823a65 (2299 passed, 169 deselected) | Lead | — | COMPLETED | — | full suite | 2299 passed | — |
| T1 | Contracts + ownership (docs/wa-orchestrator-contracts.md) | Lead | T0 | COMPLETED | docs | — | reviewed | — |
| T2 | Foundation: schema, migrations, contract code, config flags | Foundation | T1 | NOT_STARTED | | | | |
| T3 | WS-A inbound reliability + Phase 0 correlation/TTL | Reliability | T2 | NOT_STARTED | | | | |
| T4 | WS-B outbound delivery + Phase 0 send classifier/correction | Delivery | T2 | NOT_STARTED | | | | |
| T5 | WS-C pipeline, capabilities, facts, composer, LLM port | AI | T2 | NOT_STARTED | | | | |
| T6 | WS-E knowledge | Knowledge | T2 | NOT_STARTED | | | | |
| T7 | Integration of T3–T6 | Lead/Integrator | T3–T6 | NOT_STARTED | | | | |
| T8 | WS-D conversation state | AI | T7 | NOT_STARTED | | | | |
| T9 | Security review + tests | Security | T7 | NOT_STARTED | | | | |
| T10 | QA: 20 scenarios, failure injection, load test | QA | T7 | NOT_STARTED | | | | |
| T11 | Defect resolution | owners | T9, T10 | NOT_STARTED | | | | |
| T12 | Docs: design (as built), CLAUDE.md, deploy, ops | Lead | T11 | NOT_STARTED | | | | |
| T13 | Final verification: full suite, migrations, load, report | Lead + QA | T12 | NOT_STARTED | | | | |
