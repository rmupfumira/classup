"""Web session cookies (F-09).

* ``access_token`` — short-lived JWT (60 min), HttpOnly.
* ``refresh_token`` — rotated on every use, HttpOnly. AuthMiddleware uses
  it to mint a new access token transparently when the old one expired,
  so the web app does not log people out every hour. Lifetime: parents
  90 days always; staff 30 days with "remember me", 24 hours without
  (all sliding: rotation restarts the period).
* ``mfa_challenge`` — the 5-minute MFA challenge while the web login waits
  for the 6-digit code; scoped to ``/login``.
"""

from __future__ import annotations

from starlette.responses import Response

from app.config import settings

ACCESS_COOKIE = "access_token"
REFRESH_COOKIE = "refresh_token"
# Set (with the access cookie, never a refresh cookie) inside the Android/iOS
# app's web view by the exchange endpoint. Tells AuthMiddleware to send an
# expired page load to /app/renew instead of the login form.
APP_COOKIE = "cu_app"
MFA_COOKIE = "mfa_challenge"
MFA_COOKIE_PATH = "/login"


def _common() -> dict:
    return {"httponly": True, "secure": settings.is_production, "samesite": "lax"}


def refresh_lifetime(role: str | None, remember: bool):
    """How long a refresh token lasts. Parents are always remembered, for
    ``jwt_parent_refresh_token_expire_days`` (they use ClassUp on their own
    phone and shouldn't have to sign in again and again); staff get 30 days
    with "remember me", 24 hours without. Sliding: rotation restarts it."""
    from datetime import timedelta

    if role == "PARENT":
        return timedelta(days=settings.jwt_parent_refresh_token_expire_days)
    if remember:
        return timedelta(days=settings.jwt_refresh_token_expire_days)
    return timedelta(hours=settings.jwt_session_refresh_hours)


def refresh_max_age(remember: bool) -> int:
    if remember:
        return settings.jwt_refresh_token_expire_days * 24 * 60 * 60
    return settings.jwt_session_refresh_hours * 60 * 60


def set_auth_cookies(response: Response, tokens, remember: bool) -> None:
    """Set both session cookies from a LoginResponse (or any object with
    ``access_token`` / ``refresh_token``)."""
    response.set_cookie(
        key=ACCESS_COOKIE,
        value=tokens.access_token,
        max_age=settings.jwt_access_token_expire_minutes * 60,
        path="/",
        **_common(),
    )
    response.set_cookie(
        key=REFRESH_COOKIE,
        value=tokens.refresh_token,
        max_age=getattr(tokens, "refresh_expires_in", None) or refresh_max_age(remember),
        path="/",
        **_common(),
    )


def set_app_session_cookies(response: Response, access_token: str) -> None:
    """The app web view's session: an access cookie plus the app marker.
    Deliberately no refresh cookie: only the native layer refreshes."""
    response.set_cookie(
        key=ACCESS_COOKIE,
        value=access_token,
        max_age=settings.jwt_access_token_expire_minutes * 60,
        path="/",
        **_common(),
    )
    response.set_cookie(key=APP_COOKIE, value="1", path="/", **_common())


def clear_app_cookie(response: Response) -> None:
    response.delete_cookie(key=APP_COOKIE, path="/", **_common())


def clear_auth_cookies(response: Response) -> None:
    response.delete_cookie(key=ACCESS_COOKIE, path="/", **_common())
    response.delete_cookie(key=REFRESH_COOKIE, path="/", **_common())


def set_mfa_cookie(response: Response, challenge: str) -> None:
    response.set_cookie(
        key=MFA_COOKIE, value=challenge, max_age=300, path=MFA_COOKIE_PATH, **_common(),
    )


def clear_mfa_cookie(response: Response) -> None:
    response.delete_cookie(key=MFA_COOKIE, path=MFA_COOKIE_PATH, **_common())
