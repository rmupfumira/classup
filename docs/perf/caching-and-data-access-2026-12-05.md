# Caching and data access review (5 Dec 2026)

Three reviews, all read-only, on the local dev database and private test databases. "Measured" means counted with a statement counter on real requests. "Estimated" means scaled to a school of about 600 students. Nothing has been changed in the app yet.

Already done before this review: one database session per request, cached subscription verdicts and audit config (WP1); prebuilt CSS and long-cached static files (WP4); query budgets on the busy pages (WP6); slimmer detail pages (WP7). Those all hold up on real data. For example, the dashboards run 16–20 statements and the unread badges 1 each.

## 1. The short version

1. **Messages are the worst page.** With only 3 messages in the school, the inbox runs about 50 database statements and opening one conversation runs 71. Each message drags in its student, class, teachers and parents automatically, three times over. It gets slower as conversations grow.
2. **Many pages load the whole school to fill a class drop-down.** Photos, announcements, documents, fee items, classes and timetable each read every student and parent: about 330 rows today, roughly 2,000 at 600 students.
3. **Some actions send email or WhatsApp one parent at a time while the admin waits.** These are urgent announcements, school-wide events and generating invoices. At school scale that means hundreds of sends inside one click, so expect timeouts.
4. **Saving a class register is chatty.** 40 students take 405 statements and 1.7 s, even on this PC.
5. **Every page repeats work.** It reloads the school's record 2–5 times and makes two separate badge calls. The WhatsApp settings are read from the database and decrypted on every use.
6. **The WhatsApp worker does about 150 statements and 27 transactions per answered message.** The fixes below cut that by about a third, so one worker would handle roughly 20–24 messages a second instead of about 15. That alone won't get replies under 30 seconds.
7. **Four indexes are missing** that will matter as data grows (messages inbox, invoice and payment lists, announcement banners).

## 1b. Why the database calls look like this

Mostly design decisions that made sense when each feature was built and now cost more as features stack up. None of them is a mistake in the business logic.

1. **"Load related data automatically" is the default almost everywhere.**
   - **Why it was done:** the app uses asynchronous database access. In that mode, touching a related record that wasn't loaded (say `message.student.name` in a template) doesn't quietly fetch it; it crashes the page. The safe habit was therefore to mark relationships "always load" (`lazy="selectin"`): **106 relationships** in `app/models` are set this way, against 22 "load on use" and 14 "never".
   - **What it costs:** loading one message pulls in its student, which pulls in the class, which pulls in the teachers and the parents, and so on down the chain. Every page pays for the whole family tree, whether it shows it or not. That is the messages problem (A1) and the class drop-down problem (A2).
   - **Fix:** each page asks for exactly what it shows, which is what WP7 already started for the detail pages.

2. **The school record is loaded by the request "gatekeeper" (middleware), then again by the page.**
   - **Why:** the middleware uses its own short database session. An object from one session can't be used safely in another, so each page fetched its own copy.
   - **Fix:** the copy can be attached cheaply without a new read (A3).

3. **Some notifications are sent while the admin waits.**
   - **Why:** announcements, events and invoices were built before the notification outbox existed (the outbox came with attendance alerts). The simple way at the time was "send now".
   - **Fix:** move them onto the outbox, which already retries and runs in the background (Wave B).

4. **The class register saves one student at a time.**
   - **Why:** this was deliberate, for correctness. Each student is saved separately so one bad row can't lose the whole class, and so that "never say saved unless it really saved" holds.
   - **Fix:** a batch save keeps that guarantee but needs careful work, so it's left for later (Wave D).

5. **The WhatsApp worker uses many small transactions on purpose.**
   - **Why:** every step is "fenced" so that a crash, retry or second worker can never send a parent the same message twice or a reply meant for someone else. That safety design is correct.
   - **Fix:** skip steps when nothing changed and stop re-reading data already in hand, without loosening the fences (Wave C).

6. **The existing speed tests count statements, not rows.**
   - **Why:** a page that loads 2,000 rows in one statement passes a "few statements" test. So the over-fetching stayed hidden.
   - **Fix:** the new tests also count rows, or check which tables are touched.

In short, a framework constraint (async loading) pushed the code toward "load everything", and features were built one at a time before shared tools like the outbox existed. The fixes are local, page by page, and need no change to the data model.

## 2. Recommended plan, in order

Each item is small to medium, low risk unless noted, and comes with the test that proves it.

### Wave A: quick, low risk (about 2–3 days in all)

| # | Change | Saves | Proof |
|---|---|---|---|
| A1 | **Messages inbox and thread:** stop the automatic loading chain (load only sender and student). Get each thread's latest message with one query instead of loading every reply. | Inbox ~50 → ≤10 statements, thread 71 → ≤12; flat as conversations grow | New budget test with 3 threads × 5 replies, asserting the count doesn't grow with replies |
| A2 | **Class drop-downs:** use the existing "light" class list on photos, announcements, documents, fee items, invoice generation, add student, timetable, classes and the classes API | ~330 → ~50 rows per page today; ~2,000 rows avoided at scale | Test that those pages never query parents or class students |
| A3 | **Reuse the school record already loaded for the request** instead of re-reading it (a `current_tenant()` helper, used in pages and feature checks) | 1–4 queries per page (parent dashboard: 4 reads → 1) | Budgets drop; "school table read at most once" check |
| A4 | **Cache the WhatsApp settings** for 60 s, cleared when they're saved; the same for the subscription plan catalogue | 1–2 queries per parent dashboard; ~2 per parent in every notification run | Edit-then-read test; second render reads no settings |
| A5 | **Combine the two badge calls into one** (`/api/v1/me/badges`), reused for 30 s on the phone | 1 of every 3 requests disappears | API test plus a check that a second page within 30 s doesn't fetch |
| A6 | **Opening a conversation doesn't write when nothing is unread** | One write and commit per view | No UPDATE when nothing is unread |
| A7 | **One shared Redis connection.** The AI quota code opens a new Redis connection on every call and never closes it (about 12 per AI message). | Stops connection leaks under WhatsApp load | Unit test counting connections |
| A8 | **Add the 4 missing indexes** (built without locking, see section 4) | Inbox, invoice and payment lists stay fast as data grows | EXPLAIN shows index use |

### Wave B: move slow sends out of the click (about 3 days)

| # | Change | Saves | Proof |
|---|---|---|---|
| B1 | **Urgent announcements:** insert in-app notifications in one batch; send email and WhatsApp through the existing outbox, as attendance already does | A school-wide urgent notice no longer sends ~900 emails and ~900 WhatsApps inside the request | ≤10 statements for 50 recipients; no sends during the request |
| B2 | **Event invitations** (with the calendar file): send through the outbox | Same, for school-wide events | Same pattern |
| B3 | **Invoice generation:** load all parents in one query; send emails through the outbox | ~600 reloads, 600 look-ups and 600 inline emails avoided | Statement count for 30 invoices |
| B4 | **Accounting dashboard:** one grouped query for bank balances instead of 5 per bank; the profit-and-loss figure computed once | 17 statements, growing by 5 per bank → about 6, flat | Budget test with several banks |

### Wave C: WhatsApp worker throughput (about 3–4 days, needs care)

| # | Change | Saves per core | Risk |
|---|---|---|---|
| C1 | **Delivery receipts:** skip the summary refresh when nothing changed, and match receipts in batches | ~12–15% CPU | Low–medium; idempotency rests on row locks, kept |
| C2 | **Cache per-school checks for 30–60 s** (subscription, plan, school, WhatsApp settings), as snapshots keyed by school, never shared database objects | ~11% | A suspended school could keep sending for up to the cache time |
| C3 | **Trim the send path** (22 → ~15 statements per message part), keeping the claim fence on every write | ~9% | Medium; every write must keep its claim check |
| C4 | **Trim the turn:** load children once, skip unchanged number writes, fold small checks together | ~5% | Low |
| C5 | **Worker without connection pre-ping** (one line) | ~10–15% | Medium; prove with a fault test first |

Together C1–C5 are about 1.3–1.5× per core. That's useful headroom, but the 30-second target still depends on how real traffic behaves. You decided to watch the reply-speed page before scaling, and nothing here changes that.

### Wave D: bigger change, do later

- **Class register save in batches:** one insert for the class instead of one per student. 405 statements → about 40 for 40 students. Large, with medium risk to the "never say saved unless saved" rule, so it needs careful tests.
- **School record cached across requests** with a version number in Redis, so pages skip even the first school read. It saves one database round trip per page, but every way of saving school settings must bump the version.

## 3. What not to do

- **Don't cache the user record across requests.** It holds the password hash and the active flag, and the existing token check already covers sign-outs.
- **Don't cache "access blocked" subscription verdicts.** Only "access granted" is cached today, so a payment unlocks immediately. Keep it that way.
- **Don't put school data in shared caches without the school id in the key.** Every cache proposed above is keyed by school.

## 4. Indexes to add

These are built with `CONCURRENTLY` so tables stay usable, in one migration:

```sql
CREATE INDEX CONCURRENTLY ix_message_recipients_user_message ON message_recipients (user_id, message_id);
CREATE INDEX CONCURRENTLY ix_billing_invoices_tenant_created ON billing_invoices (tenant_id, created_at DESC) WHERE deleted_at IS NULL;
CREATE INDEX CONCURRENTLY ix_billing_payments_tenant_created ON billing_payments (tenant_id, created_at DESC) WHERE deleted_at IS NULL;
CREATE INDEX CONCURRENTLY ix_announcement_dismissals_user ON announcement_dismissals (user_id, announcement_id);
-- WhatsApp conversation history per parent:
CREATE INDEX CONCURRENTLY ix_wa_turns_tenant_user_created ON whatsapp_bot_turns (tenant_id, user_id, created_at DESC);
```

Already indexed (no change needed): attendance by school, class or student plus date; notifications; daily reports; message threads; audit logs; students by class.

## 5. Two things to check on production

- **Audit level.** The dev database logs every page view (65k rows locally). Production should be on the standard level, which logs changes only.
- **Pre-ping and RLS.** These add one round trip per database checkout and per transaction in production, so every session saved above saves more there than on this PC.

## 6. Notes on method

- Statement counts are from test runs that couldn't write to the database (read-only connections, sign-in tokens issued directly). The worker numbers come from a private, freshly migrated test database that was deleted afterwards.
- Local timings use a connection-per-request setup on Windows (about 200 ms per connection), so local milliseconds don't predict production. Statement and row counts do.
- The documents page (`/settings/knowledge`) was reviewed from the code only.
- Scripts and raw numbers are in the session's scratch folder (perf-a, perf-b, perf-c).

**Suggested next step:** approve Wave A. It's the biggest win for the least risk, starting with Messages, which parents feel most.
