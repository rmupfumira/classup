# ClassUp on Android and iOS: architecture assessment (revision 2)

| | |
|---|---|
| **Date** | 2026-12-09 |
| **Status** | Proposal for review. Nothing is implemented. |
| **Replaces** | Revision 1 of this file and `docs/mobile-app-plan.md` |
| **Companion documents** | All in `docs/mobile/`: decision records `adr/0001`–`0007`, `poc-plan.md`, `risk-register.md`, `roadmap.md` |

**How this document marks claims**

| Tag | Meaning |
|---|---|
| **[Code]** | Checked in this repository (`azure` branch, commit f1d60d7) |
| **[Docs]** | Checked in official Capacitor, Apple or Google documentation or source code, December 2026. URLs are in §13. |
| **[Design]** | A proposal, not yet tested |
| **[Open]** | An unresolved question. Section 12 lists them, and the proof of concept (POC) answers them. |

**Corrections to revision 1**

| Revision 1 said | Corrected | Why |
|---|---|---|
| Capacitor 7 | **Capacitor 9** (released 30 Nov 2026): iOS 16+, Android minSdk 26, target API 37 | [Docs] Capacitor support policy |
| Native tab bar with one web view per tab | **One web view, role-aware tab bar rendered by the server.** A native tab bar is deferred (ADR-0006). | [Docs] No supported multi-web-view hosting. Ionic Portals is commercial, and Ionic stopped selling it to new customers in Feb 2025. |
| Web push already delivers notifications | **No business event sends push today.** Only the admin and self test endpoints call `push_service.send_to_user`. | [Code] `grep` of callers |
| Approval percentages | Removed. They weren't evidence-based. | §8 replaces them with the specific rules and how we meet each |
| "TestFlight early = early approval" | **TestFlight Beta App Review isn't App Store approval** | [Docs] App Store Connect help |
| "Hide subscription on iOS" | Rewritten in §8.4 after reading Apple 3.1.3(c) and Google's payments policy | [Docs] |
| Self-service deletion, any style | **Delete the login and personal data; the school keeps its records** (§8.5) | [Docs] Apple: deactivation alone is "insufficient" |
| 8–10 weeks | **POC 4–6 weeks, then about 4–5 months to production** (`roadmap.md`) | Login redesign, push, device testing and review were underestimated |

---

## 1. Recommendation

The direction you agreed is sound: Capacitor, the existing FastAPI + Jinja2 application, no rewrite, all business rules on the server. **It only works with a specific set of controls**, because a remote page that can call native features is a security boundary. The design is:

1. **One web view loads ClassUp's own domain** through `server.url`.
   - That domain is the only origin the Capacitor bridge serves.
   - **Nothing else may load in the main web view.** On iOS that is enforced with App-Bound Domains; on Android with Capacitor's origin-restricted bridge.
2. **Native code owns the parts that must be dependable:**
   - the login tokens (Keychain/Keystore, signed by a key bound to the installation);
   - push registration and taps;
   - links into the app;
   - the Android back button;
   - the biometric lock;
   - the offline and error screens;
   - file download and share.
3. **Pages ask, native decides.** Pages call one small first-party plugin (`ClassUpNative`) with a short list of operations. They do not get general-purpose plugins (HTTP, Filesystem, Cookies).
4. **The web view never holds a refresh token.** It receives a short-lived access cookie through a one-time exchange code. This removes the refresh race that, with today's reuse detection, would sign the user out on every device (§4.1).
5. **Installations, signed-in sessions and push subscriptions are separate records.** An installation belongs to no school. Sessions and push subscriptions belong to one school's user record, so tenant isolation stays where it is today.
6. **Push becomes a channel of the existing notification outbox.** It isn't a second notification system.
7. **Offline in v1 means the register keeps working when the signal drops,** using the existing IndexedDB queue. Nothing else is cached.

**Where this approach is appropriate:**
- forms and record views;
- reports;
- fees and statements;
- admin screens;
- messaging threads;
- anything that changes often.

These are about 95% of ClassUp's screens, and building them once is the main benefit.

**Where it limits us:**
- **Cold start with no connection.** The register can't be opened offline from a cold start (§6).
- **Transitions.** Moving between screens is a full page load, not a native transition.
- **Navigation chrome.** It is drawn by the server inside the web view.
- **Review risk.** Apple may still judge parts of the app as a website, and Capacitor's source says `server.url` "is not intended for use in production" (§3.6, R-01, R-02).

If the POC or a usability test shows one of these is unacceptable for a high-traffic screen, **that screen becomes native on its own**. The architecture allows this without a rewrite.

---

## 2. What the code shows (all [Code])

### 2.1 Front end

| Fact | Evidence |
|---|---|
| No Next.js, React or TypeScript; the only `package.json` is Railway tooling | `package.json`: "The app itself has no Node dependencies" |
| 227 Jinja templates (49,782 lines); 179 inline `<script>` blocks with a CSP nonce | `app/templates/**`, `app/middleware/csp.py` (nonce per request, no `unsafe-inline`, `frame-ancestors 'none'`) |
| Pages are built on the server; 35 of the 39 web modules call services directly | e.g. `app/web/dashboard.py` imports `get_attendance_service`, `get_report_service` |
| Writes go through `/api/v1` via `ClassUp.fetch`; a 401 redirects to `/login?message=session_expired` | `app/static/js/app.js:51-53` |
| A role-aware bottom tab bar for phones, for every role | `app/templates/components/_mobile_nav.html:41` (`cu-tabbar md:hidden`) |
| One `/dashboard` route renders per role | `app/web/dashboard.py:359` and `_get_*_dashboard_data` |
| 10 file inputs, none using `capture=` | `grep` of `app/templates` |
| Prefetch rules for the sidebar and tab bar | `components/_speculation_rules.html` |
| PWA: service worker v12 never stores pages, PDFs or API data | `app/static/sw.js` header |
| Offline register: IndexedDB events, idempotent `POST /api/v1/attendance/events/sync`, results per event, tagged with the user, synced events pruned after 36 h | `app/static/js/attendance-sync.js`, `app/api/v1/attendance.py:153`, `AttendanceEvent` model |
| Safe `next=` handling | `app/web/_parent_context.py:72` `safe_next_path` |

### 2.2 Login and sessions

| Fact | Evidence |
|---|---|
| One login path for the web form and the API. Several schools per email are handled with a school chooser (`MultipleTenantsException`). Lockout per account. TOTP 2FA with backup codes. | `app/services/auth_service.py:107`; `app/models/user.py` (`totp_*`) |
| Access JWT: 60 min (capped by `jwt_access_token_max_minutes`); claims `sub, tenant_id, role, name, exp, iat, jti, type, tv` | `app/config.py:248-249`, `app/utils/security.py:68` |
| Refresh JWT lifetime, sliding: parents 90 days; staff 30 days with "remember me", 24 h without | `app/utils/auth_cookies.py` `refresh_lifetime` |
| Cookies `access_token` and `refresh_token`: HttpOnly, `SameSite=Lax`, `Secure` in production, `path=/` | `app/utils/auth_cookies.py` |
| **Silent refresh:** when the access cookie has expired and a refresh cookie is present, `AuthMiddleware` rotates it on the request | `app/middleware/auth.py:141-152` |
| **Each refresh token works once.** Presenting it again within 30 s returns the same new pair; **after that it is treated as theft and `token_version` is bumped, which revokes every session the user has** | `auth_service.refresh_token` (~lines 756–828); `jwt_refresh_reuse_grace_seconds=30` |
| `token_version` is checked on every request through a short-lived cache, and bumping it signs out everywhere | `app/services/token_version.py`, `auth.py:130-137` |
| Logout burns the refresh token | `revoke_refresh_token` |
| Switch school: new tokens for the *other user record* of the same person (linked by `users.person_id`). If the target school needs 2FA the current session hasn't done, an MFA challenge comes first; the old session is revoked once the switch completes. | `auth_service.switch_school:338`, `app/services/school_join_service.py`, `app/web/auth.py:901`, `app/api/v1/auth.py:783` |
| **No CSRF token middleware.** The defence is `SameSite=Lax` plus JSON APIs that browsers can't send cross-site without CORS. | `app/middleware/*` (no CSRF module) |
| WebSocket uses a one-off ticket (cookie or bearer) | `app/api/v1/websocket.py` |

### 2.3 Tenancy, permissions, data

| Fact | Evidence |
|---|---|
| Each school is a tenant; `TenantScopedModel` requires `tenant_id` | `app/models/base.py:60` |
| **Postgres row-level security** per tenant, with `rls_bypass` / `account_scope` for audited exceptions | `alembic/versions/20261202_000101_tenant_rls.py`, `app/utils/rls.py` |
| Roles: `SUPER_ADMIN`, `SCHOOL_ADMIN`, `TEACHER`, `PARENT`. No campus, school-group or group-admin model. | `app/models/user.py:24-30` |
| Permissions through `require_role`, `require_feature`, `require_staff`, `PermissionChecker` | `app/utils/permissions.py` |
| `/api/v1` only | `app/api/v1` |

### 2.4 Notifications and jobs

| Fact | Evidence |
|---|---|
| In-app `notifications` (tenant, user, student, type, reference, read and archive state) | `app/models/notification.py:140` |
| `notification_outbox`: channels **EMAIL and WHATSAPP only**; statuses PENDING/SENDING/SENT/SKIPPED/FAILED/DEAD; `UNIQUE(tenant_id, dedupe_key)`; attempts, `next_attempt_at`, `locked_until`, `provider_message_id`, `delivered_at` | `app/models/notification_outbox.py` |
| Per-user preferences `users.notification_prefs` = `{event: {email, whatsapp}}`, plus master opt-ins | `app/models/user.py:130-139` |
| VAPID web push service, `push_subscriptions` (tenant-scoped: endpoint, keys, `last_seen_at`). **No business event calls it.** | `app/services/push_service.py`, `app/models/push_subscription.py`; callers are only `api/v1/push.py:217` and `api/v1/admin.py:748` |
| Realtime WebSocket fan-out | `app/services/realtime_service.py` |
| Jobs: arq registry, `for_each_tenant`, outbox sweep | `app/jobs.py`, `app/job_definitions.py` |
| Deactivation exists for teachers and parents; **no self-service deletion** | `app/services/user_service.py:265, 540` |
| Audit middleware records path and method of writes | `app/middleware/audit.py` |

---

## 3. Loading remote ClassUp pages in Capacitor (ADR-0002)

### 3.1 How the bridge behaves [Docs, from Capacitor 9 source]

| Behaviour | iOS | Android |
|---|---|---|
| Bridge injected at document start | Every **main-frame** page, **from any origin** (`WKUserScript`, `forMainFrameOnly: true`, no origin filter) | Only the app origin (`server.url`) via `addDocumentStartJavaScript(…, {allowedOrigin})` |
| Origin check on plugin calls | **None** (`WebViewDelegationHandler` doesn't check the frame origin) | `addWebMessageListener` with allowed-origin rules: app origin + `allowNavigation` hosts; main frame only. `useLegacyBridge` removes the rules. |
| `allowNavigation` remote page gets the bridge | Yes | Not on modern WebViews |
| On every navigation | `bridge.reset()`: all JS listeners dropped | `bridge.reset()`: all JS listeners dropped |
| Events held until a listener exists | `appUrlOpen`, `pushNotificationActionPerformed` | Also `backButton`, `pushNotificationReceived`, `registration` |
| Links outside allowed hosts | Cancelled and opened in the system browser | `ACTION_VIEW` → system browser |
| Third-party cookies | Blocked since iOS 14 unless App-Bound Domains | Not enabled by core |

### 3.2 Configuration [Design]

```ts
// mobile/capacitor.config.ts (production; staging differs only in host and appId)
const config: CapacitorConfig = {
  appId: 'za.co.classup.app',
  appName: 'ClassUp',
  webDir: 'www',                       // bundled: offline/error page + splash only
  server: {
    url: 'https://app.classup.co.za',  // bridge origin == the only content origin
    cleartext: false,
    // allowNavigation: intentionally EMPTY
    errorPath: 'offline.html',         // [Open] confirm in POC (Q-03)
  },
  ios: {
    limitsNavigationsToAppBoundDomains: true, // + Info.plist WKAppBoundDomains = [app.classup.co.za]
    contentInset: 'never',
  },
  android: {
    useLegacyBridge: false,            // keep the origin-checked bridge
    webContentsDebuggingEnabled: false,// true only in the staging build
  },
  plugins: {
    CapacitorHttp: { enabled: false }, // pages use fetch(); no native HTTP from JS
    CapacitorCookies: { enabled: false },
  },
};
```

**Rules that go with the configuration:**

1. **No third-party origin ever loads in the main web view.**
   - Signed file links (R2/Azure Blob), payment providers, help pages and external links open in the system browser, or in `@capacitor/browser` (SFSafariViewController / Custom Tabs, which have **no bridge**).
   - Documents the app should keep go through native download (§7).
   - This matters most on iOS, where any main-frame page would get the bridge.
2. **Installed plugins are the attack surface.** Every installed plugin can be called by any page on the app origin. The list is pinned:
   - `@capacitor/app`, `push-notifications`, `browser`, `share`, `file-transfer`, `network`, `splash-screen`, `status-bar`/`system-bars`;
   - the local `ClassUpNative` plugin.
   - **Not installed:** Filesystem with broad write access, CapacitorHttp, Cookies, and the community secure-storage plugins, which would expose tokens to JS. `ClassUpNative` stores tokens natively and never returns them.
3. **Cross-site scripting on the app origin now means native access.** The existing nonce CSP is kept and treated as a release blocker. `native.js` never calls `ClassUpNative` operations with page-supplied URLs; it passes server-relative paths, which native code validates (`^/[A-Za-z0-9/_\-.]*$`, same origin).

### 3.3 Calling native features from remote pages

- **Listeners are wiped on every page load,** so **anything that must be dependable is handled in native code**, not in page listeners:
  - push taps;
  - opening links;
  - the back button;
  - foreground and background changes;
  - session renewal.
- **Pages only send requests:** share this file, open this document, ask for notification permission, log out, switch school, renew session.
- The adapter is `app/static/js/native.js`, loaded from `base.html`:

```js
// app/static/js/native.js  (sketch)
const N = window.Capacitor?.isNativePlatform?.() ? window.Capacitor.Plugins.ClassUpNative : null;
export const ClassUpApp = {
  available: !!N,
  async shareDocument(path, title) {        // server-relative path only
    if (!N) return webShareFallback(path, title);   // today's share.js behaviour
    return N.shareDocument({ path, title });
  },
  async renewSession(next) { return N?.renewSession({ next }); },
  // …
};
```

- **In a normal browser** `window.Capacitor` is undefined, so every call falls back to today's behaviour. That keeps the web app working exactly as before.

### 3.4 Login across full page loads [Design]

- The web view's login lives in an **HttpOnly access cookie** set by the exchange endpoint (§4). Cookies survive full page loads, as they do in any browser.
- The web view has **no refresh cookie**, so `AuthMiddleware` has nothing to rotate silently.
- **When the access cookie expires:**
  - a page request gets a redirect to `/app/renew?next=…` instead of `/login`, because the app marker cookie is present;
  - an API call gets a 401, and `ClassUp.fetch` calls `ClassUpApp.renewSession()` instead of redirecting.
- **Renewal itself:** native refreshes (signed), gets a new exchange code and hands it to the page, which exchanges it and continues.

### 3.5 Navigation and history [Design]

- History is the web view's own back/forward list.
- **Android back button**, handled natively:
  1. If the current path is a tab root from the server's navigation manifest, minimise the app.
  2. Otherwise, if the web view can go back, go back.
  3. Otherwise, go to the role's home.
- **iOS:** edge-swipe back gesture on the web view. The `allowsBackForwardNavigationGestures` setting needs checking (Q-05).
- **Links into the app and push taps:** native validates the path and the target school (§5.5), then loads `https://app.classup.co.za{path}` in the web view.

### 3.6 Why `server.url` is acceptable here, and its risks

- **What the docs say:** Capacitor's source comments say `server.url` and `allowNavigation` are "not intended for use in production". The Live Reload guide only warns not to commit dev config. No official doc forbids it [Docs].
- **What we rely on:**
  - documented behaviour: injection on the app origin, the Android origin rules, App-Bound Domains on iOS;
  - a pinned Capacitor major, so upgrades are deliberate and re-run the POC security tests.
- **Fallback if Capacitor drops or breaks remote loading** (R-02):
  1. a thin first-party WKWebView / Android WebView host with the same `ClassUpNative` contract (the contract doesn't depend on Capacitor internals);
  2. or bundled local pages for the native frame plus `allowNavigation`. Only an option on Android, where the bridge wouldn't reach remote pages anyway.

---

## 4. Login and sessions (ADR-0003)

### 4.1 Why the design is shaped this way

- **The race is real.** Today, if two holders present the same refresh token more than 30 s apart, ClassUp bumps `token_version` and the user is **signed out on every device** [Code].
- If the native layer and the web view both refreshed (native from Keychain, the web view through `AuthMiddleware`'s silent refresh), a slow network or a backgrounded app could trigger exactly that.
- **So exactly one party holds and rotates the refresh token: native.**

### 4.2 Records [Design]

| Table | Scope | Columns (key ones) |
|---|---|---|
| `app_installations` | **Platform-wide (no `tenant_id`)** | `id` (UUID7), `platform` (IOS/ANDROID), `public_key` (P-256, SPKI), `app_version`, `os_version`, `push_provider`, `push_token` (nullable, unique), `push_token_updated_at`, `created_at`, `last_seen_at`, `revoked_at` |
| `device_sessions` | **Tenant-scoped + RLS** | `id` (= `sid` claim), `tenant_id`, `user_id`, `installation_id` FK, `created_at`, `last_refreshed_at`, `expires_at`, `revoked_at`, `revoked_reason`, `capabilities` (JSONB) |
| `app_push_subscriptions` | **Tenant-scoped + RLS** | `id`, `tenant_id`, `user_id`, `installation_id` FK, `created_at`, `revoked_at`. `UNIQUE(installation_id, user_id)` |

**An installation stores no personal data.** The public key lives inside the device's secure hardware; the private key never leaves it:
- **iOS:** Secure Enclave, `kSecAttrTokenIDSecureEnclave`.
- **Android:** Android Keystore, StrongBox when available.

### 4.3 Endpoints [Design]

| Endpoint | Auth | What it does |
|---|---|---|
| `POST /api/v1/app/installations` | none; rate-limited | Register `{platform, public_key, app_version, os_version}` and get back `{installation_id}`. A reinstall gets a new installation. |
| `PUT /api/v1/app/installations/{id}/push-token` | installation signature | Record a new or rotated FCM token; works with no user signed in |
| `POST /api/v1/auth/login` *(existing)* | as today | With `X-ClassUp-Installation` + signature headers, it also creates a `device_session` and puts `sid`/`iid` into the tokens. Responses for the school chooser, MFA and lockout are unchanged. |
| `POST /api/v1/auth/login/mfa`, `POST /api/v1/auth/switch-school` *(existing)* | as today + signature | Same additions |
| `POST /api/v1/auth/refresh` *(existing)* | refresh token + signature when the token has `iid` | Rotation unchanged. **A refresh token carrying `iid` is refused without a valid installation signature.** |
| `POST /api/v1/auth/app-session/code` | bearer access token (with `sid`) + signature | Returns `{code, expires_in: 30}` |
| `POST /api/v1/auth/app-session/exchange` | the code (JSON body); `Origin` must equal `APP_BASE_URL`; header `X-ClassUp-App: 1` | Uses up the code and sets the HttpOnly `access_token` cookie (with `sid`) and the HttpOnly `cu_app=1` marker. **Never sets a refresh cookie.** Returns 204. |
| `GET /app/renew?next=` | none | A small Jinja page: calls `ClassUpApp.renewSession(next)`, exchanges, then `location.replace(safe_next_path(next))` |
| `GET /api/v1/app/sessions`, `DELETE /api/v1/app/sessions/{sid}` | user | "My devices" list and per-device sign-out; also on the web |
| `POST /api/v1/auth/logout` *(existing)* | as today | Also revokes `sid` and that installation's push subscription for this user |

**The installation signature.**

- **Headers:**
  - `X-ClassUp-Installation: <id>`
  - `X-ClassUp-Timestamp: <unix seconds>`
  - `X-ClassUp-Nonce: <128-bit random>`
  - `X-ClassUp-Signature: ECDSA-P256-SHA256(id | ts | nonce | method | path | sha256(body))`
- **Server checks:**
  - the timestamp is within ±120 s;
  - the nonce hasn't been seen before, stored in Redis for 5 min.
- **Effect:** a copied refresh token is **useless without the device's hardware key**.

### 4.4 Lifetimes [Design]

| Credential | Lifetime | Where |
|---|---|---|
| Native refresh token | As today: parent 90 days sliding; staff 30 days sliding ("remember" is always on in the app because of the biometric lock) | Keychain `AfterFirstUnlockThisDeviceOnly` / Keystore-wrapped. Never in JS. |
| Native access token | 60 min (existing cap) | Native memory only |
| Web view access cookie | 60 min, same token type plus `sid` | Web view cookie store, HttpOnly |
| Exchange code | **30 s, single use** | Redis: key `appx:{sha256(code)}` → `{sid, user_id, tenant_id, iid, tv}`, consumed with `GETDEL` |
| Installation signature | ±120 s, nonce stored 5 min | Redis |

### 4.5 Replay, CSRF and leaks [Design]

**The exchange code:**
- 256-bit random and stored only as a hash.
- Bound to `sid`; the exchange also re-checks that the session isn't revoked and that `tv` is current.
- **Single use**, through an atomic `GETDEL`.
- **Never in a URL.** It goes from native → page through the plugin result → a POST body.
- Excluded from logging: the audit middleware records only path and method [Code]. A POC test confirms nothing logs request bodies, including Sentry breadcrumbs.

**The exchange endpoint:**
- **JSON only**, so a cross-site POST needs a CORS preflight, which is refused.
- **`Origin` must equal `APP_BASE_URL`**; requests without `Origin` are refused.

**Wider CSRF:** the app doesn't change today's CSRF posture. Adding a CSRF token for the 20 HTML form POSTs is a separate web-hardening item (R-14) and doesn't block mobile.

### 4.6 Logout, revocation and expiry [Design]

| Event | Native | Web view | Server |
|---|---|---|---|
| **User taps Sign out** | `ClassUpNative.logout()` → call `/auth/logout` (signed); wipe Keychain/Keystore tokens | Clear cookies and site data (`WKWebsiteDataStore.removeData` / `CookieManager.removeAllCookies` + `WebStorage.deleteAllData`) after the offline-queue check (§6) | Burn the refresh token, revoke `sid`, revoke that user's push subscription on this installation |
| **Sign out while offline** | Wipe local tokens and site data; queue a signed revocation for the next connection | Same | Revocation arrives later; until then the refresh token still can't be used without the wiped hardware-bound key **[Open: Q-07 whether the key itself should be deleted]** |
| **"Sign out this device" from another device, admin deactivation, password change (`tv` bump), reuse detection** | The next refresh fails (401) → native shows login | The next request fails the `sid` or `tv` check → `/app/renew` → renewal fails → login | `device_sessions.revoked_at` set; `session_revoked:{sid}` cached like `token_version` and checked by `AuthMiddleware` |
| **Access cookie expires during use** | Refresh (signed) → code | `/app/renew` or 401 → exchange → continue | Normal rotation |
| **Refresh token expires** (90 or 30 days unused) | Login | Login | — |

### 4.7 Background, termination, biometrics [Design]

- **Background:**
  - Native puts a privacy cover over the web view, so the app switcher shows no data.
  - If the app is in the background for longer than N minutes, **unlocking needs biometrics or the device passcode** (`LAContext` / `BiometricPrompt`). The default N is 5 for staff and 30 for parents; schools can change it [Open: D-6].
- **Resume:**
  - If the access token expires within 10 min, native renews before removing the cover.
  - Native then fires `resume` so pages can flush the register queue.
- **Termination and cold start:** native loads tokens → renews → exchange → loads the target page (the role's home, a link or a push path). A cold start always begins with a fresh web view session.
- **Biometric data never reaches the server.** It only unlocks the Keychain item.

### 4.8 School switching [Design]

1. The existing switch-school page lists linked accounts (`person_id`).
2. In the app, choosing a school calls `ClassUpNative.switchSchool(tenantId)`.
3. Native calls `/api/v1/auth/switch-school` (bearer + signature). As today, an MFA challenge may come back; the page shows the code field and native completes `/auth/login/mfa`.
4. Result:
   - a **new `device_session` for the target school's user record**;
   - the old session is revoked (same as the web);
   - native stores the new refresh token;
   - a new exchange loads the target school's home.
5. **Push subscriptions for every account the person has signed into on this installation stay active** [Design, D-4]. A parent with children at two schools keeps getting both schools' notifications. A tap for the school that isn't active asks "Switch to Northside Primary?" before loading anything. The lock screen shows only generic text (§5.6).
6. Tenant isolation is unchanged: every request still carries a single-tenant token, and RLS applies.

### 4.9 What does *not* change

- **There is no second login system.** The same `/auth/login`, `/auth/refresh`, `/auth/switch-school`, lockout and TOTP serve the web and the app. The additions are:
  - an optional installation binding;
  - one exchange endpoint;
  - a `sid` check.
- Web cookies and the browser flow are untouched.

---

## 5. Installations, sessions and push (ADR-0004)

### 5.1 Model

```
app_installations (platform-wide)          1 ── * device_sessions (tenant, user)        → tokens carry sid + iid
   push_token (one per install)            1 ── * app_push_subscriptions (tenant, user) → who may receive pushes here
users (tenant row) ── person_id ── users (other tenant row)        ← existing link across schools
```

| Requirement | How it's met |
|---|---|
| Several users on one installation | One person signed in at a time. Logout revokes all of their sessions and subscriptions on the installation; the next person registers their own. |
| A person with several schools | One subscription per school user record that has signed in on the installation |
| Device registration and revocation | `app_installations` + `device_sessions`; "My devices" on web and app; an admin deactivating a user revokes all of their sessions |
| Push token rotation | `PUT …/push-token` signed by the installation, no user needed. One token per installation, so rotation updates one row. |
| Several devices per user | Many sessions and subscriptions per user record |
| Routing by school | Recipients are resolved as `app_push_subscriptions WHERE tenant_id = outbox.tenant_id AND user_id = recipient AND revoked_at IS NULL`, then the installation's token. **There is no query by person**, so one school's notification can't leak to another school's context. |
| Future school groups | Installations belong to no school. A future group-admin role is another user record or role with its own sessions; nothing here assumes one school per device. |

### 5.2 Delivery through the existing outbox

1. `OutboxChannel.PUSH` is added. No new queue.
2. **The producer is the in-app notification.** Wherever a `notifications` row is created (`notification_service.create_notification` / `create_bulk_notifications`), a PUSH outbox row is queued with `dedupe_key = push:{notification_id}`. The unique constraint makes this **idempotent**.
3. **Dispatch:**
   - the existing sweep claims the row;
   - it resolves subscriptions (§5.1);
   - it sends one FCM HTTP v1 message per installation, with `collapse_key`/`apns-collapse-id` = notification id;
   - it records each attempt in a new `push_delivery_attempts` table: `outbox_id, installation_id, status ACCEPTED | INVALID_TOKEN | RETRYABLE | FAILED, provider_message_id, error_code, attempted_at`.
4. **Outbox status:**
   - `SENT` = at least one provider accepted it. **That means "accepted by FCM/APNs", not delivered or read.**
   - Read state stays on `notifications.is_read`. It is set when the user opens the notification in the app (`POST /api/v1/notifications/{id}/read` already exists as `mark_as_read`), not when the push is accepted.
5. **Retries:** FCM 429 and 5xx use the existing backoff and `DEAD` after the maximum attempts. `UNREGISTERED` or `INVALID_ARGUMENT` set `INVALID_TOKEN`, clear `installation.push_token`, and don't retry.
6. **Pruning:** a daily job (`app/job_definitions.py`) revokes installations not seen for 90 days and subscriptions whose installation or user is revoked or deleted.
7. **Web push** (existing VAPID) becomes the second transport under the same PUSH channel, for PWA users. It's wired to events for the first time as part of this work.

### 5.3 Preferences

- Extend `users.notification_prefs` from `{email, whatsapp}` to `{email, whatsapp, push}` per event. A missing key still means on, as today.
- There's one preferences page (Jinja) for web and app.
- The OS-level permission is separate. Native reports `granted/denied` with the session's capabilities, so the page can explain how to turn it on in Settings.

### 5.4 Which channel for what

| Category | Today | Proposed |
|---|---|---|
| Routine (photo shared, report ready, event invitation, invoice sent, payment received) | In-app + email/WhatsApp per the existing policy and preferences | In-app + **push**. WhatsApp **only if the school enables "save on WhatsApp: skip routine WhatsApp when the parent has the app"** (default **off** at launch, D-5) |
| Important (attendance ABSENT/LATE, URGENT/EMERGENCY announcements, overdue reminder) | In-app + email + WhatsApp per policy | In-app + push + **existing WhatsApp/email policy unchanged** |
| INFO/IMPORTANT announcements | In-app only, unless the school opts in | In-app + push |

**Nothing is taken away from the existing policy by default.** Push is added first; cost saving is a deliberate per-school switch once delivery is proven.

### 5.5 Push taps

- **Payload data:** `{n: notification_id, t: tenant_id, p: "/server/relative/path"}`. No personal data.
- **Native handles the tap**, using the held `pushNotificationActionPerformed` event:
  1. validate `p` (same-origin path pattern);
  2. if `t` ≠ the active session's school and a subscription for `t` exists, ask to switch (§4.8);
  3. after the biometric unlock, load the path;
  4. mark read through the API.
- The page never handles the tap.

### 5.6 Lock-screen privacy

- **Title:** the school's name. **Body:** generic text from a fixed list per type, e.g. "New message from the school", "Attendance update", "New invoice".
- **Never on the lock screen:** a child's name, medical information, amounts or message text. This follows Apple 4.5.4, which says not to send "sensitive personal or confidential information" [Docs].
- A per-school setting to show a child's first name is possible later, off by default (D-5).

---

## 6. Offline (ADR-0005)

### 6.1 Version 1

| Scenario | Behaviour | Basis |
|---|---|---|
| **The signal drops while the register is open** | Taps queue in IndexedDB (existing), sync when back online, results per event (existing) | [Code] `attendance-sync.js` |
| App killed or phone restarted with unsent marks | The queue survives: IndexedDB on the app origin is persistent. **iOS needs App-Bound Domains for the origin's storage to behave like Safari's**; the POC checks this (Q-04). The next staff page that opens (online) flushes it; `attendance-sync.js` is on every staff page [Code]. | [Design] |
| Coming back to the foreground | Native `resume` → `native.js` → `ClassUpAttendance.flush()`; also on `online` | [Design] |
| Retry and idempotency | Existing: same event id and payload on every retry; the server answers ACCEPTED, ALREADY_PROCESSED, DUPLICATE, CONFLICT, REJECTED or RETRY | [Code] |
| Conflicts | Existing: CONFLICT or REJECTED is shown to the teacher as "needs attention". The server is the judge. | [Code] |
| Switching school or user | Events are tagged with the user record (one per school); only the signed-in user's events are sent (existing). Another school's events wait until that account is active again. | [Code] + [Design] |
| **Sign out with unsent events** | Native asks `native.js` for the pending count → "3 attendance marks haven't been sent. Signing out deletes them." → **Cancel / Sign out anyway**. Signing out wipes them. | [Design] |
| Retention | Synced events pruned after 36 h (existing). **Unsent events dropped after 7 days**, with a notice. | [Code] + [Design] |
| Protection of local data | Events hold ids, statuses and staff notes, never names [Code]. Encrypted at rest by the OS (iOS Data Protection, Android file-based encryption). Wiped on logout. No app-level encryption in v1 (R-10). | [Design] |
| **Cold start with no connection** | The bundled offline screen ("You're offline. Attendance you've already marked will be sent when you're back online."). **The register can't be opened from a cold start offline** in v1, because the page needs the server and the service worker doesn't store pages (privacy rule). | Limitation, stated openly |
| Everything else | Online only | — |

### 6.2 Later

| Version | Feature | Condition |
|---|---|---|
| v1.1 | Message and form drafts in IndexedDB, tagged with the user, wiped on logout | Low risk; no learner records |
| v2 | Opening the register offline from a cold start (class lists in an encrypted native store, a time limit, wiped on logout or remote revoke) | Only if the schools ask for it. It means caching learner names, so it needs a privacy review (POPIA) and remote wipe. |
| Not planned | Broad offline copies of learner records, reports or finance data | Risk outweighs benefit |

---

## 7. What each native feature needs (ADR-0007)

| Feature | Owner | Plugin | How the page asks | Permission | Desktop browser | Plugin missing or denied |
|---|---|---|---|---|---|---|
| **Taking a photo, picking photos, uploading files** | Web (existing upload API) | **None**: the standard `<input type=file accept="image/*">`, with `capture="environment"` where a camera shot is wanted. Android's file chooser uses the system photo picker, so **no `READ_MEDIA_*` permission** is needed (Google photo policy [Docs]). | Existing forms | iOS: camera usage text in Info.plist, asked by the OS on first use. Android: CAMERA asked when the camera is chosen **[Open Q-06]** | Works as today | Picker without the camera; the upload still works |
| **Download a PDF to keep or open** | Native | `@capacitor/file-transfer` (download to the cache folder, cookie or bearer auth) + `@capacitor/share` or native Quick Look / intent | `ClassUpApp.openDocument(path)` | None (app cache folder) | Normal download | Falls back to opening in the system browser |
| **Share a PDF** (statements, report cards, invoices; the PDF sharing rule) | Native | file-transfer + `@capacitor/share` (`files: [file://…]`) | `ClassUpApp.shareDocument(path, title)` | None | Today's `share.js` (Web Share with the PDF, download fallback) | Download fallback |
| **QR scanning** | Native | `@capacitor/barcode-scanner` (official) | `ClassUpApp.scanQr()` | Camera, asked when used | Hidden | Hidden or manual entry. **Not in v1: no use for it yet.** |
| **Push** | Native | `@capacitor/push-notifications` + FirebaseMessaging on iOS (`FirebaseAppDelegateProxyEnabled=false` for Capacitor 9 [Docs]) | `ClassUpApp.requestPushPermission()` from an explanation screen after login | iOS prompt; Android 13+ `POST_NOTIFICATIONS`, **asked in context, never on first launch** | Existing web push prompt (`_push_soft_prompt.html`) | In-app list + email/WhatsApp per policy |
| **Links into the app** | Native | `@capacitor/app` `appUrlOpen` (held) + AASA / assetlinks | — | — | Normal links | Opens the browser |
| **Back navigation** | Native | `@capacitor/app` + `ClassUpNative` | — | — | Browser back | — |
| **Foreground / background** | Native | `@capacitor/app` | Page listens for `resume` (re-registered each load) | — | `visibilitychange` | — |
| **Biometric lock** | Native | `ClassUpNative` (LAContext / BiometricPrompt) | Settings page toggle → `ClassUpApp.setBiometricLock(on)` | Face ID usage text | n/a | Device passcode, or off |
| **Session renewal, login, logout, switch school** | Native | `ClassUpNative` | `/app/login`, `/app/renew`, the logout button, the switch-school page | — | Existing web flow | — |

**About files:**
- No file bytes pass through the JS bridge as base64. File Transfer and Share work with native paths, and uploads stay a normal browser form upload [Docs].
- Signed storage links never open in the main web view (§3.2).

---

## 8. App Store and Google Play

No approval odds here; instead, each rule and how ClassUp meets it. Sources in §13.

### 8.1 Minimum functionality and "repackaged website"

**The rules:**
- **Apple 4.2:** an app needs features "that elevate it beyond a repackaged website" [Docs].
- **Apple 4.3(b):** don't submit apps "indistinguishable from what's already widely available" [Docs].
- **Google:** bans "webview of a website without permission" and "limited functionality" [Docs]. Our own site is permitted; functionality must be real.

**What raises us above "a website in a frame":**
- push with notification taps that open the right page;
- biometric lock;
- native PDF download and share;
- offline register continuation;
- links that open in the app;
- native back handling and session renewal;
- a login that doesn't expire after an hour;
- the camera or file picker.

**What doesn't count:** cosmetic chrome alone.

**Still a risk:** Apple's judgement of an app with mostly web screens is not predictable (R-01). Reduce it with:
- reviewer notes that list each native feature and where to find it;
- a demo school account for each role (2.1 requires demo access);
- making sure the first screen a reviewer sees after login shows native features at work: the notification permission explanation and a push the reviewer can trigger.

### 8.2 Downloaded code, hidden features, native APIs

- **2.5.2** forbids downloaded code that "introduces or changes features or functionality". The WebKit exception wording that revision 1 relied on **is no longer in the current text** [Docs].
- **4.7** allows HTML5 mini apps, and **4.7.2** says the app may not "extend or expose native platform APIs … to the software without prior permission" [Docs]. It isn't clear that 4.7.2 covers our own pages, since it's framed around third-party mini apps (R-03).
- **2.5.19 (Oct 2026):** no "hidden, dormant, or undocumented features"; adding features not in the reviewed version is covered [Docs].

**How we stay inside these rules [Design]:**
- **The native surface is fixed in the binary** (`ClassUpNative` + the pinned plugins). Server deploys can't add native capabilities.
- **No feature flag hides a module from the reviewer.** Review notes describe every role's modules. New *web* modules follow the normal product path, the same on web and app.
- Major changes in what the app does natively ship as a new binary and go through review.
- Ask Apple's App Review (pre-submission question / contact) whether 4.7.2 applies, before the production submission (part of Phase 9).

### 8.3 Privacy

**Apple** [Docs]:
- Privacy labels are required, and "data collected via web traffic must be declared", which includes our own pages.
- A privacy manifest (`PrivacyInfo.xcprivacy`) is required, with required-reason APIs (Capacitor has a guide).
- No App Tracking Transparency prompt, because there's no cross-company tracking.
- 5.1.4 still requires a privacy policy and compliance with children's privacy law for apps holding minors' data.
- **Not in the Kids Category.**

**Google** [Docs]:
- The Data Safety form covers everything sent off the device, including web view data we control.
- In Families / target audience, select **adult age groups only**.

**ClassUp's declarations** [Design]:
- contact info (name, email, phone);
- user content (messages, photos);
- photos uploaded;
- identifiers (installation id, push token);
- diagnostics (Sentry);
- learner data processed on behalf of schools.

The privacy policy names the school as the responsible party for learner records (POPIA) and ClassUp as operator.

### 8.4 Payments and subscriptions

| Who pays | What | Apple | Google | ClassUp v1 |
|---|---|---|---|---|
| School (organisation) | ClassUp plan | **3.1.3(c) Enterprise Services** fits: "sold directly by you to organizations or groups for their employees or students", with "classroom management tools" as an example. "Consumer, single user, or family sales must use in-app purchase." [Docs] | **No business-to-business exemption.** Cloud and business software counts as digital. But "any app [may] be consumption-only, even if it is part of a paid service." [Docs] | **No plan purchase inside either app.** School admins see **plan status read-only** (name, renewal date, "Manage your plan at classup.co.za" as plain text, **no link or button**, except where US-storefront rules allow links). Purchase stays on the web. |
| Parent | School fees | **3.1.3(e)** physical services used outside the app must *not* use in-app purchase [Docs, applying it to fees is my reading] | "Physical services" are exempt [Docs] | Parents see invoices and statements and download or share PDFs. **No in-app fee payment in v1** (Parent PayNow is already deferred). Banking details are shown as today. |

**This isn't "blindly hiding" the subscription.** Plan status is shown. Only the buying action stays on the web, because Google has no B2B exemption and Apple's 3.1.3(c) doesn't clearly allow pointing users to the web outside the US.

Apple's 22 Oct 2026 Apple School Manager multiseat in-app purchase option is noted but not needed (D-8).

### 8.5 Account deletion

**The rules:**
- **Apple 5.1.1(v):** apps that support account creation "must also offer account deletion within the app". Apple's support page adds:
  - delete "any data associated with the account that the developer isn't legally required to maintain";
  - "only offering to temporarily deactivate … is insufficient";
  - tell people what will be kept [Docs].
- **Google:**
  - an in-app path **and** a web link for deletion requests;
  - data may be kept "for legitimate reasons such as security, fraud prevention or regulatory compliance" [Docs].
- **Not confirmed:** whether accounts a school creates are treated differently. Neither store addresses it, so assume the requirement applies.

**Workflow [Design]:**

1. **Where:** in the app and on the web, Profile → Account → "Delete my ClassUp login". Also a public page `/account/delete` (the Google web link) that asks for login or sends a signed email link.
2. **Explanation screen.**
   - **Deleted:** your login, contact details, devices, push and WhatsApp subscriptions, preferences, 2FA secrets.
   - **Kept by the school** as the responsible party: your children's school records (attendance, reports, invoices and payments), messages you sent to the school, and audit entries. They're attributed to "Former parent / Former staff member".
3. **Scope:** choose "this school" or "all my schools" (accounts linked by `person_id`).
4. **Re-authentication:** password + TOTP if enabled, or a biometric-unlocked fresh refresh.
5. **Immediately:**
   - the account is deactivated (`is_active=false`), `token_version` bumped, all `device_sessions` and push subscriptions revoked;
   - an audit event is written (write-only audit rule);
   - the school admin is notified.
6. **Within 30 days** (an arq job, idempotent):
   - personal fields are anonymised: name → "Former parent", email → a hashed tombstone, phone, WhatsApp number, avatar, TOTP and prefs cleared;
   - `parent_students` history is kept, consistent with the existing orphan cleanup [Code: `deactivate_parent`].
   - Pending invitations expire.
7. **Staff:** the same flow. **Blocked for the last SCHOOL_ADMIN of a school**, who must hand over first. Staff authorship on records is kept as "Former staff member".
8. **Super admin:** not available in the app (D-7).

Whether a grace period before anonymisation is acceptable to Apple isn't confirmed (Q-09). Default: anonymise within 30 days, cancellable only for the first 7 days, stated on screen.

### 8.6 Other requirements

| Requirement | Detail [Docs] |
|---|---|
| Sign in with Apple | **Not required**: ClassUp "exclusively uses your company's own account setup" (4.8) |
| Push | 4.5.4: must not be required for the app to work; marketing needs explicit opt-in. **ClassUp sends no marketing pushes.** |
| TestFlight | External testing needs **TestFlight App Review**, which is **separate** from App Store review and isn't approval |
| Google target API | Since 31 Aug 2026: API 36+. Capacitor 9 targets 37. |
| Google developer verification | Enforced in 4 countries from 30 Sep 2026; worldwide in 2027 |
| Google signing | AAB + Play App Signing (Google holds the app signing key; we keep the upload key) |
| Photos | No `READ_MEDIA_*`; use the system picker |
| One app, not one per school | Apple 4.3(a) and Google's repetitive-content rule. A branded app per school would conflict. |

---

## 9. Navigation and mobile experience (ADR-0006)

### 9.1 Server-defined, role-aware navigation

- **Navigation manifest** (new, [Design]): `GET /api/v1/app/navigation` returns, for the current session:
  - the tab roots;
  - the home path;
  - which modules are enabled (tenant features, plan, role).
- Native uses it for back-button decisions. The visible tab bar remains `_mobile_nav.html`, already role-aware [Code].
- **The server stays the only judge** of what a role sees.

| Role | Home | Tabs (v1, from `_mobile_nav.html`; final list in the UX pass) | Notes |
|---|---|---|---|
| Parent | `/dashboard` (parent) | Home · Messages · Learning · Fees (or Attendance) · More | Existing parent portal designed like an app |
| Teacher | `/dashboard` (teacher; class selector) | Home · Register · Messages · Reports · More | Register is the main offline case |
| School admin | `/dashboard` (admin) | Home · Messages · Students · Fees · More | Desktop-heavy screens (accounting, imports, year end) open as normal pages; a "better on a computer" hint on the heaviest |
| Super admin | — | **Not supported in the app** (D-7): native features on the platform's highest-privilege account add risk for little value | Message: "Use classup.co.za on a computer" |

### 9.2 Behaviour

| Concern | Behaviour [Design] |
|---|---|
| Moving between pages | Full page loads in one web view; the existing prefetch rules keep them fast. Native shows a thin top progress bar on navigation start (`WKNavigationDelegate` / `WebViewClient`). |
| Android back | Native rule in §3.5; predictive back (`enableEdgeGestureHandler`, Capacitor 9) |
| iOS | Edge-swipe back; the large-title, sheet-style parent screens already exist; safe areas through the `system-bars` `insetsHandling` choice (Capacitor 9 no longer injects the CSS variables by default [Docs]), verified in the POC |
| Loading and errors | Server error pages as today; native offline/error page when the server can't be reached (`errorPath`, Q-03) |
| Session expiry | `/app/renew` (§3.4), seamless when the refresh token is valid, otherwise login |
| Offline indicator | `@capacitor/network` → native banner; the register keeps its own sync status |
| Push and links | §5.5 |
| Resume | §4.7 |
| Pull to refresh | Native refresh control that reloads the current page (iOS `UIRefreshControl` on the scroll view; Android `SwipeRefreshLayout`) **[Open Q-08: does it conflict with the chat screens' scrolling]** |

### 9.3 Server-rendered screens just for the app (Jinja, not native)

- `/app/login`: the existing login design, but submitting calls `ClassUpNative.login`, so **tokens never reach JavaScript**.
- `/app/renew`
- A notification-permission explanation screen
- "My devices"
- Account deletion
- An app section in Settings: biometric lock, notifications

### 9.4 Truly native views

- Splash screen
- Privacy cover and biometric lock screen
- The offline/error page (bundled HTML in `www/`)
- Progress bar, pull to refresh, offline banner
- The "switch school?" prompt for push taps

**A native tab bar is deferred** (ADR-0006): it would need custom native code steering one web view, with little gain over the existing tab bar. Revisit after the usability test.

---

## 10. Versions and compatibility

### 10.1 What needs a new app build

| Change | Web deploy only | New app build | Store review |
|---|---|---|---|
| Business rules, templates, CSS, server JS | ✔ | | |
| API changes that stay backward compatible | ✔ | | |
| A web feature that uses a native capability the installed build already reports | ✔ | | |
| A new Capacitor plugin, new permission or entitlement, lifecycle or navigation changes, a new `ClassUpNative` operation, an SDK upgrade, new link domains | | ✔ | ✔ |
| Changes to `native.js` that call only existing operations | ✔ | | |
| Significant new *native* behaviour (2.5.19) | | ✔ | ✔ |

### 10.2 The compatibility contract [Design]

- **What the app sends** with every exchange and signed native call:
  - `X-ClassUp-App: ios|android/<semver>`
  - `X-ClassUp-Bridge: <int>`: the version of the `ClassUpNative` contract
  - `X-ClassUp-Capabilities: push,share-file,open-document,biometric-lock,qr` (the capability list)
- **The server stores them** on `device_sessions.capabilities`.
- **Templates check them** with a Jinja helper, `{% if app_can('share-file') %}`, so a page **never offers an action the installed build can't do**. Otherwise the web fallback shows.
- **`GET /api/v1/app/config`** (public) returns:
  - `min_supported` and `latest` per platform;
  - `api_contract: 1`;
  - store links;
  - a maintenance message.
- **`min_supported`** is raised only for security fixes or a break in the bridge contract. The app then shows a blocking "Update required" screen.
- **Support window:** the server supports the last **two bridge versions and at least 6 months** of builds.
- **API contract:** `/api/v1` changes stay additive. A breaking change means `/api/v2` running in parallel for the support window.
- **Minimum server version:** the app checks `api_contract` in `/app/config` and shows "Service updating" if it's older than the app needs. This guards against a staging build pointed at an old server.

---

## 11. Repository

There's no need for a monorepo, a shared UI package or a TypeScript domain package: there's no front-end code to share, and copying the rules into TS would create a second implementation. This matches the actual layout (`templates/` and `static/` live inside `app/`):

```
ClassUpV2/
├── app/                                (existing; still where every feature is built)
│   ├── api/v1/app.py                   NEW  installations, push-token, config, navigation, sessions
│   ├── api/v1/auth.py                  CHANGED  installation binding, app-session code/exchange
│   ├── models/app_installation.py      NEW  app_installations, device_sessions, app_push_subscriptions,
│   │                                        push_delivery_attempts
│   ├── services/app_session_service.py NEW  signature check, code issue/consume, sid revocation
│   ├── services/push_service.py        CHANGED  FCM transport next to VAPID
│   ├── services/notification_service.py CHANGED  queue PUSH outbox rows
│   ├── middleware/auth.py              CHANGED  sid revocation check; app-aware expiry (/app/renew)
│   ├── web/app_shell.py                NEW  /app/login, /app/renew, /account/delete, /.well-known/*
│   ├── templates/app/*.html            NEW  login (app mode), renew, devices, delete, push explainer
│   ├── static/js/native.js             NEW  ~200 lines, browser-safe adapter
│   └── static/js/app.js                CHANGED  401 → renewSession() inside the app
├── mobile/                             NEW
│   ├── capacitor.config.ts             per environment (staging / production)
│   ├── www/offline.html                bundled offline/error page
│   ├── plugins/classup-native/         local plugin: Swift + Kotlin + TS definitions
│   │   ├── ios/  android/  src/definitions.ts
│   ├── ios/  android/                  generated native projects (committed)
│   └── .maestro/                       device test flows
├── tests/                              server tests for every new endpoint and model
└── .github/workflows/mobile.yml        NEW  builds + TestFlight / Play internal
```

---

## 12. Open questions and decisions

### Technical questions the POC must answer

| # | Question |
|---|---|
| Q-01 | Does the iOS bridge work with `server.url` and `limitsNavigationsToAppBoundDomains=true` together, with storage and service worker behaviour intact? |
| Q-02 | Can File Transfer download using the web view's session, or must native send its bearer token? The latter is preferred (it doesn't depend on the cookie store). |
| Q-03 | Does `server.errorPath` (or an equivalent) show the bundled page when the remote origin can't be reached at cold start, on both platforms? |
| Q-04 | Does IndexedDB on the app origin persist across app kills and reboots on iOS with App-Bound Domains? |
| Q-05 | iOS swipe-back setting for the web view in Capacitor 9 |
| Q-06 | Android: does `<input type=file capture>` in Capacitor's web view trigger the camera, and does it need the CAMERA permission? |
| Q-07 | Logout: delete the installation key, or keep it and only revoke sessions? |
| Q-08 | Native pull to refresh versus scrolling in the chat screens |
| Q-09 | Is a 7-day cancellable grace period before anonymisation acceptable to Apple? |
| Q-10 | Can Android `BackButton` minimise-the-app at tab roots be done cleanly? (`canGoBack=false` behaviour isn't fully documented.) |

### Owner decisions

| # | Decision | Recommendation |
|---|---|---|
| D-1 | Approve the single-web-view remote-content architecture with the controls in §3 | Yes, subject to the POC exit criteria |
| D-2 | Installation-bound refresh tokens (hardware key signatures) in v1 | Yes. It's the main defence for long-lived parent sessions. About 1 extra week. |
| D-3 | Which roles in v1 | Parents + teachers + school admins; no super admin |
| D-4 | Keep push subscriptions for all of the person's school accounts on the installation | Yes |
| D-5 | "Skip routine WhatsApp when the parent has the app" setting; child's first name on the lock screen | Build both, **default off** |
| D-6 | Biometric lock after background: default minutes for staff / parents | 5 / 30, editable by the school |
| D-7 | Super admin in the app | No |
| D-8 | Plan purchase in the app | No (read-only status); revisit Apple School Manager in-app purchase later |
| D-9 | Store account owner (company name, D-U-N-S, Google verification) | Start now |
| D-10 | School groups / campuses | Not part of this project; the design doesn't block them |
| D-11 | Data retention: anonymise within 30 days of deletion; unsent attendance dropped after 7 days | Yes; check with your POPIA adviser |

---

## 13. Sources

**Capacitor** (checked 2026-12-08/09; source at ionic-team/capacitor `main` def5be7):
- Support policy: https://capacitorjs.com/docs/main/reference/support-policy
- Updating to 9: https://capacitorjs.com/docs/updating/9-0
- Config: https://capacitorjs.com/docs/config
- Deep links: https://capacitorjs.com/docs/guides/deep-links
- Security: https://capacitorjs.com/docs/guides/security
- Push with Firebase: https://capacitorjs.com/docs/guides/push-notifications-firebase
- Cookies: https://capacitorjs.com/docs/apis/cookies
- Camera: https://capacitorjs.com/docs/apis/camera
- File Transfer: https://capacitorjs.com/docs/apis/file-transfer
- Barcode scanner: https://capacitorjs.com/docs/apis/barcode-scanner
- Privacy manifest: https://capacitorjs.com/docs/ios/privacy-manifest
- Source files read: `android/.../Bridge.java`, `MessageHandler.java`, `WebViewLocalServer.java`, `BridgeWebViewClient.java`; `ios/Sources/Capacitor/JSExport.swift`, `WebViewDelegationHandler.swift`; `cli/src/declarations.ts`
- Ionic Portals license: https://github.com/ionic-team/ionic-portals/blob/main/LICENSE.md
- Ionic commercial products announcement: https://ionic.io/blog/?p=6282

**Apple:**
- App Review Guidelines: https://developer.apple.com/app-store/review/guidelines/
- Developer news (2.5.19, 4.7.2, Apple School Manager multiseat): https://developer.apple.com/news/?id=92th7e5i, https://developer.apple.com/news/?id=vvzx6cul, https://developer.apple.com/news/?id=ey6d8onl, https://developer.apple.com/news/?id=yfo21auu
- Account deletion: https://developer.apple.com/support/offering-account-deletion-in-your-app/
- Privacy: https://developer.apple.com/app-store/user-privacy-and-data-use/, https://developer.apple.com/app-store/app-privacy-details/
- TestFlight: https://developer.apple.com/help/app-store-connect/test-a-beta-version/invite-external-testers

**Google:**
- Spam policy: https://support.google.com/googleplay/android-developer/answer/9899034
- Minimum functionality: https://support.google.com/googleplay/android-developer/answer/9898783
- Account deletion: https://support.google.com/googleplay/android-developer/answer/13327111
- Data safety: https://support.google.com/googleplay/android-developer/answer/10787469
- Target API: https://developer.android.com/google/play/requirements/target-sdk
- Developer verification: https://developer.android.com/developer-verification
- Families: https://support.google.com/googleplay/android-developer/answer/9893335
- Payments: https://support.google.com/googleplay/android-developer/answer/9858738, https://support.google.com/googleplay/android-developer/answer/10281818
- Photo and video permissions: https://support.google.com/googleplay/android-developer/answer/14115180
- Notification permission: https://developer.android.com/develop/ui/views/notifications/notification-permission
- App signing: https://support.google.com/googleplay/android-developer/answer/9842756

**Not confirmed officially:**
- the date of Apple's June 2026 4.3(b) change (secondary sources only);
- the full text of Apple's privacy manifest documentation (the page wouldn't load);
- either store's stance on accounts created by a school;
- whether 4.7.2 applies to first-party pages.
