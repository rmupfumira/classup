"""Web session cookies (F-09).

* ``access_token`` — short-lived JWT (60 min), HttpOnly.
* ``refresh_token`` — rotated on every use, HttpOnly. AuthMiddleware uses
  it to mint a new access token transparently when the old one expired,
  so the web app does not log people out every hour. Lifetime: 30 days
  with "remember me", 24 hours (sliding) without.
* ``mfa_challenge`` — the 5-minute MFA challenge while the web login waits
  for the 6-digit code; scoped to ``/login``.
"""

from __future__ import annotations

from starlette.responses import Response

from app.config import settings

ACCESS_COOKIE = "access_token"
REFRESH_COOKIE = "refresh_token"
MFA_COOKIE = "mfa_challenge"
MFA_COOKIE_PATH = "/login"


def _common() -> dict:
    return {"httponly": True, "secure": settings.is_production, "samesite": "lax"}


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
        max_age=refresh_max_age(remember),
        path="/",
        **_common(),
    )


def clear_auth_cookies(response: Response) -> None:
    response.delete_cookie(key=ACCESS_COOKIE, path="/", **_common())
    response.delete_cookie(key=REFRESH_COOKIE, path="/", **_common())


def set_mfa_cookie(response: Response, challenge: str) -> None:
    response.set_cookie(
        key=MFA_COOKIE, value=challenge, max_age=300, path=MFA_COOKIE_PATH, **_common(),
    )


def clear_mfa_cookie(response: Response) -> None:
    response.delete_cookie(key=MFA_COOKIE, path=MFA_COOKIE_PATH, **_common())
