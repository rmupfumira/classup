# ClassUp mobile: risk register

- **Scales:** Likelihood L/M/H; Impact L/M/H.
- **Status:** open, unless noted.
- **"Validated by"** names the POC test (`poc-plan.md`) or phase (`roadmap.md`) that tests the mitigation.

| ID | Area | Risk | L | I | Mitigation | Validated by |
|---|---|---|---|---|---|---|
| R-01 | Store approval | Apple treats the app as a repackaged website (4.2) or near-duplicate (4.3) | M | H | Real native features: signed long-lived login, push with links into the app, biometric lock, native PDF download and share, offline register, back handling. Reviewer notes listing each one; demo accounts per role. Plan for at least one review round. | Phase 9; usability pass in Phase 6 |
| R-02 | Architecture | Capacitor's `server.url` isn't meant for production; a future release could break remote loading | M | H | Pin the major version; repeat the POC security tests on every upgrade; the `ClassUpNative` contract doesn't depend on Capacitor, so a thin custom web view host is a fallback | POC checks; each upgrade |
| R-03 | Store approval | Apple 4.7.2 (native APIs exposed to code not in the binary) is read as covering our pages | L–M | H | Small, fixed native surface built into the binary; ask App Review before production submission; describe every module | Phase 9 |
| R-04 | Security | A page from another site loads in the main web view and gets the bridge (iOS injects into any origin) | M | H | `allowNavigation` empty; App-Bound Domains + `limitsNavigationsToAppBoundDomains`; external/storage/payment links go to the system or in-app browser; Android's origin-checked bridge | POC "no bridge for other sites" |
| R-05 | Security | Cross-site scripting on ClassUp's site now has native access | L | H | Existing nonce CSP (no `unsafe-inline`) kept as a release blocker; Jinja autoescape; `ClassUpNative` checks paths and never takes URLs from pages; no generic HTTP/Filesystem/Cookies plugins; app-mode security review | Phase 8 security testing |
| R-06 | UX / auth | The access cookie expires mid-form and the user loses work | M | M | Renewal on 401 keeps the page and retries; proactive renewal on resume | POC test 11 |
| R-07 | Security | An exchange code or token leaks into logs, analytics or history | L | H | Code only in plugin result → POST body; audit records path/method only; Sentry scrubbing; log grep in CI | POC test 4 |
| R-08 | Performance | The web view is slow on low-end Android (cold start, page loads) | M | M | Existing speed work (prebuilt Tailwind, lean pages, prefetch rules); measure; make the worst screen native if needed | POC test 1; Phase 8 |
| R-09 | Auth | Phone clock drift breaks signature timestamps | M | L | ±120 s window; the server returns its time on failure so the app corrects its offset | POC test 3 |
| R-10 | Privacy | Data left on a shared or lost phone (queue, cookies, files in cache) | M | H | No learner records cached; queue holds ids/statuses/notes only; logout wipes everything; cache files deleted after sharing; device-level encryption; "sign out this device" from the web | POC test 12; Phase 7 |
| R-11 | Reliability | A parent misses an urgent alert because push was used instead of WhatsApp | L | H | Urgent policy unchanged (push is added); routine WhatsApp skipping is per school and off by default; delivery attempts recorded | Phase 5 tests |
| R-12 | Operations | FCM/APNs outage, quota, or expired APNs key or Firebase credentials | L | M | Outbox retry and dead-letter queue; credentials in `system_settings` with expiry monitoring; alert on spikes in DEAD/INVALID_TOKEN | Phase 5; monitoring in Phase 10 |
| R-13 | Privacy | Lock-screen notifications reveal children's names or personal details | M | H | Generic text by type; payload is ids and path only; first name per school, off by default | POC test 10 |
| R-14 | Security (existing) | No CSRF token for the 20 HTML form POSTs; relies on `SameSite=Lax` | L | M | Separate web-hardening item; the exchange endpoint requires JSON + Origin | Tracked separately |
| R-15 | Reliability | iOS evicts or isolates web view storage, losing unsent attendance | L–M | M | App-Bound Domains; test persistence across kills and reboots; 7-day retention notice | POC Q-04; Phase 7 |
| R-16 | UX | Back-button and history confusion (Android back exits unexpectedly; iOS gesture conflicts) | M | M | Native back rule based on the navigation list; usability pass | POC test 6; Phase 6 |
| R-17 | Compatibility | Server pages use a native operation an installed app doesn't support | M | M | Capability headers → `app_can()` in templates; bridge version support window; `min_supported` only for security | Phase 3 tests |
| R-18 | Store approval | Account-deletion flow judged insufficient (deactivation vs deletion, school-held data) | M | M | Deletes the login + anonymises within 30 days; explains what the school keeps; web link for Google; confirm the grace period (Q-09) | Phase 9 |
| R-19 | Store / payments | A store objects to plan management or fee information | L | M | No purchase in the app; read-only plan status with no link outside the US storefront; fees are physical services with no payment in the app | Phase 9 |
| R-20 | Delivery | Account and verification lead times (D-U-N-S, Google verification) delay the POC | M | M | Start now (D-9) | Before the POC |
| R-21 | Delivery | One developer across Swift, Kotlin, Python and the release process | H | M | Small native surface; cloud Mac/Codemagic; contract tests; plan buffer | Roadmap |
| R-22 | Security | Weak secure storage on old or rooted Android devices | L | M | Keystore (StrongBox when available); keys can't be exported; signatures bind tokens to the device; Play Integrity considered later | Phase 4 |
| R-23 | Privacy / legal | POPIA: learner data, retention, operator vs responsible party | M | H | The school is the responsible party; the privacy policy and Data Safety/Apple labels are accurate; retention decisions D-11 checked with your adviser | Phase 9 |
| R-24 | Operations | An app release goes out with a broken bridge contract | L | H | Phased rollout; `min_supported`/maintenance via `/app/config`; Sentry crash-free target ≥ 99.5% before 100% | Phase 9–10 |
