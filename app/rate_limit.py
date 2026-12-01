"""Rate limiting configuration using slowapi (F-10).

* Storage: Redis when ``REDIS_URL`` is set, so every worker / replica
  shares one counter; per-process memory otherwise. If Redis becomes
  unreachable, slowapi's in-memory fallback keeps enforcing the same
  limits per process — never unlimited.
* Key: the real client IP. See :func:`client_ip`.

Per-IP limits sit in front of the per-account lockout in
``app/services/login_throttle.py``.
"""

from __future__ import annotations

from slowapi import Limiter
from starlette.requests import Request

from app.config import settings

# Named limits so web and API routes share the same policy.
LOGIN_LIMIT = "10/minute"
MFA_LIMIT = "10/minute"
REFRESH_LIMIT = "30/minute"
TWO_FA_DISABLE_LIMIT = "5/minute"
FORGOT_PASSWORD_LIMIT = "3/minute"
RESET_PASSWORD_LIMIT = "5/minute"
INVITATION_VERIFY_LIMIT = "10/minute"
WS_TICKET_LIMIT = "30/minute"


def client_ip(request: Request) -> str:
    """The address rate limits are keyed on.

    With an explicit ``FORWARDED_ALLOW_IPS`` list, uvicorn's
    ProxyHeadersMiddleware has already resolved ``request.client`` to the
    rightmost untrusted X-Forwarded-For hop, so we use it as is.

    With ``FORWARDED_ALLOW_IPS="*"`` (Railway — its edge proxy range is not
    published) uvicorn would take the LEFTMOST X-Forwarded-For entry, which
    the client controls. Instead we use the header the edge proxy
    overwrites (``CLIENT_IP_HEADER``, default X-Real-IP), else the
    rightmost X-Forwarded-For entry (the one the nearest proxy appended).
    """
    if settings.forwarded_allow_ips.strip() == "*":
        header = (settings.client_ip_header or "").strip().lower()
        if header:
            value = request.headers.get(header, "").strip()
            if value:
                return value.split(",")[-1].strip()
        xff = request.headers.get("x-forwarded-for", "")
        if xff:
            hops = [h.strip() for h in xff.split(",") if h.strip()]
            if hops:
                return hops[-1]
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def build_limiter(storage_uri: str | None) -> Limiter:
    """Limiter on ``storage_uri`` (Redis) or memory, with the in-memory
    fallback switched on so a Redis outage never disables limits."""
    is_redis = bool(storage_uri) and storage_uri.startswith(("redis://", "rediss://"))
    return Limiter(
        key_func=client_ip,
        default_limits=["200/minute"],
        storage_uri=storage_uri or "memory://",
        storage_options={"socket_connect_timeout": 1, "socket_timeout": 1} if is_redis else {},
        in_memory_fallback_enabled=True,
        key_prefix="classup-rl",
    )


# Shared limiter instance — imported by API and web endpoints
limiter = build_limiter(settings.redis_url)


async def rate_limit_exceeded_handler(request: Request, exc):
    """429 for everyone: JSON for API callers, a friendly page for the web."""
    from fastapi.responses import JSONResponse

    from app.exceptions import wants_json

    retry_after = "60"
    if wants_json(request) or request.url.path.startswith("/api/"):
        response = JSONResponse(
            status_code=429,
            content={
                "status": "error",
                "message": "Too many attempts. Please wait a minute and try again.",
            },
        )
    else:
        from app.templates_config import templates

        response = templates.TemplateResponse(
            "errors/generic.html",
            {
                "request": request,
                "message": "Too many attempts. Please wait a minute and try again.",
                "status_code": 429,
            },
            status_code=429,
        )
    response.headers["Retry-After"] = retry_after
    return response
