# ClassUp Staging on iPhone: build and TestFlight

The iOS project (`ios/App`) is generated and committed. Plugins come in through
Swift Package Manager (no CocoaPods). The app loads
https://classup-staging.up.railway.app, the same as the Android build.

## One-time setup (Apple Developer account)

1. **App ID**: developer.apple.com → Certificates, IDs & Profiles → Identifiers → **+** →
   App IDs → App. Bundle ID (explicit) `za.co.classup.app.staging`. Tick
   **Push Notifications**. Save.
2. **APNs key**: Keys → **+** → name it "ClassUp push", tick **Apple Push
   Notifications service (APNs)** → Continue → Register → **Download** the `.p8`
   file. You can only download it once. Note the **Key ID** on that page and your
   **Team ID** (top right of the developer site).
3. **Railway → staging service → Variables** (you set these, never in chat or git):
   - `APNS_KEY_P8`: the whole text of the .p8 file, including the BEGIN/END lines
   - `APNS_KEY_ID`: the Key ID
   - `APNS_TEAM_ID`: the Team ID
   - `APNS_TOPIC`: `za.co.classup.app.staging` (the default, so this one is optional)

   Then delete the downloaded .p8 from Downloads, or keep it in a password manager.
4. **App Store Connect** (appstoreconnect.apple.com) → Apps → **+** → New App: iOS,
   name "ClassUp Staging", bundle ID `za.co.classup.app.staging`, SKU `classup-staging`.

## Build on the Mac

You need Xcode 16 or later, Node 20 or later, and git.

```sh
git clone <repo> && cd ClassUpV2 && git checkout staging
cd mobile
npm ci
npx cap sync ios
open ios/App/App.xcodeproj
```

In Xcode:

1. Select the **App** target → **Signing & Capabilities** → Team = your team
   (keep "Automatically manage signing" on). Check that **Push Notifications** is
   listed as a capability. If it isn't, click **+ Capability** → Push Notifications.
2. **Run on your own iPhone first**: plug it in, pick it as the run destination, press ▶.
   (The first time, the iPhone asks you to trust the developer: Settings → General →
   VPN & Device Management.) Sign in. Allow notifications when asked. Pushes work
   here too: the server falls back to Apple's sandbox for Xcode builds.
3. **TestFlight**: run destination "Any iOS Device (arm64)" → Product → **Archive** →
   Distribute App → **TestFlight & App Store** → Upload. Every upload needs a higher
   build number: App target → General → Build.
4. In App Store Connect → the app → **TestFlight**: when processing finishes (10–30
   min), answer the export-compliance question if asked (the app says it uses no
   non-exempt encryption). Under **Internal Testing**, add testers (up to 100 people
   on your team, no review). For people outside your team, use **External Testing**;
   the first build goes through a short beta review. Testers install the
   **TestFlight** app and accept the email invite.

## Icon and launch screen

`python scripts/ios_assets.py` (from `mobile/`) redraws the 1024 px icon and the
navy launch image from the logo.svg geometry.

## Notes

- Push: the app hands its APNs token to `/api/v1/push/app-token` (platform IOS,
  provider APNS). The server sends to Apple directly (`app/services/apns_service.py`).
  No Firebase on iPhone.
- `WKAppBoundDomains` in Info.plist lists the staging and production hosts. Any other
  site opens outside the app.
