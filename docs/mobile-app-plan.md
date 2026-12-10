# ClassUp Android and iOS apps: architecture plan

> **Superseded** by `docs/mobile-architecture-assessment.md` (revision 2) and `docs/mobile/`. Kept for history.

Date: 2026-12-09. Status: **proposal, nothing built.** The owner rules on the decisions in §11 before work starts.

## 1. Summary

Ship **one ClassUp app for every school**, on Android and iOS. It should be a **native shell around the existing server-rendered web app**, built with **Capacitor**. It should add native features where the browser falls short:

- push notifications
- biometric unlock
- the camera
- the share sheet, which shares the real PDF
- links that open in the app
- a dependable offline register

The work is mostly done already. ClassUp is a PWA with web push. It has an offline attendance queue, rotating refresh tokens, and a parent portal redesigned to look and feel like an app (`docs/parent-portal-mobile-redesign.md`). A rewrite in React Native or Flutter would mean building every screen twice and keeping them in step with Jinja forever. One developer can't sustain that.

**Push notifications pay for the work.** Each WhatsApp template message costs money and push costs nothing. A parent who has the app gets push first. WhatsApp becomes a fallback only for urgent messages, or for parents who never open the app.

Estimate: **about 6–8 weeks** to a first store release for parents and teachers. A small budget from the start of the work through the first release is in §10.

## 2. What we build on

| Already there | Where | What the app gets from it |
|---|---|---|
| Server-rendered pages for every role, mobile-first, 44px touch targets | `app/templates`, `app/web` | The app's screens, unchanged |
| Every action goes through the REST API with a standard response wrapper | `app/api/v1/*` | Native features call the same endpoints |
| Access token, plus a refresh token that can be used only once | `app/api/v1/auth.py` (`/refresh`) | The login stays secure on the phone (§5) |
| PWA: manifest and a privacy-safe service worker that never stores pages, PDFs or API data | `app/static/sw.js`, `pwa.js` | An offline page, fast static files, the same privacy rule |
| Web push through VAPID, `push_subscriptions` table | `push_service.py`, `api/v1/push.py` | Becomes one channel in a multi-channel push service (§6) |
| Offline attendance queue in IndexedDB, idempotent sync | `static/js/attendance-sync.js` | Works in the app's web view unchanged |
| Every notification goes through one gate | `parent_notifier` | Where the "push first, WhatsApp as fallback" rule lives |
| Login links keep `?next=` | `_require_auth` | The same rule makes app links land on the right page |
| Native share of the PDF itself | `share.js`, memory rule | The native share sheet replaces the Web Share API |

**Gaps the app work has to fill:**

- **No self-service account deletion.** Apple requires it for any app with accounts (guideline 5.1.1(v)), and Google Play now requires it too.
- No native push tokens (FCM/APNs).
- No app-link verification files.
- No minimum-version check to force an update.

## 3. Options considered

| Option | What it is | Verdict |
|---|---|---|
| **A. Capacitor shell over the live web app** | A native app whose web view loads ClassUp, with plugins for push, biometrics, camera, share, files and links | **Chosen.** Every screen already exists, and server releases update the app instantly with no store review. Native code stays small. |
| B. Better PWA only | "Add to home screen" | Keep it, but it isn't enough. You can't find it in the stores, iOS push only works once installed and most parents never install it, and there's no biometric unlock or proper share. |
| C. React Native / Expo, or Flutter, against the REST API | Fully native screens | **Rejected for now.** It roughly doubles the user-interface work. Every feature (fees, reports, events, year end…) would be built twice, and a parent on a new screen would see different rules from the web. Revisit only if web-view performance on cheap Android phones fails the targets in §8. |
| D. Fully native (Kotlin + Swift) | Two separate code bases | Rejected. That's three front ends for one developer. |
| E. Hotwire / Turbo Native | A web shell with native navigation | Not a fit: ClassUp doesn't use Turbo. |

**Way out:** Capacitor lets us replace any single screen with a native one later, for example a Messages screen if chat ever needs to feel truly native. Option A doesn't trap us.

## 4. Target architecture

```
┌──────────────────────── ClassUp app (one store listing per platform) ─────┐
│  Native layer (Capacitor 7)                                               │
│   • Push: FCM on Android, APNs through FCM on iOS → device token          │
│   • Secure storage (Keystore / Keychain): refresh token, device id        │
│   • Biometric unlock (local gate; the server never sees biometrics)       │
│   • Camera / photo picker → existing upload API                           │
│   • Share sheet with the PDF bytes, file save                             │
│   • App Links / Universal Links → open the path in the web view           │
│   • Version check at start → "update required" screen                     │
│  Bridge: window.ClassUpNative (small JS API; missing in the browser)      │
│  WebView: https://<env>.classup.co.za  (the same pages, cu-app body class)│
└───────────────────────────────────────────────────────────────────────────┘
            │ HTTPS (cookies in the web view; bearer token for native calls)
┌───────────▼───────────────────────────────────────────────────────────────┐
│ ClassUp server (unchanged apart from the items below)                     │
│  + device_tokens table + /api/v1/devices (register / unregister)          │
│  + push_service: channels WEB_PUSH | FCM ; parent_notifier: app first     │
│  + /api/v1/app/config  (min version, feature flags, store links)          │
│  + /.well-known/assetlinks.json, /.well-known/apple-app-site-association  │
│  + account deletion (self-service, POPIA-aligned)                         │
└───────────────────────────────────────────────────────────────────────────┘
```

**One app for every school, not one app per school.** Signing in by email picks the school, as on the web, and the school's name and colours load after login. A separately branded app for one school per store listing could be a paid extra later. Each one means a separate store listing, separate review and separate signing keys.

**Builds:** two app variants, `staging` and `production`. Each has its own bundle ID, server address and Firebase project. Testers install the staging build through TestFlight and the Play internal testing track. Production stays separate, as it is today.

**Who the app is for:**
- **Parents:** the main audience.
- **Teachers:** register, reports and photos.
- **School admins and the super admin:** the app works for them, but admin screens are designed for desktop and stay on the web. The app doesn't hide them; it just doesn't add native features for them.

## 5. Login and sessions

- **The web view uses the cookie login it uses today.** The login page is the same page. The app's web view keeps its own cookie store, separate from the phone's browser.
- **Native calls use bearer tokens.** Registering a device or unregistering it on logout uses a bearer token. On login, the page passes the tokens to the native layer through the bridge. The refresh token goes into Keystore or Keychain; it never goes into localStorage.
- **Biometric unlock is a local gate.** After a period of inactivity, the app asks for Face ID or a fingerprint before showing the web view. It doesn't replace the server login and the server never receives anything biometric. It can be switched on and off per device; on is recommended for teachers and admins, who see other people's children.
- **On a shared phone, logout clears everything:** cookies, secure storage and the device's push token on the server, plus the existing service worker cache wipe. This keeps the same privacy rule as `sw.js`.
- **Refresh tokens are already rotating and single-use.** The native layer must handle a "token already used" answer by signing out cleanly.

## 6. Push notifications (where the money is saved)

**Data model.** New table `device_tokens`, scoped to the school (it has `tenant_id`):

| Column | What it holds |
|---|---|
| `id`, `tenant_id`, `user_id` | Standard keys |
| `platform` | ANDROID or IOS |
| `token` | The FCM token, unique |
| `app_version` | The installed app version |
| `device_label` | A name for the phone |
| `last_seen_at` | When the app last checked in |
| `revoked_at` | Set when the token stops working |

This sits next to the existing `push_subscriptions` table; it doesn't replace it.

**Sending.** `push_service.send(user, notification)` sends to every active channel the user has: web push and FCM. Through FCM, Android delivers directly and iOS goes through APNs. FCM is free.

**Stale tokens.** A token FCM reports as `UNREGISTERED` gets `revoked_at` set, and tokens not seen for 60 days are pruned. A cleanup job runs daily from `app/job_definitions.py`.

**Which channel gets used.** This rule goes in `parent_notifier`:

| Notification | App installed and token active | No app |
|---|---|---|
| Routine: report ready, photo, invoice sent, event invitation | **Push only** | WhatsApp or email, as today |
| Urgent: absence, URGENT or EMERGENCY announcement, overdue reminder | Push **and** WhatsApp | WhatsApp or email |

The school can change this per category. The default should save money without risking a missed emergency. Every skipped send is logged with its reason, as the existing gate does.

**Message content.** The visible text stays generic for privacy, for example "New message from Grade 3 teacher". Tapping it opens the deep link path, and the details load after the app is unlocked. A child's name or a medical detail never appears on the lock screen.

**Tracking delivery.** The existing outbox / `notification_outbox_sweep` pattern covers retries and keeps the "sends never raise" rule.

## 7. Native features (first release)

| Feature | How | Server change |
|---|---|---|
| Push and notification taps | `@capacitor/push-notifications` with FCM | §6 |
| Links that open in the app | Android App Links + iOS Universal Links | Two `.well-known` files and an `?app=1`-safe `next=` |
| Biometric unlock | Community biometric plugin + secure storage | None |
| Camera and photo upload | `@capacitor/camera` → existing `/api/v1/files/upload` | None |
| Share a PDF (statement, report card, invoice) | Native share with the PDF bytes; save to Files / Downloads as the fallback | None; follows the PDF sharing rule |
| Offline register | The existing IndexedDB queue + resend when the app comes back to the foreground | None |
| Forced update | `/api/v1/app/config` → "update required" screen | New public endpoint |
| Haptics and status bar | Small Capacitor plugins | None |

**Not in the first release:**
- Tap-to-pay
- Home-screen widgets
- A watch app
- An offline cache of pages: this would break the privacy rule
- Native chat screens

## 8. Quality targets

| Metric | Target | How we check |
|---|---|---|
| Cold start to usable home, mid-range Android (e.g. Galaxy A14) on 3G | ≤ 3.5 s | Play Console vitals, manual tests |
| Crash-free sessions | ≥ 99.5% | Sentry (Capacitor SDK) |
| A push sent that is never delivered (excluding revoked tokens) | < 1% | Outbox counts vs FCM responses |
| WhatsApp template sends per active parent each month | −50% within 3 months of launch | WhatsApp send log, before and after |
| Store rating | ≥ 4.3 | Store dashboards |

The speed plan's existing work keeps the pages small: prebuilt Tailwind, load-only-what-you-read, immutable static files. A web view adds roughly 0.5–1 s to a cold start over the browser, which is why the target is 3.5 s.

## 9. App store rules

| Rule | Risk | How we handle it |
|---|---|---|
| Apple 4.2: apps that are just a website | **Medium.** The main rejection risk for shell apps. | The first release must ship real native features: push, biometrics, camera, native share, app links, offline register. The review notes should point them out. |
| Apple 5.1.1(v), Google Play: account deletion | Rejected without it | Build "Delete my account" for parents and teachers. It follows the existing orphan-cleanup rules (soft delete, then purge on schedule). A web page for deletion requests is also needed for Google. |
| Apple 3.1.1: in-app purchase | School fees are payments for real-world services, which are exempt. The school's own ClassUp plan is bought by a business. | **iOS hides the "upgrade plan" button.** A school whose plan has lapsed sees "Ask your school administrator". No prices or purchase links for ClassUp's plans. |
| Children's data | ClassUp is for parents and staff, not children | Don't list it in the Kids category. Fill in the privacy labels (Apple) and the data safety form (Google) correctly. The POPIA notice links to the privacy policy. |
| Developer accounts | Use an **organisation** account so the listing shows the company name | Apple: $99/year, needs a D-U-N-S number (takes weeks, so **start now**). Google: $25 once, organisation verification. |

## 10. Delivery plan

**Phase 0: foundations (week 1, server only, can start now)**

1. Register the developer accounts. Apply for the D-U-N-S number first.
2. `/api/v1/app/config` and the `.well-known` link files.
3. Self-service account deletion: API, web page and tests. The web needs this anyway for POPIA.
4. The `device_tokens` table and migration, `/api/v1/devices`, and the FCM channel in `push_service`. FCM credentials go in `system_settings`, like the WhatsApp settings.

**Phase 1: shell (weeks 2–3)**

1. A new repository `classup-mobile` with Capacitor 7, the staging and production variants, icons and the splash screen in ClassUp colours.
2. The `window.ClassUpNative` bridge and a `cu-app` body class. Hide the PWA install prompts in the app.
3. Login handover to secure storage, logout clean-up, biometric unlock.
4. Push registration, notification taps opening deep links.

**Phase 2: native features (weeks 4–5)**

1. Camera upload, native PDF sharing, offline register resend on resume.
2. The "push first" rule in `parent_notifier` with per-school settings.
3. iOS rules: the plan-upgrade button hidden, privacy labels.
4. Sentry and a basic opt-in analytics event for app opens.

**Phase 3: testing and release (weeks 6–8)**

1. Builds through GitHub Actions + Fastlane, or Codemagic, which builds iOS without owning a Mac. **Signing keys stay in the CI's secret store**, never in the repository.
2. Internal testing: TestFlight and the Play internal track, with the staging build, using the staging testers already approved for WhatsApp v2.
3. A device test pass: low-end Android, iPhone SE size, Android 10+, iOS 16+.
4. Store submissions. **Plan for one round of Apple rejection.**
5. Phased Play rollout (10% → 50% → 100%), Apple phased release.

**Testing (CLAUDE.md rules):**
- **Server:**
  - unit and integration tests for devices, push channels, the channel rule in `parent_notifier`, app config and account deletion;
  - tenant isolation for `device_tokens`;
  - checks that the `.well-known` files have the right structure.
- **App:**
  - a TypeScript unit test for the bridge;
  - one automated smoke test per platform (log in → home → open a notification link) with Maestro.
- **Coverage:** server coverage stays ≥ 80%.

**Costs**

| Item | Cost |
|---|---|
| Apple developer program | $99/year |
| Google Play | $25 once |
| FCM | Free |
| Codemagic | Free tier, ~$0–50/month while releasing |
| Sentry | Free tier at first |

Offsetting this, WhatsApp template fees go down (§6).

**Rough effort:** about 6–8 weeks for one developer with Claude doing most of the code, plus waiting time for the D-U-N-S number and the first Apple review.

## 11. Decisions for the owner

1. **Approach:** Capacitor shell over the web app (recommended) or full native screens (React Native or Flutter)?
2. **Who goes in the first release:** parents + teachers (recommended), or parents only?
3. **Push first:** routine notifications go by push only when the app is installed, with WhatsApp kept for urgent ones (recommended). Or keep WhatsApp for everything?
4. **Branding:** one ClassUp app for every school (recommended), or a branded app per school as a paid extra later?
5. **Developer accounts:** which company's name goes on the store listing? D-U-N-S applications take 1–3 weeks.
6. **Lowest supported versions:** Android 10+ / iOS 16+ (recommended). Older phones still have the web app.
7. **Release timing:** after the WhatsApp go-live on 1 Jan 2027 (recommended, so the two releases don't overlap), or in parallel?

## 12. Risks

| Risk | Likelihood | Mitigation |
|---|---|---|
| Apple rejects the app as "just a website" | Medium | Native features in release 1, clear review notes, a demo account for the reviewer |
| The web view is slow on cheap Android phones | Low–Medium | Speed plan work already done; measure in Phase 3. A native screen only where needed. |
| Push gets lost, so a parent misses an emergency | Low | Urgent notifications always go to WhatsApp too; delivery is counted |
| A refresh token is stolen from a rooted phone | Low | Keystore/Keychain, single-use rotation, a device list where the parent can sign other devices out |
| One developer looking after three platforms | Medium | Only the shell is native; all features stay on the server |
| Store rules change around fees and payments | Low | Parent PayNow is already on hold; plan purchases stay on the web |
