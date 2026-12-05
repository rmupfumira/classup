# Parent portal: native-app mobile redesign

Date: 2026-12-05. Scope: the **PARENT** role only. Staff pages keep their markup; every change is behind `user.role == 'PARENT'` (body class `cu-parent`, parent-only templates, CSS scoped to `.cu-parent`). Theme unchanged: navy `#1B3A6B`, gold `#C9962A`, Inter.

## 1. Native-app patterns

| Pattern | How |
|---|---|
| App shell | Existing floating header + bottom tab bar. Parents get a labelled 5-tab bar and an unread **count** on Messages. |
| Large titles | Each parent screen opens with a large title (28–30px, 800) and a short subtitle instead of the dark hero banner. Desktop (≥ md) keeps the hero. |
| Safe areas | `env(safe-area-inset-*)` on the chat app bar, the composer and the floating compose button, so nothing sits under the notch or the home indicator. |
| Standalone mode | Chat screen fills the viewport (`100dvh`). The existing refresh button stays hidden on the chat screen, where it would cover the composer. |
| Refresh | Browser pull-to-refresh stays on. The installed app keeps the existing refresh button (speed plan WP3). |
| Skeletons | Not needed here: home, inbox, thread and fees are already server-rendered. |
| Bottom sheets | Already used: absence sheet, notifications sheet, drawer. No new modals. |
| Press states | Cards and rows shrink slightly (`scale(.98)`) and tint on `:active`. Reduced motion turns this off. |
| Chat | Full-screen thread: own app bar (back, avatar, name, child · topic), bubbles with tails, day separators, a sticky composer. The tab bar and header are hidden while a thread is open, like WhatsApp or iMessage. |

Safety rules from the speed plan stay in force. Nothing new is prefetched. `/messages/thread/{id}` is still declined when prefetched. Service worker bumped to **v11** because `app.css` changed.

## 2. Information architecture (tabs)

**Home · Messages · Learning · Fees · More**

If billing is off, the Fees slot becomes **Attendance**. Messaging moves out of More and gets the second slot, because "How do I contact the school?" is the job that still fails (assessment v2 §4). Attendance stays one tap away: it is the Home "Today" card, and it is also listed in More (the drawer mirrors the sidebar).

## 3. Messaging redesign

- **Thread list** (`messages/parent_inbox.html`): large title "Messages". Each row shows:
  - an avatar: a building icon for *School office*, initials for a teacher;
  - the name, plus a child chip;
  - the topic;
  - a one-line preview, with "You:" when the last message is yours;
  - a short time ("14:05", "Yesterday", "28 Nov").
  
  Unread rows are bold and carry a gold count. A round gold **compose** button (+) floats above the tab bar. The empty state has two actions: "Message the school" and the WhatsApp invite.
- **Thread** (`messages/parent_thread.html`, same JS and API as staff):
  - Your messages are navy bubbles on the right, the school's are white on the left. Each school message is labelled with the existing staff label ("Ada Admin (school office)").
  - Day separators ("Today", "Yesterday", "Fri 28 Nov").
  - **Read state** on your last message: "Sent" or **"Seen"**, worked out from `message_recipients.is_read`.
  - A sticky composer: attach (office threads), an auto-growing field and a round send button.
  - A closed thread shows a calm notice instead of the composer.
- **Compose**: a large title on phones. Send sits above the tab bar. A "Prefer WhatsApp?" link appears when the assistant is available.

## 4. WhatsApp assistant invite

The service `app/services/parent_assistant.whatsapp_assistant_invite(db, user)` decides whether the invite shows and in which state. Rules:

1. **Hidden** unless `whatsapp_verification.whatsapp_available` is true. That means the tenant feature `whatsapp_enabled` is on, the plan includes WhatsApp, the subscription is in good standing, and Meta is configured.
2. **Connected and opted in** → `chat`. The link is `https://wa.me/<business display number>?text=Hi! I'd like some help, please.` (a fixed greeting, no personal data).
3. **Connected but replied STOP** → `paused`. The link is prefilled with `START`.
4. **Not connected** → `connect`. **Connected more than 12 months ago** → `reconnect`. Both link to the existing path at `/profile#whatsapp-section`, never a dead `wa.me` link.
5. **No business display number configured** → no `wa.me` link, so `chat` and `paused` are not shown at all.
6. Wording depends on bot mode: AI (plan and tenant `whatsapp_ai_enabled`) is called the "assistant"; MENU is called "{School} on WhatsApp".

Placements:
- **Home**: a help card after Quick actions. In the `connect` state it is the existing dismissible prompt (`#wa-connect-prompt`, "Not now").
- **Messages**: a card under the thread list, and inside the empty state.
- **Compose** and **Fees**: a one-line "Prefer WhatsApp?" / "Questions about fees?" link.

Copy (EN; AF reuses the English for now):

| State | Title | Body | Button |
|---|---|---|---|
| chat · AI | Ask our WhatsApp assistant | Quick answers about attendance, reports, fees and school events, day or night. Just say hi. | Chat on WhatsApp |
| chat · menu | {School} on WhatsApp | Check attendance, reports, fees and events, or message the school, straight from WhatsApp. | Open WhatsApp |
| paused | WhatsApp messages are paused | You turned off WhatsApp messages from {School}. Send START to turn them back on. | Send START |
| connect | Get help on WhatsApp | {School} has a WhatsApp assistant for quick answers about attendance, reports, fees and events. Connect your number once to start chatting. | Connect WhatsApp |
| reconnect | Reconnect WhatsApp | It's been over a year since you connected your number. Reconnect it to keep chatting on WhatsApp. | Reconnect |

Footer, shown with chat · AI: "Answers come from your school's records in ClassUp. For anything urgent, call the school."
