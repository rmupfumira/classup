"""Authentication middleware for JWT token validation."""

import logging
import uuid
from typing import Callable

from fastapi import Request, Response
from fastapi.responses import RedirectResponse
from starlette.middleware.base import BaseHTTPMiddleware

from app.utils.auth_cookies import (
    ACCESS_COOKIE,
    APP_COOKIE,
    REFRESH_COOKIE,
    clear_auth_cookies,
    set_auth_cookies,
)
from app.utils.security import decode_access_token, decode_refresh_token
from app.utils.tenant_context import (
    clear_all_context,
    set_current_user_id,
    set_current_user_role,
    set_tenant_id,
)

logger = logging.getLogger(__name__)


def _rewrite_cookie_header(request: Request, cookies: dict[str, str | None]) -> None:
    """Change the cookies downstream handlers see for this request.

    Handlers (``_require_auth``, ``/login``, ``/``) read
    ``request.cookies["access_token"]`` themselves, so after a silent
    refresh they must see the new token, and after a revocation they must
    see none.
    """
    current = dict(request.cookies)
    for name, value in cookies.items():
        if value is None:
            current.pop(name, None)
        else:
            current[name] = value
    header = "; ".join(f"{k}={v}" for k, v in current.items())
    headers = [(k, v) for k, v in request.scope["headers"] if k != b"cookie"]
    if header:
        headers.append((b"cookie", header.encode("latin-1")))
    request.scope["headers"] = headers
    # Starlette caches parsed cookies on the Request object.
    request.__dict__.pop("_cookies", None)


class AuthMiddleware(BaseHTTPMiddleware):
    """Middleware that extracts and validates JWT tokens from requests.

    Supports both cookie-based auth (for web) and Authorization header (for API).

    F-09:
    * a token whose ``tv`` no longer matches the user's token_version
      (password change, deactivation, role change, sign out everywhere)
      is ignored — and its cookies are cleared;
    * a web request whose access cookie is missing or expired but which
      carries a valid ``refresh_token`` cookie is refreshed transparently
      (rotation), so people are not logged out every hour.
    """

    # Paths that don't require authentication
    EXEMPT_PATHS = {
        "/",
        "/login",
        "/login/mfa",
        "/register",
        "/forgot-password",
        "/reset-password",
        "/health",
        "/api/docs",
        "/api/redoc",
        "/api/openapi.json",
        "/api/v1/auth/login",
        "/api/v1/auth/login/mfa",
        "/api/v1/auth/refresh",
        "/api/v1/auth/register",
        "/api/v1/auth/forgot-password",
        "/api/v1/auth/reset-password",
        "/api/v1/auth/invitations/verify",
        "/api/v1/invitations/verify",
        "/api/v1/whatsapp/webhook",
        "/api/v1/paystack/webhook",
        # Payment gateway webhooks — gateway posts here, no JWT possible.
        # Each provider's route does its own HMAC signature check.
        "/api/v1/yoco/webhook",
        "/api/v1/paynow/webhook",
        "/api/v1/plans",
        "/api/v1/auth/trial-signup",
        # Android/iOS app: authorised by an installation signature or a
        # one-time exchange code (mobile_session_service), not a JWT.
        "/api/v1/app/installations",
        "/api/v1/auth/app-session/exchange",
        "/app/renew",
        # Public List-Unsubscribe endpoint — Gmail / Yahoo POST here
        # on one-click unsubscribe. Authorised by the signed
        # ``?u=<user_id>&sig=<hmac>`` query string; no cookie or JWT.
        "/unsubscribe",
    }

    # Exempt pages that still get a silent refresh on GET, so a returning
    # user with a valid refresh cookie lands on the dashboard rather than
    # the login form.
    # /register too: an invitation link opened while signed in becomes
    # "add this school to your account" (school_join_service), which needs
    # the checked (token version) and refreshed session.
    REFRESH_ON_GET = {"/", "/login", "/register"}

    # Path prefixes that don't require authentication
    EXEMPT_PREFIXES = {
        "/static/",
        "/favicon",
        # Local-disk file links (development only); authorised by their
        # signed, expiring token like R2's presigned URLs.
        "/dev-files/",
    }

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        """Process request and extract authentication context."""
        # Clear context from previous request
        clear_all_context()

        # Check if path is exempt from auth
        path = request.url.path
        if self._is_exempt_path(path) and not (
            request.method == "GET" and path in self.REFRESH_ON_GET
        ):
            return await call_next(request)

        bearer = self._bearer(request)
        token = bearer or request.cookies.get(ACCESS_COOKIE)
        payload = decode_access_token(token) if token else None
        if payload is not None and not await self._token_is_live(payload):
            payload = None
            if bearer is None:
                # Revoked cookie: make the handler see no token at all.
                _rewrite_cookie_header(request, {ACCESS_COOKIE: None})
                token = None

        refreshed = None
        clear_cookies = False
        if payload is None and bearer is None and request.cookies.get(REFRESH_COOKIE):
            refreshed = await self._silent_refresh(request.cookies[REFRESH_COOKIE])
            if refreshed is not None:
                tokens, remember = refreshed
                payload = decode_access_token(tokens.access_token)
                _rewrite_cookie_header(
                    request,
                    {ACCESS_COOKIE: tokens.access_token, REFRESH_COOKIE: tokens.refresh_token},
                )
            else:
                clear_cookies = True
                _rewrite_cookie_header(request, {ACCESS_COOKIE: None, REFRESH_COOKIE: None})
        elif payload is None and bearer is None and token:
            # Expired / invalid access cookie and no way to refresh it.
            clear_cookies = True
            _rewrite_cookie_header(request, {ACCESS_COOKIE: None})

        if payload is None and bearer is None and self._needs_app_renewal(request):
            # Inside the Android/iOS app the web view has no refresh cookie:
            # the app renews natively and hands back a new exchange code.
            from urllib.parse import quote

            target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
            redirect = RedirectResponse(
                url=f"/app/renew?next={quote(target, safe='')}", status_code=302,
            )
            clear_auth_cookies(redirect)
            clear_all_context()
            return redirect

        if payload:
            # Set context variables
            try:
                user_id = uuid.UUID(payload["sub"])
                set_current_user_id(user_id)

                if payload.get("tenant_id"):
                    tenant_id = uuid.UUID(payload["tenant_id"])
                    set_tenant_id(tenant_id)

                if payload.get("role"):
                    set_current_user_role(payload["role"])
            except (ValueError, TypeError):
                # Invalid UUID format - context will remain unset
                pass

        response = await call_next(request)

        if refreshed is not None:
            tokens, remember = refreshed
            # Don't clobber cookies the handler itself set (login/logout).
            already = {
                v.decode("latin-1").split("=", 1)[0]
                for k, v in response.raw_headers if k == b"set-cookie"
            }
            if ACCESS_COOKIE not in already and REFRESH_COOKIE not in already:
                set_auth_cookies(response, tokens, remember)
        elif clear_cookies:
            already = {
                v.decode("latin-1").split("=", 1)[0]
                for k, v in response.raw_headers if k == b"set-cookie"
            }
            if ACCESS_COOKIE not in already:
                clear_auth_cookies(response)

        # Clear context after request
        clear_all_context()

        return response

    def _needs_app_renewal(self, request: Request) -> bool:
        """A page load in the app's web view with no usable session.

        Public pages (``/``, ``/login``, ``/register``) never redirect, so a
        failed renewal can always fall back to the login page.
        """
        from app.config import settings

        path = request.url.path
        return (
            settings.mobile_app_enabled
            and request.method == "GET"
            and request.cookies.get(APP_COOKIE) == "1"
            and not request.cookies.get(REFRESH_COOKIE)
            and not path.startswith("/api/")
            and not self._is_exempt_path(path)
        )

    @staticmethod
    async def _token_is_live(payload: dict) -> bool:
        """Token version still current and, for app tokens (``sid``), the
        device session not revoked."""
        from app.services import token_version

        if not await token_version.token_is_current(payload):
            return False
        if payload.get("sid"):
            from app.services import mobile_session_service

            return await mobile_session_service.session_is_active(payload["sid"])
        return True

    async def _silent_refresh(self, refresh_cookie: str):
        """Rotate the refresh cookie. Returns (LoginResponse, remember) or None."""
        payload = decode_refresh_token(refresh_cookie)
        if not payload:
            return None
        from app.database import get_db_context
        from app.exceptions import ClassUpException
        from app.services.auth_service import get_auth_service

        try:
            async with get_db_context() as db:
                tokens = await get_auth_service().refresh_token(db, refresh_cookie)
        except ClassUpException:
            return None
        except Exception:  # noqa: BLE001 - never 500 a page over a refresh
            logger.exception("Silent token refresh failed")
            return None
        return tokens, bool(payload.get("rm", True))

    def _is_exempt_path(self, path: str) -> bool:
        """Check if the path is exempt from authentication."""
        if path in self.EXEMPT_PATHS:
            return True

        for prefix in self.EXEMPT_PREFIXES:
            if path.startswith(prefix):
                return True

        # Public signed-link RSVP: /events/{uuid}/rsvp?u=…&r=…&sig=…
        # Parent taps a button in the event invitation email — the HMAC
        # in the query string is the authorisation, so we don't need
        # (and can't get) a JWT here.
        if path.startswith("/events/") and path.endswith("/rsvp"):
            return True

        return False

    @staticmethod
    def _bearer(request: Request) -> str | None:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            return auth_header.removeprefix("Bearer ").strip() or None
        return None

    def _extract_token(self, request: Request) -> str | None:
        """Extract JWT token from request.

        Priority:
        1. Authorization header (Bearer token)
        2. access_token cookie

        Returns:
            Token string or None if not found
        """
        return self._bearer(request) or request.cookies.get(ACCESS_COOKIE)
