# ADR-0004: Installations, device sessions and push subscriptions are kept separate; push goes through the existing outbox

- **Status:** Proposed
- **Assessment:** §5

## Context

- **One person can have several school accounts.** Each school has its own `users` row, and the rows are linked by `person_id` [Code]. Switching school issues tokens for the other row.
- **Push isn't really in use yet.** The VAPID web push service exists, but no school event sends a push [Code].
- **The outbox has email and WhatsApp only.** It already handles retries, deduplication and dead letters [Code].

## Decision

- **`app_installations`** belongs to the whole platform, not to a school. It stores:
  - the device's public key;
  - its single current FCM token;
  - app and OS versions;
  - when it was last seen, and whether it has been revoked.
- **`device_sessions`** belongs to a school and is protected by row-level security. It holds one signed-in session per school user record on an installation.
- **`app_push_subscriptions`** belongs to a school and is protected by row-level security:
  - It records which school user records may receive pushes on which installation, unique per installation and user record.
  - A subscription stays active across school switches until that person logs out of the installation.
- **Push becomes a new outbox channel (`OutboxChannel.PUSH`):**
  - Every in-app notification row queues a PUSH outbox row with the dedupe key `push:{notification_id}`.
  - The sender finds subscriptions for the outbox row's school and recipient only, then sends through FCM HTTP v1. iOS gets an FCM token through APNs.
  - Each send attempt is recorded in `push_delivery_attempts`.
  - The outbox row is marked SENT when FCM or APNs **accepts** the message. That doesn't mean it was delivered or read; whether the user has read it still comes from `notifications.is_read`.
  - When FCM reports the token as gone or invalid, the token is removed. A daily job revokes installations not seen for 90 days.
- **The existing web push becomes a second transport** under the same PUSH channel.
- **Preferences:** `users.notification_prefs` gains a `push` key per event.
- **No new channel policy by default.** Push is added to the existing rules for every notification. Skipping routine WhatsApp messages for parents who have the app is a per-school setting, **off by default**.
- **The lock screen shows generic text only.** A push carries just the notification id, school id and page path.

## Alternatives

| Alternative | Why not |
|---|---|
| Push token stored as the device's identity, tied to one school | Breaks people with several schools and token rotation, and mixes up identity with delivery. |
| Reuse the existing `push_subscriptions` table | Its columns are specific to web push (endpoint and keys). A separate table keeps both clean. |
| A separate push queue or service | Duplicates the outbox. |

## Consequences

- One school's notifications can never be routed to another school, because there is no lookup by person.
- Future school groups or a group-admin role need no change here.
- Four new tables, an FCM credential stored in `system_settings` (like the WhatsApp settings), and a daily cleanup job.

## Risks

- R-11: a parent misses an urgent alert. The existing WhatsApp and email policy for urgent alerts stays in place.
- R-12: an FCM outage or quota limit.
- R-13: lock-screen notifications leak private details.
