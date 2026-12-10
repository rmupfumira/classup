# ClassUp Staging on iPhone: build and TestFlight

The iOS project (`ios/App`) is generated and committed. Plugins come in through
Swift Package Manager. The app loads https://classup-staging.up.railway.app, the
same as the Android build.

Building needs a current Xcode (Swift tools 6, and Apple's upload SDK rule), so
it runs on a **GitHub-hosted Mac**: `.github/workflows/ios-testflight.yml`. No Mac
of our own is needed.

## A. Apple, once (browser)

1. **App ID**: developer.apple.com → Certificates, IDs & Profiles → Identifiers → **+** →
   App IDs → App. Description "ClassUp Staging", Bundle ID **Explicit**
   `za.co.classup.app.staging`. Under Capabilities tick **Push Notifications**.
   Continue → Register.
2. **Push key (APNs)**: Keys → **+** → name "ClassUp push", tick **Apple Push
   Notifications service (APNs)** → Configure → environment **Sandbox & Production** →
   Save → Continue → Register → **Download** the `.p8`. You can only download it once.
   Note the **Key ID**.
3. **Team ID**: Membership details (developer.apple.com/account → Membership). It's
   10 characters.
4. **Railway → ClassUp staging web service → Variables**:
   - `APNS_KEY_P8`: open the push `.p8` in a text editor and paste all of it, including
     the BEGIN/END lines
   - `APNS_KEY_ID`: the push key's Key ID
   - `APNS_TEAM_ID`: the Team ID
5. **App record**: appstoreconnect.apple.com → Apps → **+** → New App. Platform iOS,
   Name "ClassUp Staging" (must be unique on the App Store; add a word if it's taken),
   language English (U.K.), Bundle ID `za.co.classup.app.staging`, SKU
   `classup-staging`, User Access Full.
6. **Build key (App Store Connect API)**: App Store Connect → Users and Access →
   **Integrations** → App Store Connect API → Team Keys → **+**. Name "GitHub
   TestFlight", Access **Admin** (Xcode's automatic signing must create the
   distribution certificate and profile). Generate → **Download** the `.p8` (once
   only). Note the **Key ID** and the **Issuer ID** above the list.

Keep both `.p8` files in a password manager and delete them from Downloads.

## B. GitHub, once

github.com/rmupfumira/classup → Settings → Secrets and variables → Actions → **New
repository secret**, four times:

| Secret | Value |
|---|---|
| `ASC_KEY_P8` | all the text of the **build** key `.p8` (step A6) |
| `ASC_KEY_ID` | its Key ID |
| `ASC_ISSUER_ID` | the Issuer ID |
| `APPLE_TEAM_ID` | the Team ID |

## C. Make a build

Push a tag starting with `ios-` on the commit you want (normally `staging`):

```sh
git tag ios-0.2.0-1 origin/staging && git push origin ios-0.2.0-1
```

Or use Actions → **iOS TestFlight** → Run workflow. That button only appears once the
workflow file is on `main`. The run takes about 10–15 min, and its summary says when
the build is uploaded. Apple then processes it for 10–30 min.

## D. Testers

App Store Connect → the app → **TestFlight**:

- **Internal testing** (people on your App Store Connect team, up to 100, no review):
  create a group, add the build and the testers.
- **External testing** (anyone by email or a public link, up to 10,000): create a
  group, add the build. The first build goes through a short beta review (usually
  under a day) and asks for test notes plus a demo login for the reviewer. Use a
  staging test account, never a real parent's.

Testers install **TestFlight** from the App Store, open the invite, and tap Install.
Builds expire after 90 days.

## Notes

- Push: the app hands its APNs token to `/api/v1/push/app-token` (platform IOS,
  provider APNS). The server sends to Apple directly (`app/services/apns_service.py`),
  with no Firebase on iPhone. Without the three `APNS_*` variables, iPhones simply get
  no pushes.
- `WKAppBoundDomains` in Info.plist lists the staging and production hosts. Any other
  site opens outside the app.
- Icon and launch image: `python scripts/ios_assets.py` (from `mobile/`).
- With a Mac on macOS 15+ and Xcode 26 (and Node 24) you can also build by hand: `npm ci && npx cap
  sync ios`, open `ios/App/App.xcodeproj`, set the Team, then Run or Product → Archive.
- **Staying signed in** (`App/ClassUpNative.swift`): the app keeps the sign-in itself. A
  Secure Enclave key identifies the install, the refresh token sits in the Keychain (this
  device only) and every auth call is signed. The web view only gets a 60-minute access
  cookie through a one-time code, so closing the app or opening it from a notification
  never asks for the password again. It needs `MOBILE_APP_ENABLED=true` on the server.
  With it off, the login form falls back to the plain web sign-in (cookies only, which
  iOS can lose when the app is closed). Sign-out in the app ends the native session too.
- **Xcode 27 before April 2027**: Apple will refuse uploads built with an older SDK
  (warning ITMS-90725). Xcode 27 is expected on GitHub's `macos-26` runners only, so
  switch the workflow's default runner from `macos-15` back to `macos-26` (or pick it per
  run under Run workflow).
