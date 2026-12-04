# ClassUp WhatsApp AI Orchestrator: Design (as built)

| | |
|---|---|
| **Revision** | 3, "as built". Revision 2 was the approved proposal; revision 1 was written earlier the same day |
| **Status** | Implemented on branch `wa-orchestrator` (from `attendance-sync` @ `1823a65`), behind `WA_PIPELINE_V2` (default off). Not deployed |
| **Code basis** | `wa-orchestrator` after T11 defect resolution and the QA re-verification (`2864ac0`, report `21989af`) |
| **Scope** | Inbound WhatsApp pipeline, MENU and AI bots, capabilities, conversation state, outbound delivery, school knowledge |
| **Related** | `docs/wa-orchestrator-contracts.md` (binding interfaces), `docs/wa-orchestrator-tracker.md` (tasks, lead rulings), `docs/wa-orchestrator-qa-report.md`, `docs/wa-orchestrator-operations.md` (runbook), `docs/wa-orchestrator-testing.md`, `docs/deploy-checklist.md` (rollout), `docs/whatsapp-bot-security-assessment.md`, `docs/whatsapp-contact-school-design.md` |

Revision 3 keeps revision 2's reasoning and replaces every description with what the code does. Section 2 lists every deviation from revision 2. Anything revision 2 proposed that was not built is in section 26 ("Not implemented / future"), not in the body.

Status labels used in tables:

| Label | Meaning |
|---|---|
| **BUILT** | Implemented on `wa-orchestrator` |
| **RETAINED** | Existed before; unchanged or only moved |
| **LEGACY** | The path that runs with `WA_PIPELINE_V2` off |
| **FUTURE** | Not built; see section 26 |

---

## 1. Executive summary

The WhatsApp bot was evolved in place, not replaced. With `WA_PIPELINE_V2` off nothing changes: the legacy pipeline (section 3) runs as before, plus the Phase 0 fixes. With the flag on, four things are different.

**1. Postgres is the WhatsApp work queue.**
- The webhook stores the message with Meta's timestamp (`provider_ts`) and runs `NOTIFY wa_work` in the same transaction. Nothing is queued in Redis.
- An **inbound dispatcher** in the worker process claims work from `whatsapp_inbound_messages`. A claim carries a fresh `claim_id`, a monotonically increasing `claim_version` (the fencing token) and a 60 s lease renewed by a 15 s heartbeat.
- Per-sender order comes from claiming only each sender's oldest unfinished message ("head of line"), under a transaction-scoped advisory lock held for milliseconds.

**2. Replies are planned, then delivered.**
- A turn (`pipeline.run_turn`) returns a `Plan` and never calls Meta. `claims.commit_plan` writes the parts (state `PENDING`), the turn row, the flow effects, the conversation update and the inbound `DONE` in one transaction fenced by the claim.
- An **outbound dispatcher** sends each part: an attempt row is committed before the HTTP call, its `attempt_id` travels as `biz_opaque_callback_data`, ambiguous outcomes become `UNKNOWN` and are settled by delivery receipts, and at most one ambiguous retry is allowed per part.
- **Delivery is at-least-once with bounded duplicates. It is not exactly-once** (section 13.1).

**3. Facts are rendered by the application.** Capabilities return typed facts. The AI ends every turn with a `respond` tool call that references fact ids, cards and deliverables; the composer substitutes the app-rendered values and rejects anything else. A lexical prose check is defence in depth.

**4. One capability layer, two interaction styles.** Fourteen capabilities call the portal's domain services. MENU calls them directly; the AI reaches them through a tool adapter that sees child handles (`c1`, `c2`), never UUIDs.

Conversation state (active child, pending clarification, retry shortcut, Contact-the-school flow) is durable in `whatsapp_conversations` and written inside the fenced plan commit. School policy questions are answered from approved, versioned **knowledge articles** with full-text search, thresholds and a no-answer path.

**Not yet deployable to production:** production has no `classup-worker` service, and the flag must stay off there until it exists (section 25). Capacity under load is an open decision (QA-R-04, section 24).

---

## 2. As-built differences from revision 2

Sources: the tracker, the contracts, the T3–T11 commit messages and the code.

### 2.1 Architecture and modules

| # | Revision 2 | As built | Why / source |
|---|---|---|---|
| D1 | `pipeline.py` performs the fenced plan commit | The commit lives in `claims.commit_plan`; `pipeline.run_turn` only returns a `Plan` | Contract §3 (WS-A owns the fence) |
| D2 | Modules `replies.py`, `recorder.py`, `flows/contact.py`, card renderers in `facts.py` | Not created. Reply types stay in `whatsapp_menu_bot`; turn rows are written by `claims`; cards are `wa_bot/cards.py`; the contact flow stays in `whatsapp_contact_flow.py` with a pluggable store | Smaller change; behaviour-preserving extraction |
| D3 | — | New modules: `inbound_steps.py` (shared LINK / system event / sender matching / backlog helpers for both pipelines), `notify.py` (LISTEN/NOTIFY), `plan.py`, `errors.py`, `_frozen.py`, `capabilities/runtime.py` (execution contract), `capabilities/catalogue.py`, `llm/breaker.py`, `outbound/attempts.py`, `outbound/parts.py`, `outbound/gates.py`, `outbound/corrections.py` | Contract §2–3 |
| D4 | Capability files per domain (`children.py`, `billing.py`, `attendance.py`, `reports.py`, `events.py`, `announcements.py`, `photos.py`, `contact.py`, `school_info.py`, `knowledge.py`) | `billing.py` (fee_balance, payment_history, invoice_pdf), `attendance.py`, `reports.py` (latest_report, report_pdf), `school.py` (children, class_teacher, announcements, school_events, school_information), `media.py` (photos, contact_school), `knowledge.py` | Grouped by data source |
| D5 | `whatsapp_service` send gains a `retry_ambiguous=False` mode | A separate `send_once(payload, *, biz_opaque_callback_data) -> SendOutcome` plus `upload_media_once`; the legacy `_post` keeps its own (Phase 0) retry rules | Contract §3 WS-B |
| D6 | Upgrade `anthropic` SDK (ADR-8) | Stays on `anthropic==0.42.0`, which supports `tool_choice`. Thinking blocks are stripped from echoed assistant turns; a model that rejects a forced `tool_choice` gets `auto` and a plain-text stop is treated as a protocol violation | Contract §3 WS-C ("No SDK upgrade") |
| D7 | A contextvar assertion makes capabilities, engines and the composer raise under RLS bypass | Not built. Bot and capability work explicitly enters `without_bypass()` + `tenant_scope(tenant_id)` (`capabilities/runtime.py`, `pipeline.py`, `outbound/recipes.py`); platform steps use named `rls_bypass` reasons allow-listed in `tests/test_rls.py` | See section 26 |
| D8 | Both dispatchers LISTEN on a dedicated asyncpg connection outside the pool | Inbound: dedicated asyncpg connection (`notify.PgListener`, `application_name=classup-listen`, ping every interval). Outbound (`OutboundDispatcher._listen_loop`): holds **one connection from the SQLAlchemy pool** for its LISTEN | Known limitation L7 |

### 2.2 Inbound

| # | Revision 2 | As built |
|---|---|---|
| D9 | Claim condition: head of line and claimable state | Also requires that **no other** message from the sender is `PROCESSING` under a live lease, and the candidate query leaves such senders out (a late message with an older `provider_ts` waits for the in-flight turn) (c8db41c) |
| D10 | Heartbeat failure = lost only when the update returns 0 rows | Also lost when no renewal has been **confirmed** for one lease length (e.g. a blocked connection); the turn is cancelled |
| D11 | Recoverable vs terminal list (§14.5) | Plus: `INTERNAL` on two consecutive attempts goes straight to `DEAD`; a claim re-taken after its last attempt's lease expired is marked `DEAD` before running; a lost state race (`STATE_CONFLICT`) is retried after 2 s ±20 % instead of the failure backoff (46d816d) |
| D12 | Stale backlog beyond 6 h → `DONE` with outcome `NO_REPLY` | As designed, reason `STALE_BACKLOG`; STOP/START still apply; an unredeemed LINK code in a stale or dead message is redacted (c8db41c, 9f020a2) |
| D13 | Supersede = the legacy rule | Plus late-delivered chit-chat behind an already answered (`DONE`) message within the catch-up window is skipped (`pipeline.is_supersedable`) |
| D14 | STOP/START and LINK commit as flow steps | They are `Plan.effects`, applied by `commit_plan` under the fence. A LINK whose outcome changed before commit raises `StateConflictError` and the turn is re-run; a re-run of a redacted LINK row answers from the stored verification (9f020a2, 46d816d) |
| D15 | — | `commit_plan` refuses a plan addressed to another number, or naming a user outside the plan's school (`PlanRoutingError`) before any write (c8db41c) |
| D16 | DEAD admin re-run (unspecified) | `job_dead_letters` row with `job_name = whatsapp_inbound_requeue`; "Re-run" on `/admin/jobs` queues the `whatsapp_inbound_requeue` arq job, which resets a `DEAD` row to `RECEIVED` (`claims.requeue_dead`) |
| D17 | The worker refuses to start if the alembic head doesn't match | Built (`worker_runtime.check_schema_head`), and with the flag on only |

### 2.3 Outbound

| # | Revision 2 | As built |
|---|---|---|
| D18 | `dedupe_key varchar(120)` | `varchar(160)`; part key `in:<inbound_id>:<suffix>` |
| D19 | Attempt outcomes `ACCEPTED, NOT_SENT, REJECTED, AMBIGUOUS` | Plus `PENDING` (the row committed before the call) |
| D20 | Pre-call lease check renews or aborts | The pre-call phase (re-checks, render, upload) is bounded by the claim's lease; the attempt row, the single call and the recorded outcome run outside that bound, with the call's own bound. An overrun call is recorded `AMBIGUOUS`. A claim that ends before the call (lease expired with no attempt, pre-call timeout, unexpected error) uses up an attempt with a `NOT_SENT` row (52bcc89) |
| D21 | Classifier table §15.4 | Also: HTTP 401 / Meta 190 (auth) → not sent, retried; rate-limit codes are 130429, 131056, 80007 and 4; `ReadError`/`WriteError` are ambiguous; `UnsupportedProtocol` is not sent |
| D22 | Media render failure: retry once, then FAILED | As designed (`MAX_RENDER_FAILURES = 2`); a media recipe must belong to the part's own recipient and school; a strict media part with no recipient user is `CANCELLED` / `NO_RECIPIENT` |
| D23 | Send-time re-checks cancel a part whose gate fails | A gate snapshot is stored in `payload["_gate"]` at planning. A **text** part is cancelled only when a gate that held at planning no longer holds (so the STOP confirmation and the connect prompt still go out); **media** parts need every gate at send time |
| D24 | Settle delay applied when deriving status | Applied when **matching**: a `failed` event is matched only once 60 s old. An `UNKNOWN` part is still settled at once by any event for its attempt (a failed receipt proves Meta accepted it) |
| D25 | Receipts matched by `biz_opaque_callback_data` | The attempt id is **not trusted on its own**: a receipt whose recipient or wamid contradicts the named attempt is stored but matched by wamid only (9c0225f, T9) |
| D26 | Unmatched receipts retried for 10 minutes | As designed, newest first, with a **per-process in-memory** doubling backoff (5 s → 60 s) per event |
| D27 | Corrections at most 2 per inbound; the rest folded into the second | As designed; an attachment that fails after the last allowed correction was planned is folded into it while it is still `PENDING`; corrections queue right after their inbound's parts |
| D28 | `duplicate_sent` metric | `whatsapp_outbound_attempts.duplicate_confirmed` plus the log line `wa-out: duplicate_sent part=… copies=…` |
| D29 | Gateway stores every receipt | Only receipts whose `value.metadata.phone_number_id` is the configured business number (c8db41c) |

### 2.4 AI, capabilities, composer

| # | Revision 2 | As built |
|---|---|---|
| D30 | Catalogue of 10 existing + 4 new tools | 14 capabilities and 14 AI tools (section 7.3). `knowledge_search` is offered to the model only when the school has at least one servable article |
| D31 | `respond` enforced by `tool_choice` on the final iteration | Forced on the last iteration and after a plain-text stop. A `respond` sent together with other tool calls is a protocol violation: one forced retry, then fallback (9f020a2) |
| D32 | Prose check (amounts, dates, invoice numbers, status lexicon) | Also rejects amounts and dates written out in words (currency words, hundred/thousand, ordinal + month) and "owed" (9c0225f) |
| D33 | Staff text labelled untrusted | Announcement and event staff text is also sanitised like knowledge excerpts (control, zero-width and bidi characters, placeholder braces) (9c0225f) |
| D34 | AI history saved in Redis by the AI bot | The AI engine never writes Redis during the turn. The history travels in `Plan.history`; `commit_plan` caches it only after the fenced commit (WA-QA-16, 2864ac0). History is rebuilt from the message logs when Redis has none, including clarification questions from interactive parts (WA-QA-19a/19b) |
| D35 | Prompt version not specified | `PROMPT_VERSION = "wa-v2.2"` (`engines/ai.py`) |
| D36 | Capability SQL errors logged | Logged as exception classes and SQLSTATE only (T9-06); the engine also has `hide_parameters=True` (`app/database.py`) so database errors never carry bound values |

### 2.5 Conversation state

| # | Revision 2 | As built |
|---|---|---|
| D37 | Remove the contact flow's in-memory fallback | With the flag on, the flow's state is in `whatsapp_conversations.flow` for the turn (`whatsapp_contact_flow.use_session_store`). With the flag off the legacy Redis store with its in-memory fallback is unchanged (WS-D carry-over, open) |
| D38 | Retry shortcut recorded for corrections | Recorded only when a new correction is planned (`conversation.record_retry_shortcut`) (WS-D carry-over) |
| D39 | — | The Contact-the-school *Send* checkpoints its idempotency marker (`send_key` = inbound id) before the thread is created, so a replayed Send acknowledges the existing thread (`ConversationDraft.checkpoint_flow`, `contact_service.count_parent_threads` / `ack_for_latest_thread`) |
| D40 | `remember_business_number` write | Runs in a savepoint so a failed `system_settings` write rolls back only the savepoint (WA-QA-05, 2864ac0) |

### 2.6 Knowledge

| # | Revision 2 | As built |
|---|---|---|
| D41 | `search` a generated column | Plain `tsvector` maintained by `knowledge_service` (per-language config) (contract §1) |
| D42 | Afrikaans config to be evaluated | `dutch` + accent folding + an Afrikaans stop list + trigram typo correction. Accent folding and trigram similarity run **in the app**: neither `unaccent` nor `pg_trgm` is required |
| D43 | `pypdf` (if needed) | `pypdf==6.8.0` in `requirements.txt` (the contract named 5.1.0) |
| D44 | No-answer precision ≥ 0.9 gate | **Not met** (en 0.850, af 0.773; recall en 0.944, af 0.944). Lead ruling: ship behind the AI flag as a documented limitation |
| D45 | — | PDF import parses in a worker thread with a 60 s deadline, at most two parses per process (timeout → 422, no slot → 409); approve refuses a future-dated version while another is published; per-article advisory lock on approve / new version (3453db4) |
| D46 | Staleness job for all schools | `knowledge_staleness` runs only for schools with `whatsapp_ai_enabled` |

### 2.7 Operations

| # | Revision 2 | As built |
|---|---|---|
| D47 | Retention: 180 days; events 30 days; unmatched events 7 days | Attempts, delivery events and turn rows share the message-log retention (`WHATSAPP_RETENTION_DAYS`, default 180, minimum 7); unmatched events 7 days; idle conversations 30 days. `ai_tool_calls` is **kept for audit** (lead ruling: no purge) |
| D48 | `wa_turn` log line per turn; Sentry tags; Bot health panel; alerting | Not built. The turn row is the record; monitoring is by log lines and SQL (section 20) |
| D49 | `WA_DISPATCH_IN_WEB` refused in production | As designed; only `APP_ENV=production` is refused (T9-07: needs a lead ruling on staging) |
| D50 | Post-window apology template (owner decision) | Lead ruling: no template. A part whose window closed ends `EXPIRED` |
| D51 | Phase 1 interim inline send | Never built: Phases 1 and 2 shipped together, so the turn never sends |

---

## 3. Legacy pipeline (`WA_PIPELINE_V2` off)

Unchanged in shape. Phase 0 fixes apply to it.

```mermaid
sequenceDiagram
    autonumber
    participant M as Meta
    participant W as Web webhook
    participant DB as Postgres
    participant R as Redis / arq
    participant K as whatsapp_inbound job
    M->>W: webhook (HMAC)
    W->>DB: INSERT inbound (provider_ts, status RECEIVED) + COMMIT
    W->>R: enqueue whatsapp_inbound(inbound_id)
    W-->>M: 200
    R->>K: job
    K->>R: sender lock (Redis SET NX, 330 s TTL; per-process fallback)
    K->>DB: backlog: SKIPPED rows get processed_at + status SKIPPED
    K->>DB: claim: processed_at + status DONE
    K->>M: reply parts (no in-call retry on ReadTimeout / WriteTimeout / RemoteProtocolError)
    K->>DB: outbound log row (state ACCEPTED, or FAILED when error and no wamid)
    Note over K: an attachment that fails after another part was accepted gets one correction text
    M-->>W: statuses (discarded with the flag off)
```

Phase 0 (applies with the flag off and on):
- `ai_tool_calls.whatsapp_message_id` is populated and the log `request_id` is the inbound id (`claims.correlation_scope`).
- The legacy `_post` no longer retries `ReadTimeout`, `WriteTimeout` or `RemoteProtocolError` in-call; connect errors, 429 and 5xx are still retried.
- `_send_reply` sends one correction (`outbound.corrections.legacy_correction_reply`) when a document or image fails after another part was accepted.
- The Redis sender-lock TTL is 330 s (job timeout 300 s + margin).

The legacy path also writes the new `status` column (`DONE` / `SKIPPED`) whenever it sets `processed_at`, so the two pipelines agree on which rows are finished.

---

## 4. Final architecture

### 4.1 Principles (unchanged from revision 2)

1. **Postgres is the source of truth for all WhatsApp work.** Redis holds caches (AI history, rate counters, caps, the school-picker choice, the breaker counter); arq runs scheduled and other queued jobs. Losing either never loses or blocks a parent's message.
2. **The LLM proposes; the application disposes.** Identity, tenant, child ownership, gates, limits, facts and delivery are decided in code.
3. **Plan and deliver are separate.** A turn's external effects are model calls, reads, audit rows, fenced metadata updates and the idempotent Contact-the-school steps. Its result is committed as parts under a fence; sending is a separate, recoverable step.
4. **Truthful by construction.** Critical values come from typed facts. Nothing is "sent" until Meta accepted it, and nothing "delivered" until a receipt says so.
5. **Deterministic first.** Fixed-meaning inputs never reach the LLM.
6. **Honest guarantees.** Local state changes are exactly-once (conditional updates, unique keys). External sends are at-least-once with bounded duplicates. Loss happens only on permanent rejection, window closure, opt-out, staleness or exhausted attempts, and is always recorded.

### 4.2 Runtime layout

```
classup (web)                                  classup-worker (python -m app.worker_runtime)
  POST /api/v1/whatsapp/webhook                  Supervisor
    HMAC verify → addressed-to-us filter           ├─ InboundDispatcher   (LISTEN wa_work on a dedicated asyncpg
    → rate limit (Redis, Postgres fallback)        │    connection + 5 s poll; 5 turns at once)
    → INSERT inbound (provider_ts)                 │    └─ pipeline.run_turn → Plan → claims.commit_plan (fenced)
      + NOTIFY wa_work → COMMIT → 200              ├─ OutboundDispatcher  (LISTEN wa_send on a pooled connection
    statuses for our number                        │    + 5 s poll; 5 sends at once)
    → whatsapp_delivery_events + NOTIFY wa_send    │    └─ lease recovery → receipts → UNKNOWN reconcile → claim → send
                                                   └─ arq Worker (scheduled + queued jobs; restarted on exit)
```

With the flag off, `startup.py worker` execs `arq app.worker.WorkerSettings` as before. `WA_DISPATCH_IN_WEB=true` (development and tests only, refused when `APP_ENV=production`) runs both dispatchers as web lifespan tasks instead.

### 4.3 Component diagram

```mermaid
flowchart LR
    subgraph Meta["Meta Cloud API"]
        MW[Webhook field: messages<br/>inbound messages + statuses]
        MS[Send API + Media API]
    end
    subgraph Web["classup (web)"]
        GW["Gateway: app/api/v1/whatsapp.py"]
    end
    subgraph PG["PostgreSQL (RLS)"]
        IN[(whatsapp_inbound_messages<br/>work queue)]
        OUT[(whatsapp_outbound_messages<br/>parts + legacy log)]
        ATT[(whatsapp_outbound_attempts)]
        EV[(whatsapp_delivery_events)]
        TURN[(whatsapp_bot_turns)]
        CONV[(whatsapp_conversations)]
        TC[(ai_tool_calls)]
        KN[(knowledge_articles)]
        DL[(job_dead_letters)]
        DOM[(Domain tables)]
    end
    subgraph Redis["Redis (caches only for WhatsApp)"]
        HIST[AI text history]
        RL[rate counters, AI caps, breaker, picker]
        Q[arq queue - other jobs]
    end
    subgraph Worker["classup-worker: app/worker_runtime.py"]
        IDP[InboundDispatcher]
        PIPE[pipeline.run_turn]
        STEPS[inbound_steps + guards]
        RT[router]
        FL[flows: LINK, STOP/START, picker,<br/>contact, clarify, retry]
        MN[engines/menu]
        AI[engines/ai + ai_adapter + llm/*]
        CAP[capabilities/* via runtime.execute]
        CMP[composer + cards]
        CL[claims.commit_plan]
        ODP[OutboundDispatcher]
        ARQ[arq Worker]
    end
    MW --> GW --> IN
    GW --> EV
    IN -. NOTIFY wa_work .-> IDP
    IDP --> PIPE --> STEPS --> RT
    RT --> FL
    RT --> MN
    RT --> AI
    MN --> CAP
    AI --> CAP
    CAP --> DOM
    CAP --> TC
    CAP --> KN
    AI --> HIST
    STEPS --> RL
    PIPE --> CMP
    PIPE --> CL
    CL --> OUT
    CL --> TURN
    CL --> CONV
    CL --> DL
    OUT -. NOTIFY wa_send .-> ODP
    ODP --> ATT
    ODP --> MS
    ODP --> EV
    ODP --> OUT
    ODP --> TURN
    ARQ --> Q
```

### 4.4 Module map

```
app/api/v1/whatsapp.py            Gateway (both flags); legacy job path; _receipts_for_us; legacy _send_reply
app/worker_runtime.py             Supervisor: dispatchers + supervised arq; schema-head check
app/worker.py                     arq WorkerSettings (max_jobs 10, job_timeout 300 s)
scripts/startup.py                worker → app.worker_runtime with the flag on, else arq
app/services/wa_bot/
  timing.py                       every timing constant (section 14), checked at import
  claims.py                       Claim, claim_next, heartbeat, commit_plan, mark_skipped/retry/dead, requeue_dead
  inbound_dispatcher.py           InboundDispatcher (run_forever, run_once), backlog verdict, classify_error
  inbound_steps.py                shared steps: system events, LINK, sender matching, onboarding, is_flow_critical
  notify.py                       wa_work / wa_send channels, PgListener
  pipeline.py                     run_turn → Plan, is_supersedable, reply_to_parts
  guards.py                       the gate chain (shared with the legacy path)
  router.py                       deterministic pre-router
  context.py, _frozen.py          TurnContext and deep-immutable values
  plan.py                         PlannedPart, Plan, TurnRecord, PlanEffects, ConversationUpdate, HistoryUpdate
  facts.py, cards.py              typed facts, deterministic cards (en/af)
  composer.py                     respond validation, fact substitution, fixed texts, prose check
  ai_adapter.py                   model-facing tools, handle resolution, per-turn limits
  engines/menu.py, ai.py, flows.py
  llm/port.py, anthropic.py, breaker.py
  conversation.py                 whatsapp_conversations: load, draft, apply_update, history rebuild, purge_idle
  errors.py                       ErrorCode taxonomy, CapabilityError, StateConflictError
  capabilities/registry.py, runtime.py, catalogue.py, _common.py,
               billing.py, attendance.py, reports.py, school.py, media.py, knowledge.py
  outbound/parts.py               insert_planned_parts, deliver_before, delivery summary
  outbound/dispatcher.py          OutboundDispatcher
  outbound/attempts.py            attempt rows, pure transition rules, failure reasons
  outbound/receipts.py            ingest_status_payload, process_unmatched, derive_delivery_status
  outbound/recipes.py             render invoice/report PDFs and photos at send time, re-authorised
  outbound/window.py              24 h window
  outbound/gates.py               send-time recipient checks
  outbound/corrections.py         idempotent corrections; legacy_correction_reply
app/services/knowledge_service.py, app/api/v1/knowledge.py, app/web/knowledge.py, app/templates/knowledge/*
```

The legacy modules (`whatsapp_bot`, `whatsapp_menu_bot`, `whatsapp_ai_bot`, `whatsapp_bot_tools`, `whatsapp_contact_flow`) remain and call the extracted shared code (`guards`, `inbound_steps`).

---

## 5. Message lifecycle

### 5.1 Normal AI turn: plan, then deliver

```mermaid
sequenceDiagram
    autonumber
    participant M as Meta
    participant GW as Gateway
    participant DB as Postgres
    participant ID as InboundDispatcher
    participant P as pipeline.run_turn
    participant L as LLM (port)
    participant OD as OutboundDispatcher
    M->>GW: message webhook (HMAC)
    GW->>DB: INSERT inbound RECEIVED (provider_ts), NOTIFY wa_work, COMMIT
    GW-->>M: 200
    DB-->>ID: notification (or 5 s poll)
    ID->>DB: advisory xact lock(wa-in:digits), head check, claim PROCESSING, claim_version+1, claim_id, lease 60 s
    ID->>ID: heartbeat task (15 s) + wait_for(turn, 90 s) inside a 120 s task timeout
    ID->>ID: backlog verdict: skip / stale / run
    ID->>P: run_turn(claim)
    P->>DB: identity, gates (tenant scope), conversation.load, TurnContext
    P->>L: system + history + message, tools from ai_adapter
    L-->>P: tool_use get_fee_balance(child=c2)
    P->>DB: capability fee_balance (authorise, billing_service), audit row
    L-->>P: respond(message "{f1}", cards [balance:c2])
    P->>P: composer validates, renders cards
    P-->>ID: Plan(parts, turn, effects, conversation, history)
    ID->>DB: commit_plan: inbound DONE WHERE fence, parts PENDING, turn row, effects, conversation, NOTIFY wa_send + wa_work, COMMIT
    ID->>ID: cache Plan.history in Redis (after commit)
    DB-->>OD: notification
    OD->>DB: advisory xact lock(wa-out:phone), head part, SENDING, claim_id, lease 45 s
    OD->>DB: re-checks; INSERT attempt (PENDING, attempt_id) COMMIT
    OD->>M: POST /messages, biz_opaque_callback_data = attempt_id
    M-->>OD: 200 wamid
    OD->>DB: attempt ACCEPTED, part ACCEPTED, turn delivery_summary
    M->>GW: statuses sent / delivered / read (attempt_id echoed)
    GW->>DB: INSERT delivery events (deduped), NOTIFY wa_send
    OD->>DB: match events, derive delivery_status, refresh summary
```

### 5.2 Clarification (two children)

The AI calls `respond` with `needs_clarification` (`CHILD_CHOICE` with child handles). The composer renders buttons (`clarify:` ids). The conversation draft stores the pending state (original request, options as student ids) with a 30-minute expiry, written by `commit_plan` with the parts. The parent's tap is routed by the router (`clarify`) to the pending request; the AI then answers for the chosen child. If Redis was flushed in between, the history is rebuilt from the message logs, including the clarification question from the interactive part (WA-QA-19b).

### 5.3 Stale worker loses its claim

Worker A claims (version 7, claim `a1`) and stalls. Its lease passes; worker B re-claims (version 8, claim `b1`) and commits. A's heartbeat returns no row (or no renewal is confirmed for one lease length) and cancels A's turn; any later write by A (`commit_plan`, `mark_retry`, `mark_dead`, heartbeat) carries `claim_id = a1` and affects 0 rows. A never calls Meta: only the outbound dispatcher sends, and only parts committed under the current claim. Verified by scenarios S03 and S04.

### 5.4 Meta accepted, the worker crashed before recording it

The part is `SENDING` with a `PENDING` attempt row. Lease recovery finds the attempt row, marks it `AMBIGUOUS` (`LEASE_EXPIRED`) and the part `UNKNOWN` with `reconcile_until = now + 120 s`. A receipt carrying that `attempt_id` (or the wamid) settles the part `ACCEPTED` with no resend. Without a receipt: one ambiguous retry for a duplicate-tolerant part with attempts left before `deliver_before`; a second ambiguity ends `FAILED` / `UNCERTAIN`. A receipt that proves both copies arrived sets `duplicate_confirmed`. Verified by S07 and S08.

### 5.5 Text succeeds, PDF fails

The inbound stays `DONE` and the turn outcome is unchanged; the delivery summary becomes `PARTIAL`. The document part ends `FAILED` (synchronously: render, upload or rejection; or asynchronously: its delivery status settles `FAILED` after 60 s without positive evidence). One correction part (`correction:<failed part id>`) is planned while the window is open, and the retry shortcut ("Reply *invoice* to try again") is stored in the conversation. Verified by S09.

### 5.6 Redis unavailable

The gateway stores and NOTIFYs without Redis; the per-phone rate limit falls back to a Postgres count. The dispatchers keep running; arq exits and is restarted with backoff. AI caps fail closed, so AI-mode schools get MENU answers (`FALLBACK_MENU`, reason `AI_CAP*`). History is rebuilt from the logs. Nothing is replayed when Redis returns. Verified by S06 and S19.

### 5.7 Out-of-order receipts

`delivery_status` is derived from all of a part's events: read > delivered > failed (settled) > sent. A `failed` alongside `delivered`/`read` sets `status_conflict` and no correction is sent. Verified by S08 (five orderings).

---

## 6. Component responsibilities

| Component | Status | Responsibility | Never does |
|---|---|---|---|
| Gateway | BUILT (flag-on path) | Verify HMAC, filter to our business number, dedupe, rate limit, store inbound with `provider_ts` + NOTIFY; store our receipts; 200 / 503 | Run the bot, call Meta, enqueue (flag on) |
| Worker supervisor | BUILT | Run both dispatchers and arq; restart arq with backoff; exit 1 if a dispatcher dies; refuse to start on a schema-head mismatch | Business logic |
| InboundDispatcher | BUILT | LISTEN + poll, head-of-line claims, heartbeat, deadlines, backlog verdict, retry / DEAD | Send to Meta |
| `pipeline.run_turn` | BUILT | Inbound steps, gates, `TurnContext`, router, engine, composer → `Plan` | Send, commit domain state, write after losing its claim |
| `claims.commit_plan` | BUILT | The fence: parts, turn row, effects, conversation update, inbound `DONE`, NOTIFY; history cached after commit | Accept a plan for another number or school |
| Guards | RETAINED (extracted) | The legacy gate order, unchanged; STOP/START deferred to plan effects in v2 | — |
| Router | BUILT | Deterministic pre-routing (section 6.1) | Call the LLM |
| MENU engine | BUILT | Menu ids, pickers, capabilities, shared cards | — |
| AI engine | BUILT | Bounded tool loop through the LLM port ending in `respond`; caps; breaker; MENU fallback | Render values itself; write Redis during the turn |
| Capability runtime | BUILT | Validate, authorise, run under timeout and tenant scope, typed result + facts, error taxonomy, audit rows | Hold domain rules (services do) |
| Composer | BUILT | Validate `respond`, substitute facts, render cards, fixed no-answer texts, prose check | Accept values not in the fact table |
| OutboundDispatcher | BUILT | Lease recovery, receipt matching, `UNKNOWN` reconciliation, part claims, re-checks, render, attempts, one call, outcome, corrections, delivery summary | Re-run the LLM |
| Knowledge service | BUILT | Versioned, approved articles; staleness; FTS with thresholds; citations | Answer fee or attendance questions |

### 6.1 Router order

The first match handles the message:

1. Meta system events, 2. LINK code, 3. STOP/START, 4. school picker tap, 5. `cancel` inside a flow, 7. Contact-flow step — handled by `inbound_steps` and `guards` before the router.
6. Answer to a pending clarification (`clarify:` button) → `clarify`.
8. Failed-delivery retry shortcut (pending `RETRY_DELIVERY`) → `retry`.
9. Menu interactive id → MENU (even in AI mode) → `menu`.
10. Media outside a flow → the mode's engine with a placeholder → `media`.
11. Free text → AI (AI mode, configured) or MENU → `ai` / `menu`.

No per-message intent classifier (ADR-3). Intents are recorded afterwards from the capabilities called (`whatsapp_bot_turns.intents`).

---

## 7. Capabilities and tools

### 7.1 Layers

```
Domain services (portal) ── billing_service, attendance_service, report_service, event_service,
        ▲                   announcement_service, contact_service, parent_dashboard_service, knowledge_service
        │
capabilities/runtime.execute ── validate → authorise → wait_for(timeout) under tenant scope →
        ▲          ▲              typed result + facts → error taxonomy → audit row (ai_tool_calls)
        │          │
  engines/menu   ai_adapter (generated JSON schemas, child handles, per-turn limits, model-visible errors)
```

Shared: authorisation (parent, active, opted in, verified, plan and tenant features, child in context, `_verify_parent_owns_child`), validation, business rules, timeouts, audit, errors, cards. Not shared: the interaction model.

### 7.2 Execution contract

| Step | Where | Rule |
|---|---|---|
| Resolve the child | `ai_adapter` | The handle must be one of this turn's `TurnContext.children`; another family's handle, a UUID or a name → `NOT_ALLOWED` before any capability runs |
| Validate | capability request model (`extra="forbid"`) | The schema the model saw is advisory |
| Authorise | `runtime.execute` | Role, active, opted in, verified, features, child ownership |
| Limit | `ai_adapter` | `max_per_turn` per tool (default 5), `MAX_TOOL_CALLS = 12` per turn, identical calls answered from the first result |
| Execute | `runtime.execute` | `asyncio.wait_for(timeout_s)` under `without_bypass()` + `tenant_scope(tenant_id)` |
| Audit | `runtime` → `ai_tool_calls` | `whatsapp_message_id`, `claim_id`, `source` (`AI`/`MENU`), `duration_ms`, `error_class`, args hash. Written in its own short transaction (`flush_audit`), so a fenced-out turn still leaves its audit trail |
| Return | `ai_adapter` | Fact ids + display strings + card / deliverable ids, or a fixed message per error code |

### 7.3 Catalogue (as built)

| Capability | Kind | AI tool | Notes |
|---|---|---|---|
| `children` | READ | `get_my_children` | `parent_dashboard_service.load_children` (made public) |
| `fee_balance` | READ | `get_fee_balance` | Requires `billing` |
| `payment_history` | READ | `get_payment_history` | Statement |
| `attendance_history` | READ | `get_attendance` | ≤ 30 days |
| `latest_report` | READ | `get_latest_report` | Finalised only |
| `class_teacher` | READ | `get_teacher` | |
| `announcements` | READ | `get_announcements` | Body untrusted + sanitised |
| `school_events` | READ | `get_school_events` | `event_service`; description untrusted + sanitised |
| `school_information` | READ | `get_school_information` | Contact settings + tenant contact fields |
| `invoice_pdf` | DELIVERABLE | `prepare_invoice_pdf` | Returns a recipe |
| `report_pdf` | DELIVERABLE | `prepare_report_pdf` | Returns a recipe |
| `photos` | DELIVERABLE | `prepare_photos` | Returns recipes (≤ 10) |
| `contact_school` | DRAFT | `draft_message_to_school` | Parent confirms with Send (flow) |
| `knowledge_search` | KNOWLEDGE | `search_school_knowledge` | Offered only when the school has a servable article |

Recipes (internal ids, never LLM-supplied): `invoice_pdf {student_id, invoice_id, parent_id, tenant_id}`, `report_pdf {student_id, report_id, parent_id, tenant_id}`, `photo {student_id, file_entity_id, parent_id, tenant_id, caption}`. They are rendered by the outbound dispatcher at send time (section 13.3).

### 7.4 Error taxonomy (`wa_bot/errors.py`)

Business errors (expected; don't count toward the breaker): `NO_DATA`, `NOT_FOUND`, `NOT_ALLOWED`, `FEATURE_DISABLED`, `INVALID_INPUT`, `LIMIT_REACHED`. Failures: `DEPENDENCY_UNAVAILABLE`, `TIMEOUT`, `RATE_LIMITED`, `INTERNAL`. Each has a fixed model-visible message; no exception text reaches the model. In the inbound dispatcher, a `CapabilityError` that escapes a turn with `DEPENDENCY_UNAVAILABLE`, `TIMEOUT` or `RATE_LIMITED` is retryable; any other is `INTERNAL`.

### 7.5 Sequential execution

Capability calls in a turn are sequential (one `AsyncSession`; reads take milliseconds against seconds per model call; PDF rendering is in the outbound dispatcher).

---

## 8. Response truthfulness

### 8.1 Facts and cards

Facts (`facts.py`): `MONEY, DATE, DATETIME, INVOICE_REF, STATUS, COUNT, PERCENT, NAME, NO_DATA, UNTRUSTED_TEXT`, each with an id (`f1`…), child handle, typed value, app-rendered `display` and source capability. Knowledge facts carry provenance (article id, version, effective date, ref) as their value; the model sees only the display text. Cards (`cards.py`) render balance, attendance, report, teacher, payment history, events and announcements deterministically in `en`/`af`; MENU and AI render the same card for the same data.

### 8.2 The `respond` tool

```json
{"message": "Here's Sipho's account. The balance is {f1}.",
 "cards": ["balance:c2"], "deliverables": ["d1"],
 "needs_clarification": null, "no_answer": null}
```

- `message`: prose with `{fN}` placeholders only.
- `needs_clarification`: `{kind: CHILD_CHOICE | INVOICE_CHOICE | FREE_TEXT, question, options}` → buttons.
- `no_answer`: `{reason: NOT_SUPPORTED | NO_DATA | OUT_OF_SCOPE | KNOWLEDGE_NOT_FOUND}` → a fixed translated text (`composer.fixed_text`) with a Contact-the-school button where relevant.

### 8.3 Composition rules (the guarantee)

1. Every placeholder names a fact from this turn for a child in context.
2. Card and deliverable references exist and belong to the context's children.
3. The app substitutes `display` and renders cards.
4. On rejection: one regeneration; on a second rejection the deterministic fallback (a neutral intro plus the cards of every READ result this turn; else MENU). The turn records `respond_rejections`, `prose_check_failed` and outcome `FALLBACK_MENU` / reason `RESPOND_REJECTED`.
5. A `NO_DATA` or error result can be mentioned only through its card or `no_answer`.

### 8.4 Defence in depth

The lexical check rejects, outside placeholders: currency symbols and amounts, amounts and dates in words, date patterns, invoice-number patterns, multi-digit numbers and a status lexicon in English and Afrikaans. Composer rejections are logged as fixed problem codes, never model text. Residual risk: prose that conveys a status without the lexicon (section 24).

---

## 9. Conversation state

### 9.1 `TurnContext`

Frozen, slotted and deep-immutable (`context.py`, `_frozen.py`): no `dict`/`list`/`set` fields, checked in `__post_init__`. `children` is rebuilt every turn from live `parent_students` links. Changes produce a new context via `dataclasses.replace`.

### 9.2 Where state lives

| State | Store | If lost |
|---|---|---|
| AI text history | Redis 24 h (cache), written only after a committed plan | Rebuilt from the inbound and outbound logs |
| School-picker choice | Redis | Picker asked again |
| Rate counters, AI caps, breaker | Redis | Rate limit → Postgres count (flag on); caps fail closed; breaker → per-process state |
| Active child, pending clarification / retry shortcut, Contact-the-school flow (flag on) | `whatsapp_conversations` | Durable |
| Contact-the-school flow (flag off) | Redis 30 min, in-memory fallback | Lost on Redis loss (legacy) |
| Work, turns, parts, attempts, events | Postgres | Durable |

### 9.3 `whatsapp_conversations`

`UNIQUE (tenant_id, user_id)`; composite foreign keys `(tenant_id, user_id) → users (tenant_id, id) ON DELETE CASCADE` and `(tenant_id, active_child_id) → students (tenant_id, id) ON DELETE SET NULL (active_child_id)`; tenant RLS. Writes are optimistic (`version = version + 1 WHERE version = :expected`; first insert races on the unique key). A lost race raises `ConversationConflictError` (a `StateConflictError`): the whole plan rolls back and the turn is re-run after 2 s ±20 %. Expired `pending` / `flow` are ignored on read. Two writes happen outside a plan, versioned the same way: the Contact-the-school Send checkpoint and `record_retry_shortcut`. Rows untouched for 30 days are deleted by `whatsapp_retention` (`conversation.purge_idle`); the POPIA orphan clean-up deletes a soft-deleted parent's rows (`conversation.delete_for_user` from `student_service`).

TTLs (`timing.py`): clarification 30 min, contact flow 30 min, retry shortcut 24 h (never past the window), idle purge 30 days.

---

## 10. Workflow execution

| Type | Examples | Persistence | After a crash |
|---|---|---|---|
| Deterministic flows | LINK, STOP/START, picker, contact flow, clarification, retry shortcut | `whatsapp_conversations` + `Plan.effects`, fenced | State is read at the start of each turn; effects commit with the plan |
| Bounded agent turn | AI loop | None mid-turn | No plan committed → the turn re-runs (reads are idempotent); committed → parts are delivered and the model is not re-run |
| Contact the school Send | Thread creation | Checkpointed marker + thread | A replayed Send acknowledges the existing thread |
| Delivery | All parts | Parts, attempts, events | Section 13 |

No workflow engine: the longest process is a 30-minute contact draft (ADR-2).

---

## 11. Knowledge

Policy prose only. Structured facts (hours, contacts, fees, attendance) come from READ capabilities.

- **Table** `knowledge_articles` (section 19): versions as rows (`article_key` + `version`), at most one `PUBLISHED` per key, body ≤ 8000 characters, `search` tsvector (GIN), tenant RLS.
- **Lifecycle:** `DRAFT → IN_REVIEW → PUBLISHED → ARCHIVED`. Publishing archives the previous published version in the same transaction. Editing a published article creates a new draft version. Approve and new-version take a per-article advisory lock. Approve refuses a future-dated version while another is published.
- **Approval:** a `SCHOOL_ADMIN` approves; with two or more active admins the approver must differ from the author (`tenant.settings.knowledge.require_second_approver`, default on).
- **PDF import:** `pypdf` in a worker thread, 60 s deadline, two parses per process; proposes one draft per page (a page over 8000 characters is split; at most 200 drafts); a person always reviews.
- **Languages by jurisdiction:** Afrikaans articles only for schools whose country is South Africa (`CountryProfile.languages`); elsewhere authoring, import and approval of `af` are refused, existing `af` articles are not served, search is English only, and the bot replies in English only.
- **Eligibility:** published, not deleted, `effective_from ≤ today ≤ effective_to` (school's local date), `review_due_at ≥ today`, `stale_reason` null, source file still exists.
- **Staleness:** deleting the source file marks its articles `SOURCE_DELETED` (`file_service`); importing a replacement PDF marks them `SOURCE_REPLACED` (`knowledge_service`); the daily `knowledge_staleness` job (01:45 UTC, schools with `whatsapp_ai_enabled`) marks `REVIEW_OVERDUE` with conditional `UPDATE … RETURNING` and notifies the admins.
- **Search** (`SEARCH_CONFIGS`): `en` = `english`, `min_rank 0.75`, `min_coverage 0.25`; `af` = `dutch` + accent folding + Afrikaans stop list, `min_rank 0.75`, `min_coverage 0.34`; both with trigram typo correction (`fuzzy_min_similarity 0.45`) computed in the app. A hit needs both thresholds. No hit in the parent's language → the other language, translated by the model with the citation. Still nothing → `KNOWLEDGE_NOT_FOUND`: "I couldn't find that in the school's information. The school office can help." with a Contact-the-school button.
- **Citations:** excerpts are `UNTRUSTED_TEXT` facts, sanitised and capped, carrying title, version and effective date.
- **UI/API:** `/settings/knowledge` (SCHOOL_ADMIN) and `/api/v1/knowledge` (list, create, settings, search, sources, import-pdf, get, versions, update, submit, return-to-draft, approve, archive, new-version, renew-review, delete), behind `require_feature("whatsapp_ai_enabled")`.
- **Evaluation** (`scripts/eval_knowledge_search.py`, 2026-12-03): en hit@3 0.943, af 0.889, cross-tenant hits 0 (pgvector trigger not met). No-answer precision en 0.850, af 0.773 (target 0.9 **not met**); no-answer recall en 0.944, af 0.944.

---

## 12. Inbound processing and recovery

### 12.1 States

```mermaid
stateDiagram-v2
    [*] --> RECEIVED: webhook commit + NOTIFY wa_work
    RECEIVED --> PROCESSING: claim (claim_version+1, claim_id, lease 60 s)
    RETRY_WAIT --> PROCESSING: next_attempt_at reached
    PROCESSING --> PROCESSING: lease expired, re-claimed (fencing)
    PROCESSING --> DONE: fenced commit_plan (outcome recorded, parts or none)
    PROCESSING --> SKIPPED: superseded (fenced)
    PROCESSING --> RETRY_WAIT: recoverable failure, attempts below 3
    PROCESSING --> DEAD: attempts exhausted, INTERNAL twice, or re-claimed past the last attempt
    DEAD --> RECEIVED: admin re-run (whatsapp_inbound_requeue)
    DONE --> [*]
    SKIPPED --> [*]
```

`processed_at` is set on `DONE`, `SKIPPED` and `DEAD` (and cleared by a re-queue), so the admin feed and retention keep working.

### 12.2 Claim

1. **Candidates** (outside the lock): per sender (`DISTINCT ON (from_phone)`), the head of unfinished rows by `(provider_ts, created_at, id)` that is claimable (`RECEIVED`, `RETRY_WAIT` due, or `PROCESSING` with expired lease), excluding senders with another row `PROCESSING` under a live lease; oldest first, `LIMIT` = free slots (≤ `CLAIM_BATCH` 20).
2. **Per sender, one short transaction:** `pg_advisory_xact_lock(hashtextextended('wa-in:<digits>', 0))`, re-read the head, then `UPDATE … SET status='PROCESSING', claim_version+1, claim_id, claimed_at=now(), lease_until=now()+60 s, attempts+1 WHERE id=:head AND claim_version=:seen AND <claimable> AND NOT EXISTS (<other live PROCESSING row for the sender>)`.

### 12.3 Fence and heartbeat

Every later write carries `id = :id AND claim_id = :claim_id AND status = 'PROCESSING' AND lease_until > now()`. The heartbeat (every 15 s, on its own engine connection, never the turn's session) renews the lease only while `claimed_at + 90 s > now()`. The dispatcher cancels the turn when the heartbeat returns no row, or when no renewal has been confirmed for one lease length. The pipeline also checks the fence before effects (Contact-the-school steps, AI engine start); a lost claim ends the turn as `NO_REPLY` / `NOT_CLAIMED`.

### 12.4 `commit_plan`

One transaction: routing check (`to_phone` = claimed sender; `user_id` in `tenant_id`) → inbound `DONE` under the fence (sets `tenant_id`, `matched_user_id`, `processed_at`) → parts (`outbound.parts.insert_planned_parts`, `ON CONFLICT (dedupe_key) DO NOTHING`, with the gate snapshot and `deliver_before`) → turn row → effects (LINK redaction / redemption, STOP / START on the accounts still on that number) → conversation update → `NOTIFY wa_send` (if parts) and `NOTIFY wa_work`. Fenced out → `False`, nothing written. After commit: clear AI history on STOP; cache `Plan.history`.

### 12.5 Backlog rules (before the turn)

- **Supersede** (`pipeline.is_supersedable`): an older menu tap, greeting or question with a newer message from the same number within `CATCH_UP_WINDOW_S` (1 h) that is still unfinished, or already `DONE` when Meta delivered the older one late, is `SKIPPED`. Never superseded: system events, LINK codes, STOP/START, media, Contact-the-school steps, or anything while the sender is in that flow. The surviving reply gets the catch-up / "Sorry for the slow reply." prefix when the parent wrote more than 2 minutes earlier.
- **Stale:** older than `STALE_REPLY_S` (6 h) by `provider_ts` → `DONE`, outcome `NO_REPLY`, reason `STALE_BACKLOG`, no parts. STOP/START still run; an unredeemed LINK code is redacted.
- **Window closed at plan time** → `NO_REPLY` / `NO_PERMITTED_CHANNEL`.

### 12.6 Failure classes

| Outcome | Cases |
|---|---|
| `RETRY_WAIT` (`last_error_class`) | `DB_ERROR` (SQLAlchemy / DBAPI / OS errors), `TURN_DEADLINE` (90 s exceeded), `DEPENDENCY_UNAVAILABLE` / `TIMEOUT` / `RATE_LIMITED` from a capability, first `INTERNAL`, `STATE_CONFLICT` (re-run after 2 s), a failed backlog check |
| Lease expiry, then re-claim | Dispatch task timeout (120 s), worker crash, lost heartbeat |
| `DONE` with a turn outcome | Every decided answer, including OFF mode, unknown sender (`NO_MATCH`), staff number, rate limit (`RATE_LIMITED`), opted out, unverified, onboarding already sent (`ONBOARDING_RECENT`), system event, stale, no permitted channel |
| `DEAD` | Attempts exhausted (3), `INTERNAL` on two consecutive attempts, or re-claimed after the last attempt's lease ran out |

`DEAD` writes, in one transaction: the status, a `job_dead_letters` row (`whatsapp_inbound_requeue`, kwargs `{"inbound_id": …}`, bumped if already open), a `FAILED` turn row, LINK-code redaction and, while the window is open, one apology part (`in:<id>:apology`, "Sorry, I couldn't answer that. Please try again or tap Contact the school."). The apology is planned in a savepoint so its failure never blocks `DEAD`.

### 12.7 Three separate outcomes

| Field | Values | Meaning |
|---|---|---|
| `whatsapp_inbound_messages.status` | `RECEIVED, PROCESSING, RETRY_WAIT, DONE, SKIPPED, DEAD` | Has the message been handled? |
| `whatsapp_bot_turns.outcome` + `reason` | `REPLIED_AI, REPLIED_MENU, REPLIED_FLOW, FALLBACK_MENU, NO_REPLY, FAILED` | What did we decide to say? |
| `whatsapp_bot_turns.delivery_summary` | `PENDING, COMPLETE, PARTIAL, UNDELIVERED, UNCERTAIN, NONE` | Did it reach Meta / the phone? |

`DONE` means planned, not delivered. A delivery problem never re-runs the turn. One turn row exists per attempt that reached `commit_plan` or `mark_dead` (`claim_id` unique).

---

## 13. Outbound delivery lifecycle

### 13.1 Guarantees

| Property | Provided? | How |
|---|---|---|
| Local idempotency | Yes | `dedupe_key` unique; attempt row before every call; transitions conditional on the part claim |
| Meta API idempotency | No | `/messages` has no idempotency key; `biz_opaque_callback_data` is for correlation |
| At-least-once attempt | Yes, within limits | Until accepted, rejected, cancelled, expired or attempts exhausted |
| Duplicates | Bounded | Only after an ambiguous outcome with no receipt in 120 s, only duplicate-tolerant parts (all current parts), at most one ambiguous retry per part (≤ 2 copies) |
| Loss | Possible, always recorded | `FAILED`, `CANCELLED`, `EXPIRED` with `failure_reason` |

### 13.2 Part state machine

```mermaid
stateDiagram-v2
    [*] --> PENDING: commit_plan / correction / apology
    PENDING --> SENDING: head-of-line part claim
    RETRY_WAIT --> SENDING: next_attempt_at reached
    SENDING --> ACCEPTED: 200 with wamid
    SENDING --> RETRY_WAIT: not sent (connect error, 429/throughput, auth, upload/transient render failure, pre-call failure)
    SENDING --> FAILED: rejected 4xx, render failed twice, upload rejected, not found, attempts exhausted
    SENDING --> UNKNOWN: ambiguous (timeout after write, 5xx, 200 without wamid, call overrun) or lease expired with an attempt row
    SENDING --> CANCELLED: gate failed at send time, recipe not allowed, no recipient
    SENDING --> EXPIRED: 131047, window closed or stale at re-check
    UNKNOWN --> ACCEPTED: receipt for the attempt (or wamid)
    UNKNOWN --> RETRY_WAIT: window passed, duplicate-tolerant, first ambiguity, attempts left, before deliver_before
    UNKNOWN --> FAILED: otherwise (UNCERTAIN)
    RETRY_WAIT --> EXPIRED: next attempt would be past deliver_before
```

`failure_reason` values: `UNCERTAIN`, `ATTEMPTS_EXHAUSTED`, `WINDOW_CLOSED`, `STALE`, `RENDER_FAILED`, `NOT_FOUND`, `RECIPE_NOT_ALLOWED`, `INVALID_PART`, `UPLOAD_REJECTED`, `USER_INACTIVE`, `OPTED_OUT`, `NOT_VERIFIED`, `TENANT_BLOCKED`, `NO_RECIPIENT`, or a Meta label (`META_<code>`, `HTTP_<status>`) for a rejection. Delivery status (`NONE, SENT, DELIVERED, READ, FAILED`) is a separate column.

### 13.3 Parts and recipes

A part row (`whatsapp_outbound_messages`) carries `inbound_message_id`, `part_seq`, `kind` (`text, interactive_buttons, interactive_list, document, image, correction, apology`), `dedupe_key`, `payload` (buttons / list / recipe / `_gate` snapshot), `body_text`, `duplicate_tolerant`, `deliver_before = min(planned_at + 6 h, window close)` and `planned_claim_version`. Media is rendered at send time through the bot tools as the recipe's school (`without_bypass` + `tenant_scope`), re-authorising parent → child; an uploaded `media_id` is stored on the attempt and reused for 24 h.

**Ordering:** per recipient, only the head part may be claimed: the oldest open part (`PENDING, SENDING, RETRY_WAIT, UNKNOWN`) by `(created_at, part_seq NULLS FIRST, id)`, under `pg_advisory_xact_lock('wa-out:<phone>')`. So text goes before its document, earlier inbounds before later ones, and an `UNKNOWN` part holds its recipient's queue until reconciled (≤ 120 s).

### 13.4 One pass of the dispatcher

1. **Lease recovery:** `SENDING` past its lease → with a `PENDING` attempt row: attempt `AMBIGUOUS` (`LEASE_EXPIRED`), part `UNKNOWN`; without: a `NOT_SENT` attempt (`PRECALL_LEASE_EXPIRED`) and the normal retry delay.
2. **Receipts:** `receipts.process_unmatched`.
3. **Reconciliation:** `UNKNOWN` past `reconcile_until` → evidence for any attempt → `ACCEPTED`; else the retry rule (13.1).
4. **Claims:** up to `CLAIM_BATCH` heads; lease 45 s (text) / 120 s (media).
5. **Send** (≤ `SEND_CONCURRENCY` at once): re-checks (staleness, window, gates), render / upload for media — all bounded by the lease minus `PRE_CALL_MARGIN_S`; then the attempt row (`PENDING`, new `attempt_id`) committed; one `send_once` call (15 s HTTP timeout, own bound); the outcome applied under the part claim; corrections and the turn summary refreshed.

### 13.5 Classifying one send (`whatsapp_service.classify_response` / `classify_exception`)

| Outcome | Class | Part |
|---|---|---|
| 200 with wamid | `ACCEPTED` | `ACCEPTED` |
| 200 without wamid | `AMBIGUOUS` (`NO_WAMID`) | `UNKNOWN` |
| 429, or Meta 130429 / 131056 / 80007 / 4 | `NOT_SENT` (`RATE_LIMITED`), delay ≥ max(`Retry-After`, 6 s) | `RETRY_WAIT` |
| 5xx | `AMBIGUOUS` (`HTTP_<status>`) | `UNKNOWN` |
| 401 or Meta 190 | `NOT_SENT` (`AUTH`) | `RETRY_WAIT` |
| Meta 131047 | `REJECTED`, window closed | `EXPIRED` / `WINDOW_CLOSED` |
| Other 4xx | `REJECTED` (`META_<code>`) | `FAILED` |
| `ConnectError`, `ConnectTimeout`, `PoolTimeout`, `UnsupportedProtocol` | `NOT_SENT` | `RETRY_WAIT` |
| `ReadTimeout`, `WriteTimeout`, `RemoteProtocolError`, `ReadError`, `WriteError`, other transport errors, call overrun | `AMBIGUOUS` | `UNKNOWN` |

### 13.6 Receipts

- The gateway keeps only receipts for the configured business number and hands them to `receipts.ingest_status_payload` (under `rls_bypass`), which inserts each verbatim (`ON CONFLICT` on `(meta_message_id, status, meta_timestamp)` NULLS NOT DISTINCT) and NOTIFYs `wa_send`. A storage failure returns 503 so Meta retries.
- `attempt_id` from `biz_opaque_callback_data` is kept only if the receipt's recipient and wamid agree with that attempt.
- `process_unmatched` matches by attempt id, else by the attempt's wamid, else (legacy and template sends) by the log row's wamid; then derives `delivery_status` and `status_conflict`, settles `UNKNOWN`, plans corrections and refreshes the summary. A `failed` event is matched only after 60 s. Unmatched events are retried for 10 minutes (newest first, 200 per pass, per-process backoff) and kept 7 days.

### 13.7 Corrections

Trigger: a document / image part ends `FAILED` (any reason) or `EXPIRED`, or its delivery status settles `FAILED`, while an earlier text part of the same inbound was `ACCEPTED`. Insert `correction:<failed part id>` `ON CONFLICT DO NOTHING`; at most 2 per inbound (serialised by a per-inbound transaction advisory lock), the last one names every still-uncorrected attachment; window must be open; a correction is never corrected. Text (en/af): "I couldn't send {things} just now. Reply *{keyword}* to try again, or open it at classup.co.za/…" A new correction stores the retry shortcut. Corrections don't count toward the delivery summary.

### 13.8 The 24-hour window and staleness

`window.closes_at = max(provider_ts of inbound from that number) + 24 h`. Checked at plan time (`NO_PERMITTED_CHANNEL`), in `deliver_before`, before every send attempt, and backstopped by Meta 131047. Bot answers are never sent as templates. Template notifications (`parent_notifier`) keep their own path and are logged in the same table with `kind` NULL; they never enter the part queue. Lead ruling: no post-window apology template — a part whose window closed ends `EXPIRED`.

### 13.9 Send-time re-checks (`outbound/gates.py`)

`user_active`, `opted_in`, `verified` (for this number) and `tenant_ok` (school active, subscription grants access, plan and school WhatsApp on). Text parts: cancelled only when a gate that held at planning no longer holds. Media parts: every gate must hold; a recipe for another recipient or school is refused.

### 13.10 Delivery summary

Derived from the inbound's parts (corrections excluded): `PENDING` while any part is open; `COMPLETE` when all accepted and none settled `FAILED`; `PARTIAL` when some reached the parent and some definitely did not; `UNCERTAIN` when some ended `FAILED`/`UNCERTAIN` without later positive evidence; `UNDELIVERED` when nothing reached the parent; `NONE` when there was nothing to send.

---

## 14. Timing and retry policies (single source: `app/services/wa_bot/timing.py`)

| Constant | Value | Relationship / use |
|---|---|---|
| `INBOUND_LEASE_S` | 60 s | ≥ 4 × heartbeat (checked at import) |
| `HEARTBEAT_S` | 15 s | |
| `TURN_DEADLINE_S` | 90 s | `asyncio.wait_for` on the turn; heartbeat never extends past `claimed_at + 90 s` |
| `DISPATCH_TASK_TIMEOUT_S` | 120 s | > turn deadline (checked) |
| `MAX_OWNERSHIP_S` | 150 s | deadline + one lease: worst case before re-claim |
| `INBOUND_MAX_ATTEMPTS` | 3 | |
| `INBOUND_RETRY_DELAYS_S` | 30 s, 120 s | ±20 % jitter (`INBOUND_JITTER`) |
| `STATE_CONFLICT_RETRY_S` | 2 s | ±20 %; a lost state race |
| `PART_LEASE_TEXT_S` | 45 s | ≥ HTTP timeout + margin (checked) |
| `PART_LEASE_MEDIA_S` | 120 s | render + upload + send |
| `SEND_HTTP_TIMEOUT_S` | 15 s | one `/messages` call |
| `PRE_CALL_MARGIN_S` | 10 s | pre-call phase ends this long before the lease |
| `UNKNOWN_RECONCILE_S` | 120 s | receipt window after an ambiguous outcome |
| `PART_MAX_ATTEMPTS` | 3 | |
| `PART_RETRY_DELAYS_S` | 5 s, 30 s | full jitter, never below `Retry-After` |
| `RATE_LIMIT_MIN_DELAY_S` | 6 s | 429 / throughput without `Retry-After` |
| `RECEIPT_SETTLE_S` | 60 s | before a `failed` receipt is acted on |
| `UNMATCHED_EVENT_RETRY_S` | 600 s | unmatched receipts re-tried |
| `UNMATCHED_EVENT_KEEP_S` | 7 days | then purged |
| `MAX_CORRECTIONS_PER_INBOUND` | 2 | |
| `POLL_INTERVAL_S` | 5 s | both dispatchers, fallback to NOTIFY |
| `TURN_CONCURRENCY` | 5 | turns per inbound dispatcher |
| `SEND_CONCURRENCY` | 5 | sends per outbound pass |
| `CLAIM_BATCH` | 20 | |
| `CATCH_UP_WINDOW_S` | 1 h | backlog supersede |
| `STALE_REPLY_S` | 6 h | no reply / part expiry |
| `WINDOW_S` | 24 h | Meta customer-service window |
| `CLARIFY_PENDING_TTL_S`, `CONTACT_FLOW_TTL_S` | 30 min | |
| `RETRY_SHORTCUT_TTL_S` | 24 h | |
| `CONVERSATION_IDLE_PURGE_S` | 30 days | |

Other retry policies:

| Where | Policy |
|---|---|
| Media render | Retried once (`MAX_RENDER_FAILURES = 2`), then `FAILED` / `RENDER_FAILED` |
| Uploaded media reuse | `MEDIA_REUSE_S = 24 h` |
| Unmatched receipt backoff | 5 s doubling to 60 s per event, per process |
| arq restart (`worker_runtime`) | 5 s doubling to 60 s, ±20 %; a run ≥ 60 s resets the backoff |
| Inbound LISTEN reconnect (`PgListener`) | doubling backoff with ±20 % jitter; ping on every interval; polling covers the gap |
| Outbound LISTEN reconnect | 1 s doubling to 60 s |
| LLM breaker | 5 dependency failures in 60 s → open 120 s |
| AI loop | 10 iterations, 15 s per call, 30 s per loop (`WHOLE_LOOP_TIMEOUT_S`), BadRequest → clear history → retry once |
| Legacy `_post` | 0.5 s, 2 s retries for connect errors, 429, 5xx only |

---

## 15. Worker configuration and runtime

- **Start:** `python scripts/startup.py worker` (or `WORKER_MODE=true`). With `WA_PIPELINE_V2` on it sets `CLASSUP_PROCESS=worker` and execs `python -m app.worker_runtime`; off, it execs `arq app.worker.WorkerSettings`. No migrations in the worker.
- **Supervisor** (`app/worker_runtime.py`): configures logging and Sentry; with the flag off runs arq only. With the flag on: `check_schema_head()` (the database `alembic_version` must equal the code's heads, else it refuses to start), `wait_for_db` (30 s), then runs `wa-inbound` (`InboundDispatcher`), `wa-outbound` (`OutboundDispatcher`) and `arq` (built from `WorkerSettings` with `handle_signals=False`: max_jobs 10, job_timeout 300 s, health_check_interval 60 s). SIGTERM / SIGINT stop cleanly (exit 0). A dispatcher that stops exits the process with 1 so the platform restarts it.
- **Healthcheck:** `scripts/healthcheck.py` treats a container whose PID 1 runs `app.worker_runtime` as a worker (always healthy); Railway has no healthcheck on the worker.
- **Variables:** the worker needs the same `WA_PIPELINE_V2` value as the web, plus the web's `DATABASE_URL`, `REDIS_URL`, `APP_*`, `SETTINGS_ENCRYPTION_KEY`, `R2_*` and `ANTHROPIC_API_KEY` (if not stored in `/admin/ai-config`).
- **One worker process per environment** is the tested configuration. Several are safe by construction (claims, fences, advisory locks), but `scripts/wa_load_test.py` has not benchmarked separate processes (QA-R-04).
- **Connection budget per worker process:** pool `DATABASE_POOL_SIZE` 10 + `DATABASE_MAX_OVERFLOW` 5. Up to 5 turns (each a session plus short heartbeat / audit connections), 5 sends, claim transactions, the outbound LISTEN connection (pooled) and arq jobs share it; the inbound LISTEN connection is outside the pool. The load test saturated 15/15 (section 24).
- **Development:** `WA_DISPATCH_IN_WEB=true` with `WA_PIPELINE_V2=true` runs both dispatchers as lifespan tasks of a single uvicorn process (warning logged; refused with `APP_ENV=production`).

---

## 16. Redis outage behaviour

| Concern | Flag off (legacy) | Flag on |
|---|---|---|
| Webhook storage | Works | Works (Postgres only) |
| Dispatch | `enqueue` falls back to an in-web task (lost on restart) | NOTIFY + poll; no Redis |
| Per-phone / per-user rate limit (30/min) | Fails open | Postgres count over the last minute (`ai_telemetry._count_recent_inbound`); a failing count allows (logged) |
| Sender ordering | Per-process lock fallback | Head-of-line claims (Postgres) |
| AI caps | Fail closed → MENU | Same (`FALLBACK_MENU`, `AI_CAP_*`) |
| AI history | Empty | Rebuilt from the message logs |
| School picker choice | Asked again | Asked again |
| Contact flow state | In-memory fallback (not shared) | Durable in `whatsapp_conversations` |
| LLM breaker | — | Per-process state |
| arq | Process exits, Railway restarts it | Supervisor restarts arq with backoff; dispatchers keep running; scheduled jobs pause and catch up (idempotent) |
| On recovery | — | Nothing to replay for WhatsApp |

---

## 17. WhatsApp webhook configuration

- **Callback URL:** `https://<APP_BASE_URL host>/api/v1/whatsapp/webhook`; verify token from `/admin/whatsapp-settings` (env fallback `WHATSAPP_VERIFY_TOKEN`); app secret for HMAC (`WHATSAPP_APP_SECRET` or the stored setting). Exempt from auth and tenant middleware; HMAC is the authentication (fail closed).
- **Webhook field:** subscribe the WhatsApp Business Account to the **`messages`** field. Meta delivers both inbound messages and message **status updates** (`value.statuses`: `sent`, `delivered`, `read`, `failed`) on that field; there is no separate status field to enable. With the flag off, statuses are acknowledged and discarded; with the flag on they are stored.
- **Business number filter:** messages and receipts are processed only when `value.metadata.phone_number_id` is the configured phone number id; receipts for another number on the same Meta app are dropped (`Ignoring N WhatsApp delivery receipt(s) for an unexpected business number`).
- **`biz_opaque_callback_data`:** every v2 send sets it to the attempt UUID (`whatsapp_outbound_attempts.attempt_id`, no PII, ≤ 512 characters). Meta echoes it on status callbacks; it is correlation, not proof (section 13.6). **Verify on staging** (appendix A1) that the field comes back on receipts for text, interactive, document and image sends before enabling the flag in production; without it, `UNKNOWN` parts can only be settled by wamid.
- **Response codes:** 200 once stored (duplicates too); 503 when the inbound or receipt store fails, so Meta retries. Bad signature → rejected.

---

## 18. Security and tenant isolation

Trust boundaries are as in revision 2: webhook bodies, parent text, LLM output, staff text, knowledge articles, Redis contents and receipts are untrusted; the HMAC-verified phone, the matched `User` row, its `tenant_id`, children from live links, plan and tenant features and typed facts are decided in code.

| Threat | Control (as built) |
|---|---|
| Forged webhook or receipt | HMAC fail-closed; business-number filter; receipts only update parts we created; a receipt contradicting its attempt id matches by wamid only |
| Recycled SIM | LINK possession proof; `verified` re-checked at send time |
| Multi-school confusion | Picker; one `(tenant_id, user_id)` conversation per school (composite FKs) |
| Cross-tenant leakage | RLS on tenant tables; capabilities under `without_bypass` + `tenant_scope`; recipes rendered as the school and checked against the part's recipient and school; `commit_plan` routing check; tests in `tests/test_security/` (MENU and AI) |
| Unrelated child | Handles, rebuilt per turn from live links; `_verify_parent_owns_child` per call |
| Prompt injection | Values only via facts and cards; staff and knowledge text labelled untrusted and sanitised; DRAFT needs a deterministic Send; per-turn limits |
| Stale-worker writes | Fenced writes; turn workers never send |
| Sending after STOP | Send-time gate → `CANCELLED` / `OPTED_OUT` |
| Exposure in logs | `mask_phone`; LINK codes redacted (also in stale and dead rows); `hide_parameters=True`; statement errors logged as classes + SQLSTATE; composer rejections as fixed codes; turn rows hold no text |
| Unauthorised documents | Recipes from validated internal ids, re-authorised at send time |
| Cost abuse | Rate limits with Postgres fallback; caps; budgets; breaker |

Platform steps (inbound log, claims, sender matching, parts, attempts, receipts, turns, retention) run under named `rls_bypass` reasons, each allow-listed in `tests/test_rls.py::ALLOWED_BYPASSES`. `whatsapp_bot_turns`, `whatsapp_conversations` and `knowledge_articles` have the `tenant_isolation` policy; `whatsapp_outbound_attempts` and `whatsapp_delivery_events` have no `tenant_id` and no policy (platform tables).

---

## 19. Database migrations

Four revisions after `20261202_000401`, single head `20261203_000104`. They deploy with the web service (`startup.py` runs `alembic upgrade head` under an advisory lock). Verified up/down/up on the local database (QA report §4).

### `20261203_000101` — inbound work queue, bot turns, tool audit

- `whatsapp_inbound_messages`: `status` varchar(12) NOT NULL default `RECEIVED`, `claim_version` bigint NOT NULL default 0, `claim_id` uuid, `claimed_at`, `lease_until` timestamptz, `attempts` smallint NOT NULL default 0, `next_attempt_at` timestamptz, `last_error_class` varchar(32), `provider_ts` timestamptz.
- Indexes: `ix_wa_inbound_pending_sender (from_phone, provider_ts, created_at, id)` and `ix_wa_inbound_pending_age (created_at)`, both `WHERE status IN ('RECEIVED','PROCESSING','RETRY_WAIT')`.
- Backfill: processed → `SKIPPED` (legacy "superseded by a newer message") or `DONE`; unprocessed and older than 6 h → `DONE`, `last_error_class='STALE'`, `processed_at=now()`; else `RECEIVED`. `provider_ts` from the stored payload's message `timestamp`, else `created_at`.
- New `whatsapp_bot_turns`: `id`, `inbound_message_id` FK SET NULL, `claim_id` UNIQUE NOT NULL, `tenant_id` FK CASCADE (nullable), `user_id` FK SET NULL, `mode`, `route`, `outcome`, `reason`, `delivery_summary` default `PENDING`, `intents` jsonb, `model`, `iterations`, `input_tokens`, `output_tokens`, `cache_read_tokens`, `capability_calls`, `capability_errors`, `respond_rejections`, `prose_check_failed`, `knowledge_hits`, `knowledge_no_answer`, `queue_lag_ms`, `llm_ms`, `capabilities_ms`, `total_ms`, `prompt_version`, `created_at`. Indexes on inbound, `(tenant_id, created_at)`, `created_at`. Tenant RLS.
- `ai_tool_calls`: `claim_id` uuid (partial index), `duration_ms` int, `source` varchar(8), `error_class` varchar(32).
- Downgrade drops all of it; **the stale backfill's `processed_at` stays set**.

### `20261203_000102` — outbound parts, attempts, delivery events

- `whatsapp_outbound_messages`: `state` varchar(12) NOT NULL default `ACCEPTED` (backfill `FAILED` where `error IS NOT NULL AND meta_message_id IS NULL`), `delivery_status` varchar(10) default `NONE`, `status_conflict` bool default false, `part_seq`, `kind` varchar(24), `dedupe_key` varchar(160), `payload` jsonb, `duplicate_tolerant` bool default true, `deliver_before`, `planned_claim_version`, `claim_id`, `lease_until`, `attempts`, `next_attempt_at`, `reconcile_until`, `failure_reason` varchar(40), `correction_of_part_id` FK self SET NULL, `updated_at`.
- Indexes: `uq_wa_outbound_dedupe` (unique, partial), `ix_wa_outbound_meta_id`, `ix_wa_outbound_pending (to_phone, created_at, part_seq) WHERE state IN ('PENDING','SENDING','RETRY_WAIT','UNKNOWN')`, `ix_wa_outbound_inbound`, `ix_wa_outbound_correction_of`.
- New `whatsapp_outbound_attempts`: `part_id` FK CASCADE, `attempt_no`, `attempt_id` UNIQUE, `started_at`, `finished_at`, `outcome` (`PENDING/ACCEPTED/NOT_SENT/REJECTED/AMBIGUOUS`), `http_status`, `error_code`, `error_class`, `meta_message_id` (indexed), `media_id`, `duplicate_confirmed`; UNIQUE `(part_id, attempt_no)`.
- New `whatsapp_delivery_events`: `meta_message_id`, `attempt_id` (indexed), `status`, `meta_timestamp`, `error_code`, `error_title`, `received_at`, `part_id` FK SET NULL (indexed), `matched_at`; UNIQUE `(meta_message_id, status, meta_timestamp)` NULLS NOT DISTINCT; partial index on `received_at WHERE part_id IS NULL`.
- Downgrade drops the columns and tables. **Caveat (QA-R-05):** a downgrade followed by a re-upgrade backfills never-sent v2 parts (PENDING, no error, no wamid) as `ACCEPTED` through the column default; see the rollback notes in `docs/deploy-checklist.md`.

### `20261203_000103` — conversations

- `UNIQUE (tenant_id, id)` on `users` (`uq_users_tenant_id`) and `students` (`uq_students_tenant_id`).
- `whatsapp_conversations` (raw DDL for `ON DELETE SET NULL (active_child_id)`, Postgres 15+), indexes `ix_wa_conv_updated` and partial `ix_wa_conv_child`, tenant RLS.

### `20261203_000104` — knowledge articles

- `knowledge_articles` (columns in section 11), checks on body length, status and version ≥ 1, `uq_knowledge_key_version`, partial unique `uq_knowledge_one_published`, GIN `ix_knowledge_search`, `ix_knowledge_tenant_status`, tenant RLS.
- **Downgrade deletes every article** (authored content): back the table up first.

No extensions are created (`unaccent`, `pg_trgm`, `vector` are not needed).

---

## 20. Monitoring and alerts

There is no metrics endpoint, Bot health panel or Sentry tagging specific to the orchestrator (section 26). Monitor with the log lines and SQL below; `docs/wa-orchestrator-operations.md` has the full queries and fixes.

### 20.1 Log lines (logger, level, text)

Logger names below drop the `app.services.` prefix (`wa_bot.claims` is `app.services.wa_bot.claims`). Phones are masked; no message text, amounts or child names are logged.

| Signal | Logger / level | Line |
|---|---|---|
| Claim | `wa_bot.claims` INFO | `WhatsApp inbound <id> claimed (claim …, version N, attempt N)` |
| Planned | `wa_bot.claims` INFO | `WhatsApp inbound <id>: DONE (claim …, outcome …, N part(s))` |
| Retry | `wa_bot.claims` WARNING | `WhatsApp inbound <id>: attempt N failed (<class>); retry in Ns` |
| DEAD | `wa_bot.claims` ERROR | `WhatsApp inbound <id>: DEAD after N attempt(s) (<class>); apology planned/not sent` |
| Fenced out | `wa_bot.claims` WARNING | `… plan commit fenced out (claim … lost)`, `… retry/skip/DEAD fenced out` |
| Claim lost | `wa_bot.inbound_dispatcher` WARNING | `… claim … lost after Ns; turn abandoned`, `heartbeat says claim … is gone`, `heartbeat failed (<class>)` |
| Deadlines | `wa_bot.inbound_dispatcher` WARNING / ERROR | `turn deadline (90s) exceeded`; `dispatch task timed out after 120s` |
| State race | `wa_bot.inbound_dispatcher` WARNING | `state changed before the plan committed (<reason>); re-running the turn` |
| LISTEN | `wa_bot.notify` INFO / WARNING | `WhatsApp LISTEN connected (wa_work)`; `WhatsApp LISTEN connection lost (…); reconnect N in Ns (polling covers the gap)`; outbound: `wa-out: LISTEN wa_send failed; polling until it reconnects` |
| Supervisor | `app.worker_runtime` ERROR / CRITICAL | `arq worker exited (<class>); WhatsApp dispatchers keep running; restart N in Ns`; `<name> stopped with <class>; exiting so the worker restarts` |
| Part outcomes | `wa_bot.outbound.dispatcher` | `wa-out: part … to … -> <STATE> <reason> (…)`; `lease expired mid-send -> UNKNOWN`; `UNKNOWN with no receipt -> …`; `ACCEPTED on evidence for attempt …`; `call overran its bound; outcome ambiguous` |
| Duplicates | `wa_bot.outbound.*` | `wa-out: duplicate_sent part=… copies=N` |
| Receipts | `app.api.v1.whatsapp`, `wa_bot.outbound.receipts` | `Stored N WhatsApp delivery receipt(s)`; `Could not store WhatsApp delivery receipts` (→ 503); `receipt names attempt … does not match; matching by wamid only` |
| Corrections | `wa_bot.outbound.corrections` | `wa-out: correction … planned for failed part …`; `no correction for part …: window closed` |
| LLM | `wa_bot.llm.breaker`, `wa_bot.engines.ai` WARNING | `LLM circuit breaker opened for 120s`; `AI loop timed out (>30s) …`; `AI call failed for user … (<kind>) — MENU` |
| Rate limit | `app.services.ai_telemetry` WARNING | `Inbound rate limit (Postgres fallback): N in the last minute` |
| Knowledge | `app.services.knowledge_service` INFO | `knowledge: N article(s) marked <reason> (tenant …)` |
| Retention | `app.services.whatsapp_log` INFO | `WhatsApp delivery-record retention (N days): deleted {…}` |

### 20.2 Health queries (run as the owner role)

```sql
-- Oldest unfinished inbound, by status (alert: RECEIVED older than 2 min)
SELECT status, count(*), min(created_at), now() - min(created_at) AS oldest_age
  FROM whatsapp_inbound_messages
 WHERE status IN ('RECEIVED','PROCESSING','RETRY_WAIT') GROUP BY status;

-- DEAD in the last 15 minutes (alert: any)
SELECT count(*) FROM whatsapp_inbound_messages
 WHERE status = 'DEAD' AND processed_at > now() - interval '15 minutes';

-- Open parts and their oldest age (alert: PENDING older than 2 min)
SELECT state, count(*), now() - min(created_at) AS oldest_age
  FROM whatsapp_outbound_messages
 WHERE state IN ('PENDING','SENDING','RETRY_WAIT','UNKNOWN') GROUP BY state;

-- Delivery outcomes, last hour (alert: FAILED or UNCERTAIN > 10 %)
SELECT state, failure_reason, delivery_status, count(*)
  FROM whatsapp_outbound_messages
 WHERE kind IS NOT NULL AND created_at > now() - interval '1 hour'
 GROUP BY 1, 2, 3 ORDER BY 4 DESC;

-- Duplicates confirmed, last hour (alert: > 0, investigate)
SELECT count(*) FROM whatsapp_outbound_attempts
 WHERE duplicate_confirmed AND started_at > now() - interval '1 hour';

-- Turn outcomes and latency, last hour
SELECT outcome, reason, count(*),
       percentile_cont(0.95) WITHIN GROUP (ORDER BY queue_lag_ms) AS p95_queue_lag_ms,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY total_ms) AS p95_total_ms
  FROM whatsapp_bot_turns WHERE created_at > now() - interval '1 hour'
 GROUP BY 1, 2 ORDER BY 3 DESC;

-- Unmatched receipts piling up (receipts for sends we never logged, or A1 failing)
SELECT count(*) FROM whatsapp_delivery_events
 WHERE part_id IS NULL AND received_at > now() - interval '1 hour';
```

### 20.3 Alerts (recommended thresholds)

| Alert | Source |
|---|---|
| Oldest `RECEIVED` inbound > 2 min | 20.2 query 1 |
| Any `DEAD` in 15 min; open `job_dead_letters` for `whatsapp_inbound_requeue` | query 2, `/admin/jobs` |
| `UNKNOWN` parts unresolved > 5 in 1 h | query 3 / 4 |
| `duplicate_confirmed` > 0 in 1 h | query 5 |
| Part `FAILED` + `EXPIRED` > 10 % in 1 h | query 4 |
| `FALLBACK_MENU` share jumps, or `LLM circuit breaker opened` | query 6, logs |
| `arq worker exited` repeating > 10 min, or `… exiting so the worker restarts` | logs |
| No `WhatsApp inbound … claimed` while inbound arrives | logs (worker down; with the flag on nothing else answers) |
| `Could not store WhatsApp …` (503s to Meta) | logs |

---

## 21. LLM provider

| Concern | As built |
|---|---|
| Port | `llm/port.py`: `LLMClient.run(system_blocks, messages, tools, tool_choice) -> LLMResult`; tests use a fake on the same port |
| Adapter | `llm/anthropic.py` on `anthropic==0.42.0`: one `AsyncAnthropic` per (process, key), `max_retries=1`, last system block `cache_control: ephemeral`, thinking blocks stripped from echoed turns, forced `tool_choice` downgraded to `auto` for models that reject it, SDK errors → `LLMErrorKind` |
| Breaker | `llm/breaker.py`: 5 failures (RETRYABLE / TIMEOUT / RATE_LIMIT / AUTH) in 60 s → open 120 s; Redis-shared, per-process fallback; open → `FALLBACK_MENU` / `BREAKER_OPEN` |
| Model | One configured model (`ai_config`); recorded on the turn row with `PROMPT_VERSION` |

## 22. Custom orchestrator versus LangGraph

Unchanged decision (ADR-2): plain Python stages over our own tables give the fencing, part-level delivery state, RLS contextvars and full Anthropic features that LangGraph's checkpointer would not, with no new dependencies. Revisit only for several cooperating agents or multi-day human-in-the-loop pauses.

---

## 23. Architecture Decision Records (as built)

| ADR | Decision | As built |
|---|---|---|
| 1 Evolve in place | Shared extracted code; new behaviour behind `WA_PIPELINE_V2` | Built; existing `test_whatsapp_*` suites pass with the flag off |
| 2 Custom pipeline | No LangGraph or workflow engine | Built |
| 3 No intent classifier | Deterministic router + tool selection | Built |
| 4 Postgres work queue | Rows, LISTEN/NOTIFY + 5 s poll, fenced claims, supervised arq, no web dispatch in production | Built (outbound LISTEN uses a pooled connection, D8) |
| 5 Shared capabilities | One registry; MENU direct, AI via adapter | Built, 14 capabilities |
| 6 Plan, then deliver | At-least-once, ≤ 1 ambiguous retry | Built |
| 7 Knowledge facts-first, FTS second, vectors last | Versioned, approved articles; thresholds; no-answer | Built; no-answer precision gate not met (ruling: ship behind the AI flag) |
| 8 Single provider behind a port | ~~Upgrade the SDK~~ | Port built; SDK kept at 0.42.0 (D6) |
| 9 Application-rendered facts | Facts, cards, `respond`, composer | Built |
| 10 Head-of-line claims | `(provider_ts, created_at, id)`, xact advisory lock | Built, plus "no other live PROCESSING" (D9) |
| 11 Messaging-window policy | Free-form only in window; no template for bot answers | Built; no post-window template (ruling) |
| 12 Tenant-safe conversation state | Composite FKs, versioned, fenced | Built |

---

## 24. Known limitations

| # | Limitation | Impact | Status / owner |
|---|---|---|---|
| L1 | **Capacity (QA-R-04).** 200 senders × 5 messages, 3 + 3 workers in one process, pool 15: inbound → `ACCEPTED` p50 73 s, p95 83 s, p99 138 s. A turn takes 0.7 s; queue lag ~45 s and planned → send ~27 s dominate; the pool saturates at 15/15; `process_unmatched` p95 3 s, max 9.9 s | Slow answers at school-wide bursts | Open: lead capacity decision (separate worker benchmark, worker count, pool size, `process_unmatched` cost) before a broad rollout |
| L2 | No production `classup-worker` service | With the flag on and no worker, nothing answers | Flag stays off in production until the worker exists |
| L3 | Exactly-once delivery is impossible | ≤ 1 duplicate per part after an ambiguous outcome with no receipt | By design; measured by `duplicate_confirmed` |
| L4 | `biz_opaque_callback_data` echo not yet verified against live Meta (A1) | Without it more `UNKNOWN` parts end retried or `UNCERTAIN` | Verify on staging |
| L5 | No message outside the 24 h window | A missed message gets no reply; parts end `EXPIRED` | Lead ruling: no template |
| L6 | Knowledge no-answer precision en 0.850, af 0.773 (< 0.9) | Some answerable questions (Afrikaans compounds, paraphrases) are declined | Lead ruling: ship behind the AI flag; compound splitting / pgvector next |
| L7 | Outbound LISTEN holds a pooled connection | One pool slot per worker process | Open (low) |
| L8 | Unmatched-receipt backoff and the breaker fallback are per process | Restarts reset them; several workers don't share them | Open (low) |
| L9 | Slow media render can hit `PRECALL_TIMEOUT` | The attempt is used up; retried, then `FAILED` | Open (low) |
| L10 | Prose without the lexicon can imply a status | Composer can't judge meaning | Mitigated by prompt rule + lexical check |
| L11 | `WA_DISPATCH_IN_WEB` is refused only when `APP_ENV=production` (T9-07) | Could be enabled by mistake on staging | Needs a lead ruling |
| L12 | Rollback: downgrade + re-upgrade backfills never-sent parts as `ACCEPTED` (QA-R-05) | Overstated delivery for those rows | Expire open parts before downgrading (deploy checklist) |
| L13 | Legacy contact flow keeps its Redis + in-memory store; retry shortcut only for new corrections; no `purge_idle` test | Flag-off behaviour unchanged | WS-D carry-over, owner decision |
| L14 | Test gaps QA-R-01 (S14 fixed texts not asserted), QA-R-02 (S20 help text), QA-R-06 (no real backend termination test), QA-R-03 (RLS probe password shared across concurrent runs) | Regressions in those spots could pass | Open (test debt) |
| L15 | No metrics endpoint, Bot health panel, Sentry tags or `wa_turn` log line | Monitoring by logs + SQL | Section 26 |

---

## 25. Production deployment sequence

The step-by-step checklist, rollback and verification queries are in `docs/deploy-checklist.md` ("WhatsApp orchestrator"). In order:

1. **Migrations** go out with the web deploy (`20261203_000101`…`000104`), flag off everywhere. Old and new code both run on the new schema.
2. **Worker deploy with the same commit** (it refuses to start its dispatchers on a schema-head mismatch).
3. **Verify the worker runs** (`=== Starting worker supervisor` / cron ticks).
4. **Staging:** set `WA_PIPELINE_V2=true` on the **worker first**, then the web.
5. **Meta webhook:** confirm the `messages` field subscription (it carries statuses) and that receipts with `biz_opaque_callback_data` arrive (A1).
6. **Monitor** (section 20) through a soak; run the QA scenarios' manual equivalents.
7. **Capacity decision** (QA-R-04) and a production `classup-worker` service.
8. **Production:** repeat 1–6.

Rollback: flag off (web first, then worker) returns to the legacy path; see the checklist for rows in flight and migration downgrade caveats.

---

## 26. Not implemented / future

| Item | Revision 2 reference | Note |
|---|---|---|
| Post-window apology / "we missed your message" Utility template | §15.8, Phase 6 | Lead ruling: not built; would need Meta approval |
| pgvector `knowledge_chunks` and an embedding API | §13.3, §22 | Trigger (af hit@3 < 0.8 or en < 0.85) not met; compound splitting / pgvector is the next step for no-answer precision |
| Afrikaans compound splitting / prefix matching | tracker T6 | Next step for L6 |
| `anthropic` SDK upgrade, thinking control | ADR-8, §20 | Kept at 0.42.0 |
| Contextvar assertion against bypass in capabilities / engines / composer | §17.3 | Explicit `without_bypass` + `tenant_scope` instead |
| `_resolve_tenant_id` silent fallback turned into an error | §18.1 | Not changed |
| Admin "Bot health" panel; delivery funnel on the admin feed | §19, Phase 2 | Not built |
| `wa_turn` log line, Sentry tags (`correlation_id`, `claim_id`, `tenant_id`, `bot_mode`), metrics export | §19 | Not built; in-process counters only (`InboundDispatcher.claims_lost`, `turns_done`, `Supervisor.arq_restarts`, `PgListener.reconnects`) |
| Removal of the legacy contact flow's in-memory fallback | Phase 4 | Flag-off path unchanged |
| Golden-conversation evaluation (50–100 per intent, en/af) | Phase 6 | Not built |
| Cheap first-iteration model routing | §20 | Not built |
| DRAFT write capabilities (RSVP, absence report) with idempotent confirmation | §12 | Not built |
| Moving `parent_notifier` templates onto outbound parts | §8 | Not built; templates keep their own path (their receipts are matched to the log row by wamid) |
| Removing the legacy pipeline | — | After production soak |
| Benchmark with a separate worker process; pool and worker tuning | QA-R-04 | Lead decision |

---

## 27. Verification status

- Contract and integration: T2–T7 reviewed and integrated; e2e smoke `tests/test_services/test_wa_e2e_smoke.py`.
- QA re-verification on `2864ac0` (`docs/wa-orchestrator-qa-report.md`): 20 scenarios (56 tests) pass with no xfails; security + `test_wa_*` + `test_knowledge_*` 523 passed; existing WhatsApp suites + `test_rls.py` pass (one RLS failure caused by concurrent runs, QA-R-03); migrations up/down/up with data preserved; load test correct (0 duplicates, 0 ordering violations, 0 DEAD) but slow (L1).
- How to run everything: `docs/wa-orchestrator-testing.md`.

### Appendix: assumptions (revision 2) and their status

| # | Assumption | Status |
|---|---|---|
| A1 | Meta echoes `biz_opaque_callback_data` on status callbacks for all message kinds | **Open**: verify on staging before production (code tolerates its absence) |
| A2 | Error semantics (130429/131056 retryable, 131047/131026/131051 permanent, 5xx ambiguous) | Encoded in the classifier (13.5); confirm against live traffic |
| A3 | arq runs programmatically and restarts in a supervisor | Confirmed (`worker_runtime`, `test_wa_inbound_runtime.py`) |
| A4 | Afrikaans FTS configuration; extension availability | Resolved: `dutch` + app-side folding and trigrams; no extensions needed |
| A5 | pgvector on production | Not needed yet |
| A6 | asyncpg LISTEN on a dedicated connection with reconnect | Confirmed for inbound (`PgListener`); outbound uses a pooled connection (L7) |
| A7 | Sentry scrubs message bodies | `before_send` scrubbing plus `hide_parameters=True` and class-only logging of statement errors |
| A8 | `ON DELETE SET NULL (column)` with composite FKs on Postgres 16 | Confirmed (migration `000103`, tests) |
