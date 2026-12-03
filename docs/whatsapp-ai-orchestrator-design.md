# ClassUp WhatsApp AI Orchestrator: Architecture Assessment and Design

| | |
|---|---|
| **Revision** | 2 (senior architecture review). Revision 1 was written earlier the same day |
| **Status** | Proposal for review. No code changed. Do not implement until approved |
| **Code basis** | Branch `attendance-sync` at `1823a65`, currently on staging |
| **Scope** | Inbound WhatsApp pipeline, MENU and AI bots, bot tools, conversation state, outbound delivery, school knowledge |
| **Related** | `docs/whatsapp-bot-security-assessment.md` (F-01 to F-17), `docs/whatsapp-contact-school-design.md` |

Status labels:

| Label | Meaning |
|---|---|
| **RETAIN** | Exists and works; keep |
| **REFACTOR** | Exists; reshape or move |
| **INTRODUCE** | Missing; build |
| **FUTURE** | Later, gated on evidence |

---

## 1. Executive summary

The WhatsApp bot is further along than `CLAUDE.md` describes. It should be evolved, not replaced.

**What already exists:**

- **Gateway:** a fail-closed HMAC webhook. Each inbound message is committed to Postgres before it is acknowledged, then deduplicated.
- **Identity:**
  - sender matching on exact digits
  - a step-up check proving the parent holds the number (`LINK CLASSUP` code, valid 12 months)
  - a "Which school?" picker for numbers linked at several schools
- **Gates:** subscription, tenant, opt-in and role checks run before any data is returned.
- **Tenant isolation:** the bot runs under Postgres row-level security, scoped to the parent's school.
- **AI tools:** ten tools with Pydantic-validated inputs and typed error codes. Staff-written text is labelled as untrusted.
- **Limits and fallback:** per-user, tenant and platform caps that fail closed, hard timeouts, and fallback to the MENU bot.
- **Logs:** a durable inbound and outbound message log.

**The design keeps all of that** and changes four things.

**1. Postgres becomes the WhatsApp work queue.**
- The webhook commits the message and sends a `NOTIFY` in the same transaction.
- An **inbound dispatcher** in the worker process claims work from Postgres. A claim carries:
  - a claim id per attempt
  - a monotonically increasing claim version used as a fencing token
  - a heartbeat-renewed lease
- Per-sender order comes from claiming only each sender's oldest unfinished message ("head of line"). A transaction-scoped advisory lock serialises the claim decision for milliseconds; no session locks or pinned connections.
- arq and Redis are no longer on the WhatsApp critical path. A Redis outage doesn't stop parents getting answers.

**2. Replies are planned, then delivered, as two separately recoverable steps.**
- A turn ends by committing its reply as **outbound parts** (state PENDING), fenced by the claim. It never calls Meta itself.
- An **outbound dispatcher** sends each part:
  - Intent and attempt are persisted before the API call.
  - Ambiguous outcomes become `UNKNOWN` and are reconciled through Meta's status callbacks, correlated by an attempt id we put in `biz_opaque_callback_data`.
  - Retries happen only when they are safe or explicitly duplicate-tolerant.
- **Delivery is at-least-once with bounded duplicate risk. It is not exactly-once:** Meta's send API has no idempotency key (see §15.1).

**3. Facts are rendered by the application, not the model.**
- Capabilities return typed facts: money, dates, invoice numbers, attendance days, statuses.
- The AI ends every turn with a structured `respond` call. It references fact ids and cards, and writes only the surrounding conversational prose.
- The application renders every critical value deterministically, reusing the MENU formatters.
- A lexical check on the prose remains as defence in depth, not as the guarantee.

**4. One capability layer, two interaction styles.**
- MENU and AI share domain services, authorisation, validation, limits, audit and fact rendering.
- MENU stays deterministic.
- The AI gets an LLM-facing adapter with generated schemas and child handles instead of UUIDs.

**No LangGraph and no general workflow engine.** The only multi-turn processes are short and parent-paced. A versioned conversation row is enough (§12).

---

## 2. Architecture Review Changes

### 2.1 Changed

- **Inbound recovery** (§14): status vocabulary `RECEIVED / PROCESSING / RETRY_WAIT / DONE / SKIPPED / DEAD`.
  - Each claim gets a `claim_id` plus a monotonically increasing `claim_version` (the fencing token).
  - A 15 s heartbeat renews a 60 s lease, up to a 90 s turn deadline. The dispatcher's own timeout is 120 s.
  - Every state write is conditional on the current `claim_id`.
  - Errors are classified as recoverable or terminal.
- **Revision 1's 5-minute lease equal to the 300 s arq timeout is gone.** The new timing relationships are listed in §14.4.
- **Outbound delivery** (§15): a durable part state machine (`PENDING, SENDING, ACCEPTED, UNKNOWN, RETRY_WAIT, FAILED, CANCELLED, EXPIRED`), with Meta delivery status (`SENT, DELIVERED, READ, FAILED`) tracked separately.
  - Intent and each attempt are persisted before the HTTP call.
  - Attempts get their own rows.
  - Receipts are stored as events and the current status is derived from them.
  - Corrections are idempotent.
- **Plan and deliver are split** (§5, §15).
  - The turn commits its outbound parts and `DONE` in one fenced transaction. A stale worker cannot dispatch anything, because the turn worker never sends.
  - Inbound status, turn outcome and delivery summary are separate fields (§14.6).
- **Sender ordering** (§14.3): revision 1's session advisory lock is replaced by a database head-of-line claim.
  - Order is deterministic by `(provider_timestamp, created_at, id)`.
  - A transaction-scoped advisory lock serialises only the claim decision.
- **Redis outage** (§16):
  - Revision 1's sweeps from web startup and webhook requests are rejected.
  - The worker process supervises a Postgres-only dispatcher next to arq. arq is restarted on Redis loss instead of killing the process.
  - The web never runs background work in production.
- **Truthfulness** (§10): typed facts and cards rendered by the application, plus a forced `respond` tool. Revision 1's regex grounding check is demoted to defence in depth.
- **Conversation model** (§11):
  - `UNIQUE (tenant_id, user_id)`.
  - Composite foreign keys tie `user_id` and `active_child_id` to the row's tenant.
  - `TurnContext` is frozen and deep-immutable by construction.
- **Delivery receipts** (§15.6): `FAILED` is not terminal on arrival. Positive delivery evidence outranks a failure, and status changes go through a settle delay.
- **24-hour window** (§15.8):
  - Free-form replies only while the customer-service window is open.
  - Templates only for their approved purpose.
  - `NO_PERMITTED_CHANNEL` when neither applies.
  - A separate product staleness rule (6 h) decides whether a late reply is still useful.
- **Tools** (§9):
  - A capability layer is shared by MENU and an LLM tool adapter; the interaction interfaces are not forced to match.
  - New error taxonomy separating business errors, dependency failures, timeouts, rate limits and internal failures.
- **Knowledge** (§13): article versions, effective dates, `DRAFT/IN_REVIEW/PUBLISHED/ARCHIVED`, source file and page references, approval, staleness, confidence thresholds, a no-answer path, and an English plus Afrikaans evaluation. `simple` is no longer presented as Afrikaans support.

### 2.2 Retained from revision 1

- Evolve in place, behind re-export shims.
- Custom pipeline; no LangGraph.
- No per-message intent-classifier LLM call.
- The inbound row is the inbound outbox.
- One capability registry.
- Child handles instead of UUIDs.
- Facts-first, then Postgres FTS, then vectors last.
- A thin LLM port, plus an `anthropic` SDK upgrade.
- Every existing security control and both bot modes.

### 2.3 Rejected (with reasons)

- **Session advisory locks for sender ordering.** They pin a pooled connection for a whole turn, need an explicit unlock on the same connection, leak across pooled sessions on error, and are not FIFO (§14.3).
- **Recovery sweeps in web processes.** These are fire-and-forget tasks in a process that serves requests, and they are lost on restart (§16).
- **Using arq for WhatsApp turns.** That would keep Redis on the critical path. arq stays for scheduled jobs and other queued work.
- **Exactly-once delivery claims.** Not achievable without a provider idempotency key (§15.1).
- **Regex validation as a correctness guarantee** (§10.5).
- **A separate `conversation_messages` table.** The inbound and outbound logs are already the transcript.
- **A generic `workflow_executions` table or a workflow engine.**
- **Storing PDF bytes in outbound parts.** Parts store a render recipe (§15.3).

### 2.4 Reviewer points answered with a qualification

- **"A user may have relationships across tenants."** In this schema a user row belongs to exactly one tenant: `idx_users_email_tenant` is unique per tenant, and parents always have `tenant_id`. A parent at two schools is two user rows sharing a WhatsApp number.
  - So `UNIQUE (user_id)` and `UNIQUE (tenant_id, user_id)` enforce the same uniqueness.
  - The composite form is still adopted, because it enables composite foreign keys that make cross-tenant references impossible (§11.3).
  - The real multi-school concern, one phone with several conversations, is handled by the school picker choosing which `(tenant_id, user_id)` conversation a message belongs to.
- **Advisory locks are not dropped entirely.** A transaction-scoped `pg_advisory_xact_lock` (milliseconds, no pinning) protects the head-of-line claim decision.

### 2.5 Unresolved concerns

- **Duplicate risk after `UNKNOWN` cannot be eliminated.** It is bounded: one extra copy at most, only for duplicate-tolerant parts, and only after the reconciliation window passes with no receipt.
- **Prose claims without numbers** ("you're all paid up") can only be caught by the lexical check and evaluation. The application can guarantee rendered values, not the meaning of free prose. Mitigations are in §10.5.
- **Production has no worker service yet.** Phase 1 cannot ship there until it does; current behaviour continues until then.
- **There is no approved template to tell a parent we missed their message outside the window.** Whether to register one is an owner decision.

### 2.6 Assumptions still to verify (also in the appendix)

1. Meta echoes `biz_opaque_callback_data` on every status callback, for text, interactive, document and image messages.
2. Meta's error codes (130429, 131026, 131047, 131056) and the semantics of HTTP 5xx after a send.
3. arq can be run programmatically and restarted inside a supervised process.
4. Afrikaans FTS quality under `simple` versus `dutch`; `unaccent` and `pg_trgm` availability.
5. pgvector on production (verified available on staging).
6. `asyncpg` LISTEN on a dedicated connection alongside the SQLAlchemy pool.
7. Sentry message-body scrubbing.

---

## 3. Current-state architecture assessment

### 3.1 Inventory

**Webhook and storage**

| Concern | Where | Status | Notes |
|---|---|---|---|
| Webhook verify | `app/api/v1/whatsapp.py:verify_webhook` | RETAIN | Constant-time token compare |
| Signature check | `receive_webhook` | RETAIN | Fail-closed HMAC (F-01) |
| Addressed-to-us filter | `_addressed_to_us` | RETAIN | F-16 |
| Persist + dedupe | `ingest_inbound_message`, `_store_inbound` | RETAIN | Meta id or a local hash. Unique index plus an IntegrityError guard. Storage failure → 503 so Meta retries |
| Per-phone rate limit | `ai_telemetry.check_phone_rate_limit` | REFACTOR | Redis; **fails open** when Redis is down (no flood bound during an outage) |
| Dispatch | `enqueue("whatsapp_inbound")` | REFACTOR | Not transactional with the insert. With no live worker it runs as a **fire-and-forget task in the web process** (`jobs.enqueue` → `create_task`), which is lost on restart. Nothing sweeps unprocessed rows |
| Claim | `_process_one` sets `processed_at` first | REFACTOR | At-most-once: a crash after the claim means no reply, and nothing notices |

**Ordering and identity**

| Concern | Where | Status | Notes |
|---|---|---|---|
| Per-sender ordering | `whatsapp_identity.sender_lock` | REFACTOR | Redis `SET NX`, 120 s TTL. A batch can outlive it. Fallback is a per-process `asyncio.Lock`, not shared across processes. Order is by insert time, not Meta's timestamp |
| Backlog handling | `_superseded_ids` | RETAIN (rules) | Answers the newest message and keeps flow-critical ones. Apology after 2 min |
| Identity | `whatsapp_identity.resolve_sender` | RETAIN | Exact digits. Verified parent wins. Picker remembered in Redis. Staff get a neutral reply |
| Possession | `whatsapp_verification` | RETAIN | `LINK CLASSUP` codes; number-change system events |

**Gates and bots**

| Concern | Where | Status | Notes |
|---|---|---|---|
| Gates | `whatsapp_bot.handle_inbound_message` | REFACTOR (move only) | Order: tenant block → subscription → plan+tenant opt-in → cancel-in-flow → STOP/START → OFF → parent only → opted-in → verified → contact flow → MENU/AI |
| Modes | `resolve_bot_mode` | RETAIN | OFF/MENU/AI; plan and tenant must both opt in |
| MENU bot | `whatsapp_menu_bot` | RETAIN | Deterministic; its `_format_*` functions become fact cards (§10) |
| Contact flow | `whatsapp_contact_flow` | RETAIN, state REFACTOR | Redis 30 min TTL with an in-memory fallback, which is not shared across processes |
| AI bot | `whatsapp_ai_bot` | REFACTOR | Claude loop: 10-iteration cap, 15 s per call, 30 s per turn, BadRequest → clear history → retry once, otherwise MENU. Tools run sequentially. The model writes every value in prose |

**Tools, prompt and state**

| Concern | Where | Status | Notes |
|---|---|---|---|
| Tools | `whatsapp_bot_tools` + `_tool_schemas` + `_run_tool` | REFACTOR | 10 tools defined in 3 places. Several query models directly instead of calling the services the portal uses. **No events tool** |
| Tool errors | `ToolErrorCode` | REFACTOR | `NOT_ALLOWED, NOT_FOUND, BAD_INPUT, UNAVAILABLE, INTERNAL_ERROR`. No timeout, rate-limit or no-data distinction |
| Ownership check | `_verify_parent_owns_child` | RETAIN | Parent, child, tenant, `deleted_at`, live link |
| Prompt safety | `_escape_name`, `label_untrusted` | RETAIN | |
| History | `bot_session_store` | RETAIN as a cache | Redis 24 h, text-only turns |
| Caps | `ai_telemetry`, `ai_config` | RETAIN | Fail closed to MENU |

**Sending, logs and providers**

| Concern | Where | Status | Notes |
|---|---|---|---|
| Sending | `whatsapp_service._post` | REFACTOR | Retries **ReadTimeout / TransportError** up to 3 times. If Meta accepted the first request and the response was lost, the parent gets duplicates. No attempt is persisted before the call |
| Outbound log | `whatsapp_outbound_messages` | REFACTOR | Written **after** the call (Meta id or error). No intent row, attempts or delivery status |
| Delivery receipts | `receive_webhook` | INTRODUCE | `statuses` payloads are dropped |
| Tool audit | `ai_tool_calls` | REFACTOR | `whatsapp_message_id` always `None`; no duration |
| Correlation | `observability` | REFACTOR | The worker logs `request_id=-` |
| Retention | `whatsapp_retention` job | RETAIN | 180 days |
| Knowledge / RAG | — | INTRODUCE | None. pgvector 0.8.6 is available on staging, not installed |
| LLM SDK | `anthropic==0.42.0` | REFACTOR | Can't disable thinking; the client is built per message |
| Worker runtime | `startup.py worker` → `execvp arq` | REFACTOR | arq's poll loop doesn't handle Redis connection errors, so the process exits and Railway restarts it (ALWAYS) |

### 3.2 Gaps versus `CLAUDE.md`

- The code has 10 tools, not 6, and no events tool. `event_service.list_events_for_parent` exists to wrap.
- `CLAUDE.md` omits verification, the picker, the contact flow, ordering, the caps and the outbound log. All must be preserved.

### 3.3 Must not regress

- **Security:** fail-closed webhook, verified possession, gates before data, RLS-scoped execution, per-call ownership checks.
- **Prompt hygiene:** sanitised names, untrusted labelling.
- **Bounded cost and latency:** caps, timeouts, iteration cap, MENU fallback.
- **History design:** text-only history.

---

## 4. Existing WhatsApp message lifecycle

```mermaid
sequenceDiagram
    autonumber
    participant P as Parent
    participant M as Meta
    participant W as Web webhook
    participant DB as Postgres
    participant R as Redis / arq
    participant K as Worker job
    participant B as Bot (gates, MENU / AI)
    P->>M: message
    M->>W: webhook (signed)
    W->>DB: INSERT inbound + COMMIT
    W->>R: enqueue(inbound_id)
    Note over W,R: GAP A - lost enqueue or a lost inline task leaves the row unprocessed forever
    W-->>M: 200
    R->>K: job
    K->>R: sender lock (Redis, 120 s TTL)
    K->>DB: SET processed_at (claim) + COMMIT
    Note over K,DB: GAP B - a crash after this is a silent drop (at-most-once)
    K->>B: identity, gates, MENU or AI (Claude tool loop)
    B-->>K: reply parts
    K->>M: POST /messages (in-call retry on timeout)
    Note over K,M: GAP C - a retry after an ambiguous timeout can duplicate. No intent is stored before the call
    Note over K,M: GAP D - the text claiming "here is the invoice" goes before the PDF, which may then fail
    K->>DB: outbound log row (meta id or error) after the call
    M-->>W: statuses (sent / delivered / read / failed)
    Note over W: GAP E - receipts are discarded
```

---

## 5. Proposed architecture

### 5.1 Principles

1. **Postgres is the source of truth for all WhatsApp work.**
   - Redis is a cache (history, rate counters, caps).
   - arq runs scheduled jobs and other queued work.
   - Losing either never loses or blocks a parent's message.
2. **The LLM proposes; the application disposes.** Identity, tenant, child ownership, gates, limits, facts and delivery are decided in code.
3. **Plan and deliver are separate.**
   - A turn's only external effects are model calls and reads.
   - Its result is committed as outbound parts under a fence.
   - Sending is a different, independently recoverable step.
4. **Truthful by construction.**
   - Critical values are rendered from typed facts.
   - Nothing is reported as sent until Meta accepted it, and nothing as delivered until a receipt says so.
5. **Deterministic first.** Fixed-meaning inputs never reach the LLM.
6. **Honest guarantees.**
   - Local state changes are exactly-once: conditional updates and unique keys.
   - External sends are at-least-once with bounded duplicates.
   - Message loss is possible only when Meta rejects permanently or the messaging window closes, and both are recorded.

### 5.2 Runtime layout

```
classup (web, 2 uvicorn workers)            classup-worker (one process)
  POST /webhook                               Supervisor
    verify → INSERT inbound|event               ├─ Inbound dispatcher  (Postgres LISTEN + 5 s poll)
    → NOTIFY wa_work → COMMIT → 200              │    └─ TurnPipeline: identity → guards → router → engine
                                                 │         → capabilities → composer → PLAN COMMIT (fenced)
                                                 ├─ Outbound dispatcher (Postgres LISTEN + 5 s poll)
                                                 │    └─ part send → attempts → receipts → corrections
                                                 └─ arq worker (scheduled + other queued jobs; restarted on Redis loss)
```

### 5.3 Component diagram

```mermaid
flowchart LR
    subgraph Meta["Meta Cloud API"]
        MW[Webhooks: messages + statuses]
        MS[Send API + Media API]
    end

    subgraph Web["classup (web)"]
        GW["Gateway<br/>verify, store, NOTIFY<br/>RETAIN + statuses INTRODUCE"]
    end

    subgraph PG["PostgreSQL (RLS)"]
        IN[(whatsapp_inbound_messages<br/>+ claim, lease, status)]
        OUT[(whatsapp_outbound_messages<br/>as outbound parts)]
        ATT[(whatsapp_outbound_attempts<br/>INTRODUCE)]
        EV[(whatsapp_delivery_events<br/>INTRODUCE)]
        TURN[(whatsapp_bot_turns<br/>INTRODUCE)]
        CONV[(whatsapp_conversations<br/>INTRODUCE)]
        TC[(ai_tool_calls)]
        KN[(knowledge_articles<br/>Phase 5)]
        DOM[(Domain tables)]
    end

    subgraph Redis["Redis (cache only for WhatsApp)"]
        HIST[AI text history]
        RL[rate counters, caps]
        Q[arq queue - other jobs]
    end

    subgraph Worker["classup-worker"]
        SUP[Supervisor<br/>INTRODUCE]
        IDP[Inbound dispatcher<br/>INTRODUCE]
        ODP[Outbound dispatcher<br/>INTRODUCE]
        ARQ[arq worker<br/>RETAIN, supervised]
        PIPE["TurnPipeline<br/>REFACTOR from _process_one"]
        ID["Identity + TurnContext<br/>RETAIN resolver"]
        GU["Guards<br/>REFACTOR (move)"]
        RT["Router<br/>REFACTOR"]
        FL["Flows: LINK, STOP/START,<br/>picker, contact, clarification"]
        MN["MENU engine<br/>RETAIN"]
        AI["AI engine + LLM adapter<br/>REFACTOR"]
        CAP["Capability registry<br/>INTRODUCE"]
        CMP["Composer: facts, cards,<br/>respond validation"]
    end

    SVC["Domain services"]

    MW --> GW --> IN
    GW --> EV
    IN -. NOTIFY .-> IDP
    SUP --> IDP
    SUP --> ODP
    SUP --> ARQ
    IDP --> PIPE --> ID --> GU --> RT
    RT --> FL
    RT --> MN
    RT --> AI
    MN --> CAP
    AI --> CAP
    CAP --> SVC --> DOM
    CAP --> TC
    CAP --> KN
    AI --> HIST
    GU --> RL
    PIPE --> CMP
    CMP -- fenced plan commit --> OUT
    PIPE --> TURN
    PIPE --> CONV
    OUT -. NOTIFY .-> ODP
    ODP --> ATT
    ODP --> MS
    ODP --> EV
    ODP --> OUT
    ARQ --> Q
```

---

## 6. Sequence diagrams

### 6.1 Normal AI turn: plan, then deliver

```mermaid
sequenceDiagram
    autonumber
    participant M as Meta
    participant GW as Gateway
    participant DB as Postgres
    participant ID as Inbound dispatcher
    participant AI as AI engine
    participant L as Claude
    participant C as Capabilities
    participant OD as Outbound dispatcher
    M->>GW: message webhook
    GW->>DB: INSERT inbound RECEIVED, NOTIFY wa_work, COMMIT
    GW-->>M: 200
    DB-->>ID: notification (or 5 s poll)
    ID->>DB: xact advisory lock(sender), head-of-line check, claim: PROCESSING, claim_version+1, claim_id, lease 60 s
    ID->>ID: start heartbeat (15 s)
    ID->>AI: TurnContext (frozen): tenant, user, children c1 c2, window, mode
    AI->>L: system + history + message, tools from adapter
    L-->>AI: tool_use get_fee_balance(child=c2)
    AI->>C: capability(ctx, c2) - authorise, call billing_service
    C-->>AI: BalanceResult + facts f1 (MONEY), f2 (DATE), f3 (INVOICE)
    AI->>L: tool_result (facts with ids, display strings)
    L-->>AI: respond(message with placeholder {f1}, cards [balance:c2])
    AI->>AI: composer validates references, renders cards deterministically
    ID->>DB: PLAN COMMIT - parts PENDING + turn row + inbound DONE, WHERE claim_id matches
    DB-->>OD: NOTIFY wa_send
    OD->>DB: claim part (SENDING) + INSERT attempt(attempt_id) COMMIT
    OD->>M: POST /messages (biz_opaque_callback_data = attempt_id)
    M-->>OD: 200 wamid
    OD->>DB: part ACCEPTED, attempt ACCEPTED, wamid, COMMIT
    M->>GW: status sent / delivered / read
    GW->>DB: INSERT delivery event, NOTIFY wa_send
    OD->>DB: match event to part, recompute delivery_status
```

### 6.2 Invoice + balance with two children (clarification)

```mermaid
sequenceDiagram
    autonumber
    participant Pa as Parent
    participant P as TurnPipeline
    participant AI as AI engine
    participant L as Claude
    participant CV as whatsapp_conversations
    participant OD as Outbound dispatcher
    Pa->>P: Send me my child's latest invoice and tell me the balance
    P->>CV: load (tenant, user) state - active_child none
    P->>AI: children c1 Thandi, c2 Sipho
    AI->>L: message, no active child
    L-->>AI: respond(needs_clarification CHILD_CHOICE, options c1 c2, both allowed)
    AI-->>P: clarification
    P->>CV: pending = CHILD_CHOICE + original request, expires 30 min (fenced, version+1)
    P-->>OD: plan part - buttons Thandi, Sipho, Both
    Pa->>P: taps Sipho (interactive id clarify c2)
    P->>CV: router resolves pending - active_child c2, clears pending
    P->>AI: original request + chosen c2
    L-->>AI: tool_use get_fee_balance(c2), prepare_invoice_pdf(c2)
    AI->>AI: facts f1 balance, f2 due date, f3 invoice number, deliverable d1 (invoice recipe)
    L-->>AI: respond(message with placeholder {f1}, cards [balance:c2], deliverables [d1])
    P-->>OD: plan parts - text (prose + balance card), document (invoice recipe)
    OD-->>Pa: text ACCEPTED, then the document is rendered at send time and sent
```

### 6.3 Stale worker loses its claim

```mermaid
sequenceDiagram
    autonumber
    participant A as Worker A (stale)
    participant DB as Postgres
    participant B as Worker B
    A->>DB: claim inbound X - claim_version 7, claim_id a1, lease 60 s
    Note over A: process stalls (GC pause, network partition, slow LLM)
    A--xDB: heartbeat fails (DB unreachable from A)
    Note over DB: lease_until passes
    B->>DB: claim X - WHERE lease_until < now() - claim_version 8, claim_id b1
    B->>DB: plan commit - parts + DONE WHERE claim_id = b1 (1 row) COMMIT
    A->>DB: heartbeat recovers - UPDATE ... WHERE claim_id = a1 returns 0 rows
    A->>A: lost ownership - cancel turn task, discard results, log claim_lost
    A->>DB: (if still trying) plan commit WHERE claim_id = a1 - 0 rows, ROLLBACK
    Note over A,DB: A never sends to Meta. Only the outbound dispatcher sends, and only parts committed by the current claim
```

### 6.4 Meta accepted, but the worker crashed before persisting the result

```mermaid
sequenceDiagram
    autonumber
    participant O1 as Outbound worker 1
    participant DB as Postgres
    participant M as Meta
    participant GW as Gateway
    participant O2 as Outbound worker 2
    O1->>DB: part P SENDING, attempt t1 (attempt_id t1) COMMIT
    O1->>M: POST /messages biz_opaque_callback_data = t1
    M-->>O1: 200 wamid.W
    O1--xO1: crash before COMMIT
    Note over DB: P stays SENDING, part lease expires
    O2->>DB: lease expired on a SENDING part - mark P UNKNOWN, attempt t1 UNKNOWN, reconcile_until now+120 s
    M->>GW: status sent, id W, biz_opaque_callback_data t1
    GW->>DB: INSERT delivery event (wamid W, attempt t1)
    O2->>DB: match event by attempt id t1 - attempt ACCEPTED, part ACCEPTED, wamid W
    Note over O2,DB: no resend - duplicate avoided because the receipt carries our attempt id
```

### 6.5 Uncertain outcome: no receipt arrives

```mermaid
sequenceDiagram
    autonumber
    participant O as Outbound dispatcher
    participant DB as Postgres
    participant M as Meta
    O->>DB: part P SENDING, attempt t1 COMMIT
    O->>M: POST /messages (t1)
    M--xO: ReadTimeout after the request was written
    O->>DB: attempt t1 UNKNOWN, part P UNKNOWN, reconcile_until now+120 s
    Note over O,DB: no in-call retry on an ambiguous error
    alt receipt for t1 arrives within the window
        O->>DB: part ACCEPTED (event matched)
    else window passes, part is duplicate-tolerant, attempts below 3, delivery window open
        O->>DB: part RETRY_WAIT, next_attempt_at with jitter
        O->>M: POST /messages (attempt t2) - accepted duplicate risk, one extra copy at most
        Note over O,DB: if a late receipt for t1 then arrives, P records both wamids and duplicate_sent is flagged in metrics
    else part is not duplicate-tolerant
        O->>DB: part FAILED reason UNCERTAIN, surfaced on the admin feed
    end
```

### 6.6 Partial response: the text succeeds, the PDF fails

```mermaid
sequenceDiagram
    autonumber
    participant O as Outbound dispatcher
    participant DB as Postgres
    participant M as Meta
    participant GW as Gateway
    O->>M: part 1 text (prose + balance card)
    M-->>O: 200 wamid T
    O->>DB: part 1 ACCEPTED
    O->>O: part 2 document - render invoice PDF from recipe
    alt synchronous failure (render error, upload error, or permanent 4xx)
        O->>DB: part 2 FAILED (error_class), turn delivery_summary PARTIAL
        O->>DB: INSERT correction part, dedupe key correction:part2 - ON CONFLICT DO NOTHING
        O->>M: correction text - I couldn't send the invoice PDF. Reply invoice to try again
    else accepted, then an asynchronous failure
        M-->>O: 200 wamid D, part 2 ACCEPTED
        M->>GW: status failed for wamid D (error code)
        GW->>DB: INSERT delivery event
        O->>DB: after a 60 s settle delay, no delivered or read evidence for D - delivery_status FAILED
        O->>DB: INSERT correction part (same dedupe key) if the window is open and no correction exists
    end
    Note over O,DB: the inbound stays DONE. Its turn outcome stays REPLIED_AI. Only the delivery summary becomes PARTIAL
```

### 6.7 Redis unavailable while work is pending in Postgres

```mermaid
sequenceDiagram
    autonumber
    participant M as Meta
    participant GW as Gateway
    participant DB as Postgres
    participant S as Worker supervisor
    participant A as arq worker
    participant ID as Inbound dispatcher
    participant R as Redis
    R--xR: Redis down
    A--xS: arq poll loop raises ConnectionError and exits
    S->>S: restart arq with backoff (5 s doubling to 60 s), keep dispatchers running
    M->>GW: message webhook
    GW->>DB: INSERT inbound RECEIVED + NOTIFY + COMMIT (no Redis needed)
    GW-->>M: 200
    DB-->>ID: notification
    ID->>DB: claim, run turn (caps fail closed so MENU, history empty so rebuilt from logs), plan commit
    Note over ID,DB: outbound dispatcher sends as normal. Rate limit falls back to a Postgres count
    R->>R: Redis back
    S->>A: arq restart succeeds, scheduled jobs resume
    Note over S,DB: nothing to replay for WhatsApp. Postgres held the work throughout
```

### 6.8 Out-of-order delivery receipts

```mermaid
sequenceDiagram
    participant M as Meta
    participant GW as Gateway
    participant DB as Postgres
    participant O as Outbound dispatcher
    M->>GW: status read (ts 10:00:09) for wamid W
    GW->>DB: INSERT event (W, read, 10:00:09)
    M->>GW: status delivered (ts 10:00:05)
    GW->>DB: INSERT event (W, delivered, 10:00:05)
    M->>GW: status failed (ts 10:00:03, code X)
    GW->>DB: INSERT event (W, failed, 10:00:03)
    O->>DB: derive - read evidence exists, so delivery_status READ, status_conflict = true
    Note over O,DB: positive evidence outranks failed. No correction is sent
```

---

## 7. Component responsibilities

| Component | Status | Responsibility | Never does |
|---|---|---|---|
| Gateway | RETAIN + statuses INTRODUCE | Verify, filter, dedupe, store inbound or delivery events, NOTIFY, 200/503 | Run the bot, call Meta, enqueue to arq |
| Worker supervisor | INTRODUCE | Run the dispatchers and arq. Restart arq with backoff. Exit only if a dispatcher dies | Hold business logic |
| Inbound dispatcher | INTRODUCE | LISTEN + poll. Head-of-line claim with fencing. Heartbeat. Retry and dead-letter policy | Send to Meta |
| TurnPipeline | REFACTOR | Build `TurnContext`, guards, router, engine, composer, **fenced plan commit** (parts + turn row + conversation state + inbound DONE) | Send to Meta, write after losing its claim |
| Identity and context | RETAIN resolver + INTRODUCE `TurnContext` | Match the sender, pick the school, verify possession, load children as handles, window state | Accept ids from the LLM |
| Guards | REFACTOR (move) | Existing gate order, unchanged | — |
| Router | REFACTOR | Deterministic pre-routing (§7.1) | Call the LLM |
| Flow engine | RETAIN | LINK, STOP/START, picker, contact flow, clarification answers, failed-delivery retry shortcut | — |
| MENU engine | RETAIN | Buttons and lists, calling capabilities and rendering cards | — |
| AI engine | REFACTOR | Bounded tool loop through the LLM adapter, ending in `respond` | Render values itself |
| Capability registry | INTRODUCE | Authorise, validate, call domain services, return typed results and facts, audit, apply the error taxonomy | Hold domain rules (services do) |
| Composer | INTRODUCE | Validate `respond`, substitute fact references, render cards, the defence-in-depth prose check, i18n strings | Accept values not in the fact table |
| Outbound dispatcher | INTRODUCE | Part claims, attempts, sends, ambiguous-outcome handling, receipt matching, status derivation, corrections, window and opt-out re-checks at send time | Re-run the LLM |
| Recorder | INTRODUCE | Turn rows, correlation, tool-call audit | Store message text or amounts |
| Knowledge | INTRODUCE (Phase 5) | Versioned, approved articles; FTS with thresholds; citations | Answer financial or attendance questions |

### 7.1 Router: no separate intent classifier

The router checks these in order; the first match handles the message:

1. Meta system events.
2. LINK code.
3. STOP/START.
4. School picker tap.
5. `cancel` inside a flow.
6. Answer to a pending clarification.
7. Contact-flow step.
8. Failed-delivery retry shortcut.
9. Menu interactive id → MENU engine (even in AI mode, as today).
10. Media outside a flow.
11. Free text → AI engine (AI mode) or MENU (MENU mode).

Intents are derived afterwards from the capabilities called and recorded on the turn row. A per-message classifier call is rejected (ADR-3): it adds 0.5–1.5 s and a model call, while Claude's tool selection already routes with the same context. Multiple intents in one message are handled by several capability calls in one turn. Ambiguity is handled by `respond.needs_clarification`. Unsupported requests produce a deterministic redirect text.

---

## 8. Module structure

Migrate gradually behind re-export shims. Existing imports and tests keep working.

```
app/api/v1/whatsapp.py              Gateway: verify, store inbound / delivery events, NOTIFY        (shrinks)
app/worker.py                       arq settings (RETAIN)
app/worker_runtime.py               Supervisor: dispatchers + supervised arq                           INTRODUCE
app/services/wa_bot/
    context.py        TurnContext, ChildRef, WindowState (frozen, deep-immutable)                   INTRODUCE
    claims.py         head-of-line claim, fencing, heartbeat, retry / dead-letter policy             INTRODUCE
    inbound_dispatcher.py   LISTEN/poll loop, concurrency limit, turn deadline                       INTRODUCE
    pipeline.py       TurnPipeline.run → Plan, fenced plan commit                                    REFACTOR (from api/v1/whatsapp.py)
    guards.py         gate chain                                                                     REFACTOR (from whatsapp_bot.py)
    router.py         deterministic pre-router                                                       REFACTOR
    composer.py       respond validation, fact substitution, cards, prose check, i18n                INTRODUCE
    facts.py          Fact, FactTable, card renderers (from menu _format_*)                         INTRODUCE / REFACTOR
    replies.py        reply part types (moved from whatsapp_menu_bot)                                REFACTOR
    outbound/
        dispatcher.py part claims, send loop, ambiguity handling, corrections                        INTRODUCE
        receipts.py   event matching, status derivation, settle logic                                INTRODUCE
        recipes.py    render recipes (invoice_pdf, report_pdf, photos) → bytes at send time          REFACTOR (from tools)
        window.py     24 h window + template purpose policy                                          INTRODUCE
    recorder.py       turn rows, correlation, tool audit                                             INTRODUCE
    conversation.py   whatsapp_conversations state                                                   INTRODUCE
    engines/menu.py, engines/ai.py, flows/contact.py                                                 RETAIN / REFACTOR
    llm/port.py, llm/anthropic.py                                                                    INTRODUCE / REFACTOR
    capabilities/registry.py, errors.py, children.py, billing.py, attendance.py, reports.py,
                 events.py, announcements.py, photos.py, contact.py, school_info.py, knowledge.py    REFACTOR (from whatsapp_bot_tools)
    ai_adapter.py     LLM-facing tool definitions, handle mapping, model-visible errors              INTRODUCE
```

`whatsapp_service` stays where it is, but its send method gains a `retry_ambiguous=False` mode used by the outbound dispatcher (§15.4). `parent_notifier` template sends keep their own path and the notification outbox. Moving them onto outbound parts is FUTURE.

---

## 9. Tool architecture

### 9.1 Layers

```
Domain services (existing)  ── billing_service, attendance_service, report_service, event_service,
        ▲                       announcement_service, contact_service, file/photo services
        │
Capability layer (shared)   ── one registry: CapabilitySpec → typed request → authorise → validate
        ▲          ▲            → call service → typed result + facts → audit → error taxonomy
        │          │
  MENU engine    AI tool adapter
  (deterministic   (generated JSON schemas, child handles, model-visible
   buttons/lists,   results with fact ids, per-turn limits, DELIVER → recipes,
   card rendering)  respond tool)
```

What is shared:
- authorisation (role, verification, opt-in, feature gates, child ownership)
- input validation and clamping
- business rules (by calling the services the parent portal uses)
- timeouts, audit and the error taxonomy
- fact and card rendering

What is not shared: the interaction model. MENU keeps button ids, list pickers and its fixed formatting. The AI sees tool schemas and fact ids. Neither is forced into the other's interface.

### 9.2 Capability spec

```python
class CapabilityKind(str, Enum):
    READ = "READ"            # returns data, no side effects
    DELIVERABLE = "DELIVERABLE"  # returns a render recipe (invoice/report PDF, photos); sent by the outbound dispatcher
    DRAFT = "DRAFT"          # prepares a write the parent must confirm via a deterministic flow step
    KNOWLEDGE = "KNOWLEDGE"  # tenant knowledge search (untrusted text, citations)

@dataclass(frozen=True, slots=True)
class CapabilitySpec:
    name: str
    kind: CapabilityKind
    request_model: type[BaseModel]       # typed input (child is a ChildRef resolved by the caller layer)
    result_model: type[BaseModel]        # typed output; produces Facts
    handler: Callable[[CapabilityCall], Awaitable[BaseModel]]
    requires_features: frozenset[str] = frozenset()
    child_scoped: bool = False
    timeout_s: float = 5.0               # recipes are built lazily, so DELIVERABLE stays cheap
    audit: Literal["hash", "none"] = "hash"
```

**AI adapter spec** (separate, references a capability):

```python
@dataclass(frozen=True, slots=True)
class AIToolSpec:
    tool_name: str                       # model-facing name
    description: str
    capability: str                      # CapabilitySpec.name
    llm_input_model: type[BaseModel]     # uses `child: Literal[handles]` built per turn, invoice by number
    max_per_turn: int = 5                # DELIVERABLE: 2 per kind; photos 1 call (≤10 images)
```

**MENU** calls capabilities directly with a `ChildRef` from its own child picker. It never goes through the AI adapter.

### 9.3 Execution contract

| Step | Where | Rule |
|---|---|---|
| Resolve the child | AI adapter | The handle must be in `TurnContext.children`, else `NOT_ALLOWED` |
| Validate | Capability | `request_model` validates; the JSON schema the model sees is advisory |
| Authorise | Capability | Parent, verified, opted in, features on (plan and tenant), then `_verify_parent_owns_child` (tenant, live link, not deleted) |
| Limit | AI adapter | `max_per_turn`, 12 tool calls per turn, dedupe of identical calls (existing fingerprint) |
| Execute | Capability | `asyncio.wait_for(timeout_s)` inside the turn's `tenant_scope` |
| Audit | Capability | `ai_tool_calls`: inbound id, claim id, capability, source (AI/MENU), args hash, outcome code, `duration_ms` |
| Return | AI adapter | Facts with ids and display strings; untrusted text labelled. No UUIDs, tenant ids or SQL |

### 9.4 Error taxonomy

Replaces the current `ToolErrorCode`. Each code has a fixed model-visible message; no exception text reaches the model.

**Business errors**

| Code | Retry in turn? | Model guidance | Parent outcome | Log | Replaces |
|---|---|---|---|---|---|
| `NO_DATA` | no | "Nothing recorded" | Deterministic "no record yet" card | INFO | — (was ambiguous with `NOT_FOUND`) |
| `NOT_FOUND` | no | Named record absent (e.g. invoice number) | Ask to check the number | INFO | `NOT_FOUND` |
| `NOT_ALLOWED` | no | Not this parent's child or record | Fixed "I can only see children linked to your account" | WARN + security counter | `NOT_ALLOWED` |
| `FEATURE_DISABLED` | no | The school doesn't use this | Fixed text | INFO | — |
| `INVALID_INPUT` | no (the model may correct once) | Input invalid | — | INFO | `BAD_INPUT` |
| `LIMIT_REACHED` | no | Per-turn or daily cap | "Try again later" / MENU | INFO | — |

**Failures**

| Code | Retry in turn? | Model guidance | Parent outcome | Log | Replaces |
|---|---|---|---|---|---|
| `DEPENDENCY_UNAVAILABLE` | once, after 0.5 s, if time allows | Temporary problem | "Temporary issue, try again" | WARN | `UNAVAILABLE` |
| `TIMEOUT` | no | Temporary problem | Same | WARN + duration | — |
| `RATE_LIMITED` | no | Temporary problem | Same | WARN | — |
| `INTERNAL` | no | Temporary problem | Same | ERROR + Sentry | `INTERNAL_ERROR` |

Business errors are expected outcomes and do not count toward the LLM circuit breaker or error-rate alerts. Failures do.

### 9.5 Catalogue

**Existing tools** (each calls the service the parent web portal uses)

| Capability | Kind | Service | AI tool | MENU | Notes |
|---|---|---|---|---|---|
| `children` | READ | `parent_dashboard_service._load_children` (made public) | rarely (in context) | yes | |
| `fee_balance` | READ | `billing_service.get_student_balance` / `get_children_balances` | `get_fee_balance` | yes | Requires `billing` |
| `attendance_history` | READ | `attendance_service.get_student_attendance_history` | `get_attendance` | yes | ≤30 days |
| `latest_report` | READ | `report_service` (finalised only) | `get_latest_report` | yes | |
| `class_teacher` | READ | `class_service` | `get_teacher` | yes | |
| `announcements` | READ | `announcement_service` (parent view) | `get_announcements` | yes | Body untrusted |
| `invoice_pdf` | DELIVERABLE | `billing_service.get_invoice` → recipe `invoice_pdf` | `prepare_invoice_pdf` | yes | "Latest" is defined as the newest issued; the existing default (oldest open) stays for "the invoice I need to pay". The descriptions say which |
| `report_pdf` | DELIVERABLE | recipe `report_pdf` | `prepare_report_pdf` | yes | |
| `photos` | DELIVERABLE | recipe `photos` | `prepare_photos` | yes | ≤10 |
| `contact_school` | DRAFT | `whatsapp_contact_flow.draft_from_ai` | `draft_message_to_school` | flow | Parent confirms with Send |

**New tools**

| Capability | Kind | Service | AI tool | MENU | Notes |
|---|---|---|---|---|---|
| `payment_history` | READ | `billing_service.get_student_statement` | `get_payment_history` | later | Phase 3 |
| `school_events` | READ | `event_service.list_events_for_parent` | `get_school_events` | later | Phase 3 |
| `school_information` | READ | `contact_service.contact_settings` + tenant contact fields | `get_school_information` | later | Phase 3 |
| `knowledge_search` | KNOWLEDGE | `knowledge_service.search` | `search_school_knowledge` | — | Phase 5 |

DELIVERABLE capabilities now return a **recipe** (kind plus internal ids, validated at plan time) instead of bytes. The PDF is rendered by the outbound dispatcher at send time (§15.3).

### 9.6 Parallel execution

Keep capability calls sequential within a turn.

- An `AsyncSession` can't be used concurrently.
- READ capabilities take milliseconds against a model call of seconds.
- PDF rendering has moved out of the turn into the outbound dispatcher, where parts for different senders already run concurrently.

---

## 10. Response truthfulness

### 10.1 Facts

Every READ result produces typed facts:

```python
class FactKind(str, Enum):
    MONEY = "MONEY"; DATE = "DATE"; DATETIME = "DATETIME"; INVOICE_REF = "INVOICE_REF"
    STATUS = "STATUS"            # enum value from the service (invoice status, attendance status)
    COUNT = "COUNT"; PERCENT = "PERCENT"; NAME = "NAME"; NO_DATA = "NO_DATA"
    UNTRUSTED_TEXT = "UNTRUSTED_TEXT"   # teacher note, announcement body, knowledge excerpt

@dataclass(frozen=True, slots=True)
class Fact:
    id: str                  # "f1".. unique within the turn
    kind: FactKind
    child: str | None        # handle
    value: object            # Decimal+currency, date, enum member, int — typed, from the service
    display: str             # rendered by the app (locale, currency via jurisdiction_service)
    source: str              # capability name
```

The fact table is a frozen tuple on the turn. The model receives each fact's `id`, `kind`, `child` and `display` in the tool result.

### 10.2 Cards

Cards are deterministic renderers per result type, generalised from the MENU's `_format_balance`, `_format_attendance`, `_format_report` and `_format_teacher`:

- `balance` card: outstanding total, unpaid invoices (number, due date, balance, status).
- `attendance` card: summary counts plus recent days with status.
- `report` card: latest report title, date, link to PDF.
- `invoice` card, `event` card, `payment_history` card.

MENU and AI render the same card for the same data, in the parent's language (`en`/`af`; other languages get English labels). Values and statuses on a card come only from typed facts.

### 10.3 The `respond` tool (structured final answer)

The AI loop ends only with a `respond` call. It is enforced with `tool_choice` on the final iteration, or by treating a plain-text stop as a protocol violation.

```json
{
  "message": "Here's Sipho's account. The balance is {f1}.",
  "cards": ["balance:c2"],
  "deliverables": ["d1"],
  "needs_clarification": null,
  "no_answer": null
}
```

- `message`: conversational prose in the parent's language. It may contain **fact placeholders** `{fN}` only.
- `cards`: card references for children in context, built from this turn's results.
- `deliverables`: recipe ids returned by DELIVERABLE capabilities this turn.
- `needs_clarification`: `{kind: CHILD_CHOICE | INVOICE_CHOICE | FREE_TEXT, question, options: [handles or fact ids]}`. The app renders buttons.
- `no_answer`: `{reason: NOT_SUPPORTED | NO_DATA | OUT_OF_SCOPE | KNOWLEDGE_NOT_FOUND}`. The app renders a fixed, translated text with the Contact-the-school button where relevant.

### 10.4 Composition rules (the guarantee)

1. Each placeholder must resolve to a fact from **this turn**, for a child in the context. Otherwise the reply is rejected.
2. Card and deliverable references must exist and belong to the context's children. Otherwise rejected.
3. The app substitutes `display` strings and renders cards. The model never supplies a value.
4. On rejection: one regeneration with a specific correction message. On a second rejection, a **deterministic fallback**: a neutral translated intro plus the cards for every READ result this turn. If there are none, the MENU response for the routed capability.
5. When a capability returned `NO_DATA` or an error, the only way to mention it is the corresponding card or `no_answer`.

**How this prevents unverified claims:**

| Claim | Can only appear as |
|---|---|
| Due date | A `DATE` fact or a card rendered from the invoice the service returned |
| Payment status | A `STATUS` fact (the service's enum) |
| Balance | A `MONEY` fact |
| Attendance | `attendance` cards or facts |

A turn that didn't call the capability has none of these to reference.

### 10.5 Defence in depth (not a guarantee)

**A lexical check on the prose outside placeholders.** It rejects:
- currency symbols and amounts
- date patterns
- invoice-number patterns
- digits other than small counts
- a status lexicon per language: paid, unpaid, overdue, owing, absent, present, late, excused, in credit, betaal, agterstallig, afwesig, laat, …

**Residual risk:** prose that conveys a status without the lexicon ("nothing to worry about on fees"). It is mitigated by:
- the system prompt rule "status and values only through placeholders and cards"
- the golden-conversation evaluation (Phase 6), which scores unsupported claims
- the turn row flag `prose_check_failed` for monitoring

This layer is explicitly not relied on for correctness.

---

## 11. Conversation data model

### 11.1 TurnContext (frozen, deep-immutable)

```python
@dataclass(frozen=True, slots=True)
class ChildRef:
    handle: str                 # "c1"
    student_id: uuid.UUID
    tenant_id: uuid.UUID
    first_name: str             # escaped for prompts
    class_name: str | None

@dataclass(frozen=True, slots=True)
class TurnContext:
    inbound_id: uuid.UUID
    claim_id: uuid.UUID
    claim_version: int
    tenant_id: uuid.UUID
    user_id: uuid.UUID
    role: str
    locale: str
    mode: BotMode
    features: frozenset[str]            # plan ∩ tenant, resolved once
    children: tuple[ChildRef, ...]      # ordered, immutable
    active_child: str | None            # handle
    pending: PendingState | None        # frozen dataclass
    window: WindowState                 # last_inbound_at, closes_at (frozen)
    terminology: tuple[tuple[str, str], ...]

    def child(self, handle: str) -> ChildRef | None: ...   # lookup over the tuple; no exposed dict
```

- No `dict`, `list` or `set` fields. Nested values are frozen dataclasses, tuples, `frozenset`s, or primitives.
- Lookup is a method over the tuple, so no mutable mapping is exposed. If a mapping is needed it is `types.MappingProxyType` over a private dict built in the constructor and not stored elsewhere.
- Changing state (e.g. a new active child) produces a **new** context via `dataclasses.replace` and a new conversation-row version. It never mutates.
- "Effectively immutable": Python can bypass `frozen` via `object.__setattr__`. A unit test asserts that every field type is in the allowed immutable set, and code review forbids `object.__setattr__` in `wa_bot`.
- `children` is rebuilt every turn from live `parent_students` links. History or stored state can never add a child.

### 11.2 Where state lives

**Redis (cache)**

| State | Store | If lost |
|---|---|---|
| AI text history | Redis, 24 h | Rebuilt from the inbound and outbound logs (last N text turns) |
| School-picker choice | Redis | Picker asked again |
| Rate counters, caps | Redis | Caps fail closed (existing). Rate limit falls back to a Postgres count |

**Postgres (durable)**

| State | Store | If lost |
|---|---|---|
| Active child, pending clarification, contact-flow state | `whatsapp_conversations` | Durable |
| Work state, turns, parts, attempts, events | Postgres tables (§22) | Durable |

### 11.3 `whatsapp_conversations`

```sql
CREATE TABLE whatsapp_conversations (
    id              uuid PRIMARY KEY,
    tenant_id       uuid NOT NULL REFERENCES tenants(id),
    user_id         uuid NOT NULL,
    active_child_id uuid NULL,
    pending         jsonb NULL,          -- {kind, options:[handles→student ids], request_text_ref, created_at}
    pending_expires_at timestamptz NULL,
    flow            jsonb NULL,          -- contact flow state (file ids, topic, draft)
    flow_expires_at timestamptz NULL,
    version         integer NOT NULL DEFAULT 0,
    created_at, updated_at timestamptz NOT NULL,
    CONSTRAINT uq_wa_conv_tenant_user UNIQUE (tenant_id, user_id),
    CONSTRAINT fk_wa_conv_user  FOREIGN KEY (tenant_id, user_id)
        REFERENCES users (tenant_id, id) ON DELETE CASCADE,
    CONSTRAINT fk_wa_conv_child FOREIGN KEY (tenant_id, active_child_id)
        REFERENCES students (tenant_id, id) ON DELETE SET NULL (active_child_id)
);
-- prerequisites (cheap: id is already the PK)
ALTER TABLE users    ADD CONSTRAINT uq_users_tenant_id    UNIQUE (tenant_id, id);
ALTER TABLE students ADD CONSTRAINT uq_students_tenant_id UNIQUE (tenant_id, id);
-- RLS: tenant_id = current setting, as for other tenant tables
```

- **Composite foreign keys** make it impossible to store a user or child from another tenant. That is a database guarantee, independent of application code.
- `ON DELETE SET NULL (active_child_id)` (Postgres 15+ column list) nulls only the child, not `tenant_id`. Soft deletes don't fire foreign keys, so the per-turn rebuild from live links and `_verify_parent_owns_child` remain the ownership check: same tenant is guaranteed by the database, being *this parent's* child by the application.
- Users are per-tenant in this schema (§2.4). One phone linked to two schools therefore has two conversation rows, one per `(tenant_id, user_id)`. The school picker decides which one a message belongs to.
- Updates are optimistic: `UPDATE … SET …, version = version + 1 WHERE id = :id AND version = :v`. They are written in the fenced plan-commit transaction, so a stale worker's state change rolls back with its plan.
- **Expiry:** expired `pending`/`flow` are ignored on read and cleared on the next write. Rows untouched for 30 days are purged. Orphan clean-up (POPIA) deletes them.

### 11.4 Rejected persistence

- **`conversation_messages`:** duplicates the logs.
- **Storing LLM reasoning, prompts or raw tool results:** privacy cost, no operational use.
- **Generic workflow and tool-execution journals:** turn rows, `ai_tool_calls`, parts and attempts already give the audit trail.

---

## 12. Workflow execution

| Type | Examples | Persistence | After a crash |
|---|---|---|---|
| Deterministic flows | LINK, STOP/START, picker, contact flow, clarification, delivery-retry shortcut | `whatsapp_conversations` (fenced, versioned) | State is read at the start of each turn. Step effects commit with the plan |
| Bounded agent turn | AI loop (multi-tool, multi-child) | None mid-turn. The plan commit is atomic | No plan committed → the turn re-runs (reads are idempotent). Plan committed → parts are delivered and the LLM is never re-run |
| Domain writes | FUTURE: RSVP, report absence | DRAFT → confirm button → flow step calls the service with idempotency key `inbound_id` inside the fenced commit | The service's unique key makes a re-run a no-op |
| Delivery | All outbound parts | Parts, attempts, events | §15 |

**Why no workflow engine:** the longest process is a 30-minute contact draft. Revisit if a process spans days or several external systems.

### 12.1 The brief's example (latest invoice + balance)

| # | Step | Mechanism |
|---|---|---|
| 1 | Resolve the parent | Identity resolver |
| 2 | Which child | Context children + active child |
| 3 | Clarify if ambiguous | `respond.needs_clarification` → pending row → buttons (§6.2) |
| 4 | Verify the relationship | Capability authorisation |
| 5 | Invoice | `invoice_pdf` DELIVERABLE → recipe |
| 6 | Balance | `fee_balance` facts |
| 7 | Validate | Composer rules (§10.4) |
| 8 | Deliver | Outbound parts. The PDF is rendered and uploaded at send time |
| 9 | Confirm the outcome | Part states plus receipts; a correction on failure (§6.6) |

---

## 13. Knowledge retrieval (Phase 5)

**Current state:** none. Structured facts (hours, contacts, term dates, fees) are served by READ capabilities. Knowledge is for policy prose only.

### 13.1 Data model: one table, versioned rows

```sql
CREATE TABLE knowledge_articles (
    id             uuid PRIMARY KEY,
    tenant_id      uuid NOT NULL REFERENCES tenants(id),
    article_key    uuid NOT NULL,          -- stable identity across versions
    version        integer NOT NULL,
    status         varchar(12) NOT NULL,   -- DRAFT | IN_REVIEW | PUBLISHED | ARCHIVED
    title          varchar(200) NOT NULL,
    body           text NOT NULL CHECK (length(body) <= 8000),
    category       varchar(40),
    language       varchar(5) NOT NULL,    -- en | af
    effective_from date NOT NULL,
    effective_to   date NULL,
    review_due_at  date NOT NULL,          -- default effective_from + 12 months
    source_file_id uuid NULL REFERENCES file_entities(id),
    source_pages   int4range NULL,         -- e.g. [3,5)
    authored_by    uuid NOT NULL, submitted_at timestamptz,
    approved_by    uuid NULL, approved_at timestamptz NULL,
    stale_reason   varchar(40) NULL,       -- SOURCE_DELETED | SOURCE_REPLACED | REVIEW_OVERDUE
    search         tsvector GENERATED ALWAYS AS (...) STORED,
    created_at, updated_at, deleted_at,
    UNIQUE (tenant_id, article_key, version)
);
CREATE UNIQUE INDEX uq_knowledge_one_published ON knowledge_articles (tenant_id, article_key)
    WHERE status = 'PUBLISHED' AND deleted_at IS NULL;
CREATE INDEX ix_knowledge_search ON knowledge_articles USING gin (search);
-- RLS on tenant_id
```

- **Lifecycle:** `DRAFT → IN_REVIEW → PUBLISHED`. Publishing a new version archives the previous published one in the same transaction.
- **Approval:**
  - A `SCHOOL_ADMIN` approves.
  - When the tenant has two or more admins, the approver must differ from the author (a tenant setting, default on).
  - PDF upload only proposes drafts (text extraction with page ranges). A person always reviews.
- **Retrieval eligibility:** `PUBLISHED`, `effective_from ≤ today`, `effective_to` null or ≥ today, `review_due_at ≥ today`, `stale_reason` null.
- **Stale invalidation:**
  - Deleting or replacing the source file sets `stale_reason`.
  - A daily scheduled job marks articles past `review_due_at` and notifies the admins.
  - Stale articles are excluded from retrieval, never served with a warning.

### 13.2 Search, thresholds, no-answer

- Each article is indexed with the configuration for its `language`:
  - `english` for `en`.
  - For `af`, **undecided until evaluated**: candidates are `simple` (no stemming, exact tokens), `dutch` (a related-language stemmer, untested on Afrikaans) and `simple` + `unaccent` + `pg_trgm` similarity. `simple` is not linguistic Afrikaans support.
- **Query:** detect the parent's language (from the AI's `respond` language, falling back to `user.language`). Search that language's articles; if there are no hits, search the other language and translate the answer with a citation.
- **Confidence:** a hit qualifies only if both hold, with thresholds calibrated per language on the evaluation set:
  - `ts_rank_cd` ≥ threshold
  - matched query lexemes / query lexemes ≥ coverage threshold
- **No answer:** no qualifying hit → `respond.no_answer = KNOWLEDGE_NOT_FOUND`. The app sends "I don't have that information. Would you like to ask the school?" with the Contact-the-school button. The model must not answer policy questions from general knowledge (prompt rule plus evaluation).
- **Citations:** excerpts are `UNTRUSTED_TEXT` facts carrying the title, version and effective date. The card shows "From *Sick child policy* (effective 1 Feb 2027)". Source page references are shown to staff in the admin view.
- **Precedence:** capability facts beat article text. Fee and attendance questions never use knowledge results (capability routing plus prompt rule).

### 13.3 Evaluation (Phase 5 exit gate)

- Seed two test tenants with about 25 articles each in English and Afrikaans.
- About 60 questions per language: answerable, paraphrased, misspelt, cross-language, and unanswerable.
- **Metrics:**
  - hit@3
  - answer precision
  - **no-answer precision** (does the system decline when nothing is relevant?)
  - wrong-tenant hits, which must be 0
- Pick the Afrikaans configuration and thresholds from these results.
- **Trigger for pgvector (FUTURE):** Afrikaans hit@3 < 0.8, or English < 0.85, after tuning.

---

## 14. Reliability: inbound processing

### 14.1 States

```mermaid
stateDiagram-v2
    [*] --> RECEIVED: webhook commit + NOTIFY
    RECEIVED --> PROCESSING: claim (claim_version+1, claim_id, lease)
    RETRY_WAIT --> PROCESSING: next_attempt_at reached, re-claim
    PROCESSING --> PROCESSING: lease expired, re-claim by another worker (fencing)
    PROCESSING --> DONE: fenced plan commit (turn outcome recorded, parts created or none)
    PROCESSING --> SKIPPED: superseded by a newer message (fenced)
    PROCESSING --> RETRY_WAIT: recoverable failure, attempts below 3
    PROCESSING --> DEAD: terminal failure or attempts = 3
    DONE --> [*]
    SKIPPED --> [*]
    DEAD --> [*]
```

`processed_at` is kept and set on entry to a terminal state, so the existing admin views and retention keep working.

### 14.2 Claim, fencing, heartbeat

**Claim transaction** (short; no pinned connection):

```sql
BEGIN;
SELECT pg_advisory_xact_lock(hashtextextended('wa-in:' || :phone_digits, 0));
-- the head of this sender's unfinished messages
SELECT id, status, claim_version FROM whatsapp_inbound_messages
 WHERE from_phone = :phone AND status IN ('RECEIVED','PROCESSING','RETRY_WAIT')
 ORDER BY provider_ts, created_at, id LIMIT 1;
-- claimable only if it is the head AND (RECEIVED, or RETRY_WAIT due, or PROCESSING with expired lease)
UPDATE whatsapp_inbound_messages
   SET status='PROCESSING', claim_version = claim_version + 1, claim_id = :new_claim_id,
       claimed_at = now(), lease_until = now() + interval '60 seconds', attempts = attempts + 1
 WHERE id = :head_id AND claim_version = :seen_version
   AND (status='RECEIVED' OR (status='RETRY_WAIT' AND next_attempt_at <= now())
        OR (status='PROCESSING' AND lease_until < now()))
RETURNING claim_version;
COMMIT;
```

- **Candidate discovery** (outside the lock): `SELECT DISTINCT ON (from_phone) … ORDER BY from_phone, provider_ts, created_at, id` over unfinished rows, limit 20, ordered oldest first.
- **The advisory lock is transaction-scoped:** held for milliseconds, released at commit or rollback, never pinned. It serialises the head decision per sender, closing the race where two workers claim two different rows for the same phone.
- **Fencing token:** `claim_version`, monotonic per row. `claim_id` (UUID per attempt) identifies the attempt in logs, tool audit and turn rows.

**Every later write by the turn is conditional:**

```sql
... WHERE id = :inbound_id AND claim_id = :claim_id AND status = 'PROCESSING' AND lease_until > now()
```

- **Heartbeat:**
  - Every 15 s, on its own short connection (never the turn's `AsyncSession`).
  - `UPDATE … SET lease_until = now() + 60 s WHERE id = :id AND claim_id = :claim_id AND status='PROCESSING' AND lease_until > now() AND claimed_at + interval '90 seconds' > now()`.
  - Zero rows means ownership is lost: the heartbeat cancels the turn task.
- **Plan commit (the fence):** one transaction that inserts:
  - outbound parts
  - the turn row
  - the conversation-state update (version-checked)
  - any confirmed DRAFT write (idempotency key = inbound id)
  - the inbound transition to `DONE` with the claim condition

  If the inbound update affects 0 rows, the transaction rolls back: a stale worker's results never become visible.
- **A stale worker cannot dispatch outbound work:**
  1. Turn workers never call Meta.
  2. Parts exist only if the fenced commit succeeded.
  3. The outbound dispatcher sends only committed parts under its own part claim.

  The only external calls a stale turn worker can make are LLM requests and reads, which cost tokens but don't affect the parent. The caps bound that cost.

### 14.3 Sender ordering: decision

**Option A: session advisory lock** (revision 1)
- **Connection use:** pins one pooled connection for the whole turn (up to 90 s). The worker pool is 15, so long AI turns starve other jobs.
- **Unlock:** must be explicit, on the same connection. A pooled connection returned on an exception path keeps the lock, because session locks survive transaction end.
- **Timeout:** needs polling with `pg_try_advisory_lock` (no native wait timeout).
- **FIFO:** no. Waiters are not queued in order, and the lock says nothing about which message is processed.
- **Stale worker:** the lock is released only when the connection dies. A hung process holds it indefinitely.
- **Multiple processes:** works.
- **Observability:** opaque (`pg_locks` only).

**Option B: database head-of-line claim + transaction advisory lock** (chosen)
- **Connection use:** the claim transaction holds a connection for milliseconds. During the turn, only the 15 s heartbeat touches the database.
- **Unlock:** nothing to release. Ownership is data (`claim_id`, `lease_until`).
- **Timeout:** no waiting at all. A sender whose head is busy simply isn't claimable, and the dispatcher moves to other senders.
- **FIFO:** deterministic. Only the oldest unfinished message per sender, by `(provider_ts, created_at, id)`, can be claimed.
- **Stale worker:** the lease expires, the fencing token advances, and the stale worker's writes are rejected.
- **Multiple processes:** works. The web never claims; worker dispatcher instances can scale.
- **Observability:** visible in rows (status, attempts, lease, claim id).

Notes:

- `provider_ts` is Meta's message timestamp (seconds) and is stored at ingest. Meta does not guarantee webhook order, so ordering by insert time alone can invert two quick messages. Ties are broken by `created_at` (our insert), then `id`.
- **A message that arrives late with an older `provider_ts`** than an already-answered one is processed when it becomes head. The existing supersede rules apply: chit-chat older than an answered message within the catch-up window is `SKIPPED`. Flow-critical messages (LINK, STOP/START, contact-flow steps, media) are never skipped.
- **Backlog collapse is kept:** when the head is supersedable and a newer unfinished message exists within the 1 h window, the head is marked `SKIPPED` under its claim and the next head is claimed immediately.
- **Head-of-line blocking is bounded:** a stuck head blocks its sender for at most `lease + deadline` per attempt (150 s), 3 attempts, then `DEAD`.

### 14.4 Timing relationships (single source)

| Parameter | Value | Constraint it satisfies |
|---|---|---|
| Inbound lease TTL | 60 s | ≥ 4 × heartbeat interval, so up to 3 heartbeats can be missed or delayed before losing the lease |
| Heartbeat interval | 15 s | ≤ lease / 4 |
| Turn deadline (hard, `asyncio.wait_for`) | 90 s | ≥ AI loop 30 s + MENU fallback + plan commit, with margin. Heartbeat never extends the lease beyond `claimed_at + 90 s` |
| Dispatcher task timeout (outer) | 120 s | > turn deadline, so our own deadline fires first and cleans up |
| Maximum ownership before recovery | 150 s | = deadline + one lease TTL |
| Inbound attempts | 3 | Retry delays 30 s and 120 s, ±20 % jitter |
| Part lease, text/interactive | 45 s | ≥ HTTP call timeout (15 s) + commit + 15 s margin. No heartbeat needed (one call) |
| Part lease, document/image | 120 s | ≥ render (≤ 30 s) + media upload (≤ 60 s) + send (≤ 15 s) + margin |
| Pre-call lease check | remaining lease ≥ call timeout + 10 s, else renew (conditional) or abort | A part claim can't expire mid-call in the normal case |
| UNKNOWN reconciliation window | 120 s | Receipts normally arrive within seconds |
| Part attempts | 3 | Delays 5 s and 30 s, full jitter |
| Receipt settle delay before reacting to `failed` | 60 s | Absorbs out-of-order callbacks |
| Dispatcher poll interval (fallback to NOTIFY) | 5 s | Bounds latency if a notification is missed |
| Dispatcher concurrency | 5 turns + 5 sends per worker process | Connection budget: about 12 of 15 pool connections at peak |
| arq job timeout (other jobs) | 300 s (unchanged) | No longer related to WhatsApp |

### 14.5 Recoverable versus terminal failures

**Recoverable** (→ `RETRY_WAIT`, then re-claim):
- Postgres errors during the turn
- `DEPENDENCY_UNAVAILABLE` in identity or guards (e.g. the subscription load fails)
- turn deadline exceeded with no fallback possible
- lost ownership (the new owner handles it; the old attempt is simply abandoned)

**Terminal, with an outcome** (→ `DONE`; the turn outcome records why):
- OFF mode
- unknown sender
- staff sender
- rate limited
- opted out (the existing resume text is the reply)
- unverified (connect prompt)
- `NO_PERMITTED_CHANNEL`
- stale backlog beyond 6 h

**Terminal, failed** (→ `DEAD` plus a `job_dead_letters` row):
- attempts exhausted
- a non-retryable bug class (`INTERNAL` repeated on the same input)

When the window is still open, a `DEAD` inbound plans one fixed apology part ("Sorry, I couldn't answer that. Please try again or tap Contact the school"), with dedupe key `apology:{inbound_id}`. Planning the apology is itself a fenced commit by the last owner.

### 14.6 Three separate outcomes

| Field | Where | Values | Meaning |
|---|---|---|---|
| Inbound processing status | `whatsapp_inbound_messages.status` | `RECEIVED, PROCESSING, RETRY_WAIT, DONE, SKIPPED, DEAD` | Has the message been handled? |
| Turn outcome | `whatsapp_bot_turns.outcome` + `reason` | `REPLIED_AI, REPLIED_MENU, REPLIED_FLOW, FALLBACK_MENU, NO_REPLY, FAILED` | What did we decide to say? |
| Delivery summary | `whatsapp_bot_turns.delivery_summary`, maintained by the outbound dispatcher | `PENDING, COMPLETE, PARTIAL, UNDELIVERED, UNCERTAIN` | Did Meta accept or deliver it? |

Example: the text is accepted and the PDF fails. The inbound is `DONE`, the outcome is `REPLIED_AI`, and the delivery summary is `PARTIAL`. Recovery never re-runs the turn because of a delivery problem; delivery problems are handled at part level (retry, correction). `DONE` means planned, not delivered.

---

## 15. Delivery model

### 15.1 What can and cannot be guaranteed

| Property | Provided? | How |
|---|---|---|
| Local database idempotency | **Yes** | Unique keys and conditional state transitions. A part is created once (`dedupe_key`). An attempt row exists before every call. State moves only forward under the part claim |
| External API idempotency | **No** | The Cloud API `/messages` endpoint has no idempotency key. Two identical POSTs create two messages. `biz_opaque_callback_data` is used for **correlation** of receipts, not deduplication |
| At-least-once delivery attempt | **Yes**, within limits | Every committed part is attempted until it is accepted, permanently failed, cancelled (opt-out), or expired (window closed or stale) |
| Duplicate risk | **Bounded, not zero** | Only after an ambiguous outcome (§15.4) with no receipt inside the 120 s window, only for duplicate-tolerant parts, at most once per part (one ambiguous retry) |
| Message loss | **Possible and always recorded** | Permanent Meta rejection, the window closing before success, opt-out before sending, or attempts exhausted. Each ends `FAILED`, `CANCELLED` or `EXPIRED` with a reason, visible in admin |
| Exactly-once end to end | **No** | Not claimed |

### 15.2 Part state machine

```mermaid
stateDiagram-v2
    [*] --> PENDING: fenced plan commit
    PENDING --> SENDING: part claim + attempt row (before the call)
    RETRY_WAIT --> SENDING: next_attempt_at reached
    SENDING --> ACCEPTED: 200 with wamid persisted
    SENDING --> RETRY_WAIT: definitely-not-sent error (connect failure, 429, 4xx retryable)
    SENDING --> FAILED: permanent rejection (4xx non-retryable, render failure non-retryable)
    SENDING --> UNKNOWN: ambiguous error, or part lease expired while SENDING
    UNKNOWN --> ACCEPTED: receipt matched by attempt id
    UNKNOWN --> RETRY_WAIT: window passed, duplicate-tolerant, attempts below max
    UNKNOWN --> FAILED: window passed, not duplicate-tolerant or attempts exhausted
    PENDING --> CANCELLED: opted out, ownership revoked, superseded
    RETRY_WAIT --> CANCELLED: opted out
    PENDING --> EXPIRED: messaging window closed or reply stale
    RETRY_WAIT --> EXPIRED: messaging window closed or reply stale
    ACCEPTED --> [*]
    FAILED --> [*]
    CANCELLED --> [*]
    EXPIRED --> [*]
```

**Mapping to the brief's list:**
- PENDING, SENDING, ACCEPTED, FAILED and UNKNOWN are **send states**.
- DELIVERED and READ are **delivery statuses** (§15.6), tracked in a separate column, because they come from callbacks after `ACCEPTED`.
- RETRY_WAIT, CANCELLED and EXPIRED are added so that waiting, opt-out and window closure are explicit rather than overloaded on FAILED.

### 15.3 Parts and recipes

Each part row (`whatsapp_outbound_messages`, extended) holds:
- `inbound_message_id`
- `part_seq`
- `kind` (text, interactive_buttons, interactive_list, document, image, correction, apology)
- `dedupe_key` (unique)
- the payload:
  - text/interactive: the rendered body and buttons
  - document/image: a **recipe**, e.g. `{"recipe": "invoice_pdf", "invoice_id": …, "student_id": …}` (internal ids, never LLM-supplied)
- `duplicate_tolerant` (true for all current bot parts)
- `deliver_before` (the window close or staleness limit, whichever is earlier)
- the planning `claim_version`

Rendering at send time means:
- PDFs aren't stored in Postgres.
- A retry re-renders the current data.
- The upload's Meta `media_id` is stored on the attempt and reused by later attempts within its validity, so it isn't uploaded again.

**Ordering within a sender:** a part is claimable only when all lower `part_seq` parts of the same inbound, and all parts of earlier inbounds for the same phone, are in a terminal send state or `UNKNOWN` past their window. Text before document, as today.

### 15.4 Classifying send outcomes

The outbound dispatcher calls `whatsapp_service` in **no-ambiguous-retry mode**: one HTTP request per attempt, so ambiguity is decided here, not hidden in a retry loop.

| Outcome | Class | Part transition |
|---|---|---|
| `ConnectError`, `ConnectTimeout`, `PoolTimeout` (request never sent) | Not sent | `RETRY_WAIT` |
| HTTP 429 / Meta throughput codes (130429, pair limit 131056) | Not accepted | `RETRY_WAIT`, delay ≥ `Retry-After` or 6 s |
| HTTP 4xx other (e.g. 131047 window, 131026 undeliverable, 131051 unsupported, 100 invalid parameter) | Rejected | `FAILED` (error code stored). 131047 → `EXPIRED` |
| HTTP 200 with a wamid | Accepted | `ACCEPTED` |
| `WriteTimeout`, `ReadTimeout`, `RemoteProtocolError`, connection reset after the request was written | **Ambiguous** | `UNKNOWN` |
| HTTP 5xx | **Ambiguous** (Meta does not document 5xx as "not processed") | `UNKNOWN` |
| HTTP 200 without a parseable wamid | **Ambiguous** | `UNKNOWN` |
| Media render failure | Not sent | `RETRY_WAIT` once, then `FAILED` |
| Media upload failure | Not sent (no message exists yet) | `RETRY_WAIT` |

The current in-call retry on ReadTimeout/TransportError is the existing duplicate source. Phase 0 restricts it for bot replies; Phase 2 replaces it.

### 15.5 Reconciling uncertain outcomes

1. Every attempt has `attempt_id` (UUID), sent as `biz_opaque_callback_data`. It contains no PII and nothing else.
2. Receipts carrying that value are matched to the attempt even when the wamid was never persisted (§6.4).
3. Unmatched receipts (no attempt id, unknown wamid) are stored and retried for matching for 10 minutes. Then they are kept for 7 days for diagnosis.
4. If no receipt arrives within 120 s after `UNKNOWN`:
   - duplicate-tolerant, attempts < 3, still before `deliver_before` → `RETRY_WAIT` (one extra copy is the accepted risk)
   - otherwise → `FAILED` with reason `UNCERTAIN`

   If a receipt for the first attempt arrives later, it is matched and `duplicate_sent` is recorded.
5. Only **one** ambiguous retry is allowed per part, so a part can produce at most two copies.
6. No Meta API exists to look up a message by our correlation value, so reconciliation relies on receipts alone (to verify: appendix A1).

### 15.6 Delivery receipts

- **Synchronous acceptance** (HTTP 200 + wamid) sets send state `ACCEPTED`. It is our record that Meta took the message, not that it reached the phone.
- **Asynchronous callbacks** (`sent`, `delivered`, `read`, `failed`, plus any unknown future status, stored verbatim) are inserted into `whatsapp_delivery_events` by the gateway (HMAC-verified, deduped on `(meta_message_id, status, meta_timestamp)`).
- The outbound dispatcher matches events to attempts and parts (by attempt id, else wamid) and **derives** `delivery_status`:

```
READ       if any read event
DELIVERED  else if any delivered event
FAILED     else if any failed event (and the settle delay of 60 s has passed since it was received)
SENT       else if any sent event
NONE       otherwise
status_conflict = failed event coexists with delivered/read
```

- Positive evidence outranks failure, because callbacks arrive out of order and a later `delivered` proves the message arrived.
- `FAILED` is not acted on (no correction) until the settle delay passes without positive evidence. It can still be superseded later; if so, `status_conflict` is set and no further action is taken.
- Event timestamps (Meta's) are kept for the admin timeline. The derivation doesn't depend on arrival order.

### 15.7 Corrections (idempotent)

- **Trigger:** a document or image part reaches `FAILED`, `EXPIRED` or `UNCERTAIN`, or its derived delivery status settles at `FAILED`, while an earlier text part of the same inbound was `ACCEPTED`.
- The correction is a new part with `dedupe_key = 'correction:' || failed_part_id`, inserted `ON CONFLICT DO NOTHING`. There is at most one correction per failed part and at most 2 per inbound; the rest are folded into the second.
- The text is fixed and translated: "I couldn't send the {invoice PDF} just now. Reply *invoice* to try again, or open it at classup.co.za/billing." It also records a retry shortcut in the conversation `pending` state.
- A correction is sent only while the window is open. It is never corrected itself; a failed correction is recorded and stops there.
- If the text part failed and the document succeeded, there is no correction: the parent has the document.

### 15.8 The 24-hour messaging window

| Situation | Permitted outbound |
|---|---|
| Within 24 h of the parent's **latest** inbound message from that number (`window.closes_at = max(provider_ts) + 24 h`) | Free-form messages: bot replies, corrections, apologies, clarification buttons |
| Outside the window, for a purpose with an approved template | That template, **only for its approved purpose**. Today: `school_reply` for staff replies (contact flow), and the `parent_notifier` notification templates for their events. Bot answers are never sent as templates |
| Outside the window, with no approved template for the purpose | Nothing. The part is `EXPIRED`, and the inbound's turn outcome is `NO_REPLY` with reason `NO_PERMITTED_CHANNEL` if it hadn't been planned. Shown on the admin feed |

- The window is checked at plan time and again before **every** send attempt; Meta's 131047 is a backstop.
- **Product staleness rule** (separate from Meta policy): a bot reply is not planned for a message older than **6 h** (`NO_REPLY` / `STALE`), and an unsent part expires 6 h after planning. A late answer to a question the parent has moved on from is unhelpful even inside the window. The existing 2-minute apology prefix is kept for late replies.
- **Owner decision (open):** whether to register a Utility template whose sole purpose is "we couldn't reply to your message; open ClassUp or message us again". Until approved, nothing is sent outside the window.

### 15.9 Send-time re-checks

Before each attempt the dispatcher re-reads:
- `whatsapp_opted_in` (STOP since planning → `CANCELLED`)
- the user's active and verified state for this number
- the tenant block and subscription
- the window

The gates are evaluated again at send time because minutes can pass between plan and send.

---

## 16. Redis outage and worker runtime

**Current behaviour:**
- Webhook `enqueue` falls back to an in-web fire-and-forget task.
- arq's poll loop raises on Redis connection errors and the process exits; Railway restarts it (ALWAYS).
- The sender lock falls back to a per-process lock.
- Rate limits fail open.
- Caps fail closed (MENU).
- History is empty.

**Target:**

1. **No WhatsApp work depends on Redis.** The webhook commits and NOTIFYs; dispatchers discover work via LISTEN and a 5 s poll on partial indexes.
2. **The worker supervisor** (`app/worker_runtime.py`, started by `startup.py worker`) runs three things in one asyncio process:
   - the inbound dispatcher
   - the outbound dispatcher
   - arq, created programmatically

   When arq exits on a Redis error, the supervisor logs it, keeps the dispatchers running, and restarts arq with exponential backoff (5 s doubling to 60 s, with jitter). If a dispatcher dies, the process exits so Railway restarts everything.
3. **LISTEN** uses one dedicated `asyncpg` connection outside the SQLAlchemy pool. If it drops, the poll loop covers the gap while it reconnects.
4. **During the outage:**
   - Caps fail closed (MENU replies).
   - History is rebuilt from the logs (Phase 4) or is empty.
   - The per-phone and per-user rate limits fall back to Postgres counts over `whatsapp_inbound_messages (from_phone, created_at)` (indexed) instead of failing open.
   - The school picker is asked again.
   - Scheduled arq jobs pause. They are idempotent and catch up when arq returns; the existing page-load safety nets still apply.
5. **When Redis recovers:** arq's restart succeeds and its jobs resume. Caps and history resume. **Nothing is replayed for WhatsApp,** because Postgres held the work throughout.
6. **The web never runs background work in production.** The inline `enqueue` fallback is removed for `whatsapp_inbound`.
   - A `WA_DISPATCH_IN_WEB=true` setting runs the dispatchers as **app-lifespan-managed tasks** (started on startup, cancelled and awaited on shutdown) in single-process local development and tests only.
   - The config check refuses it when `APP_ENV=production` (the same pattern as `check_secrets`).
7. **Prerequisite:** production must run the `classup-worker` service before Phase 1 is enabled there. Until then production keeps the current path; the new pipeline is behind `WA_PIPELINE_V2`.

---

## 17. Security and authorisation model

### 17.1 Trust boundaries

```mermaid
flowchart TB
    subgraph Untrusted
        A[Webhook bodies: messages and statuses]
        B[Parent text and media]
        C[LLM output: tool calls and respond]
        D[Staff-authored text and knowledge articles]
        E[Redis contents]
        F[Delivery receipts]
    end
    subgraph Trusted["Decided in code"]
        G[HMAC-verified sender phone]
        H[User row, exact digits + verified possession]
        I[tenant_id from the User row]
        J[children from live parent_students links]
        K[features: plan and tenant, subscription state]
        L[typed facts from domain services]
    end
    A -- HMAC --> G -- resolver --> H --> I --> J
    I --> K
    C -- adapter: handles, validation, authorisation --> J
    C -- composer: fact references only --> L
    D -- labelled untrusted --> C
    E -- re-validated every turn --> J
    F -- matched to our attempt ids, update status only --> L
```

### 17.2 Threats and controls

| Threat | Existing control | Added control |
|---|---|---|
| Forged webhook or receipt | HMAC fail-closed | Receipts can only update the status of parts we created; they never create parts |
| Recycled or borrowed SIM | LINK possession proof, number-change events | Possession re-checked at send time |
| Multi-school confusion | Picker | One `(tenant_id, user_id)` conversation per school (composite foreign key) |
| Cross-tenant leakage | RLS, dual-keyed ownership check | Composite foreign keys on conversation state. A contract test runs every capability against a foreign child. Knowledge is RLS-scoped with a 0-wrong-tenant evaluation gate |
| Unrelated child | Ownership check per call | Handles instead of UUIDs; the child set is rebuilt from live links each turn |
| Prompt injection (message) | Prompt rules | Values only via facts and cards. DRAFTs need a deterministic confirmation. Per-turn limits |
| Injection via staff text or knowledge | `label_untrusted`, `_escape_name` | Same labelling for knowledge excerpts. Approval workflow for articles |
| Context manipulation | Text-only history | History never authorises. Pending options are server-side handles. Stale-worker writes are fenced |
| Duplicate actions | Dedupe key | Fenced plan commit; part `dedupe_key`; DRAFT idempotency key; one ambiguous retry |
| Sending after STOP | Gate at turn time | Re-check at send time → `CANCELLED` |
| Exposure in logs or telemetry | `mask_phone`, LINK redaction, args hashed | `biz_opaque_callback_data` = attempt UUID only. Turn rows hold no text. Sentry scrubbing to verify |
| Unauthorised documents | Rendered for the owned child; Media API, no public URLs | Recipes are built from validated internal ids at plan time and re-authorised at send time |
| Cost abuse | Rate limits, caps, budgets | Postgres fallback for rate limits during a Redis outage. Circuit breaker for LLM outages |
| LLM self-authorising | Gates before the AI | Tools filtered by features per turn. The capability re-authorises regardless of the adapter |

### 17.3 Webhook exemption

The webhook is exempt from auth and tenant middleware; HMAC is its authentication. In the worker:
- `rls_bypass` covers only platform steps: the inbound log, sender matching across schools, STOP/START across accounts, delivery events.
- All bot work runs under `without_bypass()` + `tenant_scope(ctx.tenant_id)`.

A contextvar assertion makes capabilities, engines and the composer raise if called under bypass.

---

## 18. Multi-tenant isolation strategy

1. **Tenant source:** `TurnContext.tenant_id` comes from the matched `User` row only. `_resolve_tenant_id`'s silent fallback becomes an error once every caller goes through the pipeline.
2. **Database:** RLS on all tenant tables (51 today).
   - New tenant tables get `tenant_id NOT NULL` plus RLS in the same migration: `whatsapp_conversations`, `knowledge_articles`.
   - Composite foreign keys tie conversation references to the same tenant.
   - The platform tables `whatsapp_inbound_messages`, `whatsapp_outbound_messages`, `whatsapp_outbound_attempts`, `whatsapp_delivery_events` and `whatsapp_bot_turns` keep a nullable `tenant_id` (unknown senders) and are read only under explicit bypass reasons.
3. **Services** filter on `get_tenant_id()`, which the pipeline sets from context.
4. **Redis keys** are per `user_id`. Users are per-tenant, so keys cannot collide across tenants.
5. **Prompt caching** is exact-prefix and per user (children in the prefix), so content never crosses users.
6. **Tests:**
   - Every capability refuses a foreign handle and a foreign UUID.
   - The composite foreign keys reject cross-tenant inserts.
   - RLS hides other tenants' conversation and knowledge rows.
   - Knowledge evaluation shows zero cross-tenant hits.

---

## 19. Observability strategy

**Correlation**
- `correlation_id = inbound_message_id`; `claim_id` identifies the attempt.
- The dispatcher sets the `request_id` contextvar to the inbound id, so `RequestContextFilter` stamps every line. It also sets the `tenant_id` and `user_id` contextvars after identity resolution.
- Parts carry `inbound_message_id`; attempts carry `attempt_id`; events link to attempts. The chain webhook → turn → parts → attempts → receipts is fully joinable.
- Sentry tags: `correlation_id`, `claim_id`, `tenant_id`, `bot_mode`.

**Turn row** (`whatsapp_bot_turns`) also emits a `wa_turn` log line:

- **Ids:** `inbound_id`, `claim_id`, `attempt` (inbound attempts), `tenant_id`, `user_id`.
- **Routing:** `mode`, `route`, `intents[]`.
- **Outcome:** `outcome`, `reason`, `delivery_summary`.
- **Model:** `model`, `iterations`, input/output/cache-read tokens.
- **Capabilities:** `capability_calls`, `capability_errors` by class.
- **Timings:** `queue_lag_ms` (claim − received), `llm_ms`, `capabilities_ms`, `total_ms`.
- **Validation:** `respond_rejections`, `prose_check_failed`.
- **Knowledge:** `knowledge_hits`, `knowledge_no_answer`.
- **Versions:** `prompt_version`.

**Delivery metrics** (from parts, attempts and events):
- accepted latency
- delivered rate
- `UNKNOWN` rate and resolution (receipt-matched versus retried versus failed)
- `duplicate_sent` count
- corrections sent
- `EXPIRED` and `NO_PERMITTED_CHANNEL` counts
- failures by Meta error code

**Pipeline health:**
- pending inbound and part counts with the oldest age (the queue depth now lives in Postgres)
- claim-lost events
- lease expiries
- `DEAD` count
- arq restart count (supervisor)
- LISTEN reconnects

**Admin "Bot health" panel** (on `/admin/whatsapp-settings`): p50/p95 turn and queue-lag times, fallback rate, capability error rate by class, tokens per tenant per day, escalation rate, delivery funnel (planned → accepted → delivered → read), and uncertain and duplicate counts.

**Alerts:**
- oldest pending inbound > 2 min
- any `DEAD` in 15 min
- `UNKNOWN` unresolved > 5 in 1 h
- duplicate sent > 0 in 1 h (investigate)
- delivery `FAILED` > 10 % in 1 h
- the LLM breaker opens
- arq down > 10 min

**Never logged:** message text, amounts, child names, capability results. Phones are masked and arguments hashed.

---

## 20. LLM provider abstraction

| Concern | Assessment |
|---|---|
| Need | One provider (Claude). No requirement to switch |
| Port | `LLMClient.run(system_blocks, messages, tools, tool_choice) -> LLMResult(stop, text, tool_calls[], usage)`. One adapter keeps Anthropic specifics: cache breakpoints, thinking/effort settings, error mapping to `RETRYABLE / BAD_REQUEST / AUTH / RATE_LIMIT` |
| SDK | Upgrade `anthropic` from 0.42.0 (it can't disable thinking). One client per process. `tool_choice` support is needed for `respond` |
| Circuit breaker | 5 failures (DEPENDENCY/TIMEOUT/RATE_LIMIT, not business errors) in 60 s opens it for 120 s; AI-mode turns go straight to MENU. Counter in Redis, falling back to per-process |
| Other providers | OpenAI or Gemini would each be an adapter of about 150 lines (tool-call ids, parallel calls and caching differ). Build only for a business reason |
| Local models | Not viable on Railway without GPUs. Offline evaluation only |
| Model routing | One configured model. A cheap first-iteration model is FUTURE, gated on turn data |

---

## 21. Custom orchestrator versus LangGraph

| Criterion | Custom pipeline | LangGraph |
|---|---|---|
| Fit | Direct: async sessions, RLS contextvars, fenced commits in our own tables | State plumbing for sessions and contextvars across nodes. The checkpointer keeps its own schema |
| Shape | Guards → router → one bounded loop → composer → commit | Built for branching, cyclic, multi-agent graphs |
| Durability | Claims, leases and fencing in rows we operate | Checkpointer semantics don't provide our fencing or part-level delivery state; we'd still build those |
| Dependencies | None new | `langgraph`, `langchain-core` + wrappers |
| Provider features | Full Anthropic caching, thinking, `tool_choice` | Via wrappers, often lagging |
| Debugging | Our stack traces and logs | Framework frames; LangSmith (another processor under POPIA) |
| New evidence that would change this | — | Several cooperating agents, multi-day human-in-the-loop pauses |

**Decision:** custom (ADR-2).

---

## 22. Database changes

All new tenant tables get RLS in the same migration. Migrations deploy with the web service before the worker; the worker refuses to start its dispatchers if the alembic head doesn't match.

### Phase 1: inbound

**1. `whatsapp_inbound_messages`** (reuse; it is the work item)
- `status` varchar(12) NOT NULL DEFAULT `'RECEIVED'`
- `claim_version` bigint NOT NULL DEFAULT 0
- `claim_id` uuid
- `claimed_at` timestamptz
- `lease_until` timestamptz
- `attempts` smallint NOT NULL DEFAULT 0
- `next_attempt_at` timestamptz
- `last_error_class` varchar(32)
- `provider_ts` timestamptz (Meta timestamp; backfilled from `raw_payload`, else `created_at`)
- Partial index `(from_phone, provider_ts, created_at, id) WHERE status IN ('RECEIVED','PROCESSING','RETRY_WAIT')`
- Partial index `(created_at) WHERE status IN (...)` for the oldest-pending metric
- **Backfill:**
  - `processed_at IS NOT NULL` → `DONE` or `SKIPPED` (from `auto_reply_error = superseded`)
  - unprocessed and older than 6 h → `DONE` with turn reason `STALE` (no turn row; reason kept in `last_error_class`)
  - otherwise → `RECEIVED`

**2. `whatsapp_bot_turns`** (new, one per inbound attempt that reaches the plan commit)
- `inbound_message_id` FK, `claim_id` UNIQUE, `tenant_id` nullable
- Fields per §19
- **Why a table rather than inbound columns:**
  - It keeps Meta's message log narrow.
  - Turn fields will evolve.
  - Retention and metrics queries are separate.

  `ai_tool_calls` already exists for per-call detail.

**3. `ai_tool_calls`**
- Populate `whatsapp_message_id` (no migration).
- Add `claim_id`, `duration_ms`, `source` (AI/MENU), `error_class`.
- Add the table to the retention job.

### Phase 2: outbound

**4. `whatsapp_outbound_messages`** (reuse as the part table; existing template-send rows remain valid with the new columns null or defaulted)
- `state` varchar(12) NOT NULL DEFAULT `'ACCEPTED'` (existing rows were accepted or errored; errored → `FAILED` in backfill)
- `delivery_status` varchar(10) NOT NULL DEFAULT `'NONE'`
- `status_conflict` boolean
- `part_seq` smallint
- `kind` varchar(24)
- `dedupe_key` varchar(120) UNIQUE (nullable for legacy and template rows)
- `payload` jsonb (text/buttons or recipe)
- `duplicate_tolerant` boolean
- `deliver_before` timestamptz
- `planned_claim_version` bigint
- Part claim fields: `claim_id`, `lease_until`, `attempts`, `next_attempt_at`, `reconcile_until`
- `correction_of_part_id` uuid FK self
- Index on `meta_message_id` (none today)
- Partial index `(to_phone, created_at, part_seq) WHERE state IN ('PENDING','SENDING','RETRY_WAIT','UNKNOWN')`

**5. `whatsapp_outbound_attempts`** (new)
- `id`, `part_id` FK, `attempt_no`, `attempt_id` uuid UNIQUE (the `biz_opaque_callback_data`), `started_at`, `finished_at`
- `outcome` (`ACCEPTED, NOT_SENT, REJECTED, AMBIGUOUS`)
- `http_status`, `error_code`, `error_class`, `meta_message_id`, `media_id`
- **Why:** the brief requires per-attempt tracking. A part can carry two wamids after an ambiguous retry. Attempts must exist **before** the call for reconciliation. JSONB on the part would need read-modify-write under the claim, and couldn't be uniquely indexed by `attempt_id` for receipt matching.

**6. `whatsapp_delivery_events`** (new)
- `id`, `meta_message_id`, `attempt_id` (nullable, from `biz_opaque_callback_data`), `status` (verbatim), `meta_timestamp`, `error_code`, `error_title`, `received_at`, `part_id` (nullable until matched), `matched_at`
- UNIQUE `(meta_message_id, status, meta_timestamp)`
- Index on `attempt_id`, and on unmatched rows
- **Why:** receipts arrive out of order and may precede our own wamid commit. The current status must be **derived** from all events, and unmatched events must wait somewhere durable. No PII beyond ids; error titles are Meta's generic strings.

### Phase 4: conversations

**7. `whatsapp_conversations`** (new, §11.3)
- Plus `UNIQUE (tenant_id, id)` on `users` and `students`.
- **Why:** active child, pending clarification and flow state must survive Redis loss, be fenced with the plan, and be tenant-safe by construction. No existing table holds per-conversation state.

### Phase 5: knowledge

**8. `knowledge_articles`** (new, §13.1; versions as rows, so no second table)

**FUTURE:** `knowledge_chunks` with `vector(1024)`, only on measured FTS misses. pgvector 0.8.6 is available on staging; production is to be checked.

### Tables considered and rejected

- `conversation_messages`
- `workflow_executions` / `tool_executions`
- `whatsapp_senders` (a sender lease table, replaced by head-of-line claims on the inbound rows)
- a separate inbound outbox (the inbound row is the outbox)
- `knowledge_article_versions` (versions are rows)

### Dependencies

| Dependency | Phase | Purpose | Operational cost |
|---|---|---|---|
| `anthropic` upgrade | 3 | Thinking control, `tool_choice` for `respond` | Regression tests |
| `asyncpg` LISTEN (already a dependency) | 1 | Low-latency wake-ups | One extra connection per worker process |
| `pypdf` (if not already present) | 5 | Draft articles from policy PDFs | Small wheel |
| `unaccent`, `pg_trgm` extensions | 5 (if the evaluation picks them) | Afrikaans matching | `CREATE EXTENSION`; availability to verify |
| pgvector + embedding API | FUTURE | Semantic recall | Extension (available on staging), per-call cost, an extra data processor (POPIA notice) |

---

## 23. Architecture Decision Records

### ADR-1: Evolve in place
- **Decision:** Refactor into stage modules behind shims; new behaviour behind `WA_PIPELINE_V2`.
- **Consequence:** Incremental. Existing `test_whatsapp_*` suites stay green throughout.

### ADR-2: Custom pipeline, no LangGraph or workflow engine
- **Decision:** Plain Python stages.
- **Revisit:** if multi-agent or multi-day workflows appear.

### ADR-3: No per-message intent classifier
- **Decision:** Deterministic router plus native tool selection. Intents are recorded after the fact.

### ADR-4 (revised): Postgres is the WhatsApp work queue
- **Decision:**
  - Inbound and outbound work are rows, discovered by LISTEN/NOTIFY and a 5 s poll.
  - Claims carry a `claim_id`, a monotonic `claim_version` (fencing token) and a heartbeat-renewed lease.
  - All writes are conditional on the claim.
  - arq remains for scheduled and other jobs, supervised and restarted on Redis loss.
  - The web never runs background work in production.
- **Consequences:** No Redis dependency for parent replies, and recovery without sweeps in web processes. Requires the worker service in every environment that enables the pipeline.

### ADR-5 (revised): Capabilities shared; interaction adapters separate
- **Decision:**
  - One capability registry with a typed error taxonomy.
  - MENU stays deterministic.
  - The AI uses a tool adapter with generated schemas and child handles.

### ADR-6 (revised): Plan, then deliver; at-least-once with bounded duplicates
- **Decision:**
  - Turns commit parts under a fence.
  - A separate dispatcher persists intent and attempts before calling Meta, classifies outcomes, and reconciles ambiguity through receipts correlated by `biz_opaque_callback_data`.
  - It allows one ambiguous retry for duplicate-tolerant parts.
- **Consequence:** No exactly-once claim. Duplicates are bounded and measured; losses are recorded.

### ADR-7: Knowledge is facts-first, FTS second, vectors last; never transactional
- **Added:** versioned, approved, effective-dated articles; confidence thresholds; a no-answer path; a bilingual evaluation gate.

### ADR-8: Single provider behind a thin port; upgrade the SDK

### ADR-9 (new): Application-rendered facts
- **Decision:**
  - Capabilities emit typed facts.
  - The AI ends with a structured `respond` that references fact ids and cards.
  - The app renders all critical values.
  - Lexical prose checks are defence in depth only.

### ADR-10 (new): Head-of-line claims for sender ordering
- **Decision:** Order by `(provider_ts, created_at, id)`. Only each sender's oldest unfinished message is claimable. A transaction-scoped advisory lock covers the claim decision.
- **Rejected:** session advisory locks.

### ADR-11 (new): Messaging-window policy
- **Decision:**
  - Free-form only inside the 24 h customer-service window.
  - Templates only for their approved purpose.
  - Otherwise nothing, recorded as `NO_PERMITTED_CHANNEL`.
  - A separate 6 h product staleness rule.

### ADR-12 (new): Conversation state is tenant-safe by construction
- **Decision:**
  - `UNIQUE (tenant_id, user_id)`.
  - Composite foreign keys to `users (tenant_id, id)` and `students (tenant_id, id)`.
  - Frozen `TurnContext`.
  - State writes are versioned and inside the fenced commit.

---

## 24. Phased roadmap, acceptance criteria and tests

All phases ship behind `WA_PIPELINE_V2` (off by default) until Phase 2 is complete on staging. MENU and AI behaviour for parents stays the same unless a phase says otherwise.

**Prerequisite for Phase 1 in production:** the `classup-worker` service running there (Railway IaC rollout).

### Phase 0: Safe quick fixes (2–3 days, no schema, current pipeline)

**Work**
- Populate `ai_tool_calls.whatsapp_message_id`.
- Set the inbound id as `request_id` in the job.
- For bot replies, stop retrying `ReadTimeout`/`WriteTimeout`/`RemoteProtocolError` in `_post`; keep retries for connect errors, 429 and 5xx. This is the existing duplicate source.
- Send a correction text when a document or image part fails in the current `_send_reply`.
- Raise the Redis sender-lock TTL to ≥ job timeout + margin (330 s) until Phase 1 replaces it.

**Acceptance**
- Tool-call rows carry the inbound id.
- One `request_id` per turn in the logs.
- A simulated ReadTimeout produces one POST, not three.
- A forced PDF failure produces one correction.

**Tests**
- Unit tests for the send classifier and the correction.
- Existing suites green.

### Phase 1: Durable inbound pipeline (2 weeks)

**Work**
- Migration §22.1–3.
- Gateway: `provider_ts`, NOTIFY, no enqueue for inbound (when the flag is on).
- Worker supervisor; inbound dispatcher.
- Head-of-line claims with the transaction advisory lock, fencing, heartbeat, deadlines, retry and `DEAD` policy.
- Extraction of `TurnContext`, guards and router (behaviour-preserving).
- Fenced finish. In Phase 1 the turn still sends inline, but **only after a fenced `DONE` commit** and with a claim check before each part. This interim residual risk (a stale worker sending between its commit check and its send) is documented and removed in Phase 2.
- Turn rows.
- Postgres fallback for rate limits.
- The production config check refusing `WA_DISPATCH_IN_WEB`.

**Acceptance**
- **Worker crash after the claim:** answered by another claim within 150 s plus the retry delay, with exactly one turn row committed per successful claim.
- **Stale worker** (paused past the lease): its commit affects 0 rows and it sends nothing.
- **Two messages from one sender**, delivered to the webhook in reverse order: processed in `provider_ts` order.
- **Redis stopped:** messages are still answered (MENU via fail-closed caps); arq restarts are logged; scheduled jobs resume when Redis returns.
- **Webhook latency** p95 < 300 ms.
- The existing behaviour suite passes with the flag on.

**Tests**
- Integration: crash injection after the claim and before the commit.
- Heartbeat loss (blocked connection); lease expiry plus re-claim; fencing (the old `claim_id` write is rejected).
- Concurrent dispatchers (2 processes) on one sender: no concurrent `PROCESSING` rows for a phone.
- Out-of-order `provider_ts`.
- Backlog supersede parity with the current rules.
- Redis outage with LISTEN reconnect.
- Backfill migration.
- Coverage ≥ 80 % on new modules.

### Phase 2: Durable delivery (2 weeks)

**Work**
- Migration §22.4–6.
- Plan commit produces parts; the outbound dispatcher with part claims; attempts before calls; the no-ambiguous-retry send mode; the outcome classifier.
- `biz_opaque_callback_data`.
- Receipt ingestion and derivation with the settle delay.
- `UNKNOWN` reconciliation; corrections; window and staleness policy; send-time re-checks; recipes (PDF rendered at send time, `media_id` reuse).
- Delivery summary on turns.
- Admin feed shows planned / accepted / delivered / read / failed / uncertain.

**Acceptance**
- **Accepted-then-crash** (§6.4): the part ends `ACCEPTED` via the receipt, with no second POST.
- **Ambiguous with no receipt** (§6.5): at most 2 POSTs, and `duplicate_sent` recorded if both are later confirmed.
- **Text OK, PDF fails** (§6.6): inbound `DONE`, outcome `REPLIED_AI`, summary `PARTIAL`, exactly one correction even when the failure is reported twice (sync and async).
- **Out-of-order receipts** (§6.8): the derived status is the same regardless of arrival order.
- **STOP between plan and send:** remaining parts `CANCELLED`.
- **Window closed:** parts `EXPIRED`, nothing sent.
- **No duplicates** in a 1,000-message soak with random worker kills between attempt commit and HTTP response, except parts that passed through `UNKNOWN` and were retried.

**Tests**
- A Meta mock server with programmable latency, timeouts, 5xx, 4xx codes, lost responses and delayed or out-of-order receipts.
- Property tests for status derivation (all permutations of event order).
- Idempotency of correction insertion under concurrency.
- Recipe authorisation at send time (child unlinked after planning → part `CANCELLED`).

### Phase 3: Capabilities, AI adapter, facts (2 weeks)

**Work**
- Capability registry and error taxonomy.
- Migrate the 10 tools to call services.
- New capabilities: events, payment history, school information.
- AI adapter with handles and generated schemas.
- Facts and cards (from the MENU formatters).
- `respond` tool with composition rules and deterministic fallback.
- Lexical prose check.
- `anthropic` SDK upgrade and the LLM port.
- Circuit breaker.
- Clarification buttons.

**Acceptance**
- WhatsApp and the parent portal return identical balance, statement and report data for the same fixtures.
- A mocked model reply containing an invented amount, due date or "paid" status is never sent: the reply is rejected, regenerated once, then falls back to cards.
- A foreign handle or UUID → `NOT_ALLOWED`.
- MENU output is unchanged except for card wording approved in review.
- The breaker opens after 5 failures and closes after 120 s.

**Tests**
- A contract test per capability (schema, foreign-child refusal, timeout → `TIMEOUT`, dependency error → `DEPENDENCY_UNAVAILABLE`, audit row).
- Composer tests: unknown fact id, card for a foreign child, prose with an amount, prose with status words in `en`/`af`.
- Parity tests.
- Prompt-injection corpus against a mocked model (executor refusals), plus an opt-in live evaluation.

### Phase 4: Durable conversation state (1 week)

**Work**
- Migration §22.7.
- Active child, pending clarification and contact flow in `whatsapp_conversations`, versioned and inside the fenced commit.
- History rebuild from the logs.
- Remove the contact flow's in-memory fallback.

**Acceptance**
- A Redis flush mid contact flow loses nothing.
- A clarification answered after a worker restart resolves correctly.
- A cross-tenant `active_child_id` insert is rejected by the database.
- A concurrent version conflict retries cleanly.

**Tests**
- Composite foreign-key tests.
- Expiry.
- Orphan clean-up removes conversation rows.
- Immutability test on `TurnContext` field types.

### Phase 5: Knowledge (2–3 weeks)

**Work**
- Migration §22.8.
- Admin authoring, review and approval UI; PDF-to-draft extraction with page ranges.
- Staleness job.
- FTS search with per-language configuration and thresholds.
- `search_school_knowledge`; no-answer path; citations.

**Acceptance**
- English hit@3 ≥ 0.85 and Afrikaans ≥ 0.8 on the evaluation set, or pgvector is scheduled.
- No-answer precision ≥ 0.9.
- 0 cross-tenant hits.
- Draft, in-review, archived, stale and future-dated articles are never served.
- Fee questions never answered from articles.

**Tests**
- The bilingual evaluation set (§13.3).
- Lifecycle transitions.
- Approval rules.
- Stale invalidation on source deletion.
- Injection text inside an article.

### Phase 6: Hardening (ongoing; 1–2 weeks initial)

**Work**
- Bot health panel and alerts.
- Retention for all new tables (180 days; events 30 days; unmatched events 7 days).
- Golden-conversation evaluation (50–100 per intent, `en`/`af`), required before prompt or model changes.
- Load test: 50 parents × 3 messages per minute, with PDFs.
- F-series security regression suite.
- FUTURE items, each gated on data: cheap-model routing, pgvector, DRAFT write capabilities (RSVP, absence report), moving `parent_notifier` templates onto outbound parts, a missed-message Utility template (owner decision).

**Acceptance**
- AI turn p95 < 8 s and queue lag p95 < 3 s at load.
- 0 `DEAD` in the load test.
- Duplicates only via `UNKNOWN` retries.
- Evaluation pass rate at or above the agreed bar.

### Consistency checklist (for reviewers)

| Topic | Section |
|---|---|
| Inbound states | §14.1, §22.1, Phase 1 |
| Part states, delivery statuses | §15.2, §15.6, §22.4, Phase 2 |
| Timings (60 s lease, 15 s heartbeat, 90 s deadline, 120 s dispatcher timeout, 120 s reconciliation, 60 s settle, 3 attempts) | §14.4 only. Other sections refer to it |
| Duplicate bound (one ambiguous retry) | §6.5, §15.1, §15.5, Phase 2 |
| Window and staleness (24 h Meta, 6 h product) | §15.8, §14.5, §22.1 backfill |

---

## Appendix: assumptions to verify before implementation

| # | Assumption | How to verify | Impact if false |
|---|---|---|---|
| A1 | Meta returns `biz_opaque_callback_data` in status webhooks for text, interactive, document and image sends, and offers no endpoint to look up a message by it | Send test messages on staging with the field set; inspect the receipts; check the current Cloud API reference | Reconciliation degrades to wamid-only. `UNKNOWN` after an accepted-but-unpersisted send can't be resolved, so more `FAILED: UNCERTAIN` or duplicates |
| A2 | Error semantics: 130429 / 131056 (throughput, pair limit) are retryable; 131047 (outside the window), 131026 (undeliverable) and 131051 are permanent; 5xx may or may not have been processed | Meta error-code reference plus staging tests | Classifier table §15.4 |
| A3 | arq `Worker` can be created and run programmatically inside our asyncio supervisor and restarted after a Redis error (confirmed by reading `arq.worker`: the poll loop doesn't catch connection errors, so it exits) | Spike: stop Redis under the supervisor | If not, run arq as a child process restarted by the supervisor |
| A4 | Afrikaans FTS: `simple` versus `dutch` versus `unaccent` + `pg_trgm`; extension availability | `pg_available_extensions` on staging and production; Phase 5 evaluation | Afrikaans may need pgvector earlier |
| A5 | pgvector on production | `SELECT * FROM pg_available_extensions WHERE name='vector'` (staging: 0.8.6 available, not installed) | Vectors deferred until available |
| A6 | `asyncpg` LISTEN on a dedicated connection alongside the SQLAlchemy async engine, with reconnect | Spike | The poll interval becomes the latency bound (5 s) |
| A7 | Sentry scrubs WhatsApp message bodies and capability results | Inspect `init_sentry` `before_send` | Possible PII in error reports |
| A8 | `ON DELETE SET NULL (column)` with composite foreign keys works on the Railway Postgres 16 | Migration test | Use a trigger or plain `SET NULL` plus a check |
| A9 | Effort estimates assume one senior engineer who knows the codebase, and include tests but not soak time | — | — |
