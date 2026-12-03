# Deploy checklist (Railway)

Names only. Never paste values into this file, a ticket or a chat.
Generate secrets with `python -c "import secrets; print(secrets.token_hex(32))"`.

## Services

| Service | Start | Healthcheck |
|---|---|---|
| `classup` (web) | `python scripts/startup.py` (migrate under advisory lock, then uvicorn) | `/health/ready` |
| `classup-worker` | `python scripts/startup.py worker` (arq, no migrations), restart Always | none (arq writes its own health key) |
| PostgreSQL 16 | Railway plugin | |
| Redis | Railway plugin | |

The two app services are declared in `.railway/railway.ts` (Railway
Infrastructure as Code; `railway.toml` / config-as-code files are no longer
read by Railway). Railway does **not** read that file on deploy: changes go
out only when someone applies them. The file is a "partial" that owns only
`classup` and `classup-worker`; Postgres, Redis and the volumes are left out on
purpose (the SDK's `postgres()` helper would switch the image to Postgres 18).

To change a service (start command, healthcheck, restart policy):

1. `railway login`, then `railway link` to the project and environment.
2. `npm install` at the repo root (installs the pinned `railway` SDK).
   On Windows, set `$env:_` to the full path of `railway.exe` first; the SDK's
   version check cannot run the `railway` npm shim and reports the CLI as too
   old.
3. `railway config plan`. Read it: it must show only the change you meant.
4. `railway config apply`. Railway redeploys the changed services.

Do the same per environment (staging, then production).

Railway ignores the Dockerfile `HEALTHCHECK`; it uses the healthcheck from
`.railway/railway.ts` (web only). The Dockerfile `HEALTHCHECK`
(`scripts/healthcheck.py`: `/health` on `$PORT`, always healthy in a worker
container) is for plain Docker / compose.

The worker's variables are references to the web service's values (variables
are not managed by the IaC file), e.g. `DATABASE_URL=${{classup.DATABASE_URL}}`,
for `DATABASE_URL`, `REDIS_URL`, `APP_ENV`, `APP_SECRET_KEY`,
`JWT_SECRET_KEY`, `SETTINGS_ENCRYPTION_KEY`, `APP_BASE_URL`, `R2_*` and
whatever else below is marked "web + worker". Not `SUPER_ADMIN_*`.

## Required on web AND worker (the app refuses to start without them)

Startup fails on purpose (`UnsafeConfigError`) when `APP_ENV` is
`production`/`staging`, or the service runs on Railway, and any of these
is wrong:

- `APP_ENV` = `production` (or `staging` on the staging project). On Railway
  (`RAILWAY_ENVIRONMENT` is set by Railway) an unset `APP_ENV` is refused.
- `APP_SECRET_KEY`: at least 32 characters, not a placeholder.
- `JWT_SECRET_KEY`: at least 32 characters, not a placeholder, and
  **different from** `APP_SECRET_KEY`. (Locally it may stay empty and fall
  back to `APP_SECRET_KEY`; deployed it may not.)
- `DATABASE_URL` (Railway reference to the Postgres plugin).
- `REDIS_URL` (Railway reference to the Redis plugin). Without it, queued jobs
  run in the web process and the worker cannot run.
- `SETTINGS_ENCRYPTION_KEY`: Fernet key that encrypts the secrets stored in
  `system_settings` (SMTP password, Resend key, WhatsApp token / app secret /
  verify token, Anthropic key, payment gateway secrets, VAPID private key).
  Generate with
  `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.
  Use the **same value on web and worker** (both read the secrets). It is
  not derived from any other secret. Lose it and every stored secret must
  be re-entered in the super admin screens, so keep a copy in the team's
  password manager. A malformed value is refused everywhere, development
  included; locally an unset key falls back to one derived from
  `APP_SECRET_KEY` (with a warning).
- `SETTINGS_ENCRYPTION_OLD_KEYS` (optional, comma-separated): retired keys,
  decrypt only. Used during a rotation (see below).

`APP_DEBUG` is forced off in staging/production (a warning is logged);
`/api/docs` and SQL echo are never enabled on a deployed instance.

## Required for features to work (web; worker where noted)

- `APP_BASE_URL` (web + worker: links in emails and WhatsApp buttons).
- `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`,
  `R2_BUCKET_NAME`, optional `R2_PUBLIC_URL` (web + worker: files, PDFs).
- `WHATSAPP_APP_SECRET`: Meta app secret for inbound webhook signatures
  (unless set in `/admin/whatsapp-settings`). Never reuse `APP_SECRET_KEY`.
- `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_ACCESS_TOKEN`,
  `WHATSAPP_VERIFY_TOKEN`, `WHATSAPP_BUSINESS_ACCOUNT_ID`,
  `WHATSAPP_DISPLAY_PHONE_NUMBER` (env fallbacks; the DB settings win).
- `PAYSTACK_SECRET_KEY`, `PAYSTACK_PUBLIC_KEY`, `PAYSTACK_WEBHOOK_SECRET`
  (subscription payments; the webhook must fail closed without the secret).
- `ANTHROPIC_API_KEY` if AI-mode WhatsApp is enabled and the key is not stored
  in `/admin/ai-config` (web + worker).
- Email provider config lives in the database (`/admin/email-settings`),
  not in env vars. `EMAIL_FROM_ADDRESS` / `EMAIL_FROM_NAME` are fallbacks.

## Optional

- `SUPER_ADMIN_EMAIL`, `SUPER_ADMIN_PASSWORD`, `SUPER_ADMIN_FIRST_NAME`,
  `SUPER_ADMIN_LAST_NAME` (web): creates the first super admin on boot. The
  password is passed to the child process by environment, never argv.
  Remove `SUPER_ADMIN_PASSWORD` once the account exists.
- `SENTRY_DSN` (web + worker), `SENTRY_TRACES_SAMPLE_RATE` (default 0).
  Events carry `tenant_id` / `request_id` tags; cookies, auth headers,
  request bodies, emails and phone numbers are scrubbed.
- `LOG_FORMAT=json` (one JSON object per log line) or `text` (default,
  `key=value`). Every line carries `request_id`, `tenant_id`, `user_id`.
- `APP_LOG_LEVEL` (default `INFO`).
- `WEB_CONCURRENCY` (default 2 uvicorn workers).
- `TAILWIND_MODE=cdn` (rollback switch only). The CSP allows
  `cdn.tailwindcss.com` only while the CDN is in use; with the built CSS
  deployed it is not in the policy.
- `MAX_UPLOAD_SIZE_MB` (default 10; any request body is capped at this + 1 MB),
  `MAX_IMPORT_SIZE_MB` (default 5) and `MAX_IMPORT_ROWS` (default 5000) for
  CSV / enrollment imports.

After deploy, grep the web logs for `CSP violation` (browsers report to
`/csp-report`): any hit is a page feature the policy is blocking.

## Database connections and timeouts

Each process has its own SQLAlchemy pool: `DATABASE_POOL_SIZE` (default 10)
plus `DATABASE_MAX_OVERFLOW` (default 5) = 15 connections at most.

| Process | Count | Max connections |
|---|---|---|
| Web uvicorn workers | `WEB_CONCURRENCY` = 2 | 2 x 15 = 30 |
| arq worker | 1 | 15 |
| Migrations / advisory lock (boot only) | 1 | 2 |
| **Total** | | **47** |

Railway Postgres defaults to `max_connections = 100`, so this leaves room for
a second web replica (another 30) and admin sessions. If you add replicas or
raise `WEB_CONCURRENCY`, re-do the sum: replicas x workers x (pool + overflow)
+ 15 + headroom must stay under `max_connections`.

Server-side timeouts (asyncpg `server_settings`, milliseconds, 0 = off):

- `DATABASE_STATEMENT_TIMEOUT_MS` (web, default 30000)
- `DATABASE_WORKER_STATEMENT_TIMEOUT_MS` (worker, default 300000)
- `DATABASE_LOCK_TIMEOUT_MS` (default 10000)
- `DATABASE_IDLE_IN_TRANSACTION_TIMEOUT_MS` (default 60000)
- `DATABASE_POOL_TIMEOUT` (seconds to wait for a pooled connection, default 10)
- `DATABASE_POOL_RECYCLE` (seconds, default 1800)

Migrations run through Alembic's own engine and are not subject to these.

## Row-level security (F-08)

Migration `20261202_000101` puts a `tenant_isolation` policy on every table
with a `tenant_id` (and on `tenants`) and enables RLS. Policies never bind
the table owner or a superuser, and Railway's default `DATABASE_URL` user
(`postgres`) is both, so **deploying the migration changes nothing**. RLS
starts working only when the app connects as a restricted role with
`DB_RLS_ENFORCE=true`. Do the switch as a separate step, staging first.

### 1. Create the app role (once)

Railway -> Postgres service -> Data -> Query (or `railway connect Postgres`):

```sql
-- the owner of the tables (normally postgres); use it below
SELECT tableowner FROM pg_tables WHERE tablename = 'students';

CREATE ROLE classup_app LOGIN PASSWORD '<long random password>'
  NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE;
GRANT CONNECT ON DATABASE railway TO classup_app;   -- your PGDATABASE
GRANT USAGE ON SCHEMA public TO classup_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO classup_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO classup_app;
-- tables / sequences created by future migrations (run as the owner):
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO classup_app;
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public
  GRANT USAGE, SELECT ON SEQUENCES TO classup_app;
```

Check: `SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = 'classup_app';`
must return `f, f`.

### 2. Switch (web AND worker, same deploy)

| Variable | Web | Worker |
|---|---|---|
| `DATABASE_MIGRATION_URL` | the current owner URL (`${{Postgres.DATABASE_URL}}`) | not needed (no migrations) |
| `DATABASE_URL` | `postgresql://classup_app:<password>@${{Postgres.PGHOST}}:${{Postgres.PGPORT}}/${{Postgres.PGDATABASE}}` | same |
| `DB_RLS_ENFORCE` | `true` | `true` |

`startup.py` takes the migration lock and runs Alembic over
`DATABASE_MIGRATION_URL`; the app itself uses `DATABASE_URL`.

### 3. Verify

- Deploy log: `Row-level security: role=classup_app enforce=True bound=True`.
  A WARNING (`... not applied`) means the role is still the owner/superuser;
  an ERROR (`every tenant table will look empty`) means `DB_RLS_ENFORCE` is
  off while connected as `classup_app` — fix before promoting.
- Sign in as a school admin, a teacher and a parent; dashboards show data.
- Super admin console lists every school.
- Accept a parent invitation, tap an event RSVP link, send a WhatsApp test
  message to the bot, wait for one `event_reminders` cron tick.
- Run scripts other than `create_super_admin.py` (seed, ci_seed, fix-ups)
  with `DATABASE_URL` = the owner URL and `DB_RLS_ENFORCE=false`.

### Rollback

Set `DATABASE_URL` back to the owner URL **and** `DB_RLS_ENFORCE=false` on
web and worker, then redeploy. Always change the two together: the
restricted role with enforcement off sees no rows at all. The policies can
stay (they don't bind the owner). Removing them for good means
`alembic downgrade 20261202_000101` with a reviewed plan; that is not needed
to roll back.

### Adding tables / bypasses

- A new table with `tenant_id` needs `enable_tenant_rls("<table>")` (from
  the `20261202_000101` migration) in its migration; `tests/test_rls.py`
  fails until it has one.
- Code that must look across schools before one is known uses
  `with rls_bypass("<reason>"):` (`app/utils/rls.py`) around that lookup
  only, then `tenant_scope(...)` for the rest. Every call site is listed in
  `tests/test_rls.py::ALLOWED_BYPASSES`. Super admin requests bypass by role.

## Financial records (F-20)

Migration `20261202_000102` turns the cascading deletes on
`billing_invoices` (student, created_by), `billing_payments` (invoice,
student, recorded_by) and `platform_invoices.subscription_id` into
`NO ACTION`: deleting a student, user, invoice or subscription that still
has financial rows is refused by the database. "Delete student" now answers
409 for a student with any invoice or payment (set them Inactive instead).
Deleting a whole school (super admin) still removes its financial rows.
## Settings encryption (first rollout and key rotation)

First rollout (release with migration `20261202_000301`):

1. Set `SETTINGS_ENCRYPTION_KEY` on web and worker **before** deploying.
   Without it the new release refuses to start (the old one keeps serving).
2. Deploy. The migration encrypts the existing plaintext secrets in place
   (idempotent; values already encrypted are skipped). Its log lists field
   counts per config row, never values.
3. Check `/admin/email-settings`, `/admin/whatsapp-settings`,
   `/admin/ai-settings`, `/admin/payment-gateways` still show the secrets as
   set (masked), and send a test email / WhatsApp.

Rotating the key:

1. Generate a new key. Set `SETTINGS_ENCRYPTION_OLD_KEYS` to the current key
   and `SETTINGS_ENCRYPTION_KEY` to the new one, on web and worker. Deploy.
2. From a Railway shell on the web service:
   `python -m app.utils.settings_crypto rotate` (re-encrypts every stored
   secret with the new key; prints counts only).
3. Remove `SETTINGS_ENCRYPTION_OLD_KEYS` and redeploy.

Downgrading past `20261202_000301` decrypts the values back to plaintext and
needs a key that opens them.

## Failed jobs (dead letters)

- Queued (`@background`) jobs retry with backoff (default 3 attempts, 10 s
  then 60 s; per job in `app/job_definitions.py`). After the last attempt
  the job is stored in `job_dead_letters`. A school failing in a scheduled
  job, and a crashed cron tick, are stored there too and close themselves
  when a later run succeeds for that school.
- Super admins see open rows at `/admin/jobs` (sidebar: System > Failed
  Jobs) and can re-run (queued on the worker) or dismiss each one. Check it
  after an incident and during the weekly review.

## Before each deploy

1. CI is green on the branch (`.github/workflows/ci.yml`).
2. New env vars from the change are set on **both** services where needed.
3. Migrations are backwards compatible with the running release (the old
   release keeps serving until the new one passes `/health/ready`).

## Deploy behaviour and rollback

- `startup.py` takes a Postgres advisory lock, runs `alembic upgrade head`,
  and exits non-zero if it fails. The new release never starts; Railway keeps
  the previous one serving. Read the deploy log, fix, redeploy.
- `/health/ready` returns 503 when Postgres (or Redis, when configured) does
  not answer within 2 s; Railway will not promote the release.
- Rollback: redeploy the previous successful deployment in Railway. If the
  failed release applied part of a migration, check `alembic current` from a
  Railway shell before redeploying; downgrade only with a reviewed plan.

## Worker checks

- Each cron tick logs `Cron tick: <job> started` and `... finished in Ns
  (N school(s) reported, M failed)`. A missing tick in the logs means the
  worker is down.
- Any school failing in a job logs at ERROR from `app.jobs.summary`
  (`Job <name>: N school(s) failed: ...`) and is sent to Sentry when
  configured. Alert on that logger at ERROR.

## WhatsApp orchestrator (`WA_PIPELINE_V2`)

Design (as built): `docs/whatsapp-ai-orchestrator-design.md`. Runbook:
`docs/wa-orchestrator-operations.md`. The flag defaults to off; with it off
the release behaves as before (legacy pipeline plus the Phase 0 fixes).

### Prerequisite: a worker service

With the flag on, **only the worker answers WhatsApp**: the web stores the
message and NOTIFYs, nothing is queued in Redis, and no web process runs the
dispatchers (`WA_DISPATCH_IN_WEB` is refused in production). **Production has
no `classup-worker` service today, so the flag must stay off in production
until that service exists and has run the same commit as the web.** Staging
must have its worker running before the flag goes on there.

Variables:

| Name | Web | Worker | Notes |
|---|---|---|---|
| `WA_PIPELINE_V2` | yes | yes | Same value on both once the switch is complete (order below) |
| `WA_DISPATCH_IN_WEB` | no | no | Development / tests only; startup refuses it with `APP_ENV=production` |
| `DATABASE_POOL_SIZE` / `DATABASE_MAX_OVERFLOW` | | yes | 10 + 5 by default; the worker runs 5 turns + 5 sends + arq jobs on it (see capacity) |
| `ANTHROPIC_API_KEY` | | yes | If AI-mode schools exist and the key is not in `/admin/ai-config` |

### Deployment order

1. **Migrations via the web deploy.** Deploy the release to `classup` with the
   flag off. `startup.py` runs `alembic upgrade head`: `20261203_000101` (inbound
   work queue + backfill, `whatsapp_bot_turns`, `ai_tool_calls` columns),
   `000102` (outbound part columns, `whatsapp_outbound_attempts`,
   `whatsapp_delivery_events`), `000103` (`UNIQUE (tenant_id, id)` on users and
   students, `whatsapp_conversations`), `000104` (`knowledge_articles`). Check
   `alembic current` = `20261203_000104` (single head). The old release can run
   on this schema (columns are additive with defaults).
2. **Worker deploy with the same commit.** Redeploy `classup-worker` from the
   same commit. With the flag on, `app.worker_runtime` refuses to start when
   the database is not at the code's head (`database revision … is not the
   code's head …; the web service must migrate first`).
3. **Verify the worker is running.** Logs show `=== Starting background worker`
   (flag off) and `Cron tick: <job> started` lines. After step 4 they show
   `=== Starting worker supervisor (python -m app.worker_runtime) ===`,
   `Worker supervisor starting (WhatsApp dispatchers + arq)`,
   `WhatsApp inbound dispatcher started (concurrency 5)` and
   `WhatsApp LISTEN connected (wa_work)`.
4. **Enable `WA_PIPELINE_V2` on staging: worker first, then web.**
   - Worker first: it answers anything the web still enqueues (the legacy job
     only wakes the dispatcher when the flag is on) and polls `RECEIVED` rows.
   - Then web: it stops enqueueing, NOTIFYs instead and starts storing
     receipts.
   - Never the other way round: a web with the flag on and a worker without it
     stores messages that nobody answers.
5. **Meta webhook fields.** In the Meta app (WhatsApp > Configuration), the
   callback URL is `https://<host>/api/v1/whatsapp/webhook` and the WhatsApp
   Business Account is subscribed to the **`messages`** field. That field
   carries both inbound messages and message status updates (`statuses`:
   sent / delivered / read / failed); there is no separate status field.
   Send a test message to the bot, then confirm receipts arrive and carry
   `biz_opaque_callback_data` (design appendix A1):
   ```sql
   SELECT e.status, e.attempt_id IS NOT NULL AS has_attempt_id, e.part_id IS NOT NULL AS matched
     FROM whatsapp_delivery_events e
    WHERE e.received_at > now() - interval '15 minutes' ORDER BY e.received_at DESC;
   ```
   Expect `sent`/`delivered`/`read` rows with `has_attempt_id` and `matched`
   true for v2 parts. If `has_attempt_id` is always false, stop and investigate
   before production (UNKNOWN parts then settle by wamid only).
6. **Monitor** (queries and alerts: design §20, runbook): no `RECEIVED` row
   older than 2 minutes, no `DEAD`, parts reaching `ACCEPTED`, delivery
   summaries `COMPLETE`, no `duplicate_confirmed`, no `arq worker exited`
   loop. Soak on staging with real parents of a test school, including a
   school in AI mode, a PDF request, STOP/START and Contact the school.
7. **Capacity decision before production** (QA-R-04): the local load test
   (200 senders × 5 messages, one process) gave inbound → accepted p95 83 s
   with a saturated 15-connection pool. Benchmark with a separate worker
   process and decide worker count and pool size first.
8. **Production**: create the `classup-worker` service (`.railway/railway.ts`,
   `railway config plan` / `apply`, variables as references to the web's),
   then repeat steps 1–6 there.

### Rollback

**Flag off returns to the legacy path.** Turn `WA_PIPELINE_V2` off on the
**web first, then the worker**, and redeploy each. No migration is needed;
the new columns and tables are ignored by the legacy path.

What happens to rows in flight:

- **Inbound `DONE` / `SKIPPED` / `DEAD`**: `processed_at` is set, so the legacy
  job never answers them again.
- **Inbound `RECEIVED` / `RETRY_WAIT` / `PROCESSING`** (`processed_at` NULL): no
  one sweeps them. The legacy job answers them only as backlog when the same
  sender writes again within an hour (and its supersede rule may skip them).
  To close them instead:
  ```sql
  UPDATE whatsapp_inbound_messages
     SET status = 'DONE', processed_at = now(), last_error_class = 'ROLLBACK'
   WHERE status IN ('RECEIVED','RETRY_WAIT','PROCESSING');
  ```
- **Parts `PENDING` / `RETRY_WAIT` / `UNKNOWN` / `SENDING`**: with the flag off
  the worker runs arq only, so nobody sends them. They stay open; if the flag
  is turned back on within 6 h they would be sent late. Expire them at
  rollback:
  ```sql
  UPDATE whatsapp_outbound_messages
     SET state = 'EXPIRED', failure_reason = 'ROLLBACK', claim_id = NULL,
         lease_until = NULL, updated_at = now()
   WHERE state IN ('PENDING','RETRY_WAIT','UNKNOWN','SENDING');
  ```
  (The turn's `delivery_summary` is not recomputed by this; it stays
  `PENDING` for those turns.)
- **Receipts** arriving after the web flag is off are discarded, as before.
- **Conversation state** (active child, pending clarification, Contact-the-
  school drafts in `whatsapp_conversations`) is not read by the legacy path:
  a parent mid-way through Contact the school starts again.

**Migration downgrade** (only with a reviewed plan; not needed to roll back):

- `alembic downgrade 20261202_000401` drops all four revisions. Run the two
  `UPDATE`s above first.
- `000104` down **deletes every knowledge article**. Back up the table
  (`pg_dump -t knowledge_articles`) first.
- `000103` down drops `whatsapp_conversations` and the `UNIQUE (tenant_id, id)`
  constraints.
- `000102` down drops part state, attempts and receipts. **Re-upgrade caveat
  (QA-R-05):** the re-upgrade backfill sets `state` from `error` only, so a
  part that was `PENDING` (never sent: no error, no wamid) comes back as
  `ACCEPTED` through the column default. Expiring open parts before the
  downgrade (above) avoids it; otherwise, after the re-upgrade (`kind` and
  the other part columns are gone by then, so match on what survives — a
  legacy or template send is logged with a wamid or an error, except in the
  rare case of a 200 without a parseable wamid; review the matched rows
  first with the same `WHERE` in a `SELECT`):
  ```sql
  UPDATE whatsapp_outbound_messages SET state = 'EXPIRED', failure_reason = 'ROLLBACK'
   WHERE state = 'ACCEPTED' AND meta_message_id IS NULL AND error IS NULL;
  ```
- `000101` down drops the work-queue columns and `whatsapp_bot_turns`.
  **`processed_at` caveat:** the upgrade's backfill set `processed_at = now()`
  on unprocessed rows older than 6 h (marked `STALE`), and the downgrade leaves
  it set, so those rows are never answered by the legacy path either (they
  were never going to be). Rows `RECEIVED` at downgrade time have
  `processed_at` NULL and become legacy backlog (see above).
