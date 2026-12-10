# Mobile proof of concept (POC): plan

- **Status:** Proposed. **Nothing is built until the architecture is approved.**
- **References:** `docs/mobile-architecture-assessment.md`, ADR-0001 to ADR-0007.

## Purpose

Show on **one physical iPhone and one physical Android phone** that the riskiest parts of the architecture work.

The POC code goes into `mobile/` and into server changes on a feature branch. The server changes stay behind `MOBILE_APP_ENABLED=false` (default off), so the browser app is unchanged.

The POC is meant to be thrown away or hardened. Its server endpoints get real tests, because they are the production design.

## Scope

**In scope:**
- **App:** Capacitor 9, the staging app variant, the local `ClassUpNative` plugin (Swift + Kotlin), and the plugins push-notifications, app, file-transfer, share, network and browser.
- **Server:**
  - registering an installation;
  - signed login and refresh;
  - the device session (`sid`);
  - `app-session/code` and `app-session/exchange`;
  - `/app/renew`;
  - the `sid` revocation check;
  - an FCM transport with a single test producer (no outbox wiring yet);
  - the link files under `/.well-known`.
- **Pages:** `native.js` with browser fallbacks; app-mode login.

**Out of scope:**
- outbox wiring and notification preferences;
- account deletion;
- offline changes beyond flushing the queue on resume;
- the navigation endpoint;
- CI pipelines;
- store submission (TestFlight internal testers only).

## Prerequisites

| Item | Owner | Lead time |
|---|---|---|
| Apple Developer Program (organisation, D-U-N-S number) | Owner | 1–3 weeks |
| Google Play developer account + verification | Owner | Days to weeks |
| Firebase project (staging) + APNs key | Dev, after the accounts exist | 1 day |
| Test phones | Owner: **one older iPhone (iOS 16–17) and one low-end Android (Android 10–12, 3–4 GB RAM)**, plus your current phones | — |
| A Mac with Xcode 27, or a cloud Mac / Codemagic | Owner | — |
| Staging server reachable at its own HTTPS host, with `apple-app-site-association` served | Dev | — |

## Order of work (each step ends with its acceptance tests passing)

1. **Shell**
   - Capacitor 9 project, `server.url` set to staging, App-Bound Domains, `allowNavigation` empty.
   - Bundled offline page.
   - Answers Q-01, Q-03 and Q-05.
2. **Installation and signed login**
   - Hardware key, signed requests, `/auth/login` binding, Keychain/Keystore storage.
3. **Exchange**
   - The code and exchange endpoints, `cu_app` cookie, `/app/renew`, `ClassUp.fetch` renewing on a 401.
4. **Navigation and lifecycle**
   - Multiple pages, the back-button rule, privacy cover and biometric lock, resume renewal.
5. **Camera and upload**
   - File input with capture → the existing upload endpoint. Answers Q-06.
6. **Documents**
   - `openDocument` / `shareDocument` through File Transfer with a bearer token. Answers Q-02.
7. **Push**
   - FCM on both platforms, a test send, a tap that opens a link (cold start, background, foreground), a token-rotation endpoint.
8. **Revocation and expiry**
   - Logout, "sign out this device", `tv` bump, refresh expiry, access cookie expiry mid-form.
9. **Security and regression tests**
10. **Report**
    - Findings, measurements, answers to the open questions, and a go/no-go recommendation.

## Acceptance tests

Run each on both phones, unless the test says otherwise. A test passes only when it passes on both.

| # | Test | Acceptance criteria |
|---|---|---|
| 1 | App starts | Cold start to the first rendered ClassUp page in **≤ 3.5 s** on the low-end Android over Wi-Fi, ≤ 2.5 s on the iPhone (median of 5). No crash in 20 cold starts. |
| 2 | Native login | App-mode login: email + password, the school chooser (test user with 2 schools) and TOTP all complete. A wrong password shows the server's message and the lockout behaves exactly as on the web. |
| 3 | Login succeeds with FastAPI | `device_sessions` row created with the right `tenant_id`, `user_id`, `installation_id`. Tokens carry `sid` and `iid`. **Refresh without a signature → 401.** A signature with a timestamp outside ±120 s → 401. A replayed nonce → 401. |
| 4 | Exchange sets up the web view session | One exchange → HttpOnly `access_token` + `cu_app` cookies, **no `refresh_token` cookie**. Reusing the code → 401. An expired code (> 30 s) → 401. Wrong `Origin` → 403. **The code doesn't appear in any URL, server access log, app log or Sentry breadcrumb** (grep of logs after 20 exchanges = 0 hits). |
| 5 | Signed-in page loads | `/dashboard` renders for parent, teacher and admin test users, with the correct school name and data. |
| 6 | Moving between pages | 30 page loads across ≥ 10 different pages with no unexpected login prompt. Android back follows the rule (back within a tab; minimise at a tab root). iOS swipe-back works. |
| 7 | Camera from a remote page | On a page with `<input type=file accept=image/* capture>`, tapping opens the camera. Cancelling or denying permission leaves the form usable. Google photo policy: the Android manifest has **no `READ_MEDIA_*`**. |
| 8 | Upload | The photo uploads through the existing `/api/v1/files/upload`, stored under the right tenant path, visible on the page. 10 MB photo OK; 15 MB refused with the server's message. |
| 9 | Push arrives | A test push reaches both phones within 30 s, 19 out of 20 times, in background and killed states. The FCM token rotates (simulated by clearing app data) and the new token is recorded through the signed endpoint. |
| 10 | Push tap opens the right page | Tapping opens `/messages/...` (sample) from cold start, background and foreground, after the biometric unlock when it's on. A push for school B while school A is active shows the "Switch to …" prompt; accepting loads B's page, declining stays on A. The lock screen shows only the school name + generic text. |
| 11 | Background and resume | After 2 min in background: resumes with no login prompt and no reload of a half-filled form. After the biometric timeout: the lock is shown, unlocking restores the page. After 70 min in background (access expired): resume renews silently (≤ 2 s). The privacy cover hides content in the app switcher (screenshot proof). |
| 12 | Expiry, logout, revocation | Sign out → tokens gone from secure storage, web view cookies and storage cleared, `sid` revoked, push subscription revoked; the back button can't reach signed-in pages. "Sign out this device" from the web → the app's next request ends on the login screen within 60 s. Password change (`tv` bump) → same. Refresh token expired → login screen. |

## Security and regression checks

| Check | Method | Pass |
|---|---|---|
| **No bridge for other sites** | Temporarily serve a test page that links to (a) another site and (b) a signed storage link. Tap both. Try `window.open` to another site. | Both open outside the main web view (system browser or in-app browser). In the in-app browser, `window.Capacitor` is undefined. With App-Bound Domains on, iOS blocks a forced navigation to another site in the main web view. Android: a plugin call from a frame on another site is refused. |
| **No refresh race** | Script on the phone: 50 cycles of background/resume plus forced access expiry plus parallel API calls from the page. Also kill the app in the middle of a refresh. | **0 cases of reuse detection** in server logs, `token_version` unchanged, no sign-out. |
| **No data leaking between schools** | Test person with accounts at schools A and B on one installation. Push for A while B is active; switch; deep link to A's student id while B is active; exchange code from A's session used after switching to B. | B's session never shows A's data (404/403). Pushes route only to the subscribing school user. The old code fails. RLS tests for the new tables pass (`tests/`). |
| **No regression in the browser app** | The full pytest suite + manual smoke test in desktop Chrome, Safari on iOS and Chrome on Android with `MOBILE_APP_ENABLED` off, then on. | All tests green (last baseline 4,095 passed). Login, silent refresh, logout, share and push behave exactly as before in the browser. |
| Logging | grep server, app, Sentry and Redis-monitor output | No tokens, codes or passwords |

## Deliverables

- A working staging build on both phones (internal TestFlight + Play internal testing).
- Server endpoints with unit and integration tests (tenant isolation included). **No merge to `main`** until the architecture is approved after the POC.
- `docs/mobile/poc-report.md`: results for every test above, measurements, screen recordings, answers to Q-01 to Q-10, any design changes, go/no-go.

## Exit criteria (go)

1. Tests 1–12 and every security/regression check pass on both phones.
2. There are no unresolved findings rated High.
3. The start-up target is met, or there is a clear fix for it.

**No-go:** if test 4, the bridge-isolation check or the refresh-race check cannot pass, stop and revisit ADR-0002/0003 before building more.

## Estimate

**4–6 weeks** for one developer, excluding waiting for the accounts:
- the shell, signed login and exchange take about half;
- push on both platforms about a week;
- real-device testing and the report about a week.
