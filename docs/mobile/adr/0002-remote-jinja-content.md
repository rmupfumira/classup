# ADR-0002: One web view loading ClassUp's own site, with the native bridge kept to that site

- **Status:** Proposed
- **Assessment:** §3

## Context

ClassUp's pages are built on the server, so they can't be packaged inside the app. Capacitor 9's source code [Docs] shows that the native bridge behaves differently on each platform:

- **iOS:** every main-frame page gets the bridge, whatever site it comes from, and there is no origin check.
- **Android:** only the app's own origin and listed origins can reach the bridge, and only from the main frame.
- **Both:** the bridge is reset on every page load, and listeners registered by the page are dropped.
- **Multiple web views:** there's no supported way to host several web views. Ionic Portals is commercial and no longer sold to new customers.

## Decision

- **Load the site:** set `server.url` to `https://app.classup.co.za`. A separate staging build points at the staging host.
- **No other sites in the main web view:**
  - `allowNavigation` stays empty.
  - **iOS:** set `WKAppBoundDomains` to the app host and turn on `limitsNavigationsToAppBoundDomains`.
  - **Android:** keep the origin-checked bridge (`useLegacyBridge: false`).
- **Other sites open outside the main web view:** external links, signed file links, payment pages and help pages open in the system browser or `@capacitor/browser`. Neither of those has the bridge.
- **Pin the plugin list:** a small, fixed set of plugins, with no generic HTTP, Cookies or Filesystem plugins exposed to pages.
- **Native code handles anything that must be reliable:** push taps, links into the app, back navigation, resume and session renewal. Pages only make requests through `ClassUpNative`.
- **Offline fallback:** a bundled offline page is shown when the server can't be reached. Whether Capacitor's `errorPath` does this is open question Q-03.

## Alternatives

- **Bundle the screens in the app and allow navigation to the site:**
  - On Android, pages from the site wouldn't get the bridge.
  - On iOS, they would get it with no origin control.
  - It would also need a front-end rewrite to bundle the screens.
- **A separate web view per native tab:** no supported way to do this, and history would get complicated.
- **Our own WKWebView / Android WebView host instead of Capacitor:** this is the fallback if Capacitor drops support for remote pages. The `ClassUpNative` contract stays the same either way.

## Consequences

- A cross-site scripting bug on the app's site now means access to phone features. The per-request nonce CSP and output escaping become release blockers.
- Every installed plugin can be called by our own pages, so the plugin list must stay small and be reviewed.
- Each page load registers its listeners again (`native.js` does this).

## Risks

- R-02: Capacitor's source code calls `server.url` "not intended for use in production".
- R-04: a page from another site loads in the main web view.
- R-05: a cross-site scripting bug gains phone access.
- Open questions Q-01 and Q-03.
