# ADR-0001: Capacitor rather than a rewrite in React Native, Flutter or Next.js

- **Status:** Proposed (2026-12-09)
- **Assessment:** `docs/mobile-architecture-assessment.md` §1–2

## Context

ClassUp is built with FastAPI and Jinja2, and has no JavaScript framework:

- **Screens:** 227 templates rendered on the server, plus 13 plain JavaScript files.
- **Rules:** all business rules live in 98 Python service modules.
- **Data access:** 454 JSON API routes and 200 HTML routes.
- **Isolation:** each school's data is kept apart by Postgres row-level security.

The goal is to build each feature once and ship it to web, Android and iOS.

## Decision

Use **Capacitor 9** for the Android and iOS apps. The apps load ClassUp's existing server-rendered pages (ADR-0002), and a small first-party native layer adds the phone features (ADR-0007). FastAPI remains the only place where business rules, authorisation and validation live.

## Alternatives

| Option | Why not now |
|---|---|
| React Native + shared TypeScript packages | There's no TypeScript to share. Every screen would be written a second time and would have to keep matching the Jinja screens. |
| Flutter | Same problem, plus a new language. |
| Rewrite the front end in Next.js, then use Capacitor | Rebuilds about 50,000 lines of screens for no change the app stores care about. It also adds a Node server to run. |
| Installable web app (PWA) only | The app isn't in the stores. iOS push only works for installed web apps, and there's no hardware-bound login or native share. |

## Consequences

- Every feature is built once, and template, CSS and rule changes reach the apps with a normal web deploy.
- Changes to the native layer still need a new app build and store review (assessment §10).
- Screens feel like a web app rather than fully native. Any single screen can be made native later without a rewrite.

## Risks

- R-01: Apple rejects the app under guideline 4.2.
- R-02: Capacitor's support for loading remote pages changes.
- R-08: the web view performs poorly on cheap Android phones.

The POC tests all three before full commitment.
