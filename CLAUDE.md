# ClassUp v2 — Architecture Specification

> Single source of truth for building ClassUp. Multi-tenant SaaS for schools/daycares.
> Last Updated: 2026-11-30
## Testing Requirements
- Every new feature must have unit tests before marking complete
- Integration tests required for all API endpoints
- Test coverage must not drop below 80%
- Run tests before considering any task done
- Tests must be green — never leave failing tests

## Design Principles

- **SSR First**: Jinja2 + Tailwind CSS. JS only for interactivity (no frameworks).
- **API-First**: All UI actions go through REST API. HTML views are thin wrappers.
- **Multi-Tenant Isolation**: Row-level via `tenant_id` FK on every table. **NEVER** query tenant-scoped tables without `WHERE tenant_id = :tenant_id`.
- **Mobile-First**: Tailwind responsive utilities. Touch targets min 44px.
- **Convention Over Configuration**: Consistent patterns across all modules.
- **No native JS dialogs**: Use `ClassUp.toast(msg, type)` and `ClassUp.confirm(msg, opts)` instead of `alert()`/`confirm()`/`prompt()`.
- **Strict CSP** (`app/middleware/csp.py`): every inline `<script>` needs `nonce="{{ csp_nonce() }}"` (in `base.html` and `components/`: `{{ csp_nonce() if csp_nonce is defined }}`, they also render in bare Jinja envs; `type="application/json"` data blocks need none); inline handler attributes (`onclick=`, `onchange=`, ...) and `javascript:` URLs do not run. Write `data-onclick="fn('x')"` / `data-onchange` / `data-onsubmit` / `data-oninput` instead (`static/js/csp-actions.js`: calls to page-global functions with literal args, `this`, `event`, simple member chains). New external script/style hosts must be added to the policy.

## Tech Stack

**Backend**: Python 3.12+, FastAPI 0.115+, SQLAlchemy 2.0+ (async), Alembic, Pydantic 2.0+, PyJWT + passlib[bcrypt], Jinja2, arq (Redis-backed tasks), aiosmtplib + resend (email), boto3 (R2), httpx (WhatsApp), pandas (CSV import)

**Frontend**: Tailwind CSS 3.4 (prebuilt with the standalone binary; CDN fallback), Vanilla ES2022+ JS, Heroicons (SVG), Chart.js 4+ (CDN), Flatpickr (CDN), Dropzone.js (CDN), Native WebSocket API

**Infrastructure**: Railway (app + PostgreSQL 16 + Redis 7), Cloudflare R2 (files), SMTP or Resend (email, runtime-configurable), Meta Cloud API (WhatsApp)

## Project Structure

```
app/
├── main.py, config.py, database.py, dependencies.py
├── middleware/          # tenant.py, auth.py, audit.py, subscription.py, i18n.py
├── models/             # base.py, tenant.py, user.py, student.py, school_class.py,
│                       # attendance.py, message.py, report.py, file_entity.py,
│                       # invitation.py, teacher_invitation.py, notification.py,
│                       # system_settings.py, webhook.py, import_job.py,
│                       # billing.py, academic.py, school_event.py, event_rsvp.py,
│                       # announcement.py, whatsapp_inbound.py, tenant_subscription.py,
│                       # subscription_plan.py, accounting.py
├── schemas/            # common.py, auth.py, tenant.py, user.py, student.py, etc.
├── services/           # auth, tenant, user, student, class, attendance, message,
│                       # report, file, invitation, teacher_invitation, notification,
│                       # email, whatsapp, webhook, import, i18n, realtime,
│                       # billing_service, academic_service, event_service,
│                       # announcement_service, parent_notifier, whatsapp_menu_bot,
│                       # whatsapp_ai_bot, whatsapp_bot_tools, whatsapp_contact_flow,
│                       # contact_service, subscription_service,
│                       # gateway_service (Paystack, PayNow), jurisdiction_service,
│                       # accounting_service, ai_config, report_pdf, invoice_pdf,
│                       # knowledge_service, wa_bot/ (WhatsApp orchestrator: claims,
│                       # dispatchers, pipeline, capabilities, composer, outbound/)
├── worker_runtime.py   # worker supervisor (WA dispatchers + arq) with WA_PIPELINE_V2
├── api/v1/             # auth, tenants, users, students, classes, attendance,
│                       # messages, reports, files, invitations, admin, webhooks,
│                       # imports, websocket, billing, academic, events,
│                       # announcements, subscriptions, whatsapp, accounting, push
├── web/                # auth, dashboard, students, classes, attendance, messages,
│                       # reports, photos, documents, settings, admin, super_admin,
│                       # onboarding, imports, invitations, teachers, profile, helpers,
│                       # billing, events, accounting, timetable, subscription
├── templates/          # base.html, components/*, auth/*, dashboard/*, students/*,
│                       # classes/*, attendance/*, messages/*, reports/*, photos/*,
│                       # documents/*, settings/*, onboarding/*, imports/*,
│                       # invitations/*, teachers/*, super_admin/*, emails/*,
│                       # billing/*, events/*, accounting/*, timetable/*, subscription/*
├── static/             # css/app.css, js/{app,websocket,attendance,messages,
│                       # reports,import,onboarding,search}.js, img/
└── utils/              # security.py, pagination.py, tenant_context.py,
                        # permissions.py, validators.py, helpers.py
translations/{en,af}/messages.json
tests/, scripts/, alembic/
```

## Configuration

Settings via `pydantic-settings` from `.env`. Key vars: `MAX_IMPORT_SIZE_MB=5`, `MAX_IMPORT_ROWS=5000` (bulk import caps; request bodies are capped at `MAX_UPLOAD_SIZE_MB`+1 while streaming), `APP_SECRET_KEY`, `APP_BASE_URL`, `DATABASE_URL` (asyncpg), `REDIS_URL`, `JWT_*`, `R2_*`, `WHATSAPP_*`, `DEFAULT_LANGUAGE=en`, `SUPPORTED_LANGUAGES=en,af`, `MAX_UPLOAD_SIZE_MB=10`, `INVITATION_CODE_EXPIRY_DAYS=7`, `TAILWIND_MODE=built|cdn` (default `built`; rollback switch for one release), `FORWARDED_ALLOW_IPS` (default `*`, see Authentication), `CLIENT_IP_HEADER` (default `x-real-ip`), `LOGIN_LOCKOUT_THRESHOLD/WINDOW_SECONDS/SECONDS` (10 / 900 / 900), `DB_RLS_ENFORCE` (default false) + `DATABASE_MIGRATION_URL` (owner URL for Alembic when `DATABASE_URL` is the restricted role), `WA_PIPELINE_V2` (default false; WhatsApp orchestrator — set the same value on web and worker), `WA_TURN_CONCURRENCY` / `WA_SEND_CONCURRENCY` (default 8 / 10, range 1–20; turns and sends at once per worker process, decision D-2 — the worker service also sets `DATABASE_POOL_SIZE=20`, `DATABASE_MAX_OVERFLOW=10`), `WA_DISPATCH_IN_WEB` (default false; dev/tests only, refused with `APP_ENV=production`). The engine runs with `hide_parameters=True` (database errors never carry bound values).

Email provider config stored in `system_settings` DB table (not env vars), switchable via super admin UI.

**Secrets at rest**: secret fields in `system_settings` (email, WhatsApp, AI, payment gateway, VAPID configs — list in `app/utils/settings_crypto.SECRET_FIELDS`) are stored as `enc:v1:<Fernet>`. Services call `encrypt_settings(key, value)` on write and `decrypt_settings(key, value)` on read; plaintext legacy values still read. Key: `SETTINGS_ENCRYPTION_KEY` (+ `SETTINGS_ENCRYPTION_OLD_KEYS` for rotation, `python -m app.utils.settings_crypto rotate`); deployed instances refuse to start without it. Admin GETs return masked values only.

**Fail-safe config** (`app/config.py`): when `APP_ENV` is production/staging, or the process runs on Railway (`RAILWAY_ENVIRONMENT`), import raises `UnsafeConfigError` (no values echoed) if `APP_SECRET_KEY`/`JWT_SECRET_KEY` are missing, < 32 chars, placeholders, or equal; on Railway an unset `APP_ENV` is refused. `APP_DEBUG` is forced off in staging/production; `settings.docs_enabled` / `settings.sql_echo` are never true on a deployed instance. Local dev and tests need no new vars. Observability vars: `LOG_FORMAT=text|json`, `SENTRY_DSN`, `SENTRY_TRACES_SAMPLE_RATE`. DB vars: `DATABASE_POOL_SIZE` (10), `DATABASE_MAX_OVERFLOW` (5), `DATABASE_POOL_TIMEOUT`, `DATABASE_POOL_RECYCLE`, `DATABASE_STATEMENT_TIMEOUT_MS` (30s web), `DATABASE_WORKER_STATEMENT_TIMEOUT_MS` (5 min), `DATABASE_LOCK_TIMEOUT_MS` (10s), `DATABASE_IDLE_IN_TRANSACTION_TIMEOUT_MS` (60s) — sent as asyncpg `server_settings`. Full production list: `docs/deploy-checklist.md`.

## Database Architecture

**Principles**: UUID7 PKs (time-sortable), `tenant_id` on all tenant tables, soft deletes (`deleted_at`), JSONB for flexible data, timestamps on everything, explicit join tables.

### Tables

**tenants**: id, name, slug (unique), email, phone, address, logo_path, education_type (DAYCARE|PRIMARY_SCHOOL|HIGH_SCHOOL|K12|COMBINED), settings (JSONB), is_active, onboarding_completed, timestamps, deleted_at

**tenants.settings JSONB**: `{education_type, enabled_grade_levels[], features{attendance_tracking, messaging, photo_sharing, document_sharing, daily_reports, parent_communication, nap_tracking, bathroom_tracking, fluid_tracking, meal_tracking, diaper_tracking, homework_tracking, grade_tracking, behavior_tracking, timetable_management, subject_management, exam_management, disciplinary_records, whatsapp_enabled, whatsapp_contact_school (default true), billing, accounting}, terminology{student, students, teacher, teachers, class, classes, parent, parents}, report_config{default_report_type, enabled_sections[]}, whatsapp{enabled, phone_number_id, send_attendance_alerts, send_report_notifications, send_announcements}, branding{primary_color, secondary_color}, billing_currency, billing_banking_details, billing_payment_instructions, billing_overdue_reminders_enabled, billing_overdue_reminder_interval_days, timezone, language, office_inbox_user_ids[] (Contact-the-school office team; empty = all active SCHOOL_ADMINs), contact_school{enabled (default true), include_class_teacher (true), office_hours{days[0=Mon..6], start, end} (default Mon-Fri 07:30-16:00), reply_expectation_text, emergency_phone (empty = tenant.phone), replies_as_link_only (default false)}}`

**users**: id, tenant_id (NULL for SUPER_ADMIN), email, password_hash, first_name, last_name, phone, role (SUPER_ADMIN|SCHOOL_ADMIN|TEACHER|PARENT), avatar_path, is_active, language, whatsapp_phone (E.164), whatsapp_phone_digits (generated: digits of whatsapp_phone, partial index — the bot's exact sender lookup), whatsapp_opted_in, whatsapp_verified_at (proof the user holds the number; NULL = unverified), whatsapp_consent_at, whatsapp_consent_source (PARENT_VERIFIED|ADMIN_ENTERED|LEGACY), whatsapp_consent_version, token_version (int, default 0 — session generation, see Authentication), person_id (nullable UUID, indexed — links one person's rows at several schools; set ONLY by the verified join flow, never by email equality; see Parent Registration Flow "Joining a second school"), contact_choice_pending (bool — a joined school still has to ask how it may reach the parent), last_login_at, timestamps, deleted_at. Unique: (email, tenant_id) WHERE deleted_at IS NULL.

**whatsapp_link_codes**: id, tenant_id, user_id FK, phone_digits (E.164 digits the code must come from), code_hash (HMAC-SHA256 keyed with APP_SECRET_KEY — the code is never stored), expires_at (15 min), used_at, failed_attempts (burned at 5), created_at. See WhatsApp → Number verification.

**students**: id, tenant_id, first_name, last_name, date_of_birth, gender, age_group (INFANT|TODDLER|PRESCHOOL|KINDERGARTEN|GRADE_R|GRADE_1..12), grade_level (free text), class_id FK, photo_path, medical_info, allergies, emergency_contacts (JSONB []), notes, enrollment_date, is_active, timestamps, deleted_at

**parent_students**: id, parent_id FK, student_id FK, relationship (PARENT|GUARDIAN|OTHER), is_primary. UNIQUE(parent_id, student_id)

**school_classes**: id, tenant_id, name, description, age_group, grade_level, capacity, is_active, timestamps, deleted_at

**teacher_classes**: id, teacher_id FK, class_id FK, is_primary, assigned_at. UNIQUE(teacher_id, class_id)

**attendance_records**: id, tenant_id, student_id FK, class_id FK, date, status (PRESENT|ABSENT|LATE|EXCUSED|EXEAT), check_in_time, check_out_time, recorded_by FK, notes (staff-only register note — never shown or sent to parents), source (SCHOOL|PARENT_REPORTED), absence_report_id FK absence_reports (SET NULL, kept for audit), parent_reason (the parent's reason code), timestamps. UNIQUE(student_id, date). Canonical attendance session for the child's day; also check_in_event_id, check_out_event_id, last_event_at (device time of the newest applied status change)

**attendance_events**: id, tenant_id, event_id (device-made, stable across retries; UNIQUE(tenant_id, event_id)), payload_hash, student_id FK, class_id FK, attendance_date, action (MARK|CHECK_IN|CHECK_OUT|NOTE), status, note, source (MANUAL|QR_CODE|RFID|BIOMETRIC|FACE_RECOGNITION), actor_user_id FK, device_id, occurred_at (device), received_at, processed_at, offline, outcome (ACCEPTED|DUPLICATE|CONFLICT|REJECTED), outcome_reason, attendance_record_id FK, previous_status, is_correction. Append-only audit of every attendance action

**notification_outbox**: id, tenant_id, channel (EMAIL|WHATSAPP), kind, recipient_user_id FK, source_type, source_id, dedupe_key (UNIQUE per tenant: one row per event/channel/recipient), payload (JSONB), status (PENDING|SENDING|SENT|SKIPPED|FAILED|DEAD), attempts, next_attempt_at, locked_until, last_error, provider_message_id, sent_at (provider accepted, not delivered), delivered_at, timestamps. Written in the same transaction as the change it reports; sent by the worker after commit

**absence_reports**: id, tenant_id, student_id FK, reported_by FK users, start_date, end_date (first/last school day), reason_code (SICK|MEDICAL|FAMILY|TRAVEL|OTHER), note (≤500; class teachers, office and the reporting parent only — a co-parent sees the code), status (ACTIVE|WITHDRAWN), withdrawn_at, timestamps, deleted_at. Index (tenant_id, student_id, start_date). No register rows are written for unmarked days — ACTIVE reports overlay the register.

**messages**: id, tenant_id, sender_id FK, message_type (ANNOUNCEMENT|CLASS_ANNOUNCEMENT|STUDENT_MESSAGE|REPLY|CLASS_PHOTO|STUDENT_PHOTO|CLASS_DOCUMENT|STUDENT_DOCUMENT|SCHOOL_DOCUMENT|SCHOOL_CONTACT), subject, body, class_id FK, student_id FK, parent_message_id FK (threading), is_read (deprecated), status (SENT|DELIVERED|READ), source (WEB|WHATSAPP, default WEB), topic (SCHOOL_CONTACT roots: ABSENCE|LEARNING|WELLBEING|FEES|TRANSPORT|OTHER), is_urgent (bool, safeguarding words), reference (`C-NNNN`, per tenant from C-1001; UNIQUE(tenant_id, reference) WHERE NOT NULL), timestamps, deleted_at

**message_recipients**: id, message_id FK CASCADE, user_id FK, is_read, read_at. UNIQUE(message_id, user_id)

**message_attachments**: id, message_id FK CASCADE, file_entity_id FK, display_order

**file_entities**: id, tenant_id, storage_path, original_name, content_type, file_size, file_category (PHOTO|DOCUMENT|AVATAR|LOGO), uploaded_by FK, created_at, deleted_at. R2 path: `{tenant_id}/{category}/{entity_id}/{uuid}_{filename}`

**daily_reports**: id, tenant_id, student_id FK, class_id FK, template_id FK, report_date, report_data (JSONB), status (DRAFT|FINALIZED), finalized_at, created_by FK, timestamps, deleted_at. UNIQUE(student_id, template_id, report_date)

**report_templates**: id, tenant_id, name, description, report_type (DAILY_ACTIVITY|PROGRESS_REPORT|REPORT_CARD), frequency (DAILY|WEEKLY|TERMLY), applies_to_grade_level (comma-separated), sections (JSONB), display_order, is_active, timestamps, deleted_at

**report_templates.sections JSONB**: Array of `{id, title, type (CHECKLIST|REPEATABLE_ENTRIES|NARRATIVE|ACADEMIC_GRADES|MEALS|INFO_DISPLAY|SUMMARY|SIGNATURES), display_order, color, fields[{id, label, type (SELECT|TEXT|TIME|NUMBER|TEXTAREA|CHECKBOX|MEAL_ENTRY|SIGNATURE|DATE|CALCULATED), options[], required, auto_calculate}]}`. ACADEMIC_GRADES sections also have: `subjects[{id, name, total_marks}]`, `grading_system[{min, max, grade, description}]`. MEALS sections also have: `meal_options[]`.

**report_data JSONB**: `{sections: {section_id: {field_id: value, ...}, repeatable_section_id: {entries: [{field_id: value}]}, academic_grades_section_id: {subject_id: {marks_obtained, remarks}}}, _term_summary?, _academic_snapshot?}`. `_academic_snapshot` = `{version: 1, taken_at, sections: {academic_section_id: [{id, name, total_marks, source}]}}` — written by `report_service.finalize_report` (REPORT_CARD / any template with an ACADEMIC_GRADES section) so a later change to class subjects or totals never re-scores a published card; the card and the trend prefer it over current `class_subjects`. No migration (JSONB); cards finalised before 2026-11 have none and use current config.

**parent_invitations**: id, tenant_id, student_id FK, email, first_name, last_name, invitation_code (8-char unique), status (PENDING|ACCEPTED|EXPIRED), created_by FK, expires_at, accepted_at, created_at

**teacher_invitations**: id, tenant_id, email, first_name, last_name, invitation_code (8-char unique), status (PENDING|ACCEPTED|EXPIRED|CANCELLED), created_by FK, expires_at, accepted_at, created_at

**notifications**: id, tenant_id, user_id FK, student_id FK (nullable, SET NULL — which child it's about), title, body, notification_type, reference_type, reference_id, is_read, read_at, archived_at (12-month auto-archive), created_at. Index (tenant_id, user_id, is_read, created_at). Quiet types (`QUIET_TYPES` in notification_service: present/checked out, photos, documents, info announcements, child linked) are listed but never count toward the unread badge. Types: ATTENDANCE_MARKED, ATTENDANCE_ABSENT, ATTENDANCE_EXCUSED, ATTENDANCE_LATE, ANNOUNCEMENT_URGENT, EVENT_UPDATED, REPORT_FINALIZED, REPORT_READY, MESSAGE_RECEIVED, ANNOUNCEMENT, PHOTO_SHARED, DOCUMENT_SHARED, INVITATION_SENT, TEACHER_ADDED, STUDENT_ADDED, CLASS_CREATED, SETTINGS_CHANGED, IMPORT_COMPLETED, WHATSAPP_MESSAGE, INVOICE_SENT, INVOICE_OVERDUE, PAYMENT_RECEIVED, EVENT_INVITED, EVENT_REMINDER, EVENT_RSVP_CONFIRMED, EVENT_CANCELLED, CHILD_LINKED, TERM_OPENING

**webhook_endpoints**: id, tenant_id, url, secret (HMAC), events (JSONB []), is_active, timestamps

**webhook_events**: id, endpoint_id FK, event_type, payload (JSONB), status (PENDING|DELIVERED|FAILED), attempts, last_attempt_at, response_code, response_body, created_at

**bulk_import_jobs**: id, tenant_id, import_type (STUDENTS|TEACHERS|PARENTS), file_name, status (PENDING|PROCESSING|COMPLETED|FAILED), total_rows, processed_rows, success_count, error_count, errors (JSONB [{row, field, error}]), column_mapping (JSONB), created_by FK, completed_at, created_at

**system_settings**: id, key (unique), value (JSONB), timestamps. Platform-wide (not tenant-scoped). Email config stored here as key='email_config'.

**subjects**: id, tenant_id, name, code (unique per tenant), description, default_total_marks (default 100), category, display_order, is_active, timestamps, deleted_at

**class_subjects**: id, class_id FK CASCADE, subject_id FK CASCADE, total_marks (nullable, overrides subject default), is_compulsory (default true), display_order, timestamps. UNIQUE(class_id, subject_id). Property: `effective_total_marks` (returns total_marks or subject default)

**grading_systems**: id, tenant_id, name, description, is_default, is_active, grades (JSONB `[{min, max, grade, description, points}]`), timestamps, deleted_at

**billing_fee_items**: id, tenant_id, name, description, amount (Numeric 12,2), frequency (MONTHLY|TERMLY|ANNUALLY|ONCE_OFF), applies_to (ALL|CLASS), class_id FK (nullable), is_active, display_order, deleted_at, timestamps

**billing_invoices**: id, tenant_id, student_id FK CASCADE, invoice_number (unique per tenant among live rows, format INV-YYYY-NNNN, issued from `billing_invoice_counters`), billing_period_start/end, due_date, subtotal, total_amount, amount_paid, balance (all Numeric 12,2), status (DRAFT|SENT|PARTIALLY_PAID|PAID|OVERDUE|CANCELLED), notes, created_by FK, sent_at, last_reminder_sent_at, deleted_at, timestamps

**billing_invoice_items**: id, invoice_id FK CASCADE, fee_item_id FK SET NULL, description, quantity, unit_amount, total_amount (Numeric)

**billing_reminder_log**: id, tenant_id, invoice_id FK CASCADE, student_id, step_key ("d-3", "d0", "d+7"), offset_days, channel (IN_APP|EMAIL|WHATSAPP), outbox_id (first outbox row), recipients, created_at. UNIQUE(invoice_id, step_key, channel) — each payment reminder goes out once. RLS on.

**billing_reminder_holds**: id, tenant_id, student_id FK CASCADE, until_date (reminders paused through this date), reason, created_by FK, timestamps, deleted_at (= ended early). RLS on. Reminder policy itself: `tenant.settings.billing.reminders = {enabled, send_hour, steps[{offset_days, channels[]}]}` (`billing_reminder_service`; old `billing_overdue_reminders_*` keys migrated into it).

**billing_payments**: id, tenant_id, invoice_id FK (nullable — the first invoice it paid; NULL while all of it is account credit), student_id FK CASCADE, amount (Numeric 12,2), payment_method (CASH|BANK_TRANSFER|EFT|CARD|CHEQUE|OTHER), reference_number (UNIQUE per tenant among live payments), payment_date, notes, idempotency_key (UUID, UNIQUE per tenant where set), recorded_by FK, reversed_at, reversal_reason, reversed_by FK, deleted_at, timestamps

**billing_payment_allocations**: id, tenant_id, payment_id FK, invoice_id FK, student_id, amount (Numeric 12,2, > 0), source (PAYMENT|MATCH|AUTO|MIGRATION), allocated_by FK, release_reason, deleted_at (= released), timestamps. Invoice `amount_paid` = its live allocations from non-reversed payments.

**billing_credit_notes**: id, tenant_id, credit_note_number (CN-YYYY-NNNN, unique per tenant), invoice_id FK, student_id, amount, reason, issued_on, issued_by FK, deleted_at, timestamps. Invoice `amount_credited` = their sum; balance = total − credited − paid.

**billing_refunds**: id, tenant_id, student_id FK, amount, payment_method, reference_number, refund_date, reason, refunded_by FK, idempotency_key, deleted_at, timestamps. Only from account credit.

**billing_number_counters**: tenant_id + prefix + year (PK), last_number. Gap-free CN numbers (upsert).

**billing_invoice_counters**: tenant_id FK CASCADE + year (PK), last_number, updated_at. Last INV-YYYY-NNNN number issued; bumped by an atomic upsert whose row lock serialises concurrent invoice creation (single + bulk).

**chart_accounts**: id, tenant_id, code (unique per tenant), name, type (INCOME|EXPENSE|ASSET|LIABILITY), description, is_active, is_system (protects code 4000 Tuition Fees from edits/delete), display_order, deleted_at, timestamps. Default chart seeded on tenant create.

**bank_accounts**: id, tenant_id, name, bank_name, account_number, branch_code, account_type (OPERATING|SAVINGS|PETTY_CASH|OTHER), currency (default ZAR), opening_balance (Numeric 14,2), opening_balance_date, is_default (only one per tenant), is_active, deleted_at, timestamps

**vendors**: id, tenant_id, name, contact_person, email, phone, address, vat_number, banking_details (JSONB), notes, is_active, deleted_at, timestamps

**accounting_transactions**: id, tenant_id, date, type (INCOME|EXPENSE|TRANSFER), amount (Numeric 14,2), currency (default ZAR), account_id FK chart_accounts, bank_account_id FK bank_accounts, transfer_to_bank_account_id FK bank_accounts (for TRANSFER), vendor_id FK vendors, student_id FK students, billing_payment_id FK billing_payments (several rows per payment allowed — see Accounting), billing_refund_id FK billing_refunds (UNIQUE), billing_event (PAYMENT|MATCH|REVERSAL|REFUND), description, reference, vat_amount, vat_rate, receipt_file_id FK file_entities, created_by FK users, deleted_at, timestamps. Single-entry: one row = one money movement. P&L / cash position derived by aggregating these rows.

**school_events**: id, tenant_id, created_by FK users, title, description, event_type (PARENT_MEETING|PARENT_TEACHER_CONFERENCE|ASSEMBLY|OUTING|SPORTS|OTHER), scope (SCHOOL|CLASS|STUDENT), class_id FK (nullable), student_id FK (nullable), starts_at, ends_at (nullable), timezone (IANA), location, rsvp_required, rsvp_deadline, reminder_24h_sent_at, reminder_1h_sent_at, cancelled_at, deleted_at, timestamps. Audience resolved by scope: SCHOOL → all opted-in parents; CLASS → parents of students in that class; STUDENT → parents of that student.

**event_rsvps**: id, event_id FK CASCADE, user_id FK users, response (YES|NO|MAYBE), responded_at, created_at. UNIQUE(event_id, user_id) — latest response overwrites (upsert). Signed public URL (`/events/{id}/rsvp?u=&r=&sig=`) lets a parent RSVP from the email/WhatsApp without logging in — HMAC of `(event_id, user_id, response)` with `app_secret_key`.

**announcements**: id, tenant_id, created_by FK, title, body, severity (INFO|IMPORTANT|URGENT|EMERGENCY), scope (SCHOOL|CLASS), class_id FK (nullable), deleted_at, timestamps. Notifications: in-app for all, email + WhatsApp for URGENT/EMERGENCY (URGENT/EMERGENCY always trigger the external channels; INFO/IMPORTANT stay in-app unless the tenant opts in).

**whatsapp_inbound_messages**: id, from_phone (indexed), message_type, text (up to 8000 chars), meta_message_id (unique), raw_payload (JSONB), tenant_id FK (nullable — NULL for unknown senders), matched_user_id FK (nullable), auto_replied (bool — true only when Meta returned a message id), auto_reply_error (text), processed_at (set when the worker claims the row), created_at (indexed). Dedup boundary for Meta webhook retries (meta_message_id, or `local:<sha256>` of sender + timestamp + text when Meta sent no id). Stored + committed by the webhook (`app/api/v1/whatsapp.py:ingest_inbound_message`), answered by the `whatsapp_inbound` job (`process_stored_inbound`). Deleted after `WHATSAPP_RETENTION_DAYS` (default 180) with the outbound log, and when the tenant is hard-deleted. **Work-queue columns (orchestrator, migration `20261203_000101`)**: status (RECEIVED|PROCESSING|RETRY_WAIT|DONE|SKIPPED|DEAD; the legacy job also sets DONE/SKIPPED with processed_at), claim_version (fencing token), claim_id, claimed_at, lease_until, attempts, next_attempt_at, last_error_class, provider_ts (Meta's message timestamp — sender order). Partial indexes on unfinished rows.

**whatsapp_outbound_messages** (migration `20261203_000102`): the outbound log (legacy replies, template sends) and, with `WA_PIPELINE_V2`, the outbound **parts**: state (PENDING|SENDING|RETRY_WAIT|UNKNOWN|ACCEPTED|FAILED|CANCELLED|EXPIRED; legacy rows ACCEPTED, or FAILED with error and no wamid), delivery_status (NONE|SENT|DELIVERED|READ|FAILED), status_conflict, part_seq, kind, dedupe_key (unique, `in:<inbound_id>:<suffix>`), payload (JSONB: buttons/list, media recipe, `_gate` snapshot), duplicate_tolerant, deliver_before, planned_claim_version, claim_id, lease_until, attempts, next_attempt_at, reconcile_until, failure_reason, correction_of_part_id (FK self), updated_at.

**whatsapp_outbound_attempts**: id, part_id FK CASCADE, attempt_no, attempt_id (UNIQUE — sent as `biz_opaque_callback_data`), started_at, finished_at, outcome (PENDING|ACCEPTED|NOT_SENT|REJECTED|AMBIGUOUS), http_status, error_code, error_class, meta_message_id, media_id, duplicate_confirmed. Committed before every Meta call. Platform table (no RLS).

**whatsapp_delivery_events**: id, meta_message_id, attempt_id, status (verbatim from Meta), meta_timestamp, error_code, error_title, received_at, part_id FK SET NULL (NULL until matched), matched_at. UNIQUE(meta_message_id, status, meta_timestamp) NULLS NOT DISTINCT. Platform table. Unmatched rows kept 7 days.

**whatsapp_bot_turns**: id, inbound_message_id FK SET NULL, claim_id (UNIQUE), tenant_id (nullable), user_id, mode, route, outcome (REPLIED_AI|REPLIED_MENU|REPLIED_FLOW|FALLBACK_MENU|NO_REPLY|FAILED), reason, delivery_summary (PENDING|COMPLETE|PARTIAL|UNDELIVERED|UNCERTAIN|NONE), intents, model, iteration/token/capability counters, respond_rejections, prose_check_failed, knowledge_hits, knowledge_no_answer, queue_lag_ms, llm_ms, capabilities_ms, total_ms, prompt_version, citations (jsonb `[{document_id, version_id, version_no, section_id, page_start, page_end, retrieval, score}]`, K1), answer_mode (nullable; filled by P1), created_at. One row per turn attempt, no message text. RLS.

**whatsapp_conversations** (migration `20261203_000103`): id, tenant_id, user_id, active_child_id, pending (JSONB: clarification / retry shortcut), pending_expires_at, flow (JSONB: Contact the school), flow_expires_at, version (optimistic), timestamps. UNIQUE(tenant_id, user_id); composite FKs to `users (tenant_id, id)` CASCADE and `students (tenant_id, id)` `ON DELETE SET NULL (active_child_id)` (adds UNIQUE(tenant_id, id) on users and students). RLS. Idle 30 days → purged; orphan clean-up deletes them.

**knowledge_documents** (K1, migration `20261205_000101`): id, tenant_id, title, category, language (en|af — `af` only for South African schools), origin (UPLOAD|AUTHORED), published_version_id (composite FK `(tenant_id, published_version_id)` → versions; **the only switch for what is searchable**), created_by, archived_at, timestamps, deleted_at. UNIQUE (tenant_id, id). RLS.

**knowledge_document_versions**: id, tenant_id, document_id (composite FK CASCADE), version_no (UNIQUE per document), status (UPLOADED|EXTRACTING|EXTRACTION_FAILED|EXTRACTED|IN_REVIEW|APPROVED|PUBLISHED|SUPERSEDED|WITHDRAWN|ARCHIVED), source_file_id (composite FK to file_entities, SET NULL), content_sha256 (UNIQUE per tenant among non-archived, non-deleted versions — duplicate guard), mime_type, page_count, extractor, extractor_version, extraction_report (jsonb: per-page chars/images/table lines, low-text pages, warnings, failure code), effective_from, effective_to, review_due_at, created_by, submitted_by/at, approved_by/at, self_approved, countersigned_by/at, published_at, superseded_at, withdrawn_by/at, withdraw_reason, archived_at, stale_reason (SOURCE_DELETED|REVIEW_OVERDUE), index_generation (live chunk generation, 0 = none), ingest_attempts, timestamps, deleted_at. One open (UPLOADED…APPROVED) version per document (partial unique). Actor columns are composite FKs to users (SET NULL). RLS.

**knowledge_sections**: id, tenant_id, version_id (composite FK CASCADE), ordinal (UNIQUE per version), heading, body (≤ 8000), page_start, page_end, page_offsets (jsonb, where each page starts in body), has_table, warnings (jsonb: CURRENCY_VALUES, LOW_TEXT_PAGE, LANGUAGE_MISMATCH, INSTRUCTIONS_TO_AI, TABLE), edited_by/at, timestamps. RLS.

**knowledge_chunks**: id, tenant_id, version_id, section_id (composite FKs CASCADE), generation, ordinal (UNIQUE per version+generation), text (600–1,200 chars, ~15 % overlap), page_start, page_end, language, search (tsvector: title + heading A, text B, category C; GIN), created_at. Derived; rebuilt by re-index. No embedding columns yet (K4). RLS.

**knowledge_events**: id, tenant_id, document_id (composite FK CASCADE), version_id (SET NULL), actor_user_id (null for jobs), event (CREATED|UPLOADED|EXTRACTION_STARTED|EXTRACTED|EXTRACTION_FAILED|SECTION_EDITED|SUBMITTED|RETURNED|APPROVED|COUNTERSIGNED|PUBLISHED|SUPERSEDED|WITHDRAWN|ARCHIVED|DELETED|REVIEW_RENEWED|MARKED_STALE|REINDEXED), detail (jsonb, never document text), created_at. Append-only audit. RLS.

**knowledge_articles** (migration `20261203_000104`) — LEGACY since K1: backfilled into the tables above, left in place unused, dropped in a later release.

**ai_tool_calls** gains claim_id, duration_ms, source (AI|MENU), error_class; whatsapp_message_id is now populated (inbound id). Kept for audit (not purged).

**subscription_plans**: id, code (unique — STARTER / GROWTH / SCALE / etc.), name, description, price_monthly, price_annually (Numeric 12,2), currency (ZAR by default), max_students, max_staff, features (JSONB — attendance_tracking, messaging, billing, accounting, whatsapp_enabled, whatsapp_ai_enabled, etc.), trial_days, is_active, display_order, timestamps. Platform-wide catalogue managed by super admin at `/admin/subscription-plans`.

**tenant_subscriptions**: id, tenant_id FK (indexed, unique per active row), plan_id FK subscription_plans, status (TRIALING|ACTIVE|PAST_DUE|CANCELLED|SUSPENDED), billing_frequency (MONTHLY|ANNUAL), trial_start, trial_end, current_period_start, current_period_end, grace_period_end, cancelled_at, failed_payment_count, paystack_customer_code, paystack_subscription_code, paystack_email_token, paystack_authorization_code, timestamps. Enforced by `SubscriptionMiddleware` — non-ACTIVE/TRIALING tenants redirect to `/subscription`.

**payment_events**: id, provider (paystack|yoco|paynow), event_key (`success:<provider ref>` / `failed:<ref>`), event_type, tenant_id FK CASCADE (nullable), platform_invoice_id FK SET NULL, amount, currency, payload_hash (sha256), outcome (CREDITED|REJECTED|IGNORED|RECORDED), detail, processed_at. UNIQUE(provider, event_key) — the dedupe boundary for subscription payment webhooks; inserted first in the crediting transaction (`payment_event_service.claim_payment_event`).

### ER Summary

```
tenants → users, students, school_classes, attendance_records, messages,
          daily_reports, report_templates, file_entities, parent_invitations,
          teacher_invitations, notifications, webhook_endpoints, bulk_import_jobs,
          subjects, grading_systems, billing_fee_items, billing_invoices, billing_payments,
          chart_accounts, bank_accounts, vendors, accounting_transactions,
          school_events, announcements, tenant_subscriptions, whatsapp_inbound_messages,
          whatsapp_bot_turns, whatsapp_conversations, knowledge_documents,
          knowledge_document_versions, knowledge_sections, knowledge_chunks,
          knowledge_events, knowledge_articles (legacy)
students ←→ users (via parent_students)
school_classes ←→ users (via teacher_classes)
school_classes ←→ subjects (via class_subjects)
messages → message_recipients, message_attachments → file_entities
billing_invoices → billing_invoice_items, billing_payments
billing_invoices → students (student_id)
billing_payments → accounting_transactions (auto-link, idempotent)
accounting_transactions → chart_accounts, bank_accounts, vendors, students, file_entities
school_events → event_rsvps → users
tenant_subscriptions → subscription_plans
whatsapp_inbound_messages → users (matched_user_id), tenants (nullable)
whatsapp_inbound_messages → whatsapp_bot_turns, whatsapp_outbound_messages (parts)
whatsapp_outbound_messages → whatsapp_outbound_attempts, whatsapp_delivery_events
whatsapp_conversations → users, students (composite tenant FKs)
knowledge_documents → knowledge_document_versions → knowledge_sections → knowledge_chunks
knowledge_documents.published_version_id → knowledge_document_versions
knowledge_document_versions → file_entities (source_file_id); knowledge_events → documents, versions
students → absence_reports ← attendance_records (absence_report_id, audit link)
```

## Multi-Tenancy

Shared DB, row-level isolation. TenantMiddleware extracts tenant_id from JWT → sets contextvars → all services call `get_tenant_id()` first. Exempt paths: `/`, `/login`, `/register`, `/api/v1/auth/*`, `/health`, `/static`, `/api/v1/whatsapp/webhook`.

**Row-level security (defence in depth, F-08)** — every `tenant_id` table (and `tenants`) has a `tenant_isolation` policy on `app.tenant_id` / `app.bypass_rls`; with `DB_RLS_ENFORCE=true` `app/utils/rls.py` sets both per transaction from the tenant contextvar (requests, `for_each_tenant` jobs). Binds only when the app connects as the restricted `classup_app` role (setup + rollback in `docs/deploy-checklist.md`). Cross-school lookups before a tenant is known (login by email, invitation codes, webhooks, signed links, job fan-out) use `with rls_bypass("<reason>"):` around the lookup only, then `tenant_scope(tid)`; SUPER_ADMIN bypasses by role. Every bypass is pinned in `tests/test_rls.py::ALLOWED_BYPASSES`; a new tenant table's migration must call `enable_tenant_rls()`. Manual filters stay mandatory.

## Authentication & Authorization

**Flow**: one login path, `auth_service.login()`, used by the web form (`POST /login`) and `POST /api/v1/auth/login`: per-account lockout check → bcrypt validate → school chooser if the email+password match several schools → if `totp_enabled`, an MFA challenge (5-min JWT, single use) instead of tokens → `complete_mfa()` (web `GET/POST /login/mfa`, challenge in an HttpOnly `mfa_challenge` cookie scoped to `/login`; API `POST /auth/login/mfa`). Only then are tokens issued: HttpOnly cookies `access_token` + `refresh_token` (web) + response body (API). `?next=` survives the MFA step. The school chooser posts a 5-minute signed single-use pre-auth token (`type=preauth`), never the password.

**Tokens**: access 60 min (`JWT_ACCESS_TOKEN_EXPIRE_MINUTES`, clamped to 60 outside development); refresh 30 days with "remember me", 24 h sliding without. Access payload: `{sub, tenant_id, role, name, exp, iat, jti, type=access, tv, iss, aud}`; refresh: `{sub, exp, iat, jti, type=refresh, rm, tv, iss, aud}`. `iss=classup`, `aud=classup-app`; tokens without `iss`/`aud`/`tv` (pre-2026-12-01) are accepted until they expire.

**Revocation (`users.token_version`)**: every token carries `tv`. An ORM `before_flush` hook (`app/services/token_version.py`) bumps the version when a user's `password_hash`, `role`, `is_active` or `deleted_at` changes; `token_version.bump()` covers "sign out everywhere" (`POST /api/v1/auth/logout-all`, button on `/profile`) and refresh-token reuse. AuthMiddleware checks `tv` against a cache (`user:{id}:tv` in Redis, 60 s TTL, per-process memory when Redis is down, DB fallback) — no DB hit per request. A stale cookie is stripped from the request and cleared.

**Refresh rotation + silent refresh**: each refresh token works once (`rt_used:{jti}` in the security store). A re-presented token within 30 s (parallel requests) gets the same new pair back; after that it counts as theft and bumps `token_version` (whole family revoked). AuthMiddleware refreshes transparently: a web request with a missing/expired access cookie and a valid `refresh_token` cookie gets new cookies and the handler sees the new access token, so the hourly expiry is invisible. Logout burns the refresh token.

**Reset tokens**: bound to a fingerprint of the current `password_hash` (`ph`), so a link dies once used (or after any password change); `reset_password` also requires `is_active`. Links without `ph` are refused.

**Rate limits + lockout (F-10)**: slowapi (`app/rate_limit.py`) on Redis when `REDIS_URL` is set, memory otherwise, in-memory fallback if Redis is down (never unlimited). Limits: login (web + API) 10/min, MFA (web + API) 10/min, refresh 30/min, 2FA disable 5/min, forgot-password 3/min, reset-password 5/min, invitation verify (both endpoints + `/register` pages) 10/min. Per account: 10 failed passwords in 15 min (keyed on normalised email + school, plus email + `*` so slug-hopping doesn't help) lock the account for 15 min (429); MFA codes have their own per-user counter. State lives in `app/services/security_store.py` (Redis, per-process memory fallback). Key = client IP: with `FORWARDED_ALLOW_IPS=*` (Railway — the edge range isn't published) the key is `X-Real-IP` (overwritten by Railway's edge), else the rightmost `X-Forwarded-For` hop, never the client-supplied leftmost one; with an explicit CIDR list uvicorn resolves the rightmost untrusted hop.

**Roles**: SUPER_ADMIN (no tenant_id) → SCHOOL_ADMIN (full tenant access) → TEACHER (own classes) → PARENT (own children, read-only)

**Permission decorator**: `@require_role("SCHOOL_ADMIN", "TEACHER")` — SUPER_ADMIN always passes.

### Permission Matrix

| Resource | ADMIN | TEACHER | PARENT |
|----------|:-----:|:-------:|:------:|
| Tenants/Users CRUD | Yes | No | No |
| Classes CRUD | Yes | No | No |
| Students CRUD | Yes | Own classes | No |
| Students view | Yes | Own classes | Own children |
| Attendance record | Yes | Own classes | No |
| Attendance view | Yes | Own classes | Own children |
| Reports create/edit/finalize | Yes | Own classes | No |
| Reports view | Yes | Own classes | Own children |
| Report templates CRUD | Yes | No | No |
| Messages: announcement | Yes | Class only | No |
| Messages: reply | Yes | Yes | Own threads |
| Photos share/view | Yes | Own classes | Own children (view) |
| Documents: school-wide | Yes | No | No |
| Documents: class | Yes | Own classes | No |
| Settings, Webhooks, Import | Yes | No | No |
| Invitations create | Yes | Yes | No |
| Billing: fee items, invoices, payments | Yes | No | No |
| Billing: view own invoices/statement | Yes | No | Own children |
| Academic: subjects, grading CRUD | Yes | No | No |
| Academic: view class subjects | Yes | Own classes | No |
| Events: create/edit/cancel | Yes | Yes | No |
| Events: view + RSVP | Yes | Own classes | Own children |
| Announcements: create | Yes | Yes | No |
| Announcements: view | Yes | Own classes | Own children |
| WhatsApp bot | — | — | Own opt-in |
| Accounting: transactions, banks, vendors | Yes | No | No |

### Parent Registration Flow

Two entry paths — the admin picks one when adding a student.

**A. Captured during student enrollment (recommended default)** — the Add Student form has a Parent/Guardian section (`app/templates/students/create.html`). Admin fills first/last/email/phone/relationship/is_primary/send_whatsapp_invite for each parent (`+ Add another parent` for multiples). On submit:
- Existing PARENT user on this tenant matched by email → link via `parent_students`, flip `whatsapp_opted_in=True` + set `whatsapp_phone` if the admin ticked the WhatsApp box, fire the "new child added to your profile" email + WhatsApp mirror.
- No existing user → create a `ParentInvitation`, send email invite; if the admin gave a phone + ticked WhatsApp, also fire the `parent_signup` template so the parent gets a one-tap signup link on WhatsApp.
- Per-parent failure never rolls back the student — the response returns `{student, parent_results}` so the UI can surface which invites succeeded / failed. Sibling case handled: if the admin picked a sibling with parents to inherit, the parent section dims (parents are inherited via `link_parent`, which also fires the "new child added" notifications).

**B. Standalone invite (from the student detail page or `/invitations`)** — same underlying `InvitationService` path.

**Registration completion (same for both paths)**:
1. Parent clicks the link → `/register?code=XXXXXXXX&email=parent@example.com`
2. System looks up invitation → pre-fills form (name/email read-only)
3. Parent sets password → account created → auto-linked to student → auto-login

> Registration URL includes both `code` and `email` as query params. The `register_url` is built in the invitation API — email template must NOT append additional params.

**Joining a second school** (`app/services/school_join_service.py`) — an invitation to an email ClassUp already knows means "add this school to your account", not a second sign-up; the inviting admin/teacher does nothing differently. Opening the link (`/register?code=…[&email=…]`; code-only WhatsApp links work, the invitation holds the email):
- signed in as the invited email (any school) → one tap "Add {School} to my account" (`POST /register/join`; proof = valid session for that email + valid code);
- signed in as another email → masked email + "Sign out and continue" (`/logout?next=/register?code=…`); nothing is linked;
- not signed in → ONE neutral screen whatever the email's status (no enumeration): "Sign in with your ClassUp password" (`POST /register/join/password`, same per-account lockout as login) or "New to ClassUp? Create a password" (`/register?code=…&new=1`, the registration form). With 2FA on, nothing is written before the code: the join intent rides in the signed single-use MFA challenge and runs in `auth_service.complete_mfa`. "Forgot your password?" carries `next=` through the reset back to the invitation.
- `register_parent` (web + API) refuses an email that already has an active account at another school and sends the person to the join screen.
Joining creates the school-B PARENT row (same password hash + 2FA settings; name, phone, WhatsApp number + its `whatsapp_verified_at` copied) or reuses an existing PARENT row at that school (a second child) — but that row is joined to the person ONLY if the proof covers it (it is a proven row, already has this person_id, or has the source's password hash). Otherwise (e.g. an account someone else registered with this email) the child is linked to it but it stays separate (no person_id), and the parent is told to sign in there separately. A staff row at that school is refused. Consent is per school: `whatsapp_opted_in` is NOT copied (email stays at the registration default), `contact_choice_pending` shows a "Choose how {School} can reach you" card on that school's parent dashboard until answered (`POST /profile/contact-choice`). The child is linked via `auth_service.accept_parent_invitation` (the same path as sign-up: invitation ACCEPTED, admin notifications). `users.person_id` is set on every row the proof covered and the new row — never by email equality alone. Password change, password reset (one email per person) and 2FA enable/disable/backup-code use apply to all non-deleted rows with the same `person_id`; admin-set passwords stay per school. **Switch school**: avatar menu → `/switch-school` (web form) or `POST /api/v1/auth/switch-school {tenant_id}` — only rows linked by `person_id`, active, non-deleted, at an active school, never SUPER_ADMIN; a target needing 2FA the session hasn't done goes through `/login/mfa`. Join and switch are audited (`auth.join_school`, `auth.switch_school`; a switch only once it succeeded, and the session left behind is revoked). Audit details carry only the target school's own ids (school admins can read them); cross-school ids go to the app log at INFO. No screen names the person's other schools (the switch page lists only their own linked schools). Teacher invitations don't use this flow yet (TODO in `app/web/auth.py`).

**Orphan cleanup (POPIA/GDPR)** — when a student is soft-deleted or a parent is unlinked, any parent whose ONLY child at this tenant was that student gets their User row soft-deleted (`is_active=False`, `deleted_at` set). Historical `parent_students` rows survive so old messages/attendance stay accurate. Any PENDING `parent_invitations` for the departing student are marked EXPIRED so a stale link can't create a link to a tombstoned student.

## API Design

**URL pattern**: `/api/v1/{resource}` (JSON API), `/{resource}` (HTML views)

**Response envelope**: `{status, data, message, errors[], pagination{page, page_size, total_items, total_pages, has_next, has_prev}}`

**Pagination**: `?page=1&page_size=20` (default 20, max 100 — larger values get 422; use `app/utils/pagination.py` `MAX_PAGE_SIZE`/`page_size_query()`), `?sort_by=created_at&sort_order=desc`

### Endpoints

**Auth** `/api/v1/auth`: POST login, login/mfa, register, refresh (body or cookie; rotates), logout, logout-all, forgot-password (one link per account when an email is at several schools, one per person for linked rows), reset-password, switch-school {tenant_id} (rows linked by person_id only); GET/PUT /me; PUT /me/password (re-issues this browser's cookies, revokes the rest); POST /2fa/setup, /2fa/verify, /2fa/disable

**Tenant** `/api/v1/tenant`: GET/PUT /configuration; PUT /branding

**Admin** `/api/v1/admin` (SUPER_ADMIN): CRUD /tenants; GET /stats; GET/PUT /email-settings; POST /email-settings/test

**Users** `/api/v1/users` (SCHOOL_ADMIN): CRUD; GET /teachers, /parents

**Students** `/api/v1/students`: CRUD; GET/POST /{id}/parents; DELETE /{id}/parents/{pid}; GET /my-children (PARENT)

**Classes** `/api/v1/classes`: CRUD; GET /{id}/students, /{id}/teachers; POST /{id}/teachers; DELETE /{id}/teachers/{tid}; PUT /{id}/set-primary; GET /my-classes

**Attendance** `/api/v1/attendance`: GET /; POST / (single), /bulk; PUT /{id}; GET /class/{cid}/date/{d}, /student/{sid}, /stats; POST /absence-reports (PARENT), POST /absence-reports/{id}/withdraw (PARENT, own report), GET /absence-reports?student_id= (parent: own children; teacher: own class pupils; admin: all); POST /report-absence (PARENT, legacy single-day → a one-day report)

**Notifications** `/api/v1/notifications` (all tenant roles): GET / (`page`, `unread_only`, `child_id`=<id>|school, `category`); GET /unread-count (total + per child); PUT /{id}/read; PUT /read-all?child_id=. Web: `/notifications` full page, `/notifications/{id}/open` marks read + redirects to a server-built path. In-app rows are written regardless of email/WhatsApp preferences — the inbox is the record of truth.

**Messages** `/api/v1/messages`: GET / (inbox), /{id}, /unread-count, /announcements, /compose-context, /thread/{id}; POST / (`to=teacher` 1:1, or `to=school` + topic + optional `family` / `attachment_file_ids` = Contact the school, parents only — recipients resolved on the server, any `recipient_id` ignored), /thread/{id}/reply (optional `attachment_file_ids`); PUT /thread/{id}/read; GET /contact-threads?scope=mine|all (staff contact inbox; `all` = admins + office team, 403 otherwise; urgent first); POST /contact-attachments (one JPEG/PNG ≤ 5 MB or PDF ≤ 10 MB, content-sniffed); GET/PUT /contact-settings (SCHOOL_ADMIN)

**Reports** `/api/v1/reports`: CRUD; POST /{id}/finalize; GET /student/{sid}; CRUD /templates; GET /templates/for-student/{sid}

**Files** `/api/v1/files`: POST /upload; GET /{id}/url; DELETE /{id}

**Invitations** `/api/v1/invitations`: GET /; POST /, /verify (no auth); DELETE /{id}; POST /{id}/resend

**Webhooks** `/api/v1/webhooks`: CRUD; GET /{id}/events; POST /{id}/test

**Imports** `/api/v1/imports`: POST /upload, /{id}/start; GET /{id}, /{id}/errors, /

**Billing** `/api/v1/billing`: CRUD /fee-items; GET/POST /invoices; POST /invoices/generate; GET/PUT/DELETE /invoices/{id}; POST /invoices/{id}/send, /invoices/{id}/cancel; GET/POST /payments (no invoice allowed: `student_id` only); DELETE /payments/{id} (mistake: soft-delete); POST /payments/{id}/reverse; GET /payments/{id}/allocations, /invoices/{id}/allocations; GET/PUT /allocation-policy; GET /unmatched-payments; POST /match; GET /students/{sid}/account-credit (+ PARENT own child); GET/POST /invoices/{id}/credit-notes; GET /credit-notes; GET/POST /students/{sid}/refunds; GET /students/{sid}/statement, /students/{sid}/balance; GET /my-children/balances (PARENT); GET /summary

**Academic** `/api/v1/academic`: CRUD /subjects; GET/POST /classes/{cid}/subjects; PUT/DELETE /classes/{cid}/subjects/{sid}; POST /classes/{cid}/subjects/bulk; CRUD /grading-systems; POST /setup-defaults

**Accounting** `/api/v1/accounting` (gated by `accounting` feature): CRUD /accounts, /banks, /vendors; POST /expenses, /income, /transfers; GET /transactions; PUT/DELETE /transactions/{id}; GET /dashboard, /reports/profit-loss, /reports/expenses-by-category, /reports/cash-position

**Events** `/api/v1/events`: GET / (staff — all events on tenant), GET /my (parent — events they're invited to), POST /, PUT /{id}, DELETE /{id} (soft cancel), POST /{id}/rsvp (authenticated — records the parent's response), GET /{id} (detail with RSVP summary)

**Announcements** `/api/v1/announcements`: CRUD; GET /my (parent view)

**Subscriptions** `/api/v1/subscriptions`: GET / (current tenant's plan + status), GET /plans (public catalogue), POST /initialize-payment (Paystack/PayNow — returns hosted-checkout URL), POST /webhook/paystack, POST /webhook/paynow

**WhatsApp** `/api/v1/whatsapp`: GET /webhook (Meta verify handshake, constant-time token compare); POST /webhook (Meta inbound — `X-Hub-Signature-256` required)

**WebSocket**: `POST /api/v1/ws/ticket` → 60-second single-use ticket; connect to `/api/v1/ws/{ticket}` (`app/static/js/websocket.js`, `ClassUp.realtime.connect()`). A current access JWT still works in the path for old clients; refresh / reset / MFA / pre-auth tokens are refused.

**Super Admin** `/api/v1/admin` (SUPER_ADMIN only, in addition to email settings above): GET /whatsapp-messages (last N inbound); GET/PUT /whatsapp-settings; POST /whatsapp-settings/test-connection; POST /whatsapp-settings/send-test; GET/PUT /ai-config; PUT /tenants/{id}/features (toggle whatsapp / whatsapp_ai / accounting / billing / etc.)

## Frontend Architecture

**Design**: Primary color `#7C3AED` (purple), Inter font (self-hosted, `app/static/fonts/`), Tailwind theme in `tailwind.config.js` (mirrored inline in base.html for CDN mode). `rounded-lg` cards, `rounded-md` buttons, `shadow-sm`/`shadow-md`.

**Layout**: Sticky navbar (logo, search, class selector, notifications, avatar) + sidebar (desktop) + bottom tab nav (mobile, < md breakpoint). Main content area with toast container.

**JS Global** (`ClassUp` object): `fetch()` wrapper (handles 401 redirect, error toasts), `toast(msg, type)`, `confirm(msg, opts)` → Promise<boolean>, `debounce(fn, delay)`, date formatters.

**Patterns**: Data attributes for progressive enhancement: `data-search-url`/`data-search-target` for live search, `data-action`/`data-url`/`data-confirm` for inline actions, `data-modal` + `<dialog>` for modal forms.

**Teacher multi-class**: Class selector dropdown in navbar, selected class stored in `selected_class_id` cookie. Primary class is default on login.

## Core Modules

### Attendance
Daily page: select class + date → student list with PRESENT/LATE/ABSENT/EXCUSED toggles. **Offline-first**: each tap is an event saved on the device (IndexedDB, `static/js/attendance-sync.js`, loaded on every staff page) and synced in batches to `POST /api/v1/attendance/events/sync` in the background ("Submit register" syncs now); events stay on the device until the server answers for them, and keep their id on every retry. **One engine** (`app/services/attendance_events_service.py`) applies every source (sync, the older single/bulk/PUT endpoints, future QR/RFID/biometric) per event in a savepoint: claim the event id (idempotent), lock the child's day (`SELECT .. FOR UPDATE`, created with `ON CONFLICT DO NOTHING`), apply, record the outcome. A re-mark with the same status is a DUPLICATE (no repeat alerts); an older offline status change than what's on the register is a CONFLICT; corrections keep the previous status on the event. Parents hear only about real changes: in-app row for every status (written in the transaction), email + WhatsApp for ABSENT/LATE/EXCUSED and check-out via the **notification outbox** (`app/services/notification_outbox_service.py`, jobs `notification_outbox` after commit + `notification_outbox_sweep` every minute): claimed with SKIP LOCKED, sent with no transaction open, retryable errors back off 30s·2ⁿ with jitter up to 6 attempts then DEAD, permanent errors FAILED, opted-out SKIPPED; at-least-once (a worker that dies after the provider accepted re-sends once its claim expires). Admin stats: rates by class, chronic absenteeism alerts. The register's note field is a **staff note (not shown to parents)** — never rendered on parent pages/PDF/API/WhatsApp nor put in parent emails (Q-N05). "Today" for the register and the absence flow is the tenant-local date (`app/utils/tenant_dates.tenant_today`, N-12).

**Parent absence reports** (`app/services/absence_service.py`, P-ATT-03) — the parent's "Report an absence" modal (`components/_absence_modal.html`, dashboard + attendance page) takes Today · Tomorrow · Several days (From/Until), a reason chip and an optional note. School days = Mon–Fri inside a term of the jurisdiction calendar (`calendar_service`) and not on its holidays; without one, `tenant.settings.academic_terms`; without either, every weekday. Rules (owner rulings): max 15 school days (longer → "contact the school office", `/messages/compose?to=school&topic=ABSENCE`); up to 5 school days back; no overlap with an ACTIVE report (409 with the first); range entirely in a weekend/holiday → 422. **Lazy**: nothing is written to the register; `get_class_attendance_for_date` overlays ACTIVE reports ("Parent reported · Sick · day 2 of 3", tap for the note, Excused pre-selected, "N pupils reported absent by parents today"). **The teacher's save decides** (Q-A1): the row links `absence_report_id` + `parent_reason`; `source` stays PARENT_REPORTED only if the teacher keeps Excused, anything else → SCHOOL (badge gone). Until then the parent sees "Reported", never "Excused" (attendance page "Reported absences" card with per-day states, dashboard Today "Reported absent (Sick)"). Days the school already marked Absent/Excused get the parent's reason attached; Present/Late are never touched (all Present/Late → 409). Withdraw (reporter only) drops every unregistered day; registered days stay as the teacher saved them; 409 if all are registered. Notifications: one ABSENCE_REPORTED per class teacher + office member (in-app with `student_id`, counts toward the badge) + teacher and admin emails; ABSENCE_WITHDRAWN on withdraw; the parent gets a quiet ABSENCE_REPORT_RECEIPT row + `absence_receipt.html` email (attendance email preference). No WhatsApp receipt (no suitable approved template). An Excused saved for a reported day isn't echoed back to the parent. The free-text note never goes into a notification, email or WhatsApp body.

### Messaging
Types: ANNOUNCEMENT (school-wide), CLASS_ANNOUNCEMENT, STUDENT_MESSAGE, REPLY, CLASS_PHOTO, STUDENT_PHOTO, CLASS_DOCUMENT, STUDENT_DOCUMENT, SCHOOL_DOCUMENT, SCHOOL_CONTACT. Auto-resolves recipients based on type. Threaded chat-style view. Inbox tabs: All | Announcements | Photos | Documents; staff also get **School contact** (`/messages?tab=school`).

**Contact the school** (`app/services/contact_service.py`, P-DASH-06 + the WhatsApp design) — a parent writes to the school from the web compose page (segmented To: "{child}'s class teacher" | "School office", topic chips, optional photo/PDF, "Whole family" option) or from the WhatsApp bot. It becomes one `SCHOOL_CONTACT` thread with a reference (`C-1042`), a topic and a source. Routing (owner ruling): Fees and Transport → office team only; Absence/late, Learning & homework, Wellbeing/concern, Other → office team AND the child's class teacher(s) (`TeacherClass` on the child's class — a subject teacher is not a class teacher). No class teacher → office only, and the acknowledgement says so. Office team = `tenant.settings.office_inbox_user_ids`, default every active SCHOOL_ADMIN. "Whole family" stores the first child, labels the thread "Family" (subject prefix `Family · `) and goes to the office. Recipients are resolved on the server; a client `recipient_id` is ignored. One `MessageRecipient` per staff member; a parent's follow-up fans out to the *current* recipient set; a staff reply goes to the parent only and marks the parent's messages read for every staff member. Status is derived: "Waiting for reply · 2 days" (last message from the parent) or "Answered by {name}". Teachers see only threads routed to them (their own classes); admins and the office team see all. Co-parents do not see each other's threads. The parent sees staff as "{name} (class teacher)" / "{name} (school office)", never their phone or email; staff never see the parent's phone. Guardrails: 5 new threads / parent / day, 30 parent messages / thread / day (DB counts by user id, plus a Redis bucket on the phone digits), 2,000 characters, JPEG/PNG ≤ 5 MB or PDF ≤ 10 MB (python-magic sniff), safeguarding words (hurt, abuse, bullying, unsafe…) → `is_urgent` (sorted first, red, "Urgent:" email subject, parent reminded of the emergency number; nothing auto-answered), office hours → "The school is closed now…" in the acknowledgement, and replies are blocked once the child has left. Staff get MESSAGE_RECEIVED (with `student_id`) + the `school_contact.html` email ("New message from {child}'s parent ({topic})", 200-character preview, Reply in ClassUp deep link; per-event email opt-out honoured; List-Unsubscribe from `EmailService.send`). Settings → Messaging (`/settings/messaging`): enable, also on WhatsApp, office team, office hours, reply expectation, emergency phone, replies as link only.

### Files
Upload via Dropzone.js → client validation → POST multipart → python-magic MIME check → R2 upload → FileEntity record. Presigned URLs generated on every fetch (1h expiry). Photos max 5MB, documents max 10MB.

### Reports
Template-driven (no hardcoded logic). Section types: CHECKLIST (select/text fields), REPEATABLE_ENTRIES (dynamic table rows), NARRATIVE (textarea), ACADEMIC_GRADES (subject marks table with auto-grading), MEALS (meal intake tracking), INFO_DISPLAY (student metadata), SUMMARY (auto-calculated totals), SIGNATURES (print-only). ACADEMIC_GRADES sections prefer database `class_subjects` over template-embedded subjects. Report creation: select student → match templates by grade_level → fill form → save as DRAFT or FINALIZE. Finalization triggers notifications to parents + webhook `report.finalized`, and snapshots each subject's total into `report_data._academic_snapshot`. Default templates auto-created per education type (DAYCARE → daily report, PRIMARY/HIGH_SCHOOL → report card).

**Report card maths** live in one pure module, `app/services/report_summary.py` (`summarise_academic`): subjects = snapshot → class_subjects → template subjects; total = that total, else 100; a 0 total is skipped; missing / non-numeric marks count for nothing; subject grade on the whole-number %, overall grade on the 1-dp % (a value in a gap between bands takes the band below). `view_report_card.html` renders from it — never recompute marks in Jinja.

**Trend across terms (P-ACAD-05, parents only)** — `report_trends.load_card_points` (fixed query count) + `report_summary.build_trend` / `change_for`. FINALIZED REPORT_CARD templates only (progress / daily reports and drafts never count). A term is a point with ≥ 3 marked subjects; one point per N-07 term label (two cards with the same label → latest `finalized_at` wins; the other card says the trend uses the later one). "vs last term" is like for like over subjects marked in both cards (by subject id; name match only for template-embedded subjects); fewer than 60% shared → "Different subjects from last term". Within ±3 points (inclusive, 1 dp) = "Steady". Change shows from the 2nd point (card line + per-subject ▲/▼ with screen-reader text; list Progress card), the Chart.js line from the 3rd (last 9 terms, 0–100, grade bands only when every charted term used the same scale, `sr-only` table equivalent). Chart.js + `static/js/report-trend.js` load only on a list page that has a chart. Never shown: rank, class average, other children.

### Academic
Subjects managed per tenant with code (unique), default_total_marks, category. Subjects assigned to classes via `class_subjects` join table (with optional total_marks override, is_compulsory flag). Grading systems define grade boundaries (`[{min, max, grade, description}]`); one can be marked `is_default`. Report cards use class subjects + grading system for academic performance section. Setup defaults available per education type (primary: 9 subjects, high school: 10 subjects).

### Knowledge (school policy documents for the WhatsApp AI)
`app/services/knowledge_service.py` (documents, versions, lifecycle, search config), `knowledge_text.py` (pure: pypdf extraction, sections, chunks, warnings), `knowledge_ingest.py` (jobs), `app/services/wa_bot/retrieval/` (port + `KeywordRetriever` + eligibility); UI `/settings/knowledge`, API `/api/v1/knowledge/{documents,versions,search,settings}` (SCHOOL_ADMIN, `require_feature("whatsapp_ai_enabled")`). Policy prose only — fees, attendance and other facts come from capabilities. A **document** has **versions**; a version has **sections** (reviewed, edited, cited) and derived **chunks** (indexed). Upload (PDF only, ≤ 10 MB, SHA-256 duplicate guard per school) stores the file in R2 and creates the version UPLOADED; the `knowledge_ingest` job extracts it (pypdf in a thread, 120 s, 2 per process), structures sections (headings, else one per page; > 8000 chars split), chunks, indexes and commits everything + EXTRACTED in one transaction, or EXTRACTION_FAILED with a reason. Typed (authored) documents start EXTRACTED with one section. States: EXTRACTED → IN_REVIEW (submit) → EXTRACTED (return) | APPROVED → PUBLISHED (publish = pointer swap + previous version SUPERSEDED in one transaction; future `effective_from` → published by the daily `knowledge_lifecycle` job) → WITHDRAWN (withdraw now) | ARCHIVED (archive document). Every transition: one transaction, per-document advisory lock, a `knowledge_events` row. A new version keeps the old one served until it is published. Approval: approver ≠ author when the school has ≥ 2 active admins (`settings.knowledge.require_second_approver`, default on); `allow_self_approval=false` always needs a second admin; self-approvals are recorded (`self_approved`) and can be countersigned. Section edits re-chunk the version as a new generation. Eligible content only: published pointer + live generation + effective today (school date) + review not overdue + not stale + file present + language allowed. Search (`KeywordRetriever`, the only implementation behind `Retriever`): per-language tsvector (`en` english; `af` dutch + accent folding + stop list), trigram typo correction in the app, `ts_rank_cd` and lexeme-coverage thresholds (`scripts/eval_knowledge_search.py`, re-calibrated on chunks: unchanged), one hit per section, fallback to the other language, else no answer + Contact the school. `knowledge_search` returns per hit an UNTRUSTED_TEXT excerpt + a CITATION fact (`— {title}, v{n}, {heading or p. N} (effective {date})`), and the turn records `citations`. The AI tool is offered only when the school has a servable document. Known limit: no-answer precision en 0.85 / af 0.77 (target 0.9).

## Email System

Two providers: **SMTP** (aiosmtplib, ports 465/587) and **Resend** (resend-python). Config stored in `system_settings` table (key=`email_config`), managed via super admin UI at `/admin/email-settings`.

Config shape: `{provider, enabled, from_email, from_name, smtp_host, smtp_port, smtp_username, smtp_password, smtp_use_tls, resend_api_key}` — `smtp_password` and `resend_api_key` are encrypted at rest (see Configuration → Secrets at rest).

Tenant-scoped emails use tenant name as sender display name. Service loads config from DB on every send; skips silently if not configured.

**Triggers**: tenant created (welcome), parent invited (`parent_signup`), report finalized (`report_ready`), password reset, attendance absence, admin notifications, invoice sent, invoice overdue reminder, payment received, event invitation (with ICS attachment), event reminder (T-24h / T-1h), event RSVP confirmed, new child linked to existing parent account, parent contacts the school (`school_contact.html` to each routed staff member), staff reply to a school thread (parent).

## Billing

Fee items define charges (amount, frequency MONTHLY|TERMLY|ANNUALLY|ONCE_OFF, applies to ALL or specific CLASS). Invoices generated per student with line items from fee items; auto-numbered INV-YYYY-NNNN. Lifecycle: DRAFT → SENT (triggers email to parents) → PARTIALLY_PAID/PAID/OVERDUE/CANCELLED. Payments recorded against invoices; balance auto-recalculated. Overdue detection runs on `/billing` dashboard load (`check_overdue_invoices()`). Payment reminders: schedule (days before / on / after the due date, channels per step, send hour) at Settings > Payment reminders, run by the `billing_reminders` job; per-learner pause on `/billing/students/{id}/fees`; every fee message (invoice sent, reminder, receipt) goes through the notification outbox and shows on the invoice's "Messages sent" timeline. Parents see invoices (non-draft), statements, and balances for their children. Settings stored in `tenant.settings` JSONB: `billing_currency`, `billing_banking_details`, `billing_payment_instructions`. **Payments, credits, refunds** (`app/services/billing_credit_service.py`): a payment is split over invoices by `billing_payment_allocations`; what isn't matched is the learner's **account credit** ("Payments not yet matched"). Policy `tenant.settings.billing.allocation_policy` = `oldest_first` (default: the chosen invoice, then the oldest still-owed ones; credit auto-applies when invoices are sent) | `manual`. Overpaying is allowed (the rest is credit). Credit notes lower an issued invoice (CN-YYYY-NNNN; more already paid → the difference becomes credit). Refunds pay credit back, never more than it. Reversal (bounced cheque) keeps the payment as reversed, releases its matches and counter-posts the books; DELETE is only for an entry typed in by mistake (soft-delete, matches released, accounting rows removed); both refused once the money was refunded. Cancelling an invoice releases its matches to credit. Every change takes the learner advisory lock, then invoice row locks. Statement lines: invoice, payment, credit note, payment reversed, refund. Recording a payment posts it to accounting (see Accounting); the `payment_received` receipt goes once per payment. Invoices and payments are never hard-deleted: their FKs to students / users / invoices are NO ACTION (F-20), and "Delete student" refuses (409) a student with any invoice or payment.

**Fee reports** (`/billing/reports`, school admins only, billing feature; `app/services/billing_report_service.py`, API `/api/v1/billing/reports/{overview,expected-income,outstanding,invoices,payments,credits,discounts,monthly}`, thin pages in `app/web/billing_reports.py`, CSV at `/billing/reports/{report}/export.csv`, print layout). Read-only and aggregated in SQL with the `/billing` summary rules: billed = issued invoices (not draft / cancelled), collected = live matches from payments that stood, outstanding / overdue = open balances, credit notes only on billed invoices, account credit = standing payments − live matches − refunds. Unfiltered, the fee overview equals the `/billing` summary. Expected income = what the fee engine would bill for a month (default next month: monthly + yearly fees, termly fees for terms running that month, arrangements, discounts, pro rata) less what is already billed; the `/billing` tile loads it after the page (keeps the page's query budget). Monthly summary: billed (issue month), collected (payments that stood, by payment date, matched or not), credit notes, refunds, closing balance owed (= outstanding − account credit), rolling from an opening balance. Filters: dates (issue / payment / credit / refund date per report), the learner's current class or grade, fee category (invoices that include it; discount lines and expected income by line), invoice status, payment method. Registers show 500 rows on screen; totals and CSV cover every row.

**Payment arrangements** (`app/services/billing_plan_service.py`, tables `billing_payment_plans`, `billing_plan_instalments`, `billing_plan_invoices`): an admin agrees with a family to pay covered invoices (or an amount) in instalments — equal from a first date + count + frequency, or explicit dates/amounts that must add up exactly (Decimal; remainder on the last). One ACTIVE per learner. **An arrangement never changes its invoices**: progress is derived — live allocations to the covered invoices made since it was agreed (payment not removed/reversed) plus credit notes on them since then, capped at the total, filling instalments oldest first. Statuses ACTIVE → COMPLETED (paid, or every covered invoice settled) / BROKEN (an instalment unpaid `tenant.settings.billing.payment_plans.broken_after_days` days after its date, default 7, Settings > Billing) / CANCELLED (admin, with a reason); `mark_plans` runs in `billing_overdue` and at the start of every reminders run, incl. the `/billing` safety net (idempotent). While ACTIVE, covered invoices get no invoice reminders; each instalment gets the same reminder steps instead (`billing_reminder_log.instalment_id`, outbox kind `instalment_reminder`, Fee messages `instalment_reminder` / `instalment_overdue`, WhatsApp via the approved `announcement` template). BROKEN/CANCELLED falls back to invoice reminders. **Family notices** (`app/services/payment_plan_notices.py`): agreed (on `create_plan`: in-app `PAYMENT_PLAN_AGREED`, email with every instalment's date + amount via Fee message `payment_plan_agreed`), cancelled (`cancel_plan` from ACTIVE; Fee message `payment_plan_cancelled`) and broken (`mark_plans` ACTIVE→BROKEN, as the system; Fee message `payment_plan_broken`) — in-app `PAYMENT_PLAN_ENDED`, outbox kinds `payment_plan_agreed` / `payment_plan_ended` ("invoices" preference, email opt-out, WhatsApp gate, WhatsApp via `announcement`), linking to `/billing/statement?child_id=` (notification `reference_type="fee_statement"`). Written in the same transaction as the status change (row lock = once; outbox dedupe one per arrangement × agreed/ended × channel × parent; a queue failure is logged in a savepoint, never blocks). Re-checked before sending: agreed dropped if cancelled first; ended dropped if the status moved on (broken then paid in full). Cancelling an already-BROKEN arrangement sends nothing new. Staff notes and cancel reasons never appear. Screens: learner fees page card (set up / preview / cancel), invoice page "covered", fees overview count → `/billing/payment-arrangements`, parent statement card + PDF. API `/api/v1/billing/payment-plans…`, `/students/{id}/payment-plans…`, `/payment-plan-settings` (admin writes; parents read own children; teachers 403).

**Financial audit** (`app/services/finance_audit.py`) — every money write records ONE audit row through `finance_audit.record()` (the existing `audit_events` table via `AuditService.log_event`): action (`billing.fee_items.*`, `billing.fee_categories.*`, `billing.fee_arrangements.*`, `billing.fee_adjustments.*`, `billing.invoices.{create,generate,update,send,cancel,delete,mark_overdue}`, `billing.payments.{record,delete,reverse,match}`, `billing.credit_notes.issue`, `billing.refunds.record`, `billing.payment_plans.{create,cancel,status}`, `billing.settings.{general,schedule,reminders,allocation,payment_plans,fee_messages}`, `accounting.{accounts,banks,vendors,transactions}.{create,update,delete}`), resource, and `details` = `{summary (school words), before, after (changed fields only; money as "1500.00" strings, dates ISO), items[] (per-invoice changes for runs / matches), student_id, student_name, system}`. Written in a savepoint after the change; a failed audit write is logged and never blocks or rolls back the money operation. Rules: one row per request — the `AuditMiddleware` skips its generic row when the request's service wrote a finance row (contextvar marker; a failed request or failed audit write still gets the generic row); a write nested in a bigger one is covered by the outer row (credit applied while sending runs inside `finance_audit.part_of_bigger_change()`; the automatic postings of payments, reversals and refunds to the books write no row of their own); jobs and automatic runs are attributed to the system (`finance_audit.as_system()` / `system=True`, `user_role="SYSTEM"`, shown as "System (automatic)") even when invoices are created in an admin's name. Settings saves always record, even unchanged. Reads (GET) are never audited. `/settings/audit` (school admin; teachers redirected, API 403) shows each finance row's summary, learner and a folded "Show what changed" Before / After table with school-language field and value labels (`finance_audit.page_words()`), plus area filters (Payments, Invoices, Fees / discounts / bursaries, Credit notes, Refunds, Payment arrangements, Fee settings, Accounts). Tests: `tests/test_services/test_finance_audit.py`, `tests/test_api/test_finance_audit_api.py`.

**Payment integrity** — `record_payment` / `delete_payment` lock the invoice row (`get_invoice(lock=True)`, FOR UPDATE) before checking the balance and recompute amount_paid / balance / status from the live payment rows (`_recompute_invoice_totals`), so concurrent payments can't overpay or drift. `PaymentCreate.idempotency_key` (the invoice page and the Accounting income modal send a `ClassUp.uuid()` per form) makes a retry return the original payment ("Payment already recorded."; same key with a different invoice/amount → 409). A reference number already on a live payment of the school → 409. Invoice numbers come from `_allocate_invoice_numbers` (counter upsert; GREATEST() with the highest existing number, so imported numbers are never reissued).

**One balance function** (`billing_service`): `_ledger_source` is the single rule set for what a balance counts (charges: live, not cancelled, for parents not drafts; payments: live, for parents only those on invoices they can see, so payments on draft/cancelled invoices are left out for parents). `_balances_for` sums it in one SQL statement and backs `get_student_balance`, `get_children_balances` and `get_family_balance` (per child + family `total_to_pay` / `net_balance` / `total_in_credit`, summed in the service); statements list the same rows, so a statement's closing balance always equals the balance. Never compute a balance anywhere else (portal, WhatsApp and PDFs read these). A payment on a DRAFT keeps it a draft (`send_invoice` settles the status); deleting a payment never revives a CANCELLED invoice. Families read "X in credit", never a minus sign. Scenario matrix F1–F14: `tests/test_services/test_billing_scenarios.py` (WhatsApp = portal = PDF).

## Accounting

In-house single-entry bookkeeping for schools — eliminates the need for a separate package like Sage. One transaction row = one money movement. Gated by `tenant.settings.features.accounting`.

**Defaults seeded on tenant create**: chart of accounts (7 income + 13 expense + 1 asset + 2 liability), one default Operating Account bank. The Tuition Fees account (code `4000`) and Fee refunds (`4950`) are `is_system=True` — protected from delete/deactivate; 4000 is the default target for billing payments, 4950 for refunds.

**Concepts**:
- **Chart of accounts** — buckets for income (4xxx), expenses (5xxx), assets (1xxx), liabilities (2xxx). Admins add custom categories.
- **Bank accounts** — physical school bank accounts. Live balance = opening_balance + INCOME + transfers in − EXPENSE − transfers out (up to as_of date).
- **Vendors** — suppliers (optional on expense entry).
- **Transactions** — INCOME, EXPENSE, or TRANSFER. Each row references one account + one bank.

**Auto-link from Billing**: `accounting_service.sync_billing_payment()` (called by `link_billing_payment()` and after every match, reversal or credit note change) posts fee money per fee category: each allocation is spread over the invoice's lines by amount, each line to the fee's `income_account_id`, else its fee category's account, else 4000 Tuition Fees; the unmatched part goes to 4000; a reversed payment targets nothing. It compares that target with the payment's live rows (INCOME adds, EXPENSE takes away) and writes only the difference as new rows (`billing_event` PAYMENT / MATCH / REVERSAL), so one payment can have several rows, history is never edited, and repeating it writes nothing. Refunds post one EXPENSE row to system account **4950 Fee refunds** (INCOME type = contra-income; seeded for new tenants, added by migration `20261206_000201`), unique on `billing_refund_id`. P&L treats EXPENSE rows on income accounts as negative income; Expenses by Category leaves them out. Fee accounts reconcile: INCOME − EXPENSE = payments (live, not reversed) − refunds. Auto-linked rows can't be edited or deleted directly (change the payment or refund).

**Reports**:
- **Profit & Loss** — income & expense aggregates by account + totals + net, for a date range.
- **Expenses by Category** — sum + count per expense account, sorted desc, with percentage shares.
- **Cash Position** — live balance per bank as of a date, with grand total.
- **Dashboard summary** — this-month income/expense/net + cash total + per-bank balances.

UI: `/accounting` (admin only when feature enabled). Sub-nav: Dashboard, Expenses, Income, Vendors, Banks, Chart of Accounts, Reports. Print-friendly CSS on Reports page.

## Events

School events with per-parent RSVP. Staff create events with a scope (SCHOOL / CLASS / STUDENT), the audience is resolved from the scope, and each parent in that audience gets email + WhatsApp invitations with tap-to-respond controls.

**Types**: `PARENT_MEETING`, `PARENT_TEACHER_CONFERENCE`, `ASSEMBLY`, `OUTING`, `SPORTS`, `OTHER`.

**Audience resolution** (in `event_service.resolve_audience`):
- SCHOOL → every opted-in parent in the tenant.
- CLASS → parents of students in `class_id`.
- STUDENT → parents of `student_id`.

**Notification chain (per parent, best-effort each channel)**:
- Email with a `.ics` attachment (`event_service.build_ics`) — RFC 5545 compliant, stable UID = `classup-event-{id}@classup.co.za` so updating an event replaces the calendar entry instead of duplicating. Method REQUEST on create/update, CANCEL on soft-cancel; SEQUENCE bumps with `updated_at`.
- Email carries a signed RSVP URL: `/events/{id}/rsvp?u=<user_id>&r=<YES|NO|MAYBE>&sig=<HMAC>`. The HMAC of `(event_id, user_id, response)` with `app_secret_key` is the authorisation — the endpoint bypasses auth for signed-link RSVPs (see `AuthMiddleware` exempt list).
- WhatsApp: `event_invited` template if opted-in.

**Reminders** — arq periodic worker checks every 15 minutes for events starting in the next 24h (`reminder_24h_sent_at` NULL) and next 1h (`reminder_1h_sent_at` NULL). Fires WhatsApp `event_reminder` + updates the sent-at column so it fires exactly once per window.

**RSVP** — one row per (event, user) in `event_rsvps`, upserted so the latest response wins. Recording an RSVP fires the `event_rsvp_confirmed` template (WhatsApp) so the parent has a receipt.

**UI**:
- Staff at `/events` — list (upcoming / all tabs) + Create Event modal + per-event detail with RSVP roll-up.
- Parent at `/events` — the same list filtered to events they're invited to, with inline YES/MAYBE/NO buttons that call `POST /api/v1/events/{id}/rsvp`.
- Cancelling an event soft-cancels (sets `cancelled_at`), fires the CANCEL calendar update to every parent, and shows the event with `line-through` styling in the list.

## WhatsApp Integration

Meta Cloud API. Config lives in `system_settings.whatsapp_config` (managed via `/admin/whatsapp-settings`) — env vars (`WHATSAPP_*`, incl. `WHATSAPP_APP_SECRET`) are fallback only; `access_token`, `app_secret`, `verify_token` are encrypted at rest. Outbound via httpx POST to `graph.facebook.com`. Inbound webhook is persisted to `whatsapp_inbound_messages`, deduped by `meta_message_id`, and dispatched to the bot.

**Webhook signature (fail closed)** — every `POST /api/v1/whatsapp/webhook` must carry `X-Hub-Signature-256: sha256=<HMAC-SHA256(raw body, Meta app secret)>`. Missing header, bad signature, or no app secret configured → 403 before anything is parsed or stored. The Meta app secret never falls back to `APP_SECRET_KEY`. The verify token is shown masked (last 4 chars) in the super-admin API; saving the masked value back keeps the real one. Tests sign their payloads (see `tests/test_api/test_whatsapp_security.py`).

**Meta-approved templates (11)**:
- Utility: `attendance_alert`, `welcome`, `report_ready`, `event_invited`, `event_rsvp_confirmed`, `invoice_sent`, `payment_received`, `invoice_overdue`
- Marketing (Meta forced the reclassification on these — auto-opt-in via `users.whatsapp_opted_in` covers us): `announcement`, `event_reminder`, `parent_signup`
- `parent_signup` replaced the old `parent_invite` — Meta locks a deleted template name for 30 days, so a rename was required. The code moves out of the body into a dynamic URL button so the template reads as pure copy.

**Outbound flow** — `WhatsAppService.send_template_message` accepts `parameters` (body vars), `button_url_variables` (dynamic URL button suffixes, one per button), and `header_document_media_id` (for a doc-header template — upload via `upload_media()` first). Media sends: `send_document_from_bytes` / `send_image_from_bytes` are the one-call helpers.

**Parent notification gate** — every parent-facing WhatsApp send goes through `parent_notifier._can_notify_whatsapp(db, user)`. Requires (all of): user active + `whatsapp_phone` set + `whatsapp_opted_in=True`, tenant `settings.features.whatsapp_enabled`, tenant active and not soft-deleted, subscription passing the `SubscriptionMiddleware` rule (TRIALING with trial_end >= today, ACTIVE, or PAST_DUE within grace — `subscription_service.tenant_access_block_reason`), plan `features.whatsapp_enabled`, service configured. Any missing piece is a silent skip — logged at INFO with the specific reason (user id, never the phone) so operators can grep. Sends never raise; a failure logs and returns False.

**Subscription gate for the bot** — the inbound bot applies the same tenant + subscription rule: an inactive / soft-deleted tenant or a SUSPENDED / CANCELLED / expired-trial / past-grace subscription resolves to mode OFF (no reply). STOP / START still work.

**Queued inbound (F-13)** — the webhook verifies the signature, drops messages whose `metadata.phone_number_id` isn't the configured one (logged masked), stores + COMMITS the row (dedupe on the unique index — a Meta retry, even mid-processing, is dropped), calls `enqueue("whatsapp_inbound", inbound_id=…)` and returns 200 (503 if a row couldn't be stored, so Meta retries). The job takes a per-sender Redis lock `wa:lock:<digits>` (330 s TTL; in-process lock without Redis; a job that waits 90 s is re-queued with a 5 s delay, max 5 times), then answers every unanswered message from that number up to its own, oldest first, claiming each row (`processed_at`) before answering — at most once. Run the Railway worker for this; without Redis (or when it is down) `enqueue` runs the job in the web process, so the bot still works, just inside the web workers. Sends retry connection errors / 429 / 5xx with backoff (3 attempts, `WhatsAppService.SEND_RETRY_DELAYS`), never other 4xx, and never `ReadTimeout` / `WriteTimeout` / `RemoteProtocolError` (Meta may already have the message — no duplicates); a document/image that fails after another part was accepted gets one correction text (`outbound.corrections.legacy_correction_reply`); `auto_replied` is only true when Meta returned a message id, otherwise `auto_reply_error` and the outbound row's `error` hold `WhatsAppService.last_send_error`. Every log line of one answer carries the inbound id as `request_id`, and `ai_tool_calls.whatsapp_message_id` is set.

**Orchestrator pipeline (`WA_PIPELINE_V2`, default off; design `docs/whatsapp-ai-orchestrator-design.md` rev 3, runbook `docs/wa-orchestrator-operations.md`)** — code in `app/services/wa_bot/`. Off = the legacy path above, unchanged. On:
- **Gateway**: stores the row with `provider_ts` and `NOTIFY wa_work` in the same transaction; no enqueue. Delivery receipts (`statuses`) for our business number go to `whatsapp_delivery_events` (503 if they can't be stored).
- **Inbound** (`claims.py`, `inbound_dispatcher.py`, worker): head-of-line claim per sender (oldest unfinished by `(provider_ts, created_at, id)`, `pg_advisory_xact_lock`, no other live PROCESSING row), `claim_id` + `claim_version` fence, 60 s lease, 15 s heartbeat, 90 s turn deadline, 120 s task timeout. Failures → RETRY_WAIT (30 s, 120 s ±20 %) → DEAD after 3 attempts (or INTERNAL twice) with a `job_dead_letters` row and one apology while the window is open. Backlog: older chit-chat superseded within 1 h (SKIPPED); older than 6 h → no reply.
- **Turn** (`pipeline.run_turn` → `Plan`, never sends): shared steps (`inbound_steps`, `guards`) → `TurnContext` (frozen; children from live links, handles `c1`…) → `router` → flows / MENU (`engines/menu`) / AI (`engines/ai` + `ai_adapter` + `llm/*`, `anthropic==0.42.0`, breaker 5 failures/60 s → 120 s MENU) → `composer`. 14 capabilities (`capabilities/*`) call the portal services under `without_bypass` + `tenant_scope` and return typed facts; the AI must end with a `respond` tool call referencing fact ids / cards / deliverables, otherwise rejected → regenerated once → deterministic cards.
- **Plan commit** (`claims.commit_plan`, one fenced transaction): parts PENDING + turn row (`whatsapp_bot_turns`) + effects (STOP/START, LINK redeem/redact) + conversation update (`whatsapp_conversations`, optimistic version; conflict → re-run in 2 s) + inbound DONE + `NOTIFY wa_send`. AI history is cached in Redis only after the commit and rebuilt from the logs when missing.
- **Outbound** (`outbound/dispatcher.py`): per-recipient head-of-line part claims (45 s text / 120 s media lease), send-time re-checks (window, 6 h staleness, opt-in, verified, school + subscription), media rendered from a recipe at send time (re-authorised), attempt row committed before one `send_once` call with `biz_opaque_callback_data` = attempt id. Ambiguous (timeout after write, 5xx, no wamid) → UNKNOWN → settled by a receipt within 120 s, else at most one retry (≤ 2 copies) or FAILED/UNCERTAIN. 429/throughput → retry ≥ Retry-After or 6 s; 131047 → EXPIRED. Delivery status derived from all receipts (read > delivered > failed after 60 s settle > sent). A failed document/image after an accepted text → one correction (`correction:<part id>`, max 2 per inbound). Never sent outside the 24 h window (no template for bot answers).
- **Redis down**: nothing lost or blocked; rate limit falls back to a Postgres count, AI caps fail closed to MENU, arq restarted by the supervisor.
- **Prerequisite**: a running `classup-worker` with the same commit and flag (production has none yet — keep the flag off there). Rollout and rollback: `docs/deploy-checklist.md`.

**Sender identity (F-04 / F-05, `whatsapp_identity.py`)** — users are matched on EXACT digits (`users.whatsapp_phone_digits`), across schools, verified first then oldest — no suffix or ZA/ZW prefix-swap matching (that loose match survives only for the onboarding prompt, which reveals nothing). One verified PARENT → served. Several verified PARENT accounts (same parent at two schools) → WhatsApp list "Which school?" (`school:<user_id>` rows, school names); the pick is remembered 24 h in Redis `wa:school:<digits>` (in-process fallback) and opens that school's main menu; "switch school" shows the picker again. Only unverified parents (one or several) → the unverified path (connect prompt). Only staff → "This number is for parents. Please use the ClassUp app." (`handle_inbound_message` also refuses any non-PARENT user). STOP / START apply to EVERY account on the number, whatever its role or verification. Migration `20261201_000003` rewrote existing `whatsapp_phone` values to E.164 where unambiguous (a local `0…` number only when the school has `settings.country`; ambiguous ones are logged masked and left).

**Logging** — log lines carry a masked phone (`***1234`, `whatsapp_service.mask_phone`) or the user id, never a full number or email.

**Inbound bot modes** — resolved by `resolve_bot_mode(tenant, plan)`:
- **MENU** (default) — `whatsapp_menu_bot.py` state machine with interactive buttons + lists, backed by 6 read-only tool functions (attendance, reports, balance, invoices, events, children).
- **AI** (opt-in per tenant + plan feature `whatsapp_ai_enabled`) — `whatsapp_ai_bot.py` runs a Claude tool-use loop against the same tools, session cached in Redis with 24h TTL. Falls back to MENU if `ai_config` isn't set.
- **STOP / START** replies are handled first: STOP flips `whatsapp_opted_in=False`, START flips it back on. They fire only when the WHOLE message (trimmed, case-insensitive, punctuation stripped) is a keyword or fixed phrase (`stop`, `unsubscribe`, `opt out`, `staak`, `start`, `opt in`, …) — "When does school start?" or "cancel my lunch order" do nothing.
- **AI cost caps fail closed** — per-user and per-tenant daily caps (tenant default 2000/day) plus a platform-wide daily budget (F-14: `global_daily_message_cap` 20000 AI-answered messages, `global_daily_model_call_cap` 100000 Claude calls — checked before every loop iteration — and `global_daily_token_cap` 50M input+output tokens; `ai_config` row, else env `AI_GLOBAL_DAILY_MESSAGE_CAP` / `AI_GLOBAL_DAILY_MODEL_CALL_CAP` / `AI_GLOBAL_DAILY_TOKEN_CAP`) are Redis counters; over any cap, or if Redis is unavailable, the AI bot drops to MENU instead of running uncapped. The Anthropic client runs with `max_retries=1`. Inbound rate limits (30/min) are keyed on the phone's digits and on the matched user id.

**Number verification (F-02, `whatsapp_verification.py`)** — a phone number alone proves nothing (recycled SIMs, typos). The parent proves possession from Profile → WhatsApp → Connect: `POST /api/v1/profile/whatsapp/code` (E.164) issues a 6-digit code (15 min, single use, hashed at rest, max 5 per user per hour, burned after 5 wrong guesses, a new code retires the old one) and the page shows a `https://wa.me/<business number>?text=LINK%20CLASSUP%20<code>` button (business number = `whatsapp_config.display_phone_number`, learned from Meta's webhook metadata or set at `/admin/whatsapp-settings`; text-only when unknown). The webhook handles a whole-message `LINK CLASSUP <code>` (any case/spacing) before anything else: the code must come from exactly the number entered → sets `whatsapp_phone`, `whatsapp_verified_at`, `whatsapp_opted_in=True`, consent (PARENT_VERIFIED + `CONSENT_VERSION`) and replies "✅ WhatsApp connected to your ClassUp account."; any failure gets the neutral "That code didn't work — get a new one in the ClassUp app." The page polls `GET /api/v1/profile/whatsapp`; Disconnect = opt out + clear verification.
- **Step-up gate** — `whatsapp_bot.handle_inbound_message` serves menu/AI data, PDFs, photos and Contact the school only when `is_verified_for(user, from_phone)`: verified, from that exact number, within 12 months. Otherwise: "To keep your children's information safe, connect this number in the ClassUp app first: Profile → WhatsApp → Connect." STOP / START work for everyone. Staff replies (`contact_service.deliver_whatsapp`) go full-text only to a verified parent; unverified get the link-only `school_reply` template.
- **Not gated**: outbound notification templates (attendance, invoices, events…) still go to admin-entered opted-in numbers via `parent_notifier._can_notify_whatsapp`.
- **Clearing** — any change of `whatsapp_phone` (admin parent edit, enrolment capture, users API, the user's own profile) clears `whatsapp_verified_at`; admin-entered numbers record consent_source=ADMIN_ENTERED and admins can't mark a number verified. Meta `system` messages `user_changed_number` / `customer_changed_number` / `customer_identity_changed` clear verification and the opt-in for every user on the old number (logged with `mask_phone`). System messages never reach the bot.
- **UI** — Profile WhatsApp card for parents (Connected ✓ since … / Not connected / Needs reconnecting), a dismissible "Connect WhatsApp" card on the parent dashboard (localStorage) when the school has WhatsApp and the parent isn't verified, and a read-only verified / not verified badge on the admin parent list + detail.

**Onboarding for unknown-but-recognized numbers** — an inbound from a phone that matches `users.phone` (but no user's `whatsapp_phone`) gets a one-time (24h Redis dedupe) neutral text with log-in instructions: sign in at classup.co.za → Profile → WhatsApp → Connect, then send the code from this number. The bot never binds the number or opts anyone in itself, and the greeting does not include the account holder's name. The inbound row is still recorded against that user for the admin view.

**Contact the school on WhatsApp** (`app/services/whatsapp_contact_flow.py`) — main-menu row "✉️ Contact the school" (parents, when `contact_school.enabled` and `features.whatsapp_contact_school`): pick child (skipped with one; "Whole family" row) → topic list → "Type your message… Send *cancel* to stop" → the next text / photo (caption = same message) / PDF is captured (media downloaded server-side via `WhatsAppService.download_media`, sniffed, stored to R2 as a FileEntity) → preview with **Send / Edit / Cancel** → `contact_service.start_thread(source=WHATSAPP)` → acknowledgement ("✅ Sent to … Ref C-1042. We usually reply within 1 school day. For emergencies please call …"). State lives 30 min in Redis `wa:contact:{user_id}` (in-process fallback). The flow runs before MENU / AI dispatch; typed "cancel" inside the flow only leaves it (it is otherwise a STOP phrase). AI mode has a `contact_school(child_id, topic, message)` tool that only drafts and shows the same Send / Edit / Cancel buttons — the AI never sends. **Staff replies → WhatsApp**: through `_can_notify_whatsapp(event="messages")`; when the parent's last inbound WhatsApp (from their current number, `whatsapp_inbound_messages`) is under 24 h old the full reply goes out free-form ("*Tess Lions (class teacher)* about Leo: …" + a **Reply** button `reply:<thread_id>`, staff attachments as native media); older, or `replies_as_link_only`, sends the `school_reply` Utility template (`{{1}}` school, `{{2}}` child, URL button suffix = thread id). Template not approved → the send fails, logged; in-app + email still happen. Tapping Reply puts the bot in `thread_reply` for 30 min so the next message is appended to that thread. Every send is in `whatsapp_outbound_messages`.

**School fees on WhatsApp (school finance phase 8, `app/services/parent_fee_answers.py`)** — read-only answers for the sender's own linked children at the resolved school (multi-school: the picked school only), in the school's currency format and plain school words: **Next payment due** (learner, amount, due date, invoice or arrangement instalment, overdue flag, account credit; a late instalment is shown as overdue and the next one from today is still given), **Payment arrangement** (agreed, paid so far, next instalment, status in words: on track / an instalment is late / completed / cancelled), **Receipts** (recent payments; a reversed payment reads "reversed, no receipt"; tapping a row sends the receipt PDF as native WhatsApp media — never a ClassUp link). MENU: main-menu section "School fees" (Balance, Next payment due, Payment arrangement, Receipts; ids `menu:next_due`, `menu:arrangement`, `menu:receipts`, rows `receipt:<child>:<payment>`). Legacy AI tools `get_child_next_payment`, `get_child_payment_arrangement`, `get_child_receipts`, `send_child_receipt_pdf`. v2 pipeline capabilities `next_payment`, `payment_arrangement`, `receipts` (READ) and `receipt_pdf` (DELIVERABLE, recipe re-checks the parent ↔ child link and the payment at send time); AI tools `get_next_payment`, `get_payment_arrangement`, `get_receipts`, `prepare_receipt_pdf`. No new Meta templates (in-session replies). Tests: `tests/test_services/test_wa_parent_fees.py`.

**Media in the bot** — the AI bot can attach PDFs (invoice, report card via WeasyPrint) and images (photos) as native WhatsApp media, uploaded via Meta's Media API so no public URLs leak.

**Testing / send-test** — Super admin `/admin/whatsapp-settings` has a live inbound feed (last 20 messages) plus a per-template test-send that lets an admin fire a real template to their own number.

## WebSocket Real-Time

FastAPI WebSocket + Redis Pub/Sub (multi-instance). ConnectionManager keyed by `{tenant_id}:{user_id}`. Events: `notification`, `attendance_update`, `message_received`, `unread_count`. Client reconnects with exponential backoff (max 5 attempts).

## Onboarding Wizard (5 Steps)

Shown on first SCHOOL_ADMIN login if `tenant.onboarding_completed == false`:
1. School info (name, address, timezone, logo, colors)
2. Education type + feature toggles
3. Create classes (min 1)
4. Invite teachers (optional)
5. Summary + quick links → sets `onboarding_completed = true`

Data saved per step (not just at end).

## Bulk CSV Import

Types: STUDENTS (required: first_name, last_name), TEACHERS (required: first_name, last_name, email). Flow: upload CSV → preview + column mapping UI → background task processes rows → WebSocket notifies on completion. Non-transactional: successful rows commit, failed rows logged with `{row, field, value, message}`.

## i18n

Languages: en (default), af (Afrikaans). JSON translation files at `translations/{lang}/messages.json`. Detection priority: user.language → Accept-Language header → tenant default → app default. Jinja2 `t()` global function with dot-notation keys. Tenant terminology overrides via `tenant.settings.terminology`.

## Webhooks

Events: student.created/updated/deleted, attendance.marked/bulk, report.created/finalized, message.sent, teacher.added, parent.registered, class.created, import.completed, invoice.sent, payment.recorded, event.created/cancelled, event.rsvp_received, announcement.published. HMAC-signed delivery (`X-ClassUp-Signature: sha256=...`). Retry: 3 attempts, exponential backoff (1m, 5m, 30m).

## Background Tasks (arq)

Declared in one place: `app/jobs.py` (registry, `@scheduled` / `@background` decorators, `for_each_tenant`, `enqueue`) and `app/job_definitions.py` (the jobs). `app/worker.py` builds the arq worker from the registry, so adding a job needs no worker change.

- **Scheduled (UTC)**: `year_end` 02:00 daily, `event_reminders` every 15 min, `billing_overdue` 04:00 daily (schools with the billing feature only; marks overdue only), `billing_reminders` hourly at :05 (billing schools; acts once the school's local clock reaches its reminder send hour; one `billing_reminder_log` row per invoice × step × channel, email / WhatsApp via the notification outbox), `billing_recurring` hourly at :05 (billing schools with Settings → Billing → "Send invoices automatically" on; acts once a month at the school's chosen day + local hour, then picks up learners added later that month; run record in `settings.billing.schedule_last_run`; `app/services/billing_schedule.py`), `term_opening_reminders` hourly at :20 ("School opens tomorrow" to every parent once the school's clock reaches 16:00 on the day before a term starts after the holidays; once per term via `settings.school_year.opening_reminder_for` + row lock; in-app `TERM_OPENING` (pushes) + `announcement` outbox email / WhatsApp; `app/services/school_opening_reminders.py`), `notifications_archive` 03:30 daily (sets `archived_at` on rows older than 12 months; never deletes), `notification_outbox_sweep` every minute (parent email / WhatsApp that is due), `whatsapp_retention` 03:15 daily (deletes inbound + outbound WhatsApp log rows, send attempts, delivery events and bot turns older than `WHATSAPP_RETENTION_DAYS`, default 180, min 7; unmatched delivery events after 7 days; conversation rows idle 30 days; platform-wide, idempotent; `ai_tool_calls` kept), `knowledge_lifecycle` 01:45 daily (schools with `whatsapp_ai_enabled`: publishes approved knowledge versions on their start date, marks published versions REVIEW_OVERDUE / SOURCE_DELETED and notifies the admins; was `knowledge_staleness`), `knowledge_ingest_sweep` every 10 min (re-queues stuck uploads ≤ 3 times then STUCK, indexes unindexed versions, deletes old chunk generations), `wa_health_check` every 5 min (only with `WA_PIPELINE_V2`: evaluates the WhatsApp health thresholds and emails platform super admins, at most once an hour per alert; state in `system_settings.wa_health_alerts`; page `/admin/whatsapp-health`). Queued: `knowledge_ingest(version_id, tenant_id)`, `knowledge_reindex(version_id, tenant_id)`.
- **Queued**: `whatsapp_inbound(inbound_id)` — answers one stored inbound WhatsApp message (legacy path; with `WA_PIPELINE_V2` it only wakes the dispatcher). `whatsapp_inbound_requeue(inbound_id)` — puts a DEAD inbound back to RECEIVED (the dead-letter row of a DEAD message names it; "Re-run" on `/admin/jobs`).
- **WhatsApp dispatchers (`WA_PIPELINE_V2`)** — not arq jobs. `startup.py worker` then execs `python -m app.worker_runtime`: a supervisor running the inbound dispatcher, the outbound dispatcher and arq (built from `WorkerSettings`) in one process. arq exits on Redis loss → restarted with backoff (5 s doubling to 60 s, ±20 %) while the dispatchers keep running; a dispatcher that dies exits the process (1). SIGTERM drains (design §12.4): both dispatchers stop claiming and LISTEN (both on dedicated asyncpg connections outside the pool), in-flight turns / sends get `DRAIN_GRACE_S` = 25 s, the rest is cancelled and recovered by leases, then arq stops and the process exits 0. Log lines inside a turn / send carry `inbound_id`, `claim_id`, `tenant_id`, `route` / `part_id`, `attempt_id` (also Sentry tags), and each committed turn logs one `wa_turn` line (ids, codes, counts, timings; no text, amounts, names or full phones). It refuses to start if the database is not at the code's alembic head (the web migrates first). Flag off: plain arq, as before. `WA_DISPATCH_IN_WEB=true` (dev/tests only, refused with `APP_ENV=production`) runs both dispatchers as web lifespan tasks.
- Jobs run school by school via `for_each_tenant` (tenant context set, own transaction); a failing school is logged and the rest still run. Every job must be idempotent — the page-load safety nets (admin dashboard year end, `/events` reminders, `/billing` overdue) still run the same work.
- `await enqueue(name, **kwargs)` queues a `@background` job for the worker, or runs it in-process when Redis is missing or down.
- Retries: `@background(name, max_attempts=3, retry_delays=(10, 60))` (defaults) — a raise or timeout retries with backoff (arq `Retry` on the worker, a short loop in-process). After the last attempt the job lands in `job_dead_letters` (name, kwargs, tenant, error, attempts); per-school scheduled failures and crashed cron ticks too (auto-closed when a later run succeeds). Super admins re-run or dismiss at `/admin/jobs` (`/api/v1/admin/jobs/dead-letters`); scheduled re-runs go through the `scheduled_rerun` job, limited to that school.
- By hand: `python -m app.jobs list`, `python -m app.jobs run <name>`.
- Railway: a separate worker service (`classup-worker`) from this repo. Both app services are declared in `.railway/railway.ts` (Railway Infrastructure as Code, partial "app"; config-as-code files are no longer read) and applied with `railway config plan` / `apply` — worker: start `python scripts/startup.py worker`, restart Always, no healthcheck, no migrations. Databases are deliberately not in the file and the web service's `DATABASE_URL`, `REDIS_URL`, `APP_ENV`, `APP_*` and `JWT_SECRET_KEY` variables (the config checks refuse to start without them). Worker config: max_jobs=10, job_timeout=300s; worker processes (argv `arq`, `WORKER_MODE=true` or `CLASSUP_PROCESS=worker`) get the 5-minute statement timeout.
- Alerting: every cron tick logs `Cron tick: <job> started` / `finished in Ns (N school(s) reported, M failed)` (heartbeat). `for_each_tenant` ends with `report_job_failures`: any "failed" school logs at ERROR on `app.jobs.summary` with the job name and count, and goes to Sentry when configured.

## Error Handling

Exception hierarchy: ClassUpException(400) → NotFoundException(404), ForbiddenException(403), UnauthorizedException(401), ConflictException(409), ValidationException(422). Global handler returns JSON for `/api/*` requests, HTML error pages otherwise.

## Testing

pytest + pytest-asyncio + httpx AsyncClient. Fixtures: db_session (test DB), client, auth_client (with JWT). Cover: auth, CRUD, permissions, tenant isolation, bulk ops, file upload, WebSocket, webhooks.

## Deployment (Railway)

Services: classup-web (Uvicorn, 2 workers), classup-worker (arq), PostgreSQL, Redis. Dockerfile: multi-stage — `css` (Tailwind), `deps` (venv from `requirements.txt` only, gcc/libpq-dev stay here), runtime python:3.12-slim + libmagic1 + WeasyPrint libs (no compiler). `.dockerignore` keeps tests/, docs/, xlsx and seed scripts out. `scripts/startup.py` takes a Postgres advisory lock, runs `alembic upgrade head`, and **exits 1 if it fails** (uvicorn never starts on a half-migrated schema); the super admin is created with `--password-from-env` (password never in argv). `startup.py worker` (or `WORKER_MODE=true`) starts arq instead, without migrations. Health: `/health` = liveness (no I/O, no env name); `/health/ready` = Postgres `SELECT 1` + Redis `PING` (when configured), 2s timeout each, 200/503 — Railway's `healthcheckPath`. Every response carries `X-Request-ID` (inbound kept if well-formed); every log line carries `request_id`, `tenant_id`, `user_id` (`app/observability.py`). Sentry only when `SENTRY_DSN` is set (cookies, auth headers, bodies, emails, phones scrubbed; `tenant_id` tag). Env var list + connection budget: `docs/deploy-checklist.md`.

**CI** (`.github/workflows/ci.yml`): Python 3.12 + Postgres 16 + Redis 7; `ruff check --select E9,F63,F7,F82` (wider style backlog not gated; baseline in `pyproject.toml`), `alembic upgrade head`, readiness check, `pytest -m "not e2e"`, `pip-audit` (report-only), gitleaks (`.gitleaks.toml`). Runtime deps are all pinned in `requirements.txt`; dev/test tools in `requirements-dev.txt` (not in the image).

## Code Style

- Python: PEP 8, type hints, async for DB ops. Every service method calls `get_tenant_id()` first.
- Every API endpoint uses `@require_role()`. Every template extends `base.html`.
- HTML: Semantic elements, aria attributes. CSS: Tailwind only. JS: ES2022+, const/let, no jQuery.
- Naming: snake_case (Python/SQL), camelCase (JS), kebab-case (CSS/URLs).

## SaaS Subscriptions

The platform runs as a monetised SaaS. Every tenant has a `TenantSubscription` on one of the `subscription_plans` (STARTER / GROWTH / SCALE — configurable per market). The `SubscriptionMiddleware` gates every non-exempt request: a status of `TRIALING` (and `trial_end >= today`), `ACTIVE`, or `PAST_DUE` (still within grace) passes; everything else is redirected to `/subscription`.

**Feature gates** — plans carry a `features` JSONB dict (`whatsapp_enabled`, `whatsapp_ai_enabled`, `billing`, `accounting`, `timetable_management`, etc.). The `require_feature("<key>")` dependency (`app/utils/permissions.py`) enforces per-endpoint: raises `FeatureLockedException` (402 JSON for APIs, redirect to `/subscription?locked=<key>` for web).

**Payment providers** — `gateway_service` abstracts Paystack and PayNow. Each has its own credentials table entry; the checkout flow is `POST /api/v1/subscriptions/initialize-payment` → returns a hosted-checkout URL → parent completes on provider → webhook (`/api/v1/paystack/webhook`, `/api/v1/yoco/webhook`, `/api/v1/paynow/webhook`) verifies the signature + updates the subscription. **The Paystack webhook fails closed**: with no `PAYSTACK_WEBHOOK_SECRET`/`PAYSTACK_SECRET_KEY` every event gets 403; a malformed `metadata.tenant_id` is 400. Every credit is deduped through `payment_events` (sequential and concurrent retries change nothing and return 200), the invoice/subscription rows are locked FOR UPDATE, and the paid amount + currency must match — the platform invoice (Yoco/Paynow metadata, or the PENDING invoice initialised with that Paystack reference) or, for a Paystack charge with no initialised invoice, one monthly/annual cycle of the tenant's plan (`compute_cycle_amount`). A mismatch is logged, stored as REJECTED and credits nothing. Paynow result posts carry no timestamp, so there is no replay window — replays are absorbed by the dedupe row + PAID state.

**Jurisdiction** — `jurisdiction_service` maps tenant country → currency + timezone + tax rules + preferred payment provider. Set via super admin at `/admin/tenants/{id}`.

**Billing frequency** — subscriptions carry `billing_frequency` (MONTHLY | ANNUAL). Plans expose `price_monthly` and `price_annually`; the parent picks at checkout.

## Deep-link handling (WhatsApp / email URLs)

Every URL we drop into a WhatsApp template button or email hyperlink must survive an unauthenticated tap: the browser opens the URL cold, the user isn't logged in, and they need to land back on the intended page after login. The `_require_auth` helper in each `app/web/*` module preserves `?next=<url>` on the login redirect; the login POST handler honours it. **Any new deep-linkable route must go through `_require_auth`** (not raw `RedirectResponse(url="/login")`) so the `next=` survives.

## Build Order

1. **Foundation**: Scaffolding, config, DB setup, base models, Alembic, health check
2. **Auth + Tenancy**: User/Tenant models, JWT, auth API, middleware, login/register pages, permissions
3. **Core Entities**: Student/Class CRUD + pages, teacher-class/parent-student joins, base layout, dashboards
4. **Attendance**: Model, API (single + bulk), pages, statistics
5. **Messaging**: Message model + recipients + attachments, API, inbox/thread/compose pages
6. **Files**: FileEntity, R2 service, upload API, photo gallery, document pages
7. **Reports**: Templates + reports models, template CRUD, dynamic form, finalization + notifications
8. **Communication**: Email service (dual provider), email templates, notifications, WebSocket, WhatsApp
9. **Advanced**: Invitations, onboarding wizard, CSV import, i18n, webhooks
10. **Events**: school_events + event_rsvps, ICS-attached email, WhatsApp templates, arq reminder worker
11. **Accounting**: chart of accounts, banks, vendors, transactions, P&L / cash-position reports, billing auto-link
12. **SaaS**: subscription_plans + tenant_subscriptions, subscription middleware, Paystack + PayNow, jurisdiction service
13. **WhatsApp Bot**: menu-mode state machine, AI-mode Claude tool-use loop, media (PDF/image), parent_notifier gate
14. **Polish**: Error pages, empty states, loading states, mobile audit, worker setup, seed data, deployment

## Recent architecture changes (since 2026-03-09)

Kept as a running log — most-recent first.

- **School calendar for parents** (no migration) — `app/services/school_year_view.py` (pure `build_view` + `summarise`, `load_view`) says where the school year is: term (school days left, next break) or school holidays (when the next term opens, countdown), a public holiday / half term today, and the year at a glance. Dates: the country calendar (`calendar_service`), the school's own `academic_terms` only for years it lacks; days off only from the country calendar. Parent dashboard card (`components/_school_year_card.html`: on top in holidays, under Today in term) with the selected child's next fee payment from `parent_fee_answers.next_payment` (billing feature only); page `/school-calendar` (sidebar → School); API `GET /api/v1/school-calendar` (all tenant roles). "School opens tomorrow" reminder: job `term_opening_reminders` (see Background Tasks). Tests: `tests/test_services/test_school_opening_reminders.py`, `tests/test_services/test_school_year_view.py`, `tests/test_api/test_school_calendar.py`.
- **Push parity** (owner rule 2026-12-10: whatever goes by WhatsApp or email also goes as a push) — `app/services/push_dispatch.py` hooks the ORM: every committed `Notification` row (except `ATTENDANCE_MARKED`) is queued as the `push_notifications` job, which sends it to the user's app phones (Android: Firebase HTTP v1, `fcm_service.py`, `FCM_SERVICE_ACCOUNT_JSON`; iPhone: APNs direct over HTTP/2, `apns_service.py`, `APNS_KEY_P8` / `APNS_KEY_ID` / `APNS_TEAM_ID` / `APNS_TOPIC`, BadDeviceToken retried once on the sandbox host for Xcode builds; tokens in `app_push_tokens` with `provider` FCM|APNS, registered by `native.js` via `POST /api/v1/push/app-token`) and browsers (Web Push). Tap → `/notifications/{id}/open`. So **any new WhatsApp/email send must also write an in-app notification**; `email_service.notify_admins` does this itself, and fee/instalment reminder steps always include IN_APP. Exceptions: password reset, invitations/sign-up links, welcome, MFA.

- **Android/iOS app sessions (POC, `MOBILE_APP_ENABLED`, default off)** — Capacitor shell in `mobile/` loads the normal site. `app_installations` (platform-wide, P-256 public key) + `device_sessions` (tenant-scoped, RLS; id = `sid` claim). Login / MFA / refresh / switch-school with `X-ClassUp-Installation/-Timestamp/-Nonce/-Signature` headers bind to a device session, return tokens in the body and set no cookies; an `iid` refresh token is refused without that installation's signature. The web view gets only an HttpOnly access cookie + `cu_app=1` via a 30 s single-use code (`POST /api/v1/auth/app-session/code` → `/exchange`, same Origin + `X-ClassUp-App: 1`); AuthMiddleware sends expired `cu_app` page loads to `/app/renew`. Logout and "My devices" (`/api/v1/app/sessions`) revoke the `sid`. Signing format: `app/services/mobile_session_service.py`.

- **Assistant + financial audit (school finance phase 8, no migration)** — parents ask WhatsApp (menu, AI, v2 pipeline) for next payment due, their payment arrangement and receipts (receipt PDF as native media); every financial write leaves one audit row with before / after (`app/services/finance_audit.py`), jobs as "System (automatic)", middleware generic row skipped when a finance row was written; `/settings/audit` shows the changes in school words. See Billing → Financial audit and WhatsApp → School fees on WhatsApp.
- **Payment arrangement notices** — families are told when an arrangement is agreed (with every instalment date and amount), cancelled or broken: in-app + email (school-editable Fee messages `payment_plan_agreed` / `payment_plan_cancelled` / `payment_plan_broken`) + WhatsApp `announcement`; once per event per parent per channel; never the staff notes or cancel reason. No migration. See Billing → Payment arrangements.
- **Payment arrangements (school finance phase 6)** — instalment plans per learner that never touch invoices; progress derived from allocations/credit notes since agreed; reminders switch from covered invoices to instalments while ACTIVE, fall back when BROKEN/CANCELLED. Migration `20261206_000301` (RLS on the three new tables; `billing_reminder_log.invoice_id` nullable + `instalment_id`). See Billing.
- **WhatsApp AI answer modes + citation rule (P1)** (`app/services/wa_bot/composer.py`, design §10.5–10.7) — the composer derives an answer mode per AI turn (DATA / KNOWLEDGE / MIXED / CONVERSATIONAL / NO_ANSWER) and enforces it: data framing ≤ 240 chars outside placeholders with a strict status-implication check ("all sorted", "op datum") and the card of every referenced result; knowledge summary ≤ 600 with the app-rendered excerpt (original language, labelled when cross-language) + citation of every hit used, appended when the model leaves them out; the top two hits of different documents within 10 % of the top score are both shown; prose after an empty knowledge search is rejected for the fixed KNOWLEDGE_NOT_FOUND text. Violations → one regeneration → deterministic fallback. Turns record `answer_mode` and only the citations shown; `wa_turn` carries `answer_mode`; prompt `wa-v2.3`. Switch `WA_ANSWER_MODES` (default true; false = previous rules). Offline evaluation: `python scripts/eval_wa_answers.py` over `tests/fixtures/wa_golden/{en,af}.json` (fake LLM by default; `--llm anthropic` for a real model; see `docs/wa-orchestrator-testing.md` §6b).
- **Knowledge formats (K2)** (`app/services/knowledge_text.py`, `knowledge_ingest.py`, `knowledge_service.validate_upload_format`) — the school knowledge library takes Word (.docx) as well as PDF: sniffed by content (zip + Word main part + python-magic; a renamed `.pdf`/`.docx` is refused), same 10 MB / SHA-256 duplicate / Afrikaans-only-in-ZA rules. `python-docx==1.2.0` (+ `lxml==6.0.4`) reads body paragraphs and tables in order (headers/footers ignored); `Title`/`Heading 1–3` start sections, tables become `cell · cell · cell` rows, no page numbers so citations use the section heading. PDFs: pages with < 40 chars and an image are probable scans — left out, listed in `extraction_report.low_text_pages` and shown on the version page; only-scans → `NO_TEXT`. Table columns in PDFs are recovered with pypdf layout mode; chunks never cut a table row. Rollback switch `KNOWLEDGE_DOCX_ENABLED` (default on). OCR stays out (decision D-3). Design §9.3, operations §11.1.

- **Knowledge library UI** (Settings → School knowledge, SCHOOL_ADMIN + `whatsapp_ai_enabled`) — `app/web/knowledge.py` pages: library `/settings/knowledge` (friendly status badges, flags, state/language/"needs attention" filters, empty state, parent-question search preview), `/upload` (PDF, "new version of…", client checks, duplicate error inline), `/new` (typed document), `/approvals` (second-approver / self-approval toggles), version review `/versions/{id}` (sections with page ranges + warning chips, inline section edit, state-aware action bar, approval-rule explanation, extraction summary, history, activity log, 3 s polling while processing that swaps the page body without a reload); `/settings/knowledge/{document_id}` redirects to the version that needs work. Labels live in `app/web/knowledge_labels.py` (no internal codes on screen; en + af). JS: `app/static/js/knowledge.js`. New read endpoints: `GET /api/v1/knowledge/versions/{id}/similar` ("similar published content", §10.7: each section's top keyword-retriever matches among the school's live chunks of *other* documents) and `GET /api/v1/knowledge/documents/{id}/events` (activity log); service `approval_check` / `similar_published`.
- **Knowledge K1: document model + asynchronous ingestion** (2026-12-05, migration `20261205_000101`) — `knowledge_documents` / `_document_versions` / `_sections` / `_chunks` / `_events` (RLS, composite FKs) replace `knowledge_articles` (backfilled, left unused, dropped later; no dual-write — no school used it yet). PDF upload → `knowledge_ingest` job (sections, 600–1,200-char chunks, report, warnings incl. "instructions to an AI") → review → approve (self-approval recorded, countersign, `allow_self_approval`) → publish (pointer swap + supersede; future dates by `knowledge_lifecycle`). Retrieval behind `wa_bot/retrieval` (`Retriever` port, `KeywordRetriever` over eligible chunks; eval unchanged vs articles). `CITATION` fact; `whatsapp_bot_turns.citations` + `answer_mode`. API is now `/api/v1/knowledge/documents…` and `/versions…`. Runbook: `docs/wa-orchestrator-operations.md` §11.
- **Billing single source + `family_balance`** (WhatsApp orchestrator P0) — `billing_service._balances_for` (one SQL statement over `_ledger_source`) is the only balance computation; statements, portal, WhatsApp (`fee_balance`, `payment_history`, new `family_balance` capability / AI tool `get_family_balance` / MENU "All children" row on the balance picker with ≥ 2 children) and the PDF statement agree, pinned by the F1–F14 scenario tests. WhatsApp balance cards and facts say "in credit" (af "in krediet") and "No fees have been billed yet" instead of 0.00. Open owner decision: parents don't see payments on cancelled invoices (staff do), see design doc 10.8.

- **Languages by jurisdiction** (owner ruling 2026-12-04) — Afrikaans only for schools whose country is South Africa; every other country is English only for now. Source: `CountryProfile.languages` in `jurisdiction_service` (`ZA` = en+af, others en), helpers `tenant_languages(db, tenant)` and `restrict_language(lang, allowed)`. Applied to knowledge articles (authoring/import/approval refused, search and serving English only), the WhatsApp bot reply language (new pipeline `TurnContext.languages` + legacy AI prompt), and the language dropdowns/saves (profile, school settings, parent detail; a posted `af` is stored as `en`). Knowledge PDF import now proposes one draft per page.

- **WhatsApp orchestrator P0 operations** (2026-12-04, design rev 4 §12.4–12.5, §13.1, §13.3) — configurable capacity (`WA_TURN_CONCURRENCY` 8 / `WA_SEND_CONCURRENCY` 10; worker pool 20 + 10), graceful SIGTERM drain in `app/worker_runtime.py`, outbound dispatcher as a continuous claim loop with a separate maintenance loop and LISTEN on a dedicated asyncpg connection, correlation log fields + Sentry tags + one `wa_turn` line per turn, super-admin `/admin/whatsapp-health` page and the `wa_health_check` alert job (emails platform super admins, once an hour per alert). Load test result and the remaining capacity gap: design §12.5.
- **WhatsApp AI orchestrator** (2026-12-03, behind `WA_PIPELINE_V2`, off by default) — Postgres work queue with fenced head-of-line claims, plan-then-deliver (turns commit parts; an outbound dispatcher sends with attempt rows, `biz_opaque_callback_data` correlation and delivery receipts), worker supervisor (`app/worker_runtime.py`), 14 shared capabilities with typed facts and a `respond`-tool composer, durable `whatsapp_conversations`, and school knowledge articles. Migrations `20261203_000101`–`000104` (new tables `whatsapp_bot_turns`, `whatsapp_outbound_attempts`, `whatsapp_delivery_events`, `whatsapp_conversations`, `knowledge_articles`). Design rev 3 (as built): `docs/whatsapp-ai-orchestrator-design.md`; runbook `docs/wa-orchestrator-operations.md`; tests `docs/wa-orchestrator-testing.md`. Production needs a `classup-worker` before the flag goes on.

- **Offline-first attendance + notification outbox** (2026-12-02) — see Attendance above. New tables `attendance_events`, `notification_outbox` (RLS); `attendance_records` gains event links + `last_event_at`. Register no longer reloads on save; alerts are no longer sent inside the save request; re-saving no longer re-alerts parents; in-app texts name the real day. Staff attendance is not part of ClassUp yet.

- **Tenant RLS + no financial cascades (F-08, F-20)** — migration `20261202_000101` adds RLS policies (off until the `classup_app` role + `DB_RLS_ENFORCE` switch, see Multi-Tenancy); `20261202_000102` makes billing FKs NO ACTION and the student purge refuses billed students.

- **Input hardening (audit F-12/F-19/F-25/F-28)** — outbound requests to user-supplied URLs (webhooks) go through `app/utils/url_safety.py`: DNS-resolved, private/reserved/metadata/IPv4-mapped addresses refused at save and again at send, connection pinned to the vetted IP, no redirects, receiver bodies never stored or returned. Request bodies capped while streaming (413); CSV/xlsx imports have size and row caps. `page_size`/`limit` max 100 (422). Enforcing CSP with per-request nonce + `data-on*` handlers; violations are logged from `/csp-report`. Photo-share emails link to `/photos` (login + `?next=`) instead of embedding 7-day presigned URLs; `/api/v1/files/{id}/url` expiry max 1h.
- **Payment integrity (audit F-02/F-03/F-06/F-07, migration `20261201_000001`)** — Paystack webhook fails closed without a secret and validates `metadata.tenant_id`; subscription payments from Paystack/Yoco/Paynow deduped via the new `payment_events` table + row locks + amount/currency checks; fee payments lock the invoice, recompute from payment rows, accept an `idempotency_key`, and refuse a duplicate reference (409); deleting a payment also removes its auto-linked income; invoice numbers come from `billing_invoice_counters`. The migration renamed existing duplicate live references to `<ref> [dup-N]` (oldest kept) and blank references to NULL. Tests: `tests/test_api/test_payment_integrity.py`.
- **Auth hardening (audit F-04/F-09/F-10/F-22/F-24)** — web login now enforces 2FA through the same `auth_service.login()` path as the API (MFA step page `/login/mfa`); school chooser uses a signed pre-auth token instead of re-rendering the password; `users.token_version` (`tv` claim) revokes tokens on password change/reset, deactivation, role change, delete and "Sign out everywhere" (profile page); access tokens 60 min with rotated refresh cookie + silent refresh in AuthMiddleware; refresh reuse revokes all sessions; single-use reset links; `iss`/`aud` claims; Redis-backed rate limits with in-memory fallback + per-account lockout (10 fails / 15 min → 15 min lock); `FORWARDED_ALLOW_IPS` + rightmost-hop rate-limit key; WebSocket tickets; forgot-password handles one email at several schools; trial-signup email escaped; users/imports APIs return real HTTP status codes without exception text. Migration `20261201_000002`.
- **WhatsApp queue + exact sender matching** (2026-12-01, migration `20261201_000003`, audit F-05/F-13/F-14/F-15, assessment F-04/F-08/F-16) — the webhook only verifies, checks the destination `phone_number_id`, stores + commits and queues `whatsapp_inbound`; the worker answers under a per-sender lock (in order, at most once). Exact-digit sender matching via the generated `users.whatsapp_phone_digits` column (existing numbers normalised to E.164 where unambiguous), parent-only bot with a neutral staff reply, "Which school?" picker for one parent at several schools, STOP / START on every matched account. Send retries for transient failures and accurate `auto_replied` / errors. Platform-wide AI budget (messages, model calls, tokens) + SDK `max_retries=1`. `whatsapp_retention` job (180 days) and WhatsApp logs purged on tenant hard-delete. The bot replies fastest with the Railway worker running; without Redis it still works inline in the web process.
- **Ops hardening (audit F-11/16/17/18/20/21/26)** — fail-safe config (deployed instances refuse weak/missing/equal secrets and an unset `APP_ENV` on Railway; debug, docs and SQL echo never on when deployed); request-ID middleware + `request_id`/`tenant_id`/`user_id` on every log line (`LOG_FORMAT=json` option); optional Sentry with PII scrubbing; `/health/ready` readiness (DB + Redis) as Railway's healthcheck, `/health` no longer shows the env; startup migrations under a Postgres advisory lock that abort the boot on failure, super-admin password via env not argv; asyncpg server-side `statement_timeout`/`lock_timeout`/`idle_in_transaction_session_timeout`, pool 10+5 per process with pre-ping/recycle/timeout; cron heartbeat lines + ERROR summary of failed schools; GitHub Actions CI; all runtime deps pinned, dev tools split to `requirements-dev.txt`; multi-stage Dockerfile without the compiler in the runtime image. Env var list: `docs/deploy-checklist.md`.

- **WhatsApp number verification** (2026-11-30, migration `20261130_000001`, security finding F-02) — `users.whatsapp_verified_at` + consent columns, `whatsapp_link_codes`, `app/services/whatsapp_verification.py`, `/api/v1/profile/whatsapp` (status / code / disconnect), Profile WhatsApp card, parent dashboard prompt, admin read-only badge. Parents prove their number by sending `LINK CLASSUP <code>`; the bot's data replies, PDFs, photos, Contact the school and full-text staff replies need a verification under 12 months old from that exact number. Number changes (admin, enrolment, profile, Meta `user_changed_number`) clear it. E.164 validator on the admin parent edit (F-03 part). Legacy rule in the migration: users who messaged the bot from exactly their saved number in the last 90 days start verified (source LEGACY); everyone else must connect. See WhatsApp → Number verification.
- **Parent multi-day absence reports** (2026-11-30, P-ATT-03, migration `20261130_000002`) — `absence_reports` table + `attendance_records.absence_report_id/parent_reason`; `absence_service` (school days from the calendar, 15-day cap, 5-school-day lookback, overlap 409, lazy register overlay with Excused pre-selected, withdraw until registered, teacher/office notifications + parent receipt); register save fixes the stale "Reported by parent" badge (`source=SCHOOL` unless Excused is kept); N-05 teacher notes are staff-only everywhere (page, PDF, API, WhatsApp bot, parent emails) and the field reads "Staff note (not shown to parents)"; N-12 tenant-local today (`app/utils/tenant_dates.py`) for the absence flow, the register and the parent dashboard. `/messages/compose` accepts `?topic=` to pre-select a contact topic. No end-of-day materialisation job: under Q-A1 writing Excused rows without the teacher would be the decision the owner reserved for the teacher, so unregistered reported days stay "Reported" on the parent's side.
- **Report card trends across terms (P-ACAD-05)** — card maths moved from Jinja into `app/services/report_summary.py` (pure, heavily unit-tested; parity test against the old template maths on every finalised card in the DB). Parent `/reports` gets a Progress card (latest term %, change vs last term from the 2nd card, Chart.js line from the 3rd) and the parent report card a "vs last term" line + per-subject arrows. Finalising now snapshots subject totals into `report_data._academic_snapshot` (Q-T3). `report_terms.term_label_info` reads all calendar years in one query (`calendar_service.get_calendars`). Rules: see Core Modules → Reports.

- **Contact the school** (2026-11-28, migration `20261128_000002`) — `messages.source/topic/is_urgent/reference` + `SCHOOL_CONTACT` type; `contact_service` (routing by topic, office team, rate limits, safeguarding, office hours, references, fan-out, reply delivery with the 24 h window / `school_reply` template / link-only setting); web compose "School office" option + topic chips + attachment, staff "School contact" inbox tab with WhatsApp badge / status / urgent-first, thread labels + attachments, Settings → Messaging; WhatsApp MENU flow + AI `contact_school` draft tool + Reply button; dashboard tile "Message the teacher" / "Message the school". Overrides P-DASH-06 Q-M5: class teachers DO see non-fee threads about their own pupils.
- **WhatsApp security quick wins** (assessment 2026-11-27) — webhook requires a valid `X-Hub-Signature-256` (fails closed, no `APP_SECRET_KEY` fallback; set the Meta app secret at `/admin/whatsapp-settings` or `WHATSAPP_APP_SECRET`); whole-message STOP/START; bot + notifier honour tenant active state and the subscription rule; soft-deleted photos never sent by the bot; phones/emails out of logs; masked verify token; AI caps fail closed without Redis. `/unsubscribe` now needs a signed `?u=<user_id>&sig=<hmac>` link (`app.utils.security.build_unsubscribe_url`); old `?email=` links show a neutral "link expired, sign in" page.
- **Year end v2** (`app/services/year_end_service.py`) — the per-student outcome grid and teacher suggestions are gone. A run moves each class to the matching class one grade up (top grade leaves). Per-tenant settings in `tenant.settings.year_end` = `{students: auto|manual, class_teachers: stay|move_with_class, subject_teachers: stay|move_with_class (HIGH_SCHOOL/K12/COMBINED only; old saved "manual" reads as "stay"), stage_transition: auto_enrol|enrol_fresh, auto_from}`; defaults are students manual, teachers stay with their class (admins can always reassign teachers by hand), enrol_fresh. Auto runs come from the `year_end` job in `app/job_definitions.py` (plus a safety net on the admin dashboard load); runs are idempotent per `to_year`, one transaction per tenant. Each run stores `year_rollovers.report` (moves + problems) and is undoable for 14 days; open problems show as a dashboard card. Class changes by hand carry a reason (`ClassChangeReason`) so enrolment history records REPEATED / PROMOTED / MOVED correctly; bulk move at `POST /api/v1/students/bulk-move` (class page).
- **Prebuilt Tailwind (speed plan WP4)** — `python scripts/build_css.py` downloads the pinned Tailwind v3.4.17 standalone binary (SHA-256 checked, into gitignored `.tailwind/`) and builds `app/static/css/tailwind.css` (gitignored) from `tailwind.config.js` (content: templates, static JS, `app/**/*.py`). The Dockerfile runs the same script in a `css` build stage. `asset_url()` adds `?v=<sha256[:12]>`; only those URLs are served `Cache-Control: public, max-age=31536000, immutable`. `TAILWIND_MODE=cdn` — or a missing build, with a warning — falls back to the CDN. Class names must appear in full in source (no `bg-${color}-100`).

- **Parent capture at student enrollment** (`StudentCreate.parents[]` + inline UI section in `students/create.html`) — admins now attach parent details (name, email, phone, primary flag, "send WhatsApp signup link" checkbox) as part of Add Student. Existing parents get linked + notified "new child added"; new parents get invited (email + optional WhatsApp signup nudge). Per-parent failures never roll back the student — response returns `{student, parent_results}`.
- **Parent-notifier gate** — every parent-facing WhatsApp goes through `parent_notifier._can_notify_whatsapp` with 6 conditions; each fail path logs at INFO with the specific reason so operators can grep.
- **`parent_signup` template** — replaces `parent_invite` (Meta locked the deleted name for 30 days). Body is pure copy, invitation code moved to a dynamic URL button. Category is Marketing (Meta forced it — the auto-opt-in gate covers us).
- **Events module** — full end-to-end: create, audience resolution by scope, ICS calendar invites, signed one-tap RSVP URLs, T-24h and T-1h WhatsApp reminders via an arq worker.
- **Orphan cleanup** — student deletes and parent-unlinks now cascade to soft-delete parents whose only child at this tenant has left; pending invitations for departing students get marked EXPIRED.
- **11 Meta-approved templates** — the full transactional set (attendance, welcome, reports, invoices trio, events trio, announcement, parent_signup) with proper spacing, dynamic URL buttons where appropriate, and per-template category assignments.
- **Deep-link auth preservation** — `billing._require_auth` preserves `?next=` on login redirects so WhatsApp URL buttons land the parent on the target page after login. Same pattern still needed across other web modules (see task #124).
- **Mobile-friendliness first pass** — reports create/edit tables scroll edge-to-edge, sticky Save bar clears the mobile bottom nav, attendance floating Save button repositioned, timetable list stops clipping, accounting report tables wrapped for scroll.
