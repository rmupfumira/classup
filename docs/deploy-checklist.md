# Deploy checklist (Railway)

Names only. Never paste values into this file, a ticket or a chat.
Generate secrets with `python -c "import secrets; print(secrets.token_hex(32))"`.

## Services

| Service | Config-as-code path | Start | Healthcheck |
|---|---|---|---|
| `classup-web` | `railway.toml` | `python scripts/startup.py` (migrate under advisory lock, then uvicorn) | `/health/ready` |
| `classup-worker` | `railway.worker.toml` | `python scripts/startup.py worker` (arq, no migrations) | none (arq writes its own health key) |
| PostgreSQL 16 | Railway plugin | | |
| Redis 7 | Railway plugin | | |

The worker is a separate Railway service built from the same repo. In its
Settings set "Config-as-code path" to `railway.worker.toml`.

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
- `TAILWIND_MODE=cdn` (rollback switch only).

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
