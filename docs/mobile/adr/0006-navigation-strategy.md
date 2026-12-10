# ADR-0006: Navigation is drawn by the server and shaped by role; native handles back, links into the app and app lifecycle

- **Status:** Proposed
- **Assessment:** §9

## Context

- `_mobile_nav.html` already gives every role its own bottom tab bar [Code].
- `/dashboard` already renders a different home page for each role [Code].
- A native tab bar would be custom code on both platforms, steering a single web view. There's no supported multi-web-view option.

## Decision

- **The tab bar stays in the web pages.** The existing tab bar and home pages are kept, with tabs and permissions decided by the server.
- **A navigation list is added.** `GET /api/v1/app/navigation` lists the top-level pages of each tab, so native code knows how the back button should behave.
- **Native code handles:**
  - the Android back button and predictive back;
  - iOS swipe-back;
  - the loading progress bar and pull-to-refresh;
  - the offline banner and offline screen;
  - the biometric lock and the cover that hides the screen in the app switcher;
  - links into the app and taps on push notifications;
  - the "Switch to this school?" prompt.
- **Some web pages are made for the app only:** an app-mode login, session renewal, "My devices", account deletion and the explanation shown before asking for push permission.
- **The super admin role is not supported in the app.**
- **A native tab bar is deferred.** It will be reconsidered after a usability test with 3 parents and 2 teachers (Phase 6).

## Alternatives

- **Native tab bar now:** extra native code on both platforms and harder history handling, for mostly visual gain.
- **Native screens per module:** this is a second implementation of every feature.

## Consequences

- One navigation definition, kept on the server.
- Moving between pages is a full page load (made faster by prefetching), not a native transition.
- Desktop-heavy admin pages are reachable but not optimised for phones.

## Risks

- R-08: performance.
- R-16: the back button behaves unexpectedly. Open question Q-10.
- R-01: Apple judges the app to be a website in a wrapper.
