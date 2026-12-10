# ADR-0003: The app holds the login; the web view gets a one-time exchange code

- **Status:** Proposed
- **Assessment:** §4

## Context

- **Refresh tokens are single-use.** If one is presented again more than 30 seconds after its first use, ClassUp raises `token_version`, which **signs the user out on every device** [Code]. This is in `auth_service.refresh_token`.
- **The web view refreshes on its own.** `AuthMiddleware` quietly renews an expired session using the refresh cookie [Code].
- **The result:** if both the app and its web view held refresh tokens, they would compete to renew the session, and the loser would trigger the sign-out everywhere.
- **Parents stay signed in for a long time.** Their refresh tokens last 90 days, so a stolen one is worth a lot.

## Decision

1. **Login happens in native code.** The app-mode login page sends the details to `ClassUpNative.login`, and native code calls the existing `/api/v1/auth/login`. School selection, 2FA and lockout work exactly as they do today.
2. **The installation registers once.** At install time it creates a P-256 key in the Secure Enclave (iOS) or Keystore (Android) and registers the public key with ClassUp.
3. **Login and refresh calls are signed** with that key: installation id, timestamp, nonce, method, path and a hash of the request body. Timestamps are accepted within ±120 seconds, and each nonce only once within 5 minutes.
4. **Tokens are tied to a device session.** When an app logs in, ClassUp creates a `device_sessions` row. The tokens carry its id (`sid`) and the installation id (`iid`), and a refresh token with an `iid` is refused unless the request is signed.
5. **The web view gets a one-time code, not tokens:**
   - Native calls `POST /api/v1/auth/app-session/code` and gets back a 256-bit code that lasts 30 seconds. Only its hash is stored, in Redis.
   - The page sends the code in a POST body to `/api/v1/auth/app-session/exchange`. That endpoint accepts JSON only, requires `Origin` to match the app's address and the `X-ClassUp-App` header, and uses the code up in a single step (`GETDEL`).
   - The response sets an HttpOnly access cookie containing the `sid`, plus a `cu_app` marker cookie. **It never sets a refresh cookie.**
6. **When the cookie expires:**
   - **A page load** redirects to `/app/renew`, which runs native renewal and a new exchange.
   - **An API call** that gets a 401 asks native to renew, then retries.
7. **Revocation:** `AuthMiddleware` checks a cached `session_revoked:{sid}` flag, the same way it already checks `token_version`. Logout, "sign out this device", admin deactivation and a password change all revoke the session.
8. **Switching school** uses the existing endpoint. It creates a new device session for the other school's user record and revokes the old one, as the web already does.

## Alternatives

| Alternative | Why not |
|---|---|
| The web view keeps its own refresh cookie on a separate chain | No race, but two refresh lifecycles for one device. Revocation and auditing get harder, and it goes against "native is responsible". |
| Native code writes the cookie straight into the web view's cookie store | Avoids the exchange step, but relies on how each platform's cookie store syncs (`WKHTTPCookieStore` timing), and the server would no longer set the cookie attributes itself. Kept as a fallback if the POC finds problems with the exchange. |
| Pass the tokens to JavaScript | Rejected: long-lived tokens would be exposed to any script on the page. |
| Bearer token on every web view request | Not possible: page navigations can't carry custom headers. |

## Consequences

- **This is not a second login system.** It uses the existing endpoints, with four additions: the installation binding, the `sid` claim, one exchange endpoint and one renewal page.
- **The browser flow doesn't change.**
- **A stolen refresh token is useless without the phone's hardware key.**
- **New work:** three tables, Redis keys, a signature check and two small Jinja pages.

## Risks

- R-06: the access cookie expires while a form is half-filled. Renewal keeps the page, but a POC test confirms it.
- R-07: an exchange code leaks into logs.
- R-09: the phone's clock is wrong, so signed timestamps fall outside the window. The server returns its time in an error so native can correct the offset.
- Open questions Q-07 and Q-02.
