# ADR-0005: Offline v1 builds on the existing attendance queue and caches no learner data

- **Status:** Proposed
- **Assessment:** §6

## Context

ClassUp already has an offline queue for attendance [Code]:

- Each tap is saved as an event in IndexedDB.
- Retries are idempotent and use the same event id each time.
- The server returns an answer for each event: ACCEPTED, ALREADY_PROCESSED, DUPLICATE, CONFLICT, REJECTED or RETRY.
- Events are tagged with the user who made them.
- Events are pruned 36 hours after they sync.

The service worker never stores pages, as a privacy rule.

## Decision

v1 supports **keeping the register working when the signal drops**:

- The queue survives the app being killed or the phone restarting.
- Queued events are sent when the app comes back to the foreground or the phone goes back online.
- Conflicts are shown to the teacher; the server decides the outcome.
- If the user tries to sign out with unsent events, the app warns them and wipes the events if they go ahead.
- Unsent events are dropped after 7 days, with a notice.
- Events are protected by the phone's own storage encryption and are wiped on logout.

**Starting the app with no connection** shows a bundled offline screen. The register **can't be opened from a cold start while offline in v1**. Everything else needs a connection.

## Alternatives

- **Cache register pages in the service worker:** rejected. It breaks the privacy rule and would keep learner names on shared phones.
- **A native offline database for learner records:** too much privacy risk for v1. It is reconsidered only as an encrypted register snapshot in v2, if schools ask for it.

## Consequences

- No new sync system.
- Honest limits that teachers need to be told about.
- v1.1 adds drafts for messages and forms.

## Risks

- R-10: data left on a shared or lost phone.
- R-15: iOS clears the web view's storage. Open question Q-04.
