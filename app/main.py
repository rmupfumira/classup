"""FastAPI application factory and entry point."""

import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from slowapi.errors import RateLimitExceeded
from starlette.datastructures import Headers, MutableHeaders
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import HTTPConnection
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import settings
from app.database import close_db, start_db_stats, stop_db_stats
from app.services import push_dispatch  # noqa: F401  (registers the push-on-notification ORM hooks)
from app.exceptions import (
    create_exception_handlers,
)
from app.observability import RequestIDMiddleware, configure_logging, init_sentry
from app.rate_limit import limiter, rate_limit_exceeded_handler
from app.templates_config import templates

# Configure logging from config: APP_LOG_LEVEL, or DEBUG when APP_DEBUG is on.
# (Previously DEBUG was forced on for every environment.)
log_level = (
    logging.DEBUG
    if settings.app_debug
    else getattr(logging, settings.app_log_level, logging.INFO)
)
# Every record carries request_id / tenant_id / user_id (app.observability);
# LOG_FORMAT=json switches to one JSON object per line.
configure_logging(log_level, settings.log_format)
logger = logging.getLogger(__name__)
logger.info("Logging configured at level: %s", logging.getLevelName(log_level))
# Sentry only when SENTRY_DSN is set (PII scrubbed in before_send).
init_sentry(settings.sentry_dsn, settings.app_env, settings.sentry_traces_sample_rate)

# Base paths
BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"


# ---------------------------------------------------------------------------
# Pure-ASGI middlewares (no BaseHTTPMiddleware task hop, streaming-safe)
# ---------------------------------------------------------------------------


class ResponseHeadersMiddleware:
    """Adds ``Server-Timing`` to every HTTP response and
    ``Cache-Control: private, no-cache`` to signed-in HTML pages that don't
    set their own caching (owner decision 2: the back button stays instant,
    but the browser revalidates before reusing a personalised page).

    Server-Timing reports ``app`` (time until the response starts) and
    ``db`` (SQL time and statement count, collected by the engine hooks in
    ``app.database`` for this request's context).
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = time.perf_counter()
        stats, token = start_db_stats()
        conn = HTTPConnection(scope)
        signed_in = bool(
            conn.cookies.get("access_token")
            or conn.headers.get("authorization", "").startswith("Bearer ")
        )

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                app_ms = (time.perf_counter() - started) * 1000.0
                headers.append(
                    "Server-Timing",
                    f"app;dur={app_ms:.1f}, "
                    f'db;dur={stats.elapsed_ms:.1f};desc="{stats.queries} queries, '
                    f'{stats.checkouts} conns"',
                )
                if (
                    signed_in
                    and "cache-control" not in headers
                    and headers.get("content-type", "").startswith("text/html")
                ):
                    headers["Cache-Control"] = "private, no-cache"
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            stop_db_stats(token)


# GET routes with side effects. A browser prefetch of one of these must
# never run it (the user hasn't navigated yet).
_PREFETCH_BLOCKED_EXACT = {"/logout", "/dashboard/select-child"}
_PREFETCH_BLOCKED_PREFIXES = ("/messages/thread/",)


def _is_side_effecting_get(path: str) -> bool:
    if path in _PREFETCH_BLOCKED_EXACT or path.startswith(_PREFETCH_BLOCKED_PREFIXES):
        return True
    # /events/{id}/rsvp records an RSVP from a signed link
    return path.startswith("/events/") and path.rstrip("/").endswith("/rsvp")


class PrefetchGuardMiddleware:
    """Declines browser prefetches of side-effecting GET routes before auth,
    audit or the handler run (defence in depth behind the client allow-list)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and scope["method"] == "GET"
            and _is_side_effecting_get(scope["path"])
        ):
            from app.middleware.audit import is_prefetch_request, prefetch_declined_response

            if is_prefetch_request(Headers(scope=scope)):
                await prefetch_declined_response()(scope, receive, send)
                return
        await self.app(scope, receive, send)


class AppGZipMiddleware(GZipMiddleware):
    """Starlette gzip, minus Range requests (a gzipped 206 body would not
    match its Content-Range). Non-HTTP scopes (WebSocket) pass straight
    through in the parent class; ``text/event-stream`` and responses that
    already carry Content-Encoding are left alone there too."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and Headers(scope=scope).get("range"):
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


def start_dev_dispatchers() -> list:
    """WA_DISPATCH_IN_WEB (development / tests only): run the inbound and
    outbound WhatsApp dispatchers as lifespan tasks of this process, so a
    single ``uvicorn`` answers WhatsApp without a worker. Production runs
    them in the worker supervisor (app/worker_runtime.py)."""
    import asyncio

    from app.services.wa_bot.inbound_dispatcher import InboundDispatcher
    from app.services.wa_bot.outbound.dispatcher import OutboundDispatcher

    tasks = [
        asyncio.create_task(InboundDispatcher().run_forever(), name="wa-inbound"),
        asyncio.create_task(OutboundDispatcher().run_forever(), name="wa-outbound"),
    ]
    logger.warning("WA_DISPATCH_IN_WEB: WhatsApp dispatchers running in the web process "
                   "(development only)")
    return tasks


async def stop_dev_dispatchers(tasks: list) -> None:
    import asyncio

    for task in tasks:
        task.cancel()
    for result in await asyncio.gather(*tasks, return_exceptions=True):
        if isinstance(result, Exception):
            logger.error("WhatsApp dispatcher ended with %s", type(result).__name__,
                         exc_info=result)


def create_app() -> FastAPI:
    """Create and configure the FastAPI application."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        """Application lifespan events."""
        logger.info(f"Starting {settings.app_name} in {settings.app_env} mode")

        # Opportunistic audit log cleanup on startup — respect retention config
        try:
            from app.database import get_db_context
            from app.services.audit_service import get_audit_service
            from app.utils.rls import rls_bypass

            with rls_bypass("startup: platform audit log purge"):
                async with get_db_context() as db:
                    deleted = await get_audit_service().purge_old(db)
                    await db.commit()
            if deleted:
                logger.info(f"Startup audit purge removed {deleted} old rows")
        except Exception:
            logger.exception("Startup audit purge failed (non-fatal)")

        # F-08: say loudly when DB_RLS_ENFORCE and the DB role disagree.
        try:
            from app.database import engine as _engine
            from app.utils.rls import log_role_status

            await log_role_status(_engine)
        except Exception:
            logger.exception("RLS role check failed (non-fatal)")

        # Local development only (refused in production by the config
        # check): run the WhatsApp dispatchers inside this process.
        dispatch_tasks = start_dev_dispatchers() if (
            settings.wa_dispatch_in_web and settings.wa_pipeline_v2
        ) else []

        yield
        logger.info(f"Shutting down {settings.app_name}")
        await stop_dev_dispatchers(dispatch_tasks)
        await close_db()
        from app.redis import close_redis

        await close_redis()

    app = FastAPI(
        title=settings.app_name,
        description="Multi-tenant SaaS platform for managing schools and daycare centers",
        version="2.0.0",
        # Debug-only and never on a deployed instance (settings.docs_enabled).
        docs_url="/api/docs" if settings.docs_enabled else None,
        redoc_url="/api/redoc" if settings.docs_enabled else None,
        openapi_url="/api/openapi.json" if settings.docs_enabled else None,
        lifespan=lifespan,
    )

    # Rate limiting
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, rate_limit_exceeded_handler)

    # Security headers middleware
    class SecurityHeadersMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            response = await call_next(request)
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["X-XSS-Protection"] = "1; mode=block"
            response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
            response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
            if settings.is_production:
                response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
            return response

    # Gzip is the innermost user middleware on purpose: the
    # BaseHTTPMiddleware layers above re-stream every body in chunks, so an
    # outer gzip would never see a whole body, would ignore minimum_size and
    # would drop Content-Length. Here it sees the handler's own response.
    app.add_middleware(AppGZipMiddleware, minimum_size=1024, compresslevel=6)

    app.add_middleware(SecurityHeadersMiddleware)

    # Trust proxy headers (Railway terminates SSL at the proxy)
    # This ensures url_for() generates https:// URLs in production.
    # FORWARDED_ALLOW_IPS limits whose X-Forwarded-* we believe; rate-limit
    # keys never use the client-supplied leftmost hop (app/rate_limit.py).
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
    app.add_middleware(ProxyHeadersMiddleware, trusted_hosts=settings.forwarded_allow_ips_list)

    # Add CORS middleware
    cors_origins = ["*"] if settings.is_development else [
        settings.app_base_url,
        "https://classup.co.za",
        "https://www.classup.co.za",
    ]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Add subscription enforcement middleware (runs after auth)
    from app.middleware.subscription import SubscriptionMiddleware
    app.add_middleware(SubscriptionMiddleware)

    # Audit middleware — records user actions. Must run AFTER auth populates
    # the user/tenant context, so register it BEFORE auth (LIFO). Also runs
    # BEFORE subscription so 402 responses get logged as permission-denied.
    from app.middleware.audit import AuditMiddleware
    app.add_middleware(AuditMiddleware)

    # Add tenant context middleware — sets request.state.tenant so templates
    # (sidebar, mobile nav, banners) can check feature flags. Must run AFTER
    # AuthMiddleware populates tenant_id, so register it before Auth (LIFO).
    from app.middleware.tenant import TenantMiddleware
    app.add_middleware(TenantMiddleware)

    # Add authentication middleware
    from app.middleware.auth import AuthMiddleware
    app.add_middleware(AuthMiddleware)

    # Outer layers (added last = run first):
    #   ResponseHeaders (Server-Timing, Cache-Control) → PrefetchGuard
    #   → Auth → Tenant → Audit → Subscription → … → GZip → handler
    app.add_middleware(PrefetchGuardMiddleware)
    app.add_middleware(ResponseHeadersMiddleware)
    # Body size caps (413), checked on Content-Length and while streaming.
    from app.middleware.body_limit import BodySizeLimitMiddleware
    app.add_middleware(BodySizeLimitMiddleware)
    # CSP nonce + header (outer, so the nonce is set before any template
    # renders, including error pages).
    from app.middleware.csp import CSPMiddleware
    app.add_middleware(CSPMiddleware)
    # Outermost: every request (and every log line it causes) gets an ID.
    app.add_middleware(RequestIDMiddleware)

    # Mount static files. Content-hashed URLs (asset_url(), ?v=<sha256[:12]>)
    # get a one-year immutable Cache-Control; everything else revalidates.
    from app.utils.static_assets import HashedStaticFiles

    app.mount("/static", HashedStaticFiles(directory=str(STATIC_DIR)), name="static")

    # Register exception handlers
    exception_handlers = create_exception_handlers(templates)
    for exc_class, handler in exception_handlers.items():
        app.add_exception_handler(exc_class, handler)

    # Register routers
    register_routers(app)

    return app


def register_routers(app: FastAPI):
    """Register all API and web routers."""
    from app.api.v1 import api_router
    from app.web import web_router

    # Health check + root — MUST be registered BEFORE web_router,
    # because web_router ends with a /{slug} catch-all that would
    # otherwise shadow /health and make Railway's healthcheck fail.
    @app.get("/health", tags=["Health"])
    async def health_check():
        """Liveness: cheap, no I/O. Deliberately does not reveal the
        environment name."""
        return {"status": "healthy"}

    @app.get("/health/ready", tags=["Health"])
    async def readiness_check():
        """Readiness: Postgres (and Redis when configured), 2s timeout each.
        200 when all pass, 503 otherwise (Railway's healthcheckPath)."""
        from app.health import readiness

        status_code, body = await readiness()
        return JSONResponse(body, status_code=status_code,
                            headers={"Cache-Control": "no-store"})

    # ------------------------------------------------------------------
    # PWA routes — must also dodge the /{slug} catch-all.
    # The manifest needs the `application/manifest+json` content type, and
    # the service worker MUST be served from / (not /static/) so its scope
    # covers the whole app. We read these from disk on every request — they
    # rarely change, and there's an HTTP cache header for the SW that
    # browsers respect.
    # ------------------------------------------------------------------
    from fastapi.responses import FileResponse

    @app.get("/manifest.webmanifest", include_in_schema=False)
    async def pwa_manifest():
        """Web app manifest — registered at root for proper scope."""
        return FileResponse(
            STATIC_DIR / "manifest.webmanifest",
            media_type="application/manifest+json",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    @app.get("/sw.js", include_in_schema=False)
    async def pwa_service_worker():
        """Service worker — must be served from / for full-app scope.
        Browsers refuse to register a SW with a scope wider than its URL."""
        return FileResponse(
            STATIC_DIR / "sw.js",
            media_type="application/javascript",
            headers={
                # Don't cache the service worker itself — clients need to
                # check for updates on every page load
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Service-Worker-Allowed": "/",
            },
        )

    @app.get("/offline", include_in_schema=False)
    async def pwa_offline_fallback(request: Request):
        """Offline fallback page — pre-cached by the SW on install."""
        return templates.TemplateResponse(
            "offline.html",
            {
                "request": request,
                "app_name": settings.app_name,
                "user": None,
                "current_language": "en",
            },
        )

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon():
        """Convenience: serve the favicon from root for browsers that
        always look for /favicon.ico regardless of <link> tags."""
        return FileResponse(
            STATIC_DIR / "img" / "icons" / "favicon.ico",
            media_type="image/x-icon",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @app.get("/", include_in_schema=False)
    async def root(request: Request):
        """Redirect root to login or dashboard based on auth status."""
        from fastapi.responses import RedirectResponse

        from app.utils.security import decode_access_token

        # Check if user is authenticated with a valid token
        token = request.cookies.get("access_token")
        if token:
            payload = decode_access_token(token)
            if payload:
                return RedirectResponse(url="/dashboard", status_code=302)
            # Invalid token - clear it and go to login
            response = RedirectResponse(url="/login", status_code=302)
            response.delete_cookie("access_token")
            return response
        return RedirectResponse(url="/login", status_code=302)

    # Local-disk file downloads (development only; 404 elsewhere)
    from app.web.dev_files import router as dev_files_router
    app.include_router(dev_files_router)

    # API routes (versioned)
    app.include_router(api_router, prefix="/api/v1")

    # Web routes (HTML pages) — includes /{slug} catch-all at the end
    app.include_router(web_router)


# Create the app instance
app = create_app()


def main():
    """Entry point for running the application."""
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=8000,
        reload=settings.is_development,
        log_level=settings.app_log_level.lower(),
    )


if __name__ == "__main__":
    main()
