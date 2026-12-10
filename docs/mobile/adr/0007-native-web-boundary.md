# ADR-0007: Who does what — web pages ask, native code decides

- **Status:** Proposed
- **Assessment:** §3.3 and §7

## Context

- Remote pages can call any installed plugin.
- Listeners are dropped on every page load.
- Moving files through the bridge as base64 is slow and uses a lot of memory.
- The web app has to keep working exactly as before in ordinary browsers.

## Decision

- **One first-party plugin, `ClassUpNative`, defines what pages can ask for.** Its contract version (the `bridge` number) is reported to the server:
  - `login`, `verifyMfa`, `switchSchool`, `renewSession`, `logout`
  - `shareDocument(path)`, `openDocument(path)`
  - `requestPushPermission`, `setBiometricLock`
  - `pendingWork` (unsent events, used when signing out)
  - `scanQr` (later)
- **Pages pass only paths on our own site.** Native code checks every path and fetches the file itself, using File Transfer with its bearer token into the cache folder, then hands it to Share or Quick Look.
- **No file bytes cross the bridge.**
- **Uploads use the standard file input.** The system photo picker or camera appears with no plugin, which also meets Google's photo-permission policy. The upload goes through the same API as on the web.
- **`app/static/js/native.js` is the only place pages touch Capacitor.** In a normal browser every call falls back to today's behaviour.
- **Templates check what the installed app supports** (`app_can('share-file')`) before offering an action that needs native code.
- **Anything that must be reliable is native-owned:** push taps, links into the app, back navigation, app lifecycle and session renewal.

## Alternatives

- **Pages call the Capacitor plugins directly:** a bigger attack surface, behaviour scattered across 179 inline scripts, and no single place to check versions.
- **Return file contents as base64:** memory pressure and slow on large PDFs.

## Consequences

- Small and easy to audit, with one place to test.
- Adding a native operation needs a new app build and store review.
- The server can tell what each installed app supports.

## Risks

- R-05: a cross-site scripting bug calls a native operation.
- R-17: the bridge contract drifts between app versions. Mitigated by the support window in assessment §10.
