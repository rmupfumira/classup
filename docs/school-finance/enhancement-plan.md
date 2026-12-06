# School fee management: audit, gap analysis and enhancement plan

2026-12-05. Branch `school-finance` (from staging 8fb61ca). Companion: `terminology.md`.

This evolves the existing billing and accounting modules. No second ledger, no parallel invoice or
payment model, no silent edits to history. Every change below names the existing component it
extends.

## 1. What exists today (sources of truth)

| Concept | Source of truth | Where |
|---|---|---|
| Fees a school charges | `billing_fee_items` | `app/models/billing.py:74` |
| What a family owes | `billing_invoices` + `billing_invoice_items`; balances from the shared ledger `_ledger_source` (charges UNION payments) | `billing_service.py:219-274` |
| Money received | `billing_payments` (row-locked, idempotent, unique reference) | `billing_service.py:883-986` |
| The school's books | `accounting_transactions`, single-entry, cash basis. Each fee payment auto-posts one INCOME row to 4000 Tuition Fees | `accounting_service.py:976` |
| Messages to parents | Notification outbox (retries, dedupe, lifecycle) for bulk invoices only; everything else sends directly | `notification_outbox_service.py` |
| Scheduled work | `app/jobs.py` registry; one billing job (`billing_overdue`, 04:00 UTC) | `job_definitions.py:42` |
| School wording | `tenant.settings.terminology` (8 keys), read only by the WhatsApp AI engine | `models/tenant.py:142` |
| Parent finance on WhatsApp | Live capabilities: fee_balance, family_balance, payment_history, invoice_pdf, scoped to own children | `wa_bot/capabilities/billing.py` |

## 2. Capability matrix

| Capability | Status | Existing | Gap | Enhancement |
|---|---|---|---|---|
| Fee configuration | Partially | Amount, MONTHLY/TERMLY/ANNUALLY/ONCE_OFF, scope ALL/CLASS/DAY_SCHOLARS/BOARDERS, term pin | No categories, grade or learner level, effective dates, optional fees, overrides; CLASS scope not enforced; form offers WEEKLY/QUARTERLY that the API rejects | Fee categories; grade-level scope; learner fee assignments (override, exempt, opt-in); effective-from/to; optional flag; explicit precedence |
| Discounts, bursaries, sibling discounts | Not implemented | None (line amounts ≥ 0) | — | Fee adjustments (percentage or fixed; sibling, staff, bursary, scholarship, exemption, early payment) applied as visible negative invoice lines |
| Recurring billing | Not implemented | Frequency is a label only | Every invoice run is manual | Per-school billing schedule + `billing_recurring` job in school timezone, idempotent per learner/fee/period |
| Invoice generation | Partially | Manual batch, safe numbering, term filter | No duplicate guard, never draft, no pro-rata, `class_id` ignored, `is_active` ignored, single-create not tenant-checked | Period key + unique guard; draft-or-send option; mid-term joiner pro-rata; fixes |
| Payment processing | Fully (manual capture) | Locked, idempotent, accounting auto-post, XLSX import | No online fee payment (owner: deferred) | Keep; show "How to pay" (banking details) as the parent's Make Payment |
| Payment allocation | Not implemented | Payment belongs to exactly one invoice; no overpayment | No split, no unmatched payments, no credit | Allocation table; payment may cover several invoices or sit as account credit; oldest-first default policy |
| Credit notes, refunds, reversals | Not implemented | Payment soft-delete, invoice cancel (leaves payments live) | History changes silently, no reason recorded | Credit notes, refunds and payment reversals as their own records with reason + user; cancel of a part-paid invoice moves money to credit |
| Payment plans | Not implemented | — | — | Payment arrangement with instalments over existing invoices; reminders follow instalments |
| Parent account statements | Partially | One ledger for statements + balances, family view, PDF | All-time only; other reports use the stored `balance` | Date range + opening balance; all totals from the ledger |
| Payment reminders | Partially | Overdue only, fixed interval, off by default | No before-due reminders, no pause per family, same-day duplicates, runs on page load, server date, email ignores opt-out | Configurable schedule (e.g. −7, −3, 0, +3, +7, +14, +30 days), channels per step, per-family pause, sent-log with dedupe, through the outbox, school timezone |
| Notification lifecycle | Implemented, not integrated | Outbox with PENDING→SENT/FAILED/DEAD + retries | Only bulk invoices use it | Route all fee messages through it; timeline per invoice |
| Template customisation | Needs improvement | Fixed English email files | — | School-editable email + in-app text with variables (defaults in `terminology.md`); WhatsApp stays Meta-approved |
| Terminology configuration | Implemented, not integrated | 8 keys stored | Web, emails, PDFs ignore it | `term()` helper in Jinja + services; new keys (principal, bursar, school_fees, campus, term) |
| Financial reporting | Partially | Fee summary (all-time), arrears by class, P&L, cash position | No collection rate, no date filters, "90+" bucket starts at 61 days | Principal dashboard, collection rate, expected fee income, outstanding by age (fixed buckets), invoice + payment registers, discounts/bursaries, credit and refunds, filters |
| Accounting integration | Partially | Payments → income (4000), locked, deletion cascades | All fees post to 4000; refunds don't exist | Fee category → income account; refunds post as money out; reversals reverse the posting. Stays cash basis, single-entry (see D3) |
| Audit trail | Needs improvement | URL-level write log, no record ids | No who-changed-what on invoices/payments | Service-level audit events with record id + before/after for every financial write |
| Teacher visibility | Partially | Blocked at API/service | Empty "Financials" tab shown to teachers | Hide; optional three-word status (off by default) |
| Campus | Not implemented | Multi-school = separate tenants | — | Decision D1 |
| AI assistant (finance) | Partially | Parent WhatsApp: balance, history, invoice PDF (live data) | No next-due date, no payment arrangement answer; no staff assistant | Extend parent tools; staff finance questions = decision D2 |
| SMS | Not implemented | No provider | — | Decision D4 |

## 3. Bugs found (fix first, phase 0)

1. `create_invoice` doesn't check the learner/fee belong to the school (cross-tenant reference).
2. CLASS-scoped fees billed to every learner; inactive fees billable; request `class_id` ignored.
3. Arrears "90+ days" bucket starts at 61 days.
4. OVERDUE → PARTIALLY_PAID → OVERDUE flip resends the overdue notice nightly.
5. Overdue check + reminders run on every admin `/billing` load (side effect, races the job); server date, not school timezone.
6. Fee form offers WEEKLY and QUARTERLY; API rejects them.
7. Due-date edit only works on drafts but generated invoices are never drafts.
8. Payments list reads `payment.reference` (field is `reference_number`): Reference column always "—".
9. Single-invoice and overdue emails ignore the parent's email opt-out.
10. Accounting auto-post not in a savepoint (a DB error there can poison the payment transaction).
11. Two lookups missing a tenant filter (`_replayed_payment`, `link_billing_payment` existing-row check).
12. Resending an invoice resets `sent_at`, moving its statement date.
13. Afrikaans "termly" translated as "quarterly".
14. Summary "collected" counts payments on cancelled and draft invoices; four places sum the stored balance instead of the ledger.

## 4. Architecture of the enhancement

Principle: billing stays the record of what is owed and paid; accounting stays the record of money
in and out of the school's banks. New tables only where a concept doesn't exist.

**Extended, not replaced**
- `billing_fee_items`: + `category_id`, `grade_level_id`, `effective_from`, `effective_to`, `is_optional`, `income_account_id` (nullable; else category's account).
- `billing_invoice_items`: + `tenant_id` (closes the RLS gap), `line_type` (FEE / ADJUSTMENT), `period_key`, `adjustment_id`; partial unique (tenant, student via invoice, fee_item_id, period_key) guards duplicates.
- `billing_payments`: `invoice_id` becomes nullable (kept for compatibility = the first invoice it paid); + `reversed_at`, `reversal_reason`, `reversed_by`.
- `tenant.settings.billing` (JSONB): schedule, reminder policy, message templates, allocation policy, teacher status visibility.
- `tenant.settings.terminology`: new keys.
- Outbox: new kinds `fee_reminder`, `payment_received`, `invoice_issued` (single sends).
- Jobs: `billing_recurring` and a new `billing_reminders` (hourly, acts at the school's local send hour); `billing_overdue` keeps status marking only.

**Genuinely new**
- `billing_fee_categories`: school-configurable list, seeded from `terminology.md` §5.
- `billing_fee_assignments`: per learner: fee item, override amount, exempt, opted-in (for optional fees).
- `billing_adjustments`: discount/bursary/scholarship/sibling/staff/exemption rules (scope: school, grade, class, learner; percentage or fixed; effective dates).
- `billing_payment_allocations`: payment → invoice amounts. Unallocated remainder = account credit, visible as "Payments not yet matched".
- `billing_credit_notes`: amount, reason, invoice, issued by; reduces what's owed via the ledger.
- `billing_refunds`: money paid back to a family; posts an EXPENSE-side row ("Fee refunds", new system account 4950 contra-income) through accounting.
- `billing_payment_plans` + `billing_plan_instalments`.
- `billing_reminder_log`: invoice/plan instalment × policy step × channel, unique, with outbox id.
- `billing_reminder_holds`: pause reminders for a learner/family until a date, with reason.

**Precedence (one charge per learner per fee per period)**
1. Learner assignment marked exempt → no charge.
2. Learner assignment with an override amount → that amount.
3. Optional fee → charged only if the learner opted in.
4. Fee scope match, most specific first: learner > class > grade > residence (day/boarder) > all.
5. Effective dates must cover the period start.
6. Then adjustments apply (most specific per type; sibling discount by birth order within the family).

## 5. Decisions for the owner

- **D1 Campus.** No campus concept exists; multi-campus schools run as separate ClassUp schools today. Options: (a) add a Campus entity (classes belong to a campus; fees and reports filter by it), (b) keep separate tenants. Recommendation: (a) later, after this programme; not needed for any phase here.
- **D2 Staff finance AI.** ClassUp has no staff AI assistant. Recommendation: extend the parent WhatsApp tools now (next due date, payment arrangement, receipts); build a staff "ask finance" panel on the billing dashboard as a separate, later piece.
- **D3 Accrual accounting.** Books are cash basis. Recommendation: stay cash basis (what most small schools and their accountants expect); "outstanding school fees" lives in billing reports, not the books.
- **D4 SMS.** No provider. Recommendation: WhatsApp + email + in-app now; add SMS (e.g. Clickatell/BulkSMS) when a school asks.
- **D5 Parent online payment.** Still deferred (owner decision). "Make payment" shows the school's banking details + reference.

## 6. Delivery phases (each: backend, UI, tests, docs; each shippable to staging alone)

| Phase | Scope | Acceptance |
|---|---|---|
| 0 Fixes | Bugs 1–14 | Regression tests for each |
| 1 School language | `term()` helper + new terminology keys; rewrite billing/accounting/parent wording, status words, emails, PDFs to the standard; hide teacher Financials tab; Subscription out of Finance; customisable email templates | Five-persona checklist per screen; tests updated |
| 2 Fee structures | Categories, scopes incl. grade, learner assignments, optional fees, effective dates, adjustments (discounts, bursaries, sibling), precedence engine used by generation; duplicate guard; draft-or-send; pro-rata | Precedence + duplicate tests; invoice shows discount lines |
| 3 Automatic invoicing | Billing schedule settings + `billing_recurring` job (school timezone, idempotent, observable) | Job twice = one invoice; mid-month joiner pro-rata |
| 4 Payment reminders | Reminder policy UI, holds, reminder log, all fee messages via outbox, per-invoice message timeline | No duplicates across job + retries; opt-outs honoured |
| 5 Payments, credits, refunds | Allocations, unmatched payments, account credit, credit notes, refunds, reversals, accounting posting per fee category | Ledger and accounting reconcile in tests |
| 6 Payment arrangements | Plans + instalments, reminders by instalment, parent view | Plan doesn't change invoices |
| 7 Principal and bursar reports | Fee overview (billed, collected, outstanding, overdue, collection rate, expected income), outstanding by age, registers, discounts/bursaries, credits/refunds, monthly summary, filters | Totals equal ledger totals |
| 8 Assistant + audit | Parent WhatsApp: next payment due, arrangements, receipts; financial audit events with before/after | Scoped to own children; audit rows on every financial write |

## 7. Progress log

- **Phase 0 — done** (c7e7ffd). Bugs 1–14 fixed with regression tests (`tests/test_services/test_billing_phase0_fixes.py`).
- **Phase 2 — done** (fee structures):
  - Tables `billing_fee_categories`, `billing_fee_assignments`, `billing_fee_adjustments`; new columns on fee items (category, grade, effective dates, optional, replaces) and invoice items (tenant, learner, line type, period key, adjustment). Migration `20261205_000301` with RLS on all four tables.
  - `app/services/fee_engine.py` holds the precedence rules (pure functions); `billing_service.generate_invoices` and `preview_charges` both use it.
  - Duplicate guard: one fee per learner per billing period (unique index on `period_key`); cancelling an invoice frees the period.
  - Generation can save drafts (`send=false`) instead of sending.
  - Screens: **Fees** (`/billing/fee-items`, grouped by category, discounts and bursaries section), **What a learner pays** (`/billing/students/{id}/fees`, arrangements + next-month preview), invoice wizard draft-or-send choice.
  - API: `/api/v1/billing/fee-categories`, `/students/{id}/fee-arrangements`, `/fee-adjustments` (school admin only).
  - Tests: `test_fee_engine.py`, `test_fee_structures.py`, `tests/test_api/test_fee_setup_api.py`.
  - Not yet: pro-rata switch in Settings (read from `tenant.settings.billing.prorate_new_enrolments`, default off), a link from the learner profile to the learner fees page (after the Phase 1 wording branch merges, to avoid conflicts).
- **Phase 3 — done** (automatic invoicing):
  - Schedule in `tenant.settings.billing.schedule` = `{enabled (default off), day_of_month 1–28, send_hour 0–23 school time, action draft|send, due_in_days 0–90, enabled_by}`; card "Send invoices automatically" on Settings → Billing (own form, `POST /settings/billing/schedule`, validated server-side, shows the last run).
  - Job `billing_recurring` (hourly at :05 UTC, billing-feature schools) → `app/services/billing_schedule.py:run_for_school`. Due once the school's local time reaches the day + hour this month; a late worker still runs on a later day. Calls the existing `generate_invoices` (same fee engine, pro rata, period guard, outbox): monthly + yearly fees for the calendar month; termly fees for each term running that month (country calendar; billed once, in the term's first month); weekly and once-off fees stay with the invoice wizard. Learners starting after the month aren't billed until their month.
  - Idempotent: run record `tenant.settings.billing.schedule_last_run` (period, ran_at, created / already billed / without a parent / added later, error), the per-school advisory lock (taken first, then the record is re-read) and the period unique index. Job twice, job + manual run, two workers → one charge per learner per fee per period.
  - After the month's run, later ticks (from the send hour) invoice learners added since (mid-month joiner pays pro rata when the school has it on). A failed run is recorded on the school (shown on the card), logged, and retried next hour; other schools carry on.
  - Automatic invoices are created in the name of the admin who switched the schedule on (else the first active school admin): `created_by` is required. No migration.
  - Tests: `tests/test_services/test_billing_recurring.py`, `tests/test_api/test_billing_schedule_settings.py`.
  - **Bill next month** (owner-approved): `schedule.bill_for` = `this_month` (default) | `next_month`; card "Which month's fees: This month / Next month". With next month, the run on the chosen day bills the following calendar month (monthly + yearly fees, termly fees for terms running in it, pro-rata and future-starter rules for that month; Dec → Jan of the next year); the run record's `period` is the billed month (`months` lists every month a run billed).
  - Switching rule: the record's `period` is the latest month billed; any month at or before it is done. This → next in the same month bills the following month only; next → this never re-bills (the already-billed month only gets late-joiner catch-up). Switching to next month after this month's run was missed for the current month (record older than the current month) bills the current month and the next one in the same run, so no month is skipped silently. A failed run keeps the last billed month in the record (`failed_period` names the attempt) so the retry bills the same months.
- **Phase 4 — done** (payment reminders):
  - Policy in `tenant.settings.billing.reminders` (`enabled`, `send_hour` 06–18 school time, up to 12 steps of `offset_days` −30…+120 with channels IN_APP / EMAIL / WHATSAPP); default off with steps −3, 0 (app + email), +3, +7, +14, +30 (all channels). Schools that had the old "overdue reminders every N days" get an equivalent schedule (+1, +1+N, … to ~3 months, all channels), written by migration `20261205_000401` and also derived at read time. Page: Settings → **Payment reminders** (`/settings/payment-reminders`, saves via `PUT /api/v1/billing/reminder-policy`); the old card on Settings → Billing is now a link.
  - Tables `billing_reminder_log` (UNIQUE invoice × step × channel) and `billing_reminder_holds` (pause a learner, optionally with brothers and sisters, until a date with a reason), both with RLS. Migration `20261205_000401`, downgrade checked.
  - Job `billing_reminders` (hourly :05, billing schools): acts once the school's local clock reaches the send hour (never from 21:00); per invoice only the latest step due (no backlog); before-due / on-the-day steps never after the due date and at most 2 days late; the log row is inserted first and only the winner writes the in-app row / outbox rows, so re-runs, retries and parallel workers send once. Paid, cancelled, draft and held learners skipped; `_on_payment_plan` is the Phase 6 hook. `billing_overdue` now only marks invoices overdue.
  - All fee messages through the outbox: new kinds `fee_reminder` and `payment_received`; single invoice sends reuse `invoice_sent` (a resend is a new version). The outbox re-checks a reminder's invoice just before sending (paid meanwhile → SKIPPED) and fills in the live amount; every fee kind honours the email opt-out / "invoices" preference and the `_can_notify_whatsapp` gate. Email uses the school's Fee messages texts (`payment_reminder` before/on the due date, `overdue_reminder` after); WhatsApp uses `invoice_overdue`, `payment_received`, `invoice_sent`, and the approved `announcement` template for the friendly before-due reminder (no new templates).
  - Invoice page: **Messages sent** timeline (what, when in school time, channel, parent, Sent / Waiting to send / Not sent + reason / Could not be sent / Shown in the app); API `GET /api/v1/billing/invoices/{id}/messages`. Learner fees page: "Pause reminders until…" / "Resume reminders now"; API `/students/{id}/reminder-holds`, `DELETE /reminder-holds/{id}`.
  - Tests: `tests/test_services/test_billing_reminders.py` (+ job registry, PDF/audit and currency tests moved onto the outbox path).
- **Phase 5 — done** (payments, credits, refunds):
  - Tables `billing_payment_allocations` (payment → invoice amounts; `source` PAYMENT / MATCH / AUTO / MIGRATION; a release is a soft delete with `release_reason`, so history stays), `billing_credit_notes` (CN-YYYY-NNNN per school), `billing_refunds`, `billing_number_counters` (gap-free numbers, upsert). New columns: `billing_payments.reversed_at / reversal_reason / reversed_by`, `billing_payments.invoice_id` nullable (kept = the first invoice it paid), `billing_invoices.amount_credited`, `billing_fee_items.income_account_id`, `accounting_transactions.billing_refund_id` (unique) and `billing_event` (PAYMENT / MATCH / REVERSAL / REFUND). Migration `20261206_000201` with RLS on the four tables; upgrade → downgrade → upgrade checked.
  - Data migration: one MIGRATION allocation per existing payment for its invoice and full amount (removed payments get a released row); invoice `amount_paid` and `balance` are not touched. Matches on invoices already cancelled or deleted are released, so that money reads as account credit, as staff balances already counted it. Downgrade refuses while live payments are matched to no invoice.
  - Account credit = live, non-reversed payments − their live allocations − refunds. Shown as **Payments not yet matched** (payments list, fees overview banner, learner fees page). Every change takes the learner advisory lock first, then the invoice row locks.
  - Allocation policy `tenant.settings.billing.allocation_policy` = `oldest_first` (default: the invoice the payment was recorded against, then the oldest still-owed invoices; credit is used automatically when invoices are sent, by hand or by the schedule) | `manual` (only the chosen invoice; the rest stays credit until matched). Settings → Billing card "How payments are matched to invoices". Overpaying no longer raises an error: the rest is credit. A payment can be recorded with no invoice (`student_id` only).
  - Credit notes lower what is owed on an issued invoice (not drafts or cancelled ones; never more than the invoice). If more was already paid than the invoice now asks, the newest matches are trimmed and the difference becomes credit. Status follows payments: credit notes alone leave it Awaiting payment; nothing left to pay → Paid in full.
  - Refunds only from account credit and never more than it; idempotency key; post a money-out row to the new system account **4950 Fee refunds** (INCOME type, contra-income, `is_system`) on the fees bank. 4950 is seeded for new schools and added by the migration to schools that have a chart. P&L shows money-out rows on income accounts as negative income; Expenses by category leaves them out.
  - Reversal (bounced cheque, recalled EFT) keeps the payment on record (`reversed_at`, reason, who), releases its matches (invoices owed again), adds a REVERSAL line to the statement and counter-entries in the books dated the reversal. **DELETE /payments/{id} vs reverse**: DELETE is for an entry typed in by mistake — soft-deleted, matches released, its accounting rows soft-deleted, as if never recorded. Both are refused once the payment has been reversed or its money refunded (the family would be left with a refund the school never kept).
  - Cancelling an invoice releases its matches to account credit (with oldest-first, the next invoice sent uses it). Parents now see that money (previously hidden from parents on a cancelled invoice); staff and parent figures agree again.
  - Accounting per fee category: a payment's target is worked out per account — each match spread over the invoice's lines in proportion to line amounts, each line to the fee's `income_account_id`, else its fee category's account, else 4000; the part not matched yet to 4000. `sync_billing_payment` compares that with the payment's live rows and writes only the difference (first posting: INCOME rows dated the payment date; later matching to another category: a counter-entry on the old account and income on the new one; reversal: counter-entries). So a payment can have several rows (`billing_payment_id` no longer unique; the refund link is), history is never edited, and a second call writes nothing. Reconciles: for fee accounts (4000, category accounts, 4950) INCOME − EXPENSE = payments (not removed, not reversed) − refunds.
  - Statement and parent views: new lines Credit note (with reason), Payment reversed, Refund paid to the family; invoice pages list the money matched to that invoice ("of a R1,000 payment" when split) and credit notes; receipts list the invoices a payment paid and the part held as credit, and say when a payment was reversed. `payment_received` still goes once per payment (outbox dedupe), naming every invoice it paid; with no invoice it says the money is held as credit.
  - Screens: payments list (No invoice chip, Reversed chip, Reverse with a reason), invoice page (Credit notes card + Issue a credit note, Use account credit, Reverse / Remove per payment, overpaying allowed), learner fees page (Fees account: owed, credit, invoices still owed with "Use credit", Record a payment with or without an invoice, Pay credit back, credit notes and refunds), fees overview banner, fee form "Income category in the books".
  - API (school admin; teachers 403): `GET/PUT /allocation-policy`, `GET /unmatched-payments`, `GET /students/{id}/account-credit` (parents: own children, amount only), `POST /match`, `GET /payments/{id}/allocations`, `GET /invoices/{id}/allocations`, `GET/POST /invoices/{id}/credit-notes`, `GET /credit-notes`, `GET/POST /students/{id}/refunds`, `POST /payments/{id}/reverse`.
  - Tests: `tests/test_services/test_billing_payments_credits.py` (policy, overpayment → credit, matching, credit notes, refund limits, reversal, removal, per-category posting, reconciliation, receipt once, isolation, data migration), `tests/test_api/test_billing_credits_api.py` (routes, teacher 403, parent own children); scenario F7 / F9 rewritten for the new rules.
  - Five-persona review, 2026-12-06 (scratch school, two children, a legacy no-allocation payment, a cancelled invoice):
    - Principal (`/billing`): "Payments not yet matched" banner and collected / rate exclude unmatched money (rate 73 % on the seed, checked by hand). Fees billed counts credit notes off.
    - Bursar: recorded a payment with no invoice (credit 500 → 620), paid the credit back (620 → 0, 4950 posted), opened Reverse on the payments list and Issue a credit note on the invoice page. Fixed: learner fees tiles now read "Owed on invoices", "Account credit", "Paid so far (less refunds)"; the per-row chip for a payment with no invoice reads "No invoice" (it said "Not matched yet" even after its credit was refunded).
    - Teacher: `/billing`, `/billing/payments`, learner fees page and the account-credit API all refused (403).
    - Parent (375 px): statement shows reversals, credit notes and refunds with reasons; child list shows "R500.00 in credit"; "nothing to pay" explains the credit goes to the next invoice. Fixed: "part of a R1,000 payment" moved under the date so the amount column doesn't wrap.
    - Learner: no access (no learner login).
  - Query budgets kept (no budget raised): account credit is one UNION ALL query per set of learners, the school credit total and "collected" one round trip each, the invoice page lists matched money from the allocations and skips the old payments eager load, and the pages skip relations only the API needs (`with_relations=False`). Fees overview 21/22, invoice page 13/15, payments list 12/12.
  - Open: credit notes are not cancellable yet (issue a correcting invoice); refunds are not reversible in the UI; allocation history (released rows) is kept but not shown on screen; Phase 7 reports should list credits / refunds.
- **Phase 7 — done** (principal and bursar reports, no migration):
  - `app/services/billing_report_service.py`: fee overview (billed, credit notes, collected, collection rate, outstanding, overdue, refunds, account credit held, billed per fee category), expected income, outstanding by age (per learner, class, grade, parent name / phone / email; not yet due, 1–30, 31–60, 61–90, over 90 days, school timezone), invoices register (totals per status), payments register (by method; matched / not yet matched; reversed listed and totalled separately), credit notes and refunds register (a credit note on an invoice since cancelled is listed but not counted), discounts and bursaries (adjustment lines on billed invoices, by type and by learner), monthly summary (billed, collected, credit notes, refunds, closing balance owed, rolling from an opening balance). Every figure is a SQL aggregate with `tenant_id`; no per-invoice Python loop (a test pins the statement count and checks it doesn't grow with data).
  - Same rules as the `/billing` summary; with no filter the overview equals it (tested). Closing balance owed = outstanding fees − account credit, which the ledger guarantees (tested on the last month).
  - **Expected income** = what the fee engine (`fee_engine.charges_for`, same learners, arrangements, discounts, pro rata) would bill for a month the way the automatic run does (monthly + yearly fees; termly fees for each term running that month), less learner / fee / period already billed. Default next month (school timezone); `?month=YYYY-MM`. Weekly and once-off fees are billed by hand and not counted. Shown on the overview (with the split by fee category) and as a tile on `/billing`, which fetches `GET /api/v1/billing/reports/expected-income` after the page loads so the dashboard's query budget is unchanged.
  - Filters: dates (issue date for invoices, payment date, credit-note / refund date), the learner's current class or grade, fee category (invoice-level: invoices that include that fee; line-level for discounts and expected income), invoice status, payment method. Each report offers only the filters that apply. Empty form fields mean "any".
  - Pages `/billing/reports` (+ `/outstanding`, `/invoices`, `/payments`, `/credits`, `/discounts`, `/monthly`): each heading is the question it answers ("Which families owe, and for how long?"), report menu, GET filter form, Download CSV (every row plus totals: `/billing/reports/{report}/export.csv`) and Print (accounting-reports print pattern, with a school / report / filters / date line). Registers show 500 rows on screen with a note; totals cover every row. Mobile: tables scroll with a sticky first column, the outstanding table puts the amount owed next to the name. `/billing` quick links: "Outstanding fees by age" now opens the new report, new "Fee reports" card; the old `/billing/arrears` page stays (bookmarks, its CSV) with a link to the new one.
  - API `GET /api/v1/billing/reports/{overview,expected-income,outstanding,invoices,payments,credits,discounts,monthly}` (school admin; teachers and parents 403; billing feature off → 402). Reports are GETs: nothing is audited or written.
  - Query budgets (`tests/test_api/test_billing_reports_api.py`, WP7 fixture school): overview 9 (17 with fees set up, budget 19), outstanding 8, invoices 8, payments 8, credits 10, discounts 8, monthly 7; none grows with more learners, invoices or payments. `/billing` unchanged (22).
  - Tests: `tests/test_services/test_billing_reports.py` (mixed school built through the services: generated invoices with a sibling discount and a bursary, a class-scoped bus fee, part payment, a payment with no invoice, overpayment to credit, bounced cheque reversed, two credit notes, one on an invoice then cancelled, a refund, a draft, overdue marking, an invoice moved two months back; every report's totals against sums straight from the tables and against the `/billing` summary; filters; expected income against `preview_charges`; isolation; statement count; no writes), `tests/test_api/test_billing_reports_api.py` (JSON vs summary, pages and CSV, teacher / parent 403 on API, pages and CSV, feature gate, budgets, other school absent).
  - Five-persona review, 2026-12-06 (scratch daycare: 3 months generated with a staff discount and a bursary, part payment, overpayment, bounced cheque, credit note, refund):
    - Principal (`/billing/reports`, `/billing`): billed 52,300 / collected 34,050 / 66 % / outstanding 17,600 / overdue 4,150 / expected income January 17,350 (5 children), one tile each; same numbers as `/billing`. Fixed: the sidebar lit "Reports" (academic) on any URL containing `/reports`; now only paths starting with it. Fixed: the expected-income tile formatted with a comma decimal (en-ZA) unlike the server figures.
    - Bursar: payments register 35,550 received = 34,050 matched + 1,500 not yet matched; account credit 1,300 after the 200 refund; reversed cheque listed apart with its reason; monthly closing 16,300 = 17,600 − 1,300. Fixed: monthly "Collected" counts unmatched money too, now said on the page; closing tile dated today, not the month's end; outstanding table puts "Outstanding" next to the name (it was the last column, off-screen on a phone); the report menu scrolls the current report into view on a phone.
    - Teacher, parent: every report page, CSV and API call refused (403); nothing of the school's figures in the response.
    - Learner: no access (no learner login).
  - Open: the category filter is invoice-level for money figures (collected / outstanding are per invoice, not per fee line); expected income doesn't include weekly / once-off fees or Phase 6 payment-arrangement instalments; `/billing/arrears` duplicates the new outstanding report and can be retired once nothing links to it; registers cap the screen at 500 rows (no paging).
- **Phase 1 — done** (merged from two branches): school-language billing and accounting pages, status and payment-method words, collection rate tile, nav ("School fees", "Accounts", Subscription under Setup), no fee details for teachers (optional three-word status), school-editable fee messages (`/settings/fee-messages`), PDFs in school language.
- **Five-persona review, 2026-12-05** (local copy of the demo school, migration 000301 applied, downgrade/upgrade checked):
  - Principal (`/billing`): billed, collected, collection rate, outstanding, overdue each answered in one tile. Fixed: school words saved capitalised ("Parents") read as headings mid-sentence (now lower-cased, acronyms kept); "Generate Invoices" → "Create invoices". Open: "expected income" tile belongs to Phase 7 reports.
  - Bursar (`/billing/fee-items`, learner fees): added a Form 4 tuition that replaces the school-wide one and a 10 % second-child discount through the UI; learner preview showed the grade amount and discount lines correctly. Fixed: action buttons clipped on narrow desktops (dates folded into the status column).
  - Teacher: every billing page and fee API refused (403); learner page carries no amounts.
  - Parent (375 px): outstanding, overdue, how to pay, office contact, fees due, payment history, statement all present. Fixed: "Paid up" → "Paid in full" / "In credit". Open: payment arrangements (Phase 6); online payment deferred (decision D5).
  - Learner: no access (no learner login).
