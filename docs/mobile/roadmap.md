# ClassUp mobile: delivery roadmap

- **Status:** Proposed.
- **Assumptions:** one developer working with Claude; the owner handles accounts, decisions and device testing help. Estimates are ranges and don't include store review waiting time, which is listed separately.

| Phase | Scope | Depends on | Estimate |
|---|---|---|---|
| 0. Accounts and decisions | Apple org account (D-U-N-S), Google account + verification, Firebase, test phones, a Mac or cloud Mac; owner decisions D-1 to D-11 | — | 1–3 weeks of waiting (runs alongside other work) |
| 1. Proof of concept | `poc-plan.md` tests 1–12 + security/regression checks + report | 0 | **4–6 weeks** |
| 2. Mobile readiness of the web app | `native.js` with browser fallbacks; `cu-app` mode; `ClassUp.fetch` renewal; external-link handling (signed files, payments open outside the main web view); Chart.js served by ClassUp; capability helper `app_can()`; `/app/config` | 1 (go) | 1–2 weeks |
| 3. Capacitor projects | Staging and production variants, icons/splash, App-Bound Domains, the link files, the bundled offline page, privacy manifest, R8 rules | 1 | 1 week |
| 4. Login and native security (production) | Signed installation requests, device sessions, exchange, `sid` revocation, biometric lock and privacy cover, "My devices" (web + app), switch school, logout/offline-logout; full test suite including isolation between schools | 1, 2 | **3–4 weeks** |
| 5. Notifications and device features | `OutboxChannel.PUSH`, `push_delivery_attempts`, FCM + web push transports, producer in `notification_service`, preferences (`push` key), cleanup job, push taps + switch prompt, lock-screen text, explanation screen before asking for permission; document open/share; per-school WhatsApp-saving setting (off) | 4 | **3–4 weeks** |
| 6. Mobile UX | Navigation list, back rules, progress bar, pull to refresh, offline banner, staff tab bar review, "better on a computer" hints, safe areas; **usability test with 3 parents + 2 teachers**; native tab bar decision | 3–5 | 2–3 weeks |
| 7. Offline v1 | Flush on resume and when back online, sign-out warning with pending events, 7-day retention, persistence tests | 4 | 1 week |
| 8. Testing | Maestro flows on both platforms; matrix of real devices (low-end Android 10–12, mid-range Android 14–16, iPhone with iOS 16/17 and current); security testing (bridge isolation, exchange, revocation, isolation between schools, log scrubbing); load test of exchange/refresh; accessibility pass | 4–7 | **2–3 weeks** |
| 9. Store readiness and submission | Account deletion (in the app + web link + anonymisation job); privacy labels, Data Safety, privacy policy update; listings and screenshots; demo accounts and reviewer notes; plan status read-only; App Review question on 4.7.2; TestFlight external + Play closed testing; submission and fixes | 4–8 | 2 weeks of work + **2–4 weeks of review rounds** |
| 10. Production launch and monitoring | Production Firebase/APNs credentials, Sentry dashboards, alerts on push failures and crash rate, phased rollout (Play 10→50→100%, Apple phased release), support playbook, owner sign-off | 9 | 1–2 weeks |

## Totals

| Milestone | Estimate |
|---|---|
| **POC decision** | ~5–8 weeks from approval, including account waiting |
| **Production-ready v1 in both stores** | **~5–6 months** from approval: about 18–25 weeks of build and test after the POC, plus review rounds |
| v1.1 (message and form drafts, Apple School Manager review, possible native tab bar) | +4–6 weeks after v1 |

**Why this is longer than revision 1's 8–10 weeks:**
- the installation-signed login and exchange design;
- push as a real outbox channel (it isn't wired to any event today);
- account deletion with anonymisation;
- real-device and security testing;
- store review rounds.

## How the existing web app stays stable

- All server work lands behind `MOBILE_APP_ENABLED` (off) and the `cu_app` / `app_can()` checks.
- The browser flow (cookies, silent refresh, web push, share) is unchanged and covered by the existing suite. Coverage stays ≥ 80% and every phase's tests are green before merge (CLAUDE.md).
- Phases 2–5 can ship to production web safely while the apps are still in testing.

## Timing with other work

- **WhatsApp go-live (1 Jan 2027):** the POC doesn't touch WhatsApp. Phase 5's outbox change should land after go-live has settled (mid-January), so the two don't overlap.
