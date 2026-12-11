# School calendar → academic lifecycle and automation engine

Status: **approved 2026-12-11 — phases A–E built** (owner decisions in §10).
Branch: `mobile-poc`.

The goal: a school sets up its year once (terms, holidays, exam weeks,
deadlines), says what should happen around those dates ("14 days before
term ends, bill next term"; "3 days before term starts, remind parents"),
and ClassUp does it — once, on time, visibly, and through the same finance
and messaging rules as everything else.

---

## 1. What exists today

### 1.1 Calendar facts — two term stores, no shared model

| Store | Where | Holds | Who edits |
|---|---|---|---|
| Country calendar | `system_settings` row `calendar:<CC>:<YYYY>` (`calendar_service.py`) | terms (1–6), public holidays, school holidays, half-terms | super admin, `/admin/school-calendars` |
| School terms | `tenant.settings.academic_terms` (`academic_terms.py`) | terms only (id `t1-2026`, number 1–4, year, label, start, end); no overlap check | school admin, `/settings/academic/terms` |
| School events | `school_events` table | meetings, outings, sports (timezone, RSVP, reminders) | admins, teachers |
| Exams | `exams.academic_year` + `term` int; papers have `scheduled_at` | no "exam period" entity | admins |

There is no school-level store for holidays, exam weeks, registration
periods or fee deadlines.

**Which term store wins is inconsistent:**

- Parent calendar (`school_year_view.load_view`), absence reports and
  report-card labels use the country calendar, and fall back to the
  school's terms only for a *year* the country calendar lacks.
- Billing (`billing_service._billing_period` → `calendar_service.get_term_for_date`)
  uses **only** the country calendar.
- Year end (`year_end_service.year_start`) uses **only** the school's
  terms (else 1 January), and uses `date.today()`, not the school's date.

So a school that types its own term dates can see one term on the parent
calendar and be billed against another. This has to be fixed before
anything is triggered from "the term" (§10, decision 2).

"Current term" / "next term" are computed on demand
(`school_year_view.build_view`), in the school's timezone
(`tenant_dates.tenant_today`). That part is good and is kept.

### 1.2 Things that already fire on dates

| Behaviour | Trigger | Duplicate guard | Catch-up after downtime |
|---|---|---|---|
| "School opens tomorrow" (`school_opening_reminders.py`) | hourly; day before a term that follows a holiday, ≥ 16:00 local | row lock + settings marker + outbox dedupe key | same evening only |
| Year end (`year_end_service.run_due_year_ends`) | daily 02:00 UTC + admin dashboard safety net | tenant row lock, rollover record per year | yes (date ≤ today) |
| Automatic invoicing (`billing_schedule.py`) | hourly; school's day of month + hour; TERMLY fees billed in a term's first month | advisory lock + `schedule_last_run` + unique (learner, fee, period key) | yes, within the month |
| Payment reminders (`billing_reminder_service.py`) | hourly; steps relative to invoice due date | `billing_reminder_log` unique (invoice, step, channel) | before-due steps ≤ 2 days late |
| Event reminders (`event_service`) | every 15 min, 24 h / 1 h before | `reminder_*_sent_at` set after the loop | **none — a long outage skips them** |

Each one is a hand-built "date → action" engine with its own lock, marker
and catch-up rule. None can be configured beyond a few settings, none shows
what it is going to do, and nothing at all fires on term *end*, holidays,
exam periods or deadlines.

### 1.3 Infrastructure worth reusing

- **Jobs** (`app/jobs.py`): `@scheduled`, `for_each_tenant` (tenant context,
  per-school transaction, failures isolated), `@background` with retries,
  `job_dead_letters` + `/admin/jobs` re-run. Cron ticks are *not*
  replayed after downtime — durability has to come from data, not cron.
- **Notification outbox** (`notification_outbox_service`): durable,
  deduped (`UNIQUE(tenant_id, dedupe_key)`), claim / retry / DEAD, email +
  WhatsApp with every preference and consent gate. In-app `Notification`
  rows push to phones automatically (`push_dispatch`).
- **Announcements** (`announcement_service.create_announcement`): in-app
  for everyone, email + WhatsApp for URGENT / EMERGENCY or when the school
  opts in. No draft or scheduled-publication state.
- **Invoicing** (`billing_service.generate_invoices`): the right thing to
  call. Fee rules, pro rata, discounts, arrangements, advisory lock,
  duplicate guard per (learner, fee, period key `T<n>-<year>`), credit
  applied on send, outbox notices, one finance-audit row. Works for a
  future term already.
- **Finance audit** (`finance_audit.record`, `as_system()`), general
  audit (`AuditService.log_event`, table `audit_logs`), RLS
  (`enable_tenant_rls`, `tests/test_rls.py`), `require_role`,
  `require_feature`.
- Proven idempotency patterns: claim row with a unique key inside a
  savepoint (`payment_events`, `billing_reminder_log`), uuid5 of
  (tenant, date) (`school_opening_reminders`).

### 1.4 What is not there

- **Campuses / school groups: none.** Every tenant is one school; the
  only trace is a terminology label. `users.person_id` links one person
  across schools — it is not a grouping of schools. (§10, decision 1.)
- **No domain-event mechanism.** No bus, no subscriptions; webhook
  `dispatch_event` exists but nothing calls it.
- **No fine-grained permissions**: four roles only. There is no finance
  role.
- **No statement sending**: statements are pages and PDFs; nothing emails
  them, individually or in bulk.
- **Announcements can't be drafted or scheduled.**

### 1.5 Assessment

| Keep | Fix | Build |
|---|---|---|
| Country calendar for national dates; school terms in settings | One resolver for "the school's calendar" used by billing, year end, parent view, reminders | School calendar items (holidays, exam weeks, deadlines, registration) |
| `school_year_view` (school-local, pure, tested) | Year end on school-local date | Durable scheduler with visible, recoverable runs |
| `generate_invoices` + its duplicate guard | Event reminders lost after an outage (move onto the engine later) | Action catalogue + school automations + templates |
| Outbox, in-app + push, announcement fan-out | Deleted draft invoices still block re-billing a period (`_billed_periods` ignores deletion) | Admin UI: milestones, automations, activity |
| Jobs, dead letters, RLS, audit | | Statement emails (later phase) |

Risk of extending in place: the engine touches money. Everything it does
must go through the existing service functions (no direct writes), and the
term-source fix (§10.2) changes what billing sees for schools with their own
terms.

---

## 2. Target architecture

Three separate concepts, as the brief asks:

```
 Calendar FACTS                 Lifecycle EVENTS                 ACTIONS
 (dates the school keeps)       (derived, stable identity)       (what ClassUp does)

 country calendar ─┐            term.started   term:2027:1       billing.invoice_term
 school terms ─────┼─ resolver ─ term.ended     term:2027:1   ─►  comms.announce
 calendar items ───┘   (one)    holiday.started holiday:<id>      staff.notify
                                period.started  item:<id>         academics.outstanding_marks
                                deadline.due    item:<id>         billing.balance_notice
                                year.started    year:2027         …registry, extensible

                     Automation = trigger (event + offset + local time)
                                + conditions + scope/audience + action + params

                     Automation run = one durable row per
                     (automation, occurrence) — UNIQUE — planned, claimed,
                     executed, retried, recorded.
```

### 2.1 One calendar resolver

`app/services/academic_calendar.py` (new), pure core + one loader:

```python
@dataclass(frozen=True)
class Milestone:
    key: str          # stable identity, e.g. "term:2027:1", "item:<uuid>", "year:2027"
    kind: str         # TERM | YEAR | HOLIDAY | EXAM_PERIOD | ASSESSMENT_PERIOD
                      # | REGISTRATION | FEE_DEADLINE | EVENT | CUSTOM
    title: str
    start: date
    end: date
    source: str       # COUNTRY | SCHOOL | ITEM
    scope: dict       # {} = whole school; {"grades": [...], "classes": [...]}

async def load_calendar(db, tenant, years) -> SchoolCalendar   # milestones, terms, days off
```

Precedence (proposed, decision 2): **for each year, the school's own
terms replace the country terms if the school has entered any for that
year**; holidays = country holidays + school items. Billing's
`_billing_period`, year end, absence reports, `school_year_view` and the
engine all call this one resolver. Term identity is `term:<year>:<number>`
whichever store it came from, so editing a date never changes identity.

### 2.2 Lifecycle events

Events are **derived** from facts, not stored as they are typed in. The
taxonomy is `<subject>.<edge>`:

| Event | Anchor | Notes |
|---|---|---|
| `year.started` / `year.ended` | first term start / last term end | school year |
| `term.started` / `term.ended` | term start / end | context: `term`, `next_term`, `previous_term` |
| `holiday.started` / `holiday.ended` | holiday or break start / end | country + school items |
| `exam_period.started` / `exam_period.ended` | item dates | school items |
| `assessment_period.started` / `assessment_period.ended` | item dates | |
| `registration.opened` / `registration.closed` | item dates | |
| `fee_deadline.due` | item date | school-entered fee deadline (distinct from invoice due dates, which payment reminders already handle) |
| `event.starting` | `school_events.starts_at` | later phase; would replace the event-reminder windows |

"Ending / starting / approaching" are not separate events: they are
**offsets** on the trigger ("`term.ended`, 14 days before" = "TermEnding,
14 days"). One event type, any lead time, one identity — so a school can
attach "60 days before" and "on the day" to the same milestone without new
event types.

**Occurrence key** = `<event type>@<milestone key>`, e.g.
`term.ended@term:2027:1`. Stable across date edits.

### 2.3 Automations

Table `automations` (school-configured, RLS):

| Field | Meaning |
|---|---|
| `trigger_event` | from §2.2 |
| `offset_days` | −90 … +90 (negative = before) |
| `run_at_local` | time of day in the school's timezone (default 07:00) |
| `milestone_filter` | optional: only term 3, only a named item category |
| `conditions` | list of named, typed checks from the action's allowed set (e.g. `next_term_exists`, `has_outstanding_balance`, `report_cards_not_finalised`) |
| `scope` | whole school / grades / classes (campus later, §10.1) |
| `audience` | parents / teachers / staff / office team / finance admins — per action |
| `action` + `params` | registry key + validated params (Pydantic per action) |
| `status` | DRAFT → ACTIVE ⇄ PAUSED → ARCHIVED |
| `template_key` | set when created from a platform template |
| `created_by`, `updated_by`, timestamps, `deleted_at` | |

Multiple automations per event are allowed. Platform templates are code
(versioned, translated), not rows: "Bill next term", "End-of-term notice",
"Welcome back", "Marks outstanding". Creating from a template copies it into
a school row the school can edit.

### 2.4 Durable scheduling — `automation_runs`

One row per (automation, occurrence): `UNIQUE(automation_id, occurrence_key)`.

```
PLANNED ──due──► RUNNING ──ok──► SUCCEEDED
   │                │ ─retryable──► RETRY_WAIT ──► RUNNING …
   │                │ ─permanent / attempts exhausted──► FAILED  (visible, retry by admin)
   │                └─partial──► PARTIAL (what succeeded is recorded; retry does the rest)
   ├─ milestone moved ──► due_at recomputed (still PLANNED)
   ├─ milestone removed / automation paused or archived ──► CANCELLED
   ├─ condition false at run time ──► SKIPPED (reason)
   └─ past its late limit (downtime) ──► MISSED (visible; "run now" available)
```

- **Planner** (`@scheduled` hourly, `for_each_tenant`): resolves the
  calendar for this and next year, computes each active automation's
  occurrences in the next 120 days, `INSERT … ON CONFLICT DO NOTHING`, and
  re-aims PLANNED rows whose milestone date moved. Completed rows are never
  touched — a moved term never re-runs a succeeded automation; it is noted
  on the run ("term dates changed after this ran").
- **Executor** (`@scheduled` every 5 minutes + `@background` kick after
  manual actions): claims due rows `FOR UPDATE SKIP LOCKED` with a lease
  (attempt counter as fencing token), runs the action in the school's
  tenant scope with no transaction held across external calls, records the
  outcome. Backoff 1 min · 2ⁿ, max 5 attempts → FAILED + `job_dead_letters`
  row (existing `/admin/jobs` page sees it).
- **Downtime**: state is in Postgres, so a run due while the worker was
  down runs on the next tick, unless the action's **late limit** has passed
  (announcements: 2 days; invoicing: until the milestone itself; staff
  notices: 3 days) → MISSED, shown to the admin with "Run now".
- **Idempotency in two layers**: the run row (one per occurrence) and the
  action's own key on every write it makes — the invoice duplicate guard,
  the outbox `dedupe_key = automation_run:<run id>:…`, the announcement
  row carrying `automation_run_id` (unique). A worker that dies after
  sending but before recording re-runs safely.
- **Manual**: admins can *Run now* (a PLANNED/MISSED/FAILED run), *Skip*
  (one occurrence), *Retry*, and *Preview* (who would be affected, what it
  would create — dry run through the same code path with writes off).

### 2.5 Action registry (extensible)

`app/services/automation/actions/*.py`, each registering:

```python
@action("billing.invoice_term", feature="billing", financial=True,
        params=InvoiceTermParams, late_limit="milestone",
        conditions={"next_term_exists", "billing_feature_on"})
async def invoice_term(ctx: RunContext, params) -> ActionResult: ...
```

`RunContext` gives tenant, run id, occurrence (milestone, term, next term),
scope, audience resolver, `dry_run`. `ActionResult` = counts + items +
human summary. New modules add actions and events without touching the
calendar — the extension point the brief asks for.

First actions:

| Action | Calls | Notes |
|---|---|---|
| `billing.invoice_term` | `billing_service.generate_invoices` inside `finance_audit.as_system()` | term = this / next; TERMLY fees for that term (+ optionally MONTHLY for its first month); draft or send; due-date rule; scope = grades/classes → `student_ids`. Duplicate guard and all fee rules apply unchanged. |
| `comms.announce` | `announcement_service.create_announcement` (system author) | text with placeholders `{term}`, `{term_start}`, `{next_term_start}`…; level SCHOOL or per class; severity drives channels as today |
| `staff.notify` | in-app `create_bulk_notifications` + outbox email | audience: admins, office team, finance admins, class teachers of scope |
| `academics.outstanding_marks` | report + exam services (read) → `staff.notify` per teacher | lists unfinalised report cards / missing marks for the term |
| `billing.balance_notice` | billing balances (`_balances_for`) → outbox fee message | parents of learners still owing; uses the school-editable fee message texts |

Later: `billing.send_statements` (needs a statement email kind — new
capability), `attendance.*`, `year_end.*`, re-homing the term-opening and
event reminders as built-in automations.

### 2.6 Domain events beyond the calendar

Kept small now, open later: the registry's trigger types are an enum-like
set; a later "enrolment.withdrawn" or "payment.received" trigger plugs into
the same automations/runs tables with a different occurrence source (row
inserted by the module's service, `ON CONFLICT DO NOTHING`). No bus, no new
infrastructure in this release.

---

## 3. Database changes (one migration, RLS on all)

- `calendar_items` — tenant_id, kind, title, description, start_date,
  end_date, all_day, scope JSONB, category, visible_to_parents, created_by,
  timestamps, deleted_at. Index (tenant_id, start_date).
- `automations` — §2.3. Index (tenant_id, status, trigger_event).
- `automation_runs` — tenant_id, automation_id FK, occurrence_key,
  milestone_key, milestone_snapshot JSONB (dates at planning time), due_at
  (UTC), status, attempts, lease_until, claim_token, started_at,
  finished_at, result JSONB (counts, items ≤ 200, summary), error,
  triggered_by (SYSTEM | user id), late_limit_at. `UNIQUE(automation_id,
  occurrence_key)`; partial index on due PLANNED / RETRY_WAIT rows.
- `announcements.automation_run_id` (nullable, unique) — idempotent
  publication.
- No changes to invoices, outbox or notifications tables.
- `school_events` untouched in this release.

## 4. API (all `/api/v1`, SCHOOL_ADMIN; finance actions also `require_feature("billing")`)

- `GET /calendar?from=&to=` — resolved milestones (all roles; parents see
  items marked visible).
- `GET/POST/PUT/DELETE /calendar/items…`
- `GET /automations`, `POST /automations` (from template or blank),
  `PUT/DELETE /automations/{id}`, `POST /automations/{id}/activate|pause`
- `GET /automations/templates`
- `POST /automations/{id}/preview` — next 3 occurrences + dry-run summary
- `GET /automation-runs?status=&from=` , `POST /automation-runs/{id}/run-now|retry|skip`

Every write audited (`automation.*` actions in `audit_logs`; financial
actions' executions also produce the normal `billing.invoices.generate`
finance row, attributed "System (automatic)").

## 5. Permissions

SCHOOL_ADMIN only for calendar items, automations and runs. Financial
actions need the billing feature. Teachers and parents read the calendar.
There is no finance role today (§10.4).

## 6. User experience

- **Calendar** (`/school-calendar` for staff): year strip with terms and
  breaks, month / agenda views, item categories, "Add date". Selecting a
  milestone opens a side panel: *What happens* — each automation attached
  to it, when it runs ("Mon 17 Mar, 07:00 — 14 days before term ends"),
  who it reaches ("~412 parents"), and the last run's result. Dates and
  automation config stay separate: the panel links, it does not edit.
- **Automations** (`/settings/automations`): list grouped by milestone;
  "New automation" starts from templates (plain-language sentences:
  "*14 days before* the *end of each term*, *create next term's invoices*
  as *drafts*"), with Preview before Activate.
- **Activity** (`/settings/automations/activity`): upcoming, needs
  attention (FAILED / MISSED / PARTIAL), history; run detail shows what was
  created, skipped and why; Retry / Run now / Skip.
- `/settings/academic/terms` stays; it gains the resolver's "which dates
  are in use" explanation.

## 7. Test plan

Pure: resolver precedence, occurrence computation (offsets, local time,
DST-free zones, term spanning years), condition evaluation, state machine.
Integration: planner idempotency (run twice → same rows), date change
re-aims PLANNED and leaves SUCCEEDED, deletion cancels, executor claim race
(two executors, one run), worker death mid-run (lease expiry → retry, no
duplicate invoices / outbox rows), MISSED after late limit, partial
failure + retry completes only the rest. Finance: full scenario from the
brief — two terms, invoicing 14 days before term 1 ends, eligible learners
billed for term 2, already-billed learners skipped, audit row as System,
parents get the configured announcement. Isolation: school A's automation
never touches school B (RLS on), scope limits to grades/classes.
Permissions: teacher / parent 403, billing feature off → finance actions
refused. UI: page tests for calendar, automation editor, activity.

## 8. Phased plan

| Phase | Deliverable | Ships value on its own |
|---|---|---|
| **A. Calendar foundation** | resolver + precedence fix (billing, year end, views); `calendar_items`; staff calendar page with items | consistent dates; schools can enter holidays / exams / deadlines |
| **B. Engine** | `automations`, `automation_runs`, planner, executor, run lifecycle, audit, dead letters; actions `comms.announce`, `staff.notify` | end-of-term / welcome-back notices without code |
| **C. Finance** | `billing.invoice_term`, `billing.balance_notice`; templates; preview | next-term invoicing on the school's timetable |
| **D. Admin UX** | automation editor, milestone panel, activity page | self-service |
| **E. Academics + consolidation** | `academics.outstanding_marks`; re-home term-opening + event reminders; statement emails | fewer bespoke date jobs |

Each phase: migration (if any) + tests green + CLAUDE.md updated + pushed to
staging.

**Progress (2026-12-11)**

- A, B — built: `academic_calendar`, `calendar_items` (+ School dates on
  `/school-calendar`), migration `20261211_000101`, `automation_engine`
  (jobs `automations_plan` hourly :10, `automations_run` every 5 min,
  `automation_run_retry`), actions `comms.announce` / `staff.notify`, API.
- C — built: `billing.invoice_term` (termly fees for this / the next term,
  drafts by default, same period guard as the monthly schedule),
  `billing.balance_notice` (in-app + outbox kind `fee_notice`, own children
  only, dropped at send time when nothing is owed). Deleted drafts now
  release their billing periods (`delete_invoice`; the migration repairs
  older ones).
- D — built: `/settings/automations` (list, ideas, coming-up dates),
  editor with live preview, `/settings/automations/activity` (run now /
  try again / skip).
- E — built: `academics.outstanding_marks` (class teachers + admin list,
  REPORT_CARD cards in the term or up to 6 weeks after), `billing.send_statements`
  (outbox kind `fee_statement`: email with a statement PDF per child drawn at
  send time as the parent sees it), `comms.school_opens` + **built-in
  automations** (the planner creates `school_opens_tomorrow` for every school
  once; archived stays archived) — the `term_opening_reminders` job is gone.
  Event reminders were **not** moved onto `automation_runs`: they belong to a
  school event, not a calendar date, and already have once-only markers. The
  real problem (an outage skipped them) is fixed in `event_service`: a missed
  reminder is sent late while it still makes sense, worded with the real day.

## 9. Risks

- **Money**: only through `generate_invoices`; dry-run preview before
  activation; draft as the default action mode; the existing duplicate
  guard plus the run row. Known gap to close in phase C: a *deleted* draft
  invoice still blocks re-billing its period.
- **Two automatic billing paths** (monthly schedule + term automation):
  the duplicate guard prevents double billing, but the settings page will
  warn when both bill termly fees.
- **Term-source change** (decision 2) changes billing for schools that
  typed their own terms — needs a one-off check of staging schools.
- **Message volume**: announcements follow today's severity → channel
  rules; previews show the audience size.
- **Clock/timezone**: everything planned in school-local time, stored UTC;
  year end moved off `date.today()`.

## 10. Owner decisions (2026-12-11)

1. **Campuses — on hold.** Not part of this work. Campuses / school groups
   will be designed when the platform architecture is redone. Until then
   the engine is single-school; automation `scope` is grades / classes, and
   the `scope` JSON is left open so a `campus` key can be added later
   without a migration. **Note for the architecture refactor:** calendar
   items, automations and automation runs will each need the campus (or
   group) dimension, with group-level templates, campus overrides and
   precedence rules as described in the original brief (§7 there).
2. **Term dates: the school's own terms win.** For any year a school has
   entered its own terms, they replace the country terms everywhere,
   including billing. The country calendar covers the other years.
3. **Scope: all phases A–E.**
4. **Money automations: school admins only** (as for billing today). A
   finance role is a separate change.
