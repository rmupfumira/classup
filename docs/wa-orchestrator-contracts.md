# WhatsApp Orchestrator: implementation contracts (team lead)

Binding for every workstream. Design rationale: `docs/whatsapp-ai-orchestrator-design.md` (revision 2; section numbers below refer to it). If a contract here is wrong or blocks you, **stop and report a contract change request** in your result. Do not silently diverge.

Branch: `wa-orchestrator` (from `attendance-sync` @ `1823a65`). Commits: imperative subject, no AI or Claude attribution lines. Never push.

## 0. Global rules

- **Feature flag `WA_PIPELINE_V2`** (`settings.wa_pipeline_v2`, default `False`).
  - Off: the current pipeline runs exactly as today, and every existing test must pass unchanged.
  - On: the new pipeline runs (gateway → Postgres queue → dispatchers).
- **No new Alembic migrations** outside the Foundation task. The Foundation migration chain is the schema contract. A workstream that needs a schema change must report it; it must not add a migration (parallel migrations create multiple heads).
- **Python for tests:** `"$LOCALAPPDATA/Microsoft/WindowsApps/python3.13.exe" -m pytest -q -p no:cacheprovider <files>`. In Git Bash, prefix with `MSYS_NO_PATHCONV=1`.
  - Never `pip install -r requirements.txt`.
  - A single pinned `pip install <pkg>==<ver>` is allowed only where this contract says so.
  - Never pipe a heredoc into `python -`.
- **The test DB is shared** (the local Postgres from `.env`). Every agent runs tests against it concurrently. Therefore:
  - Use unique tenants (the existing fixtures) and **unique random phone numbers** per test (e.g. `"27" + 9 random digits`).
  - Claim and dispatch functions take an optional `only_phones: Sequence[str] | None`. Tests **must** pass it. Never run an unscoped claim loop in a test.
  - Clean up the platform rows you create (inbound, outbound, attempts, events, turns) by phone or id in teardown.
- **Worktrees:** an isolated worktree has no `.env`. Copy it from `C:/Dev/ClassUpV2/.claude/worktrees/merge-r5/.env`. Never commit `.env`.
- **Never commit:** `.env`, `app/static/css/tailwind.css`, `PLAN.md`, `=3.1.0`, `*.stackdump`, `scripts/check_super_admin.py`, `scripts/reset_super_admin_pw.py`, `scripts/setup_combined_tenant.py`.
- **Code style:**
  - Follow the existing code: async SQLAlchemy 2.0, type hints, `logger = logging.getLogger(__name__)`, `mask_phone` for phones.
  - No message text, amounts or child names in logs.
  - No TODO stubs for required functionality. No production mocks.
- **RLS:**
  - Platform-level work (inbound log, sender matching, outbound parts, attempts, events, turns) runs under `rls_bypass("<reason>")`.
  - All bot or capability work runs under `without_bypass()` + `tenant_scope(tenant_id)` (see `app/utils/rls.py`).
- **Tool use:** use the Read, Edit and Write tools for code.

## 1. Schema (Foundation owns; all in one migration chain `20261203_*`)

**`whatsapp_inbound_messages`:** add these columns.
- `status` varchar(12) NOT NULL server_default `'RECEIVED'`
- `claim_version` bigint NOT NULL default 0
- `claim_id` uuid
- `claimed_at` timestamptz
- `lease_until` timestamptz
- `attempts` smallint NOT NULL default 0
- `next_attempt_at` timestamptz
- `last_error_class` varchar(32)
- `provider_ts` timestamptz

Partial indexes:
- `ix_wa_inbound_pending_sender (from_phone, provider_ts, created_at, id) WHERE status IN ('RECEIVED','PROCESSING','RETRY_WAIT')`
- `ix_wa_inbound_pending_age (created_at) WHERE status IN (...)`

Backfill:
- `processed_at IS NOT NULL` → `SKIPPED` if `auto_reply_error = 'superseded by a newer message'`, else `DONE`.
- `processed_at IS NULL AND created_at < now() - 6h` → `DONE`, with `last_error_class='STALE'` and `processed_at=now()`.
- Otherwise `RECEIVED`.
- `provider_ts` comes from `raw_payload` (the message `timestamp`, epoch seconds) where parseable, else `created_at`.

**`whatsapp_outbound_messages`** (the part table): add these columns.
- `state` varchar(12) NOT NULL server_default `'ACCEPTED'`. Backfill `FAILED` where `error IS NOT NULL AND meta_message_id IS NULL`.
- `delivery_status` varchar(10) NOT NULL default `'NONE'`
- `status_conflict` bool NOT NULL default false
- `part_seq` smallint
- `kind` varchar(24)
- `dedupe_key` varchar(160)
- `payload` jsonb
- `duplicate_tolerant` bool NOT NULL default true
- `deliver_before` timestamptz
- `planned_claim_version` bigint
- `claim_id` uuid
- `lease_until` timestamptz
- `attempts` smallint NOT NULL default 0
- `next_attempt_at` timestamptz
- `reconcile_until` timestamptz
- `failure_reason` varchar(40)
- `correction_of_part_id` uuid FK self SET NULL
- `updated_at` timestamptz

Indexes:
- unique partial `uq_wa_outbound_dedupe (dedupe_key) WHERE dedupe_key IS NOT NULL`
- `ix_wa_outbound_meta_id (meta_message_id)`
- `ix_wa_outbound_pending (to_phone, created_at, part_seq) WHERE state IN ('PENDING','SENDING','RETRY_WAIT','UNKNOWN')`

**New `whatsapp_outbound_attempts`:**
- `id` uuid PK
- `part_id` FK outbound CASCADE
- `attempt_no` smallint
- `attempt_id` uuid UNIQUE NOT NULL (sent as `biz_opaque_callback_data`)
- `started_at`, `finished_at`
- `outcome` varchar(12): `PENDING | ACCEPTED | NOT_SENT | REJECTED | AMBIGUOUS`
- `http_status` int, `error_code` int, `error_class` varchar(32)
- `meta_message_id` varchar(128), indexed
- `media_id` varchar(128)
- `duplicate_confirmed` bool default false

**New `whatsapp_delivery_events`:**
- `id` uuid PK
- `meta_message_id` varchar(128) NOT NULL
- `attempt_id` uuid NULL (indexed)
- `status` varchar(24) NOT NULL (verbatim from Meta)
- `meta_timestamp` timestamptz
- `error_code` int, `error_title` varchar(200)
- `received_at` timestamptz NOT NULL
- `part_id` uuid NULL FK outbound SET NULL
- `matched_at` timestamptz NULL
- UNIQUE `(meta_message_id, status, meta_timestamp)`
- partial index on `received_at WHERE part_id IS NULL`

**New `whatsapp_bot_turns`:**
- `id` uuid PK
- `inbound_message_id` FK SET NULL
- `claim_id` uuid UNIQUE NOT NULL
- `tenant_id` uuid NULL FK tenants CASCADE
- `user_id` uuid NULL FK users SET NULL
- `mode`, `route` varchar(16)
- `outcome` varchar(16): `REPLIED_AI | REPLIED_MENU | REPLIED_FLOW | FALLBACK_MENU | NO_REPLY | FAILED`
- `reason` varchar(40)
- `delivery_summary` varchar(12) default `'PENDING'`: `PENDING | COMPLETE | PARTIAL | UNDELIVERED | UNCERTAIN | NONE`
- `intents` jsonb (list of str)
- `model` varchar(80)
- `iterations`, `input_tokens`, `output_tokens`, `cache_read_tokens`: int
- `capability_calls`, `capability_errors`: int
- `respond_rejections` int
- `prose_check_failed` bool
- `knowledge_hits` int
- `knowledge_no_answer` bool
- `queue_lag_ms`, `llm_ms`, `capabilities_ms`, `total_ms`: int
- `prompt_version` varchar(20)
- `citations` jsonb (K1): `[{document_id, version_id, version_no, section_id, page_start, page_end, retrieval, score}]`, from `TurnRecord.citations`
- `answer_mode` varchar(16), nullable (K1 column; written by P1)
- `created_at`

**`ai_tool_calls`:** add `claim_id` uuid, `duration_ms` int, `source` varchar(8) (`AI | MENU`), `error_class` varchar(32).

**New `whatsapp_conversations`** (design §11.3):
- `UNIQUE (tenant_id, user_id)`
- FK `(tenant_id, user_id)` → `users (tenant_id, id)` CASCADE
- FK `(tenant_id, active_child_id)` → `students (tenant_id, id)` `ON DELETE SET NULL (active_child_id)`
- Add `UNIQUE (tenant_id, id)` on `users` and `students`.
- Tenant RLS policy, copying the pattern in `alembic/versions/20261202_000101_tenant_rls.py`.

**Knowledge (K1, migration `20261205_000101`, design §8.3):** `knowledge_documents`, `knowledge_document_versions`, `knowledge_sections`, `knowledge_chunks`, `knowledge_events`; tenant RLS on each, composite `(tenant_id, …)` FKs, `UNIQUE (tenant_id, content_sha256)` among non-archived versions, GIN on `knowledge_chunks.search`. Retrieval goes only through `app/services/wa_bot/retrieval` (`Retriever` port, `KeywordRetriever`). `FactKind.CITATION` (value = provenance JSON, `untrusted` to the model). `knowledge_articles` below is **legacy** (backfilled, unused, dropped later).

**Legacy `knowledge_articles`** (design §13.1 of rev 3):
- One published version per `article_key` (partial unique).
- GIN on `search`. `search` is a **plain tsvector column maintained by the service** (no generated column), because the text-search config differs per language and is decided by evaluation.
- RLS.

Every new model is registered in `app/models/__init__.py`. Migrations follow the existing file and docstring conventions, are reversible (`downgrade`) and are safe on existing data.

## 2. Contract code (Foundation writes; owners may extend but not break signatures)

```
app/services/wa_bot/__init__.py
app/services/wa_bot/errors.py        # ErrorCode enum + CapabilityError(Exception)(code, detail) + BUSINESS_CODES set
app/services/wa_bot/context.py       # ChildRef, PendingState, WindowState, TurnContext (frozen, slots, no dict/list/set fields)
app/services/wa_bot/plan.py          # PlannedPart, TurnRecord, ConversationUpdate, Plan (frozen); part kinds; recipe dict shapes
app/services/wa_bot/facts.py         # FactKind, Fact, FactTable (immutable, add() returns new or builder pattern)
app/services/wa_bot/capabilities/__init__.py
app/services/wa_bot/capabilities/registry.py  # CapabilityKind, CapabilitySpec, CapabilityCall, register(spec), get(name), all_specs()
app/services/wa_bot/timing.py        # every constant from design §14.4, one place
```

**ErrorCode** values: `NO_DATA, NOT_FOUND, NOT_ALLOWED, FEATURE_DISABLED, INVALID_INPUT, LIMIT_REACHED, DEPENDENCY_UNAVAILABLE, TIMEOUT, RATE_LIMITED, INTERNAL`.

**Plan:**

```python
@dataclass(frozen=True, slots=True)
class PlannedPart:
    kind: str                 # text | interactive_buttons | interactive_list | document | image | correction | apology
    body: str | None          # rendered text (text/interactive/caption)
    payload: Mapping[str, Any]  # MappingProxyType; interactive: {"buttons":[...]} / {"button_text":..,"sections":[...]}; document/image: recipe
    dedupe_suffix: str        # unique within the inbound, e.g. "p0", "p1", "correction:<part_id>", "apology"
    duplicate_tolerant: bool = True

@dataclass(frozen=True, slots=True)
class Plan:
    parts: tuple[PlannedPart, ...]
    turn: TurnRecord                       # outcome, reason, mode, route, intents(tuple), metrics
    conversation: ConversationUpdate | None
    tenant_id: uuid.UUID | None
    user_id: uuid.UUID | None
    to_phone: str
```

**Recipe shapes** (internal ids, never LLM-supplied):
- `{"recipe":"invoice_pdf","student_id":..,"invoice_id":..,"parent_id":..,"tenant_id":..}`
- `{"recipe":"report_pdf","student_id":..,"report_id":..,"parent_id":..,"tenant_id":..}`
- `{"recipe":"photo","student_id":..,"file_entity_id":..,"parent_id":..,"tenant_id":..,"caption":..}`

Part `dedupe_key` = `f"in:{inbound_id}:{dedupe_suffix}"`.

**Timing constants** (`timing.py`):

| Constant | Value |
|---|---|
| `INBOUND_LEASE_S` | 60 |
| `HEARTBEAT_S` | 15 |
| `TURN_DEADLINE_S` | 90 |
| `DISPATCH_TASK_TIMEOUT_S` | 120 |
| `INBOUND_MAX_ATTEMPTS` | 3 |
| `INBOUND_RETRY_DELAYS_S` | (30, 120) |
| `PART_LEASE_TEXT_S` | 45 |
| `PART_LEASE_MEDIA_S` | 120 |
| `PRE_CALL_MARGIN_S` | 10 |
| `UNKNOWN_RECONCILE_S` | 120 |
| `PART_MAX_ATTEMPTS` | 3 |
| `PART_RETRY_DELAYS_S` | (5, 30) |
| `RECEIPT_SETTLE_S` | 60 |
| `POLL_INTERVAL_S` | 5 |
| `TURN_CONCURRENCY` | 5 |
| `SEND_CONCURRENCY` | 5 |
| `CATCH_UP_WINDOW_S` | 3600 |
| `STALE_REPLY_S` | 6*3600 |
| `WINDOW_S` | 24*3600 |
| `UNMATCHED_EVENT_RETRY_S` | 600 |
| `MAX_CORRECTIONS_PER_INBOUND` | 2 |

Jitter: full jitter for parts, ±20 % for inbound.

**Config** (`app/config.py`, Foundation):
- `wa_pipeline_v2: bool = False`
- `wa_dispatch_in_web: bool = False`
- A config check that refuses `wa_dispatch_in_web` when `app_env == "production"`. Follow the `check_secrets` pattern; startup calls it.

## 3. Workstream ownership and interfaces

### WS-A Reliability (inbound)

**Owns:**
- `app/services/wa_bot/claims.py`
- `app/services/wa_bot/inbound_dispatcher.py`
- `app/services/wa_bot/notify.py` (LISTEN/NOTIFY helpers)
- `app/worker_runtime.py`
- `scripts/startup.py`
- `app/worker.py`
- `app/api/v1/whatsapp.py`: the gateway (both flags) and the legacy path's claim, which must also set `status='DONE'`/`'SKIPPED'` when it sets `processed_at`
- `app/services/whatsapp_identity.py`: lock TTL 330 s (Phase 0)
- `app/services/ai_telemetry.py`: Postgres-count fallback when Redis is unavailable for the phone/user rate limit
- `app/main.py`: lifespan dev dispatch only
- **Phase 0 correlation:** the job/dispatcher sets the `request_id` contextvar to the inbound id; `ai_tool_calls.whatsapp_message_id` is populated
- tests `tests/test_services/test_wa_inbound_*.py`

**Interfaces:**

```python
# claims.py
@dataclass(frozen=True) class Claim: inbound_id, claim_id, claim_version, from_phone, attempt, claimed_at
async def claim_next(*, limit: int = 20, only_phones: Sequence[str] | None = None) -> list[Claim]
async def heartbeat(claim: Claim) -> bool                       # False = ownership lost
async def commit_plan(claim: Claim, plan: Plan) -> bool         # one txn: insert parts (calls WS-B outbound.parts.insert_planned_parts(session, inbound_id, claim_version, plan, window_closes_at)) + whatsapp_bot_turns row + conversation update (calls WS-D hook if present: conversation.apply_update(session, plan.conversation) — no-op until Phase 4) + inbound DONE WHERE claim matches; NOTIFY wa_send; returns False (rolled back) if fenced out
async def mark_skipped(claim, reason) -> bool
async def mark_retry(claim, error_class: str) -> bool           # RETRY_WAIT with backoff, or DEAD at max attempts (+ job_dead_letters row, + apology plan if window open)
async def mark_dead(claim, error_class: str) -> bool
# inbound_dispatcher.py
class InboundDispatcher: async def run_forever(); async def run_once(only_phones=None) -> int
#   for each claim: heartbeat task + asyncio.wait_for(pipeline.run_turn(claim), TURN_DEADLINE_S) → commit_plan / mark_*; supersede rule (design §14.3) applied via pipeline.is_supersedable
```

**Gateway when the flag is on:** insert with `provider_ts`, then `NOTIFY wa_work` (`SELECT pg_notify('wa_work', '')`) in the same transaction, then commit. No `enqueue`. Status payloads are passed to WS-B `receipts.ingest_status_payload(body) -> int` (call it under `rls_bypass`).

**Worker runtime:** `startup.py worker` → `python -m app.worker_runtime`.
- With the flag on, the supervisor runs the inbound dispatcher, WS-B's `OutboundDispatcher` and the arq Worker. arq is restarted with backoff from 5 s doubling to 60 s, with jitter, on exit.
- With the flag off it just runs arq as today.

**Dev only:** `wa_dispatch_in_web` starts both dispatchers as app-lifespan tasks.

### WS-B Delivery (outbound)

**Owns:**
- `app/services/wa_bot/outbound/__init__.py`, `parts.py`, `dispatcher.py`, `attempts.py`, `receipts.py`, `recipes.py`, `window.py`, `corrections.py`
- `app/services/whatsapp_service.py`:
  - add `send_once(payload, *, biz_opaque_callback_data) -> SendOutcome` (one HTTP request, outcome classified per design §15.4)
  - `upload_media_once`
  - status-payload parsing helpers
  - Phase 0: the legacy `_post` must not retry `ReadTimeout/WriteTimeout/RemoteProtocolError`; keep retrying connect errors, 429 and 5xx
- `app/services/whatsapp_log.py`
- Phase 0: a correction text in the legacy `_send_reply` when a document/image part fails. This lives in `app/api/v1/whatsapp.py`, a WS-A file: implement it as a function `legacy_correction_reply(failed_kind, locale)` in `outbound/corrections.py`, and WS-A or integration calls it.
- tests `tests/test_services/test_wa_outbound_*.py`

**Interfaces:**

```python
# parts.py
async def insert_planned_parts(session, inbound_id, claim_version, plan: Plan, window_closes_at) -> list[uuid.UUID]   # PENDING rows, dedupe_key in:<id>:<suffix>, ON CONFLICT DO NOTHING
# dispatcher.py
class OutboundDispatcher: async def run_forever(); async def run_once(only_phones=None) -> int
# receipts.py
async def ingest_status_payload(body: dict) -> int    # store events (dedupe), NOTIFY wa_send
async def process_unmatched(only_phones=None) -> int  # match + derive delivery_status + corrections
def derive_delivery_status(events) -> tuple[str, bool] # pure; design §15.6
# window.py
async def window_closes_at(session, phone) -> datetime | None   # max(provider_ts of inbound from phone) + 24h
# recipes.py
async def render(recipe: Mapping, session) -> RenderedMedia     # re-authorises parent→child (reuse whatsapp_bot_tools functions / _verify_parent_owns_child), raises CapabilityError(NOT_ALLOWED) → part CANCELLED
```

**Behaviour** (states and transitions exactly as design §15.2–15.9):
- Per-sender part ordering.
- An attempt row is committed before the HTTP call.
- At most one ambiguous retry.
- Send-time re-checks: opt-in, active and verified, tenant block and subscription, window.
- Turn `delivery_summary` is kept up to date.

### WS-C AI orchestration (pipeline, capabilities, facts)

**Owns:**
- `app/services/wa_bot/pipeline.py`, `guards.py`, `router.py`, `composer.py`, `cards.py`, `ai_adapter.py`, `llm/port.py`, `llm/anthropic.py`, `engines/*`
- `app/services/wa_bot/capabilities/*` except `knowledge.py`
- edits to `app/services/whatsapp_bot.py`, `whatsapp_ai_bot.py`, `whatsapp_menu_bot.py`, `whatsapp_bot_tools.py`
- tests `tests/test_services/test_wa_pipeline_*.py`, `test_wa_capabilities_*.py`, `test_wa_composer_*.py`

**Interfaces:**

```python
# pipeline.py
async def run_turn(claim: Claim) -> Plan    # loads inbound row, identity, TurnContext, guards, router, engine, composer → Plan. Must NOT send or commit domain state; reads only (+ ai_tool_calls audit rows, which carry claim_id)
async def is_supersedable(inbound_id) -> bool
def reply_to_parts(reply: MenuResponse) -> tuple[PlannedPart, ...]   # existing reply types → parts; DocumentReply/ImageReply from legacy tools must carry a recipe (add optional `recipe` field), not bytes
```

**Rules:**
- **Shared code:** the legacy path (flag off) keeps working. Guards and router logic are **extracted** (behaviour-preserving) so both paths call the same functions. Nothing is duplicated.
- **Capabilities** call existing domain services (design §9.5) and return typed results plus `Fact`s.
- **MENU** calls capabilities directly; the AI goes through `ai_adapter` with child handles.
- **`respond` tool:** the composer applies design §10.3–10.5 and cards render deterministically.
- **No SDK upgrade:** stay on `anthropic==0.42.0`, which supports `tool_choice`. The LLM port and Anthropic adapter keep prompt caching.
- **Error taxonomy:** use `wa_bot.errors`.
- **Audit:** `ai_tool_calls` carries `claim_id`, `duration_ms`, `source` and `error_class`.

### WS-E Knowledge

**Owns:**
- `app/services/knowledge_service.py`
- `app/services/wa_bot/capabilities/knowledge.py` (registered via `registry.register`)
- `app/api/v1/knowledge.py`, `app/web/knowledge.py`, `app/templates/knowledge/*`
- the router include and nav link edits (minimal hunks)
- scheduled jobs `knowledge_lifecycle` (was `knowledge_staleness`) and `knowledge_ingest_sweep`, background jobs `knowledge_ingest` and `knowledge_reindex` in `app/job_definitions.py` (K1)
- `app/services/knowledge_text.py`, `app/services/knowledge_ingest.py`, `app/services/wa_bot/retrieval/*` (K1)
- tests `tests/test_services/test_knowledge_*.py`

**Behaviour:** design §13 in full:
- lifecycle, approval and staleness
- per-language search config (English `english`; Afrikaans config decided by an evaluation script `scripts/eval_knowledge_search.py` plus a fixture set)
- thresholds and no-answer
- citations
- UNTRUSTED_TEXT facts
- PDF → draft with page ranges (K1: PDF → version with sections, chunks and page ranges via the ingest job)

`pypdf`: if not importable, add `pypdf==5.1.0` to `requirements.txt` and install that single pinned package.

### WS-D Conversation state (after integration)

**Owns** `app/services/wa_bot/conversation.py` (`load(session, tenant_id, user_id) -> ConversationState`, `apply_update(session, update)` with optimistic version check, history rebuild from logs) and contact-flow state migration.

### Security (review) and QA (independent)

- Security writes tests under `tests/test_security/test_wa_*.py` and reports findings.
- QA writes `tests/test_wa_scenarios/*` (20 scenarios), fakes (`tests/wa_fakes.py`: Meta mock via `httpx.MockTransport`, fake LLM) and `scripts/wa_load_test.py`.

## 4. Done criteria per workstream

- Code plus tests for every behaviour in its section.
- The targeted tests pass.
- The existing WhatsApp suites still pass with the flag off: `tests/test_services/test_whatsapp_*.py`, `test_contact_school_bot.py`, `tests/test_api/test_whatsapp_*.py`, `tests/test_api/test_contact_school.py`.
- `ruff check` is clean on changed files.
- One or more commits on the workstream branch.
- A result report listing files, tests, results, contract deviations and open issues.
