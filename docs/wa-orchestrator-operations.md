# WhatsApp orchestrator: operations runbook

For `WA_PIPELINE_V2` on. Design (as built): `docs/whatsapp-ai-orchestrator-design.md` (states §12–13, timings §14, log lines and alerts §20). Rollout and rollback: `docs/deploy-checklist.md`.

## Ground rules

- Run SQL from a Railway shell as the **owner** role (the restricted `classup_app` role sees no platform rows outside a bypass). Read first; every write below is a single targeted `UPDATE` with a `WHERE` on ids you have looked at.
- Never paste message text, phone numbers or amounts into tickets or chat. Use ids and `mask_phone`-style suffixes (`***1234`).
- Every state change by hand loses the fence's protection. Do it only when no worker owns the row: `status <> 'PROCESSING' OR lease_until < now()` for inbound, `state <> 'SENDING' OR lease_until < now()` for parts.
- After a manual change, wake the dispatchers: `SELECT pg_notify('wa_work', ''); SELECT pg_notify('wa_send', '');` (otherwise they pick it up within the 5 s poll).
- Logger names: `app.services.wa_bot.*`, `app.worker_runtime`, `app.api.v1.whatsapp`.

## Quick health check

```sql
-- Inbound queue
SELECT status, count(*), now() - min(created_at) AS oldest
  FROM whatsapp_inbound_messages
 WHERE status IN ('RECEIVED','PROCESSING','RETRY_WAIT') GROUP BY status;

-- Part queue
SELECT state, count(*), now() - min(created_at) AS oldest
  FROM whatsapp_outbound_messages
 WHERE state IN ('PENDING','SENDING','RETRY_WAIT','UNKNOWN') GROUP BY state;

-- Last hour of turns
SELECT outcome, reason, delivery_summary, count(*)
  FROM whatsapp_bot_turns WHERE created_at > now() - interval '1 hour'
 GROUP BY 1, 2, 3 ORDER BY 4 DESC;
```

Healthy: `RECEIVED` oldest under a minute; `PROCESSING` rows have `lease_until` in the future; parts drain to `ACCEPTED` within seconds; turn delivery summaries mostly `COMPLETE`.

**WhatsApp health page (BUILT):** super admin → System → **WhatsApp Health** (`/admin/whatsapp-health`) shows all of the above plus DEAD in 15 min, open `whatsapp_inbound_requeue` dead letters, delivery outcomes, `duplicate_confirmed`, turn outcomes with p95 queue lag / total, unmatched receipts and failures per school (last hour), with the alerts that currently hold. Not shown: gateway 503s and HMAC failures (web logs / Sentry) and knowledge ingestion (not built yet).

**Alerts (BUILT):** the `wa_health_check` job (every 5 minutes, only with `WA_PIPELINE_V2` on) evaluates the design §13.3 thresholds and emails every active platform super admin through the configured email provider, at most once an hour per alert while it holds (state in `system_settings` key `wa_health_alerts`, row-locked, so overlapping runs never double-send; a cleared alert fires again if it returns). Each firing alert is also logged at ERROR (`WhatsApp health alert <key>: …`, counts only), so Sentry sees it even if email is down. Run it by hand: `python -m app.jobs run wa_health_check`.

| Alert key | Fires when | Start at |
|---|---|---|
| `oldest_received` | oldest `RECEIVED` inbound > 2 min | §1 |
| `dead_inbound` | any `DEAD` in 15 min | §4 |
| `pending_part_age` | oldest `PENDING` part > 2 min | §6, capacity below |
| `unknown_parts` | `UNKNOWN` now + `UNCERTAIN` in 1 h > 5 | §5 |
| `duplicate_confirmed` | any in 1 h | §5 (investigate the attempts) |
| `failed_parts` | `FAILED` + `EXPIRED` > 10 % of ≥ 10 parts in 1 h | §6, §7 |
| `fallback_menu` | `FALLBACK_MENU` share ≥ 2 × its 7-day share (≥ 5 fallbacks; 20 % with no baseline) | §8 |
| `no_claims` | messages arrived in the last 5 min, last claim > 5 min ago | §1 (worker down) |

**Log correlation (BUILT):** inside a turn every line carries `request_id=<inbound_id>` plus `inbound_id=`, `claim_id=`, `tenant_id=` (once known) and `route=`; every send line carries `part_id=`, `inbound_id=` and, once the attempt row exists, `attempt_id=`. Sentry events get the same tags. One `wa_turn` INFO line per committed turn (logger `app.services.wa_bot.turns`) holds ids, masked phone, mode, route, outcome, reason, part count, capability counts, knowledge hits / no-answer, model, tokens and `queue_lag_ms` / `llm_ms` / `capabilities_ms` / `total_ms` — never text, amounts or names. With `LOG_FORMAT=json` the same fields are JSON keys.

## Deploys, restarts and capacity

- **Graceful drain (BUILT, design §12.4).** On SIGTERM the worker logs `Worker supervisor stopping: draining the WhatsApp dispatchers`; both dispatchers stop claiming and stop LISTEN, in-flight turns (heartbeats still renewing) and sends get 25 s (`DRAIN_GRACE_S`) to finish, then the rest is cancelled (`drain grace over; cancelling N turn(s)/send(s)`) and recovered by leases; arq stops last; exit code 0. A send claimed but not started when the drain begins is handed back unsent (`released unsent (draining)`, no attempt used). Railway's stop timeout must stay above 30 s (ASSUMPTION A10).
- **Capacity (D-2).** One worker process: `WA_TURN_CONCURRENCY=8`, `WA_SEND_CONCURRENCY=10` (defaults; 1–20), and on the **worker service only** `DATABASE_POOL_SIZE=20`, `DATABASE_MAX_OVERFLOW=10`. The worker logs `WhatsApp capacity: database pool … is below …` at start when the pool is smaller than 2 × turns + sends + 4. The LISTEN connections (inbound and outbound) are outside the pool.

---

## 1. Inbound stuck in `RECEIVED`

**Symptom:** parents get no answer; `RECEIVED` rows age past 2 minutes.

**Causes, in order of likelihood:**

1. The worker is not running, or runs without the flag (the web has the flag on). Check the worker logs for `Worker supervisor starting (WhatsApp dispatchers + arq)` and `WhatsApp inbound dispatcher started`. A worker that starts and exits with `database revision … is not the code's head` needs the web deploy (migrations) first.
2. The sender's head is blocked by an older row (head-of-line): a `PROCESSING` row with a live lease, or a `RETRY_WAIT` row not yet due. Only the oldest unfinished row per sender is claimable.
3. The dispatcher is saturated (`WA_TURN_CONCURRENCY`, 8 turns per worker) or the DB pool is exhausted (`QueuePool limit … reached` / `TimeoutError` in the logs). See capacity in the design §12.5.

```sql
-- Oldest waiting senders and what blocks them
SELECT id, right(from_phone, 4) AS phone_end, status, attempts, last_error_class,
       provider_ts, created_at, lease_until, next_attempt_at
  FROM whatsapp_inbound_messages
 WHERE status IN ('RECEIVED','PROCESSING','RETRY_WAIT')
 ORDER BY from_phone, provider_ts, created_at, id
 LIMIT 100;

-- Senders with a live turn in flight
SELECT right(from_phone, 4), id, claim_id, claimed_at, lease_until
  FROM whatsapp_inbound_messages
 WHERE status = 'PROCESSING' AND lease_until >= now();
```

**Fix:** start or fix the worker; nothing is lost while it is down (rows wait in Postgres). If only the LISTEN connection is down (`WhatsApp LISTEN connection lost … (polling covers the gap)`), work still flows on the 5 s poll.

## 2. Inbound stuck in `PROCESSING`

A `PROCESSING` row with `lease_until` in the past is **not** stuck: the next claim takes it over (claim_version + 1). It is re-claimed within `TURN_DEADLINE_S + INBOUND_LEASE_S` (150 s) of the original claim at worst.

```sql
SELECT id, claim_id, claim_version, attempts, claimed_at, lease_until,
       now() - claimed_at AS held_for, last_error_class
  FROM whatsapp_inbound_messages
 WHERE status = 'PROCESSING'
 ORDER BY claimed_at;
```

- `lease_until` keeps moving and `held_for` > 90 s: impossible by design (the heartbeat never extends past `claimed_at + 90 s`). Report it as a bug.
- `lease_until` in the past and nothing re-claims it: no dispatcher is running (section 1), or the sender's head is a different row.
- A row re-claimed after its third attempt is marked `DEAD` on the next claim (`ATTEMPTS_EXHAUSTED` or the last error class).

Look for these log lines with the inbound id (it is also the log `request_id`): `claimed`, `turn deadline (90s) exceeded`, `dispatch task timed out after 120s`, `heartbeat failed`, `claim … lost after`, `plan commit fenced out`.

## 3. `RETRY_WAIT` rows

```sql
SELECT last_error_class, attempts, count(*), min(next_attempt_at)
  FROM whatsapp_inbound_messages WHERE status = 'RETRY_WAIT'
 GROUP BY 1, 2 ORDER BY 3 DESC;
```

| `last_error_class` | Meaning | Action |
|---|---|---|
| `DB_ERROR` | Postgres error in the turn | Check Postgres health, pool timeouts |
| `TURN_DEADLINE` | Turn ran past 90 s | Usually slow LLM or capability; see section 8 |
| `DEPENDENCY_UNAVAILABLE`, `TIMEOUT`, `RATE_LIMITED` | A capability's dependency failed | Check the domain service / Redis / Meta media |
| `INTERNAL` | A bug | A second `INTERNAL` makes it `DEAD`; read the traceback in the log |
| `STATE_CONFLICT` | Conversation version or LINK outcome changed under the turn | Normal under concurrency; re-run in ~2 s |

Retries are at ~30 s, then ~120 s (±20 %); the third failure is `DEAD`.

## 4. `DEAD` rows and how to re-queue

`DEAD` = 3 attempts used, or `INTERNAL` twice. In the same transaction the code wrote a `job_dead_letters` row (`job_name = 'whatsapp_inbound_requeue'`), a `FAILED` turn row and, while the 24 h window was open, one apology part ("Sorry, I couldn't answer that…").

```sql
SELECT m.id, m.attempts, m.last_error_class, m.processed_at, right(m.from_phone, 4),
       d.id AS dead_letter_id, d.failure_count
  FROM whatsapp_inbound_messages m
  LEFT JOIN job_dead_letters d
    ON d.job_name = 'whatsapp_inbound_requeue' AND d.resolved_at IS NULL
   AND d.kwargs ->> 'inbound_id' = m.id::text
 WHERE m.status = 'DEAD' ORDER BY m.processed_at DESC LIMIT 50;
```

**Re-queue (preferred):** super admin → `/admin/jobs` (System > Failed Jobs) → the `whatsapp_inbound_requeue` row → **Re-run**. The job runs `claims.requeue_dead(inbound_id)`: only a `DEAD` row is touched; it goes back to `RECEIVED` with `attempts = 0`; `claim_version` keeps counting so old claims stay fenced out; an apology already planned is not repeated (dedupe key). Fix the cause first, or it will die again.

**Re-queue by SQL** (when the admin UI is unavailable; same statement as `requeue_dead`):

```sql
UPDATE whatsapp_inbound_messages
   SET status = 'RECEIVED', attempts = 0, next_attempt_at = NULL, lease_until = NULL,
       claim_id = NULL, claimed_at = NULL, processed_at = NULL, last_error_class = NULL
 WHERE id = :inbound_id AND status = 'DEAD';
SELECT pg_notify('wa_work', '');
```

Then dismiss the dead-letter row in `/admin/jobs`. A message older than 6 h is answered with nothing (`STALE_BACKLOG`) even after a re-queue; a closed window means no reply can be sent (`NO_PERMITTED_CHANNEL`).

## 5. `UNKNOWN` parts

`UNKNOWN` = Meta may or may not have the message (timeout after the request was written, 5xx, 200 without a wamid, call overran its bound, or the worker died mid-call). It waits up to 120 s (`reconcile_until`) for a receipt carrying the attempt id or wamid, then: one retry (first ambiguity, duplicate-tolerant, attempts left, before `deliver_before`), else `FAILED` / `UNCERTAIN`. It blocks later parts to the same number while it waits.

```sql
SELECT p.id, p.inbound_message_id, p.kind, p.attempts, p.reconcile_until, p.deliver_before,
       a.attempt_no, a.attempt_id, a.outcome, a.error_class, a.http_status, a.meta_message_id
  FROM whatsapp_outbound_messages p
  JOIN whatsapp_outbound_attempts a ON a.part_id = p.id
 WHERE p.state = 'UNKNOWN'
 ORDER BY p.reconcile_until, a.attempt_no;

-- Any receipt for those attempts? (matched or not)
SELECT e.status, e.received_at, e.part_id, e.attempt_id, e.meta_message_id
  FROM whatsapp_delivery_events e
 WHERE e.attempt_id IN (SELECT a.attempt_id FROM whatsapp_outbound_attempts a
                          JOIN whatsapp_outbound_messages p ON p.id = a.part_id
                         WHERE p.state = 'UNKNOWN');
```

- `UNKNOWN` past `reconcile_until` that doesn't move: the outbound dispatcher is not running its passes (look for `wa-out: dispatcher pass failed`).
- Many `UNKNOWN` with `HTTP_5xx`: a Meta incident; they settle or retry on their own.
- Receipts never carry `attempt_id`: Meta is not echoing `biz_opaque_callback_data` (design appendix A1); report it.
- Duplicates: `SELECT * FROM whatsapp_outbound_attempts WHERE duplicate_confirmed AND started_at > now() - interval '1 day';` and log `wa-out: duplicate_sent part=… copies=N`. At most one extra copy per part is the accepted risk.

Do **not** set an `UNKNOWN` part back to `PENDING` by hand: that sends a second copy.

## 6. `EXPIRED`, `FAILED` and `CANCELLED` parts

```sql
SELECT state, failure_reason, kind, count(*)
  FROM whatsapp_outbound_messages
 WHERE kind IS NOT NULL AND created_at > now() - interval '1 day'
   AND state IN ('EXPIRED','FAILED','CANCELLED')
 GROUP BY 1, 2, 3 ORDER BY 4 DESC;
```

| State / reason | Meaning | Action |
|---|---|---|
| `EXPIRED` / `WINDOW_CLOSED` | 24 h window closed (or Meta 131047) | None possible: no template for bot answers (lead ruling). Normal for late backlogs |
| `EXPIRED` / `STALE` | Not sent within 6 h of planning | Look for a dispatcher outage at that time |
| `FAILED` / `UNCERTAIN` | Ambiguous twice, or not duplicate-tolerant | Check Meta status around `started_at`; the parent may or may not have it |
| `FAILED` / `ATTEMPTS_EXHAUSTED` | 3 not-sent attempts (429, connect errors, auth, pre-call failures) | See section 7 |
| `FAILED` / `RENDER_FAILED`, `UPLOAD_REJECTED`, `NOT_FOUND` | PDF/photo could not be rendered or uploaded, or the record is gone | Check the invoice/report/photo; the parent got a correction if a text part had gone out |
| `FAILED` / `META_<code>` | Meta rejected it (4xx) | Look up the code (section 7) |
| `CANCELLED` / `OPTED_OUT`, `NOT_VERIFIED`, `USER_INACTIVE`, `TENANT_BLOCKED` | A gate that held at planning no longer holds at send time | Expected (e.g. STOP after the question) |
| `CANCELLED` / `RECIPE_NOT_ALLOWED`, `NO_RECIPIENT` | Media for a child the parent can no longer see | Expected after an unlink |

Corrections for failed media:

```sql
SELECT c.id, c.state, c.correction_of_part_id, c.inbound_message_id
  FROM whatsapp_outbound_messages c
 WHERE c.kind = 'correction' AND c.created_at > now() - interval '1 day';
```

## 7. Meta errors

Classified per attempt in `whatsapp_outbound_attempts` (`outcome`, `http_status`, `error_code`, `error_class`).

```sql
SELECT outcome, http_status, error_code, error_class, count(*)
  FROM whatsapp_outbound_attempts
 WHERE started_at > now() - interval '1 hour'
 GROUP BY 1, 2, 3, 4 ORDER BY 5 DESC;
```

| Signal | Meaning | Action |
|---|---|---|
| `NOT_SENT` / `RATE_LIMITED` (429, 130429, 131056, 80007, 4) | Throughput / pair limit | Retries wait ≥ `Retry-After` or 6 s; persistent → `ATTEMPTS_EXHAUSTED`. Check the Meta tier and burst size |
| `NOT_SENT` / `AUTH` (401, 190) | Access token expired or invalid | Fix the token in `/admin/whatsapp-settings`; parts retry, then fail |
| `NOT_SENT` / `NOT_CONFIGURED` | No WhatsApp config | Configure `/admin/whatsapp-settings` |
| `NOT_SENT` / `ConnectError`, `ConnectTimeout`, `PoolTimeout` | Network to graph.facebook.com | Usually transient |
| `AMBIGUOUS` / `HTTP_5xx`, `ReadTimeout`, … | Meta may have it | Section 5 |
| `REJECTED` / `META_131047` | Window closed | Part `EXPIRED` |
| `REJECTED` / other `META_<code>` | Permanent rejection (e.g. 131026 undeliverable, 131051 unsupported, 100 bad parameter) | 100 points to a payload bug: report with the part id |

Gateway side: `Could not store WhatsApp …` means the webhook returned 503 and Meta will retry; `Ignoring N WhatsApp delivery receipt(s) for an unexpected business number` means receipts for another number on the same Meta app (check the configured phone number id).

## 8. LLM timeouts and fallbacks

AI-mode turns fall back to MENU rather than fail. The turn row records why.

```sql
SELECT reason, count(*), percentile_cont(0.95) WITHIN GROUP (ORDER BY llm_ms) AS p95_llm_ms
  FROM whatsapp_bot_turns
 WHERE mode = 'AI' AND created_at > now() - interval '1 hour'
 GROUP BY 1 ORDER BY 2 DESC;
```

| Reason | Meaning | Action |
|---|---|---|
| `LLM_TIMEOUT`, `AI_TIMEOUT` | One call > 15 s, or the loop > 30 s | Provider latency; counts toward the breaker |
| `LLM_RATE_LIMIT` | Provider 429 | Check the Anthropic account limits |
| `LLM_RETRYABLE`, `LLM_AUTH`, `LLM_BAD_REQUEST` | Provider 5xx / connection, bad key, 400 after the history-clear retry | Auth: fix the key; others count toward the breaker (except bad request) |
| `BREAKER_OPEN` | 5 provider failures in 60 s; MENU for 120 s | Log `LLM circuit breaker opened for 120s`; closes by itself |
| `AI_CAP_USER`, `AI_CAP_TENANT`, `AI_CAP_GLOBAL`, `AI_BUDGET` | Daily caps / budgets reached, or Redis down (caps fail closed) | Expected; raise caps in `/admin/ai-config` if warranted |
| `AI_NOT_CONFIGURED` | No `ai_config` / key | Configure `/admin/ai-config` or `ANTHROPIC_API_KEY` on the worker |
| `RESPOND_REJECTED` | The model's answer failed the composer twice; cards sent | Watch the rate after a prompt or model change (`prompt_version`) |

A whole turn over 90 s is `RETRY_WAIT` / `TURN_DEADLINE` (section 3), not a fallback.

## 9. Redis outage

Expected behaviour (design §16): nothing is lost and replies continue.

- Worker logs `arq worker exited (<ConnectionError…>); WhatsApp dispatchers keep running; restart N in Ns` with backoff to 60 s. Scheduled jobs pause and catch up (idempotent).
- AI-mode schools answer from MENU (`FALLBACK_MENU` / `AI_CAP_*`); history is rebuilt from the logs; the school picker is asked again.
- The inbound rate limit uses Postgres counts (`Inbound rate limit (Postgres fallback)` when it bites).
- The breaker uses per-process state (`LLM breaker: Redis read failed; using process state`).

Act only if inbound stops being claimed (then it is not Redis: see section 1) or if the supervisor logs `… stopped with …; exiting so the worker restarts` repeatedly (a dispatcher is crashing: read its traceback). When Redis returns, arq's next restart succeeds; there is nothing to replay.

## 10. Receipts not matching

```sql
SELECT status, count(*), min(received_at), max(received_at)
  FROM whatsapp_delivery_events
 WHERE part_id IS NULL AND received_at > now() - interval '1 day'
 GROUP BY 1;
```

Unmatched receipts are retried for 10 minutes and kept 7 days. Some are normal (receipts for sends that predate the log, or for template sends whose log row has no wamid). A growing count of recent unmatched `sent` events for v2 parts means matching is behind (`process_unmatched` cost under load, QA-R-04) or the attempt id/wamid is missing. `failed` receipts are matched only after the 60 s settle delay.

## 11. Knowledge (documents, ingestion, staleness)

Since K1 (migration `20261205_000101`) knowledge is documents → versions → sections → chunks (design §8.3). Only chunks of a document's **published** version, of that version's **live generation**, in effect today and not stale are ever searched (§9.6). `knowledge_articles` is legacy and unused; do not edit it.

### 11.1 Ingestion failures

An upload creates a version `UPLOADED` and queues `knowledge_ingest` (in-process when Redis or the worker is down). The job sets `EXTRACTING`, reads the file from R2, extracts with pypdf (PDF) or python-docx (Word, `mime_type` = `application/vnd.openxmlformats-officedocument.wordprocessingml.document`) — 120 s deadline, 2 parses of either format per process — and commits sections + chunks + `EXTRACTED` in one transaction. `extraction_report.format` says which (`pdf` / `docx`); the `UPLOADED`, `EXTRACTED` and `EXTRACTION_FAILED` events carry it too.

```sql
-- Failed extractions in the last 7 days, by format and reason
SELECT tenant_id, extraction_report ->> 'format' AS format,
       extraction_report -> 'failure' ->> 'code' AS code, count(*)
  FROM knowledge_document_versions
 WHERE status = 'EXTRACTION_FAILED' AND updated_at > now() - interval '7 days'
 GROUP BY 1, 2, 3 ORDER BY 4 DESC;

-- Mixed PDFs: extracted, but with pages that look scanned (not read)
SELECT tenant_id, id, extraction_report -> 'low_text_pages' AS scanned_pages
  FROM knowledge_document_versions
 WHERE status <> 'EXTRACTION_FAILED'
   AND jsonb_array_length(coalesce(extraction_report -> 'low_text_pages', '[]')) > 0
 ORDER BY updated_at DESC LIMIT 50;
```

| Code | Meaning | Fix |
|---|---|---|
| `NO_TEXT` (PDF) | No usable text: every page with text is a probable scan (< 40 characters on a page with images) | The school uploads the Word document or a text PDF ("Save as PDF" from Word / Google Docs), or types the policy. OCR is not available (K2b, decision D-3); count these to decide |
| `NO_TEXT` (DOCX) | The Word document has no body text (only pictures, or text only in headers / text boxes) | Type the policy, or upload the original document |
| `ENCRYPTED` | Password-protected PDF | Upload an unprotected copy |
| `UNREADABLE` / `NOT_PDF` | Corrupt or not a PDF | Re-export the PDF |
| `UNREADABLE` (DOCX) / `NOT_DOCX` | Damaged Word file (the zip opened but the XML did not parse), or not a Word document | Open it in Word and save again (or save as PDF) |
| `TOO_MANY_PAGES` / `TOO_LARGE` | > 200 pages / > 500 sections (DOCX: also > 2 million characters or > 100 MB unpacked) | Split the document |
| `TIMEOUT` | Parse took > 120 s | Re-save as a simpler PDF (or save the Word file as PDF) or split it |
| `SOURCE_MISSING` | The file row was deleted before the job ran | Upload again |
| `STUCK` | The sweep re-queued it 3 times without a result | See 11.2 |

The admin retries from the version page (`/settings/knowledge/versions/{id}`, which calls `POST /api/v1/knowledge/versions/{id}/retry`) or uploads a different file; the page shows each code in plain language (`app/web/knowledge_labels.py`, `knowledge.failure_*` translations) and a stuck version (> 15 min in `UPLOADED`/`EXTRACTING`) gets the same Retry button. Logs: `knowledge: extraction failed for version … (pdf|docx, CODE, tenant …)`, `knowledge: unreadable DOCX (ExceptionType)`; success logs `knowledge: extracted version …: N sections, M chunks`.

**Format refusals at upload (no version is created).** The upload request sniffs the bytes: `%PDF-` is a PDF; a DOCX is a zip whose `[Content_Types].xml` declares a Word document main part and that holds `word/document.xml` (python-magic must agree it is a zip/Word file when libmagic is installed). Refused with a 422 and a plain message: other types ("Only Word (.docx) and PDF files can be added."), a `.docx` name on a PDF or a `.pdf` name on a Word file (a renamed file), `.doc` / password-protected Office files (OLE container), macro documents (`.docm`), templates and other Office zips, zips that unpack beyond 100 MB or hold > 2,000 parts, and — while `KNOWLEDGE_DOCX_ENABLED=false` — every DOCX ("Word documents can't be added at the moment. Save it as PDF…"). Size (10 MB), duplicate (SHA-256) and language (Afrikaans only for South African schools) rules are the same for both formats.

**Mixed PDFs (scanned pages).** Not a failure: the text pages are ingested, pages that look scanned are left out and listed in `extraction_report.low_text_pages` (query above); the version page tells the reviewer "Pages 4, 7 look like scans — their text wasn't read". If the school needs those pages answered, they type that text into a section or upload a Word / text-PDF copy.

**Turning DOCX off (rollback).** Set `KNOWLEDGE_DOCX_ENABLED=false` on the web service and restart: new DOCX uploads are refused and the file picker offers PDF only. DOCX versions already uploaded keep working (ingest, retry, re-index, search) because the job reads `mime_type`, not the switch.

### 11.2 Stuck versions

`knowledge_ingest_sweep` (every 10 minutes) re-queues versions in `UPLOADED`/`EXTRACTING` with `updated_at` older than 15 minutes, at most 3 times (`ingest_attempts`), then marks them `EXTRACTION_FAILED` / `STUCK`.

```sql
SELECT id, tenant_id, status, ingest_attempts, updated_at
  FROM knowledge_document_versions
 WHERE status IN ('UPLOADED', 'EXTRACTING') AND deleted_at IS NULL
   AND updated_at < now() - interval '15 minutes';
```

Usual causes: no worker (the job then runs in the web process; check `No background worker is running; running job knowledge_ingest in-process`), R2 unreachable (`ConnectionError` in the job log; the job is retried), or a crash mid-job (nothing was committed; the re-run starts again). Run the sweep by hand: `python -m app.jobs run knowledge_ingest_sweep`. Dead-lettered `knowledge_ingest` jobs appear at `/admin/jobs`; re-running one is safe (idempotent).

### 11.3 Re-index

A re-index builds generation g+1 and switches `index_generation` in one transaction; searches see all of g or all of g+1. Old generations are deleted by the sweep.

- One version: `knowledge_reindex(version_id, tenant_id)` (queue it, or `python -c "import asyncio; from app.services.knowledge_ingest import reindex_version; print(asyncio.run(reindex_version('<version>', '<tenant>')))"`).
- After changing `SEARCH_CONFIGS` or the chunker: `knowledge_ingest.reindex_tenant(tenant_id)` per school, then re-run `scripts/eval_knowledge_search.py`.
- After the K1 deploy: backfilled versions have `index_generation = 0` and are not searchable until the first sweep indexes them (run `python -m app.jobs run knowledge_ingest_sweep` right after the migration).

```sql
-- Versions with sections but no live chunks (should be empty after a sweep)
SELECT v.id, v.tenant_id, v.status FROM knowledge_document_versions v
 WHERE v.deleted_at IS NULL AND v.status IN ('EXTRACTED','IN_REVIEW','APPROVED','PUBLISHED')
   AND NOT EXISTS (SELECT 1 FROM knowledge_chunks c
                    WHERE c.version_id = v.id AND c.generation = v.index_generation);
```

### 11.4 Withdrawal and replacement

- A new version (typed, or an upload with `document_id`) does **not** stop the published one: the old version answers until the new one is published, then it is `SUPERSEDED` in the same transaction.
- **Withdraw now** (`POST /api/v1/knowledge/versions/{id}/withdraw` with a reason) stops serving immediately (document has no published version until another is published). Use it for a legally wrong policy. It is recorded in `knowledge_events` (`WITHDRAWN`, actor, reason).
- A version with a future `effective_from` stays `APPROVED`; `knowledge_lifecycle` publishes it on that date (school's local date).
- Never change `published_version_id`, `status` or `index_generation` by SQL: the transitions take a per-document advisory lock and write the audit row.

### 11.5 Staleness and reviews

`knowledge_lifecycle` (daily 01:45 UTC, schools with `whatsapp_ai_enabled`; was `knowledge_staleness`) publishes due versions, marks published versions `REVIEW_OVERDUE` (review date passed) or `SOURCE_DELETED` (file deleted), writes `MARKED_STALE` events and notifies the school's admins (link to `/settings/knowledge/<document id>`).

```sql
-- Published versions that are not servable, per school
SELECT v.tenant_id, v.stale_reason, count(*)
  FROM knowledge_documents d JOIN knowledge_document_versions v ON v.id = d.published_version_id
 WHERE d.deleted_at IS NULL AND d.archived_at IS NULL
   AND (v.stale_reason IS NOT NULL OR v.review_due_at < current_date
        OR v.effective_from > current_date OR (v.effective_to IS NOT NULL AND v.effective_to < current_date))
 GROUP BY 1, 2;

-- Self-approved versions still waiting for a countersignature
SELECT tenant_id, count(*) FROM knowledge_document_versions
 WHERE self_approved AND countersigned_at IS NULL AND status IN ('APPROVED','PUBLISHED')
 GROUP BY 1;
```

- Fix: the admin renews the review (`POST /api/v1/knowledge/versions/{id}/renew-review`) or publishes a new version. Do not clear `stale_reason` by SQL.
- Missed job: `python -m app.jobs run knowledge_lifecycle` (idempotent).
- Many `KNOWLEDGE_NOT_FOUND` turns for a school (`SELECT count(*) FROM whatsapp_bot_turns WHERE knowledge_no_answer AND tenant_id = :t AND created_at > now() - interval '7 days';`) usually means missing, unpublished or stale documents. Known limit: no-answer precision en 0.85 / af 0.77 (unchanged on chunks).
- Traceability: `whatsapp_bot_turns.citations` lists the version, section and pages each answer drew on; `knowledge_events` holds who uploaded, edited, submitted, returned, approved, published, withdrew.

## 12. Turning the pipeline off in an incident

Flag off on the web, then the worker (`docs/deploy-checklist.md` → Rollback), and run the two clean-up `UPDATE`s there for rows in flight. The legacy pipeline answers new messages immediately.
