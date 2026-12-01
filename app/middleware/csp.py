"""Content-Security-Policy with a per-request nonce (audit F-25).

Every HTML response carries an enforcing policy:

* scripts: same origin, cdnjs (Chart.js), the Tailwind CDN only while
  ``TAILWIND_MODE=cdn`` (or the built stylesheet is missing), and inline
  ``<script>`` blocks that carry this request's nonce. No 'unsafe-inline'
  and no 'unsafe-eval', so inline handler attributes (onclick="...") do
  not run; templates use ``data-onclick`` etc. instead (static/js/csp-actions.js).
* styles: 'unsafe-inline' stays (style="" attributes, Tailwind CDN's
  injected <style>, element.style in JS) plus Google Fonts.
* frame-ancestors 'none', base-uri 'self', object-src 'none',
  form-action 'self'.

Templates read the nonce with ``{{ csp_nonce() }}``:
``<script nonce="{{ csp_nonce() }}">``.
"""

from __future__ import annotations

import contextvars
import json
import logging
import re
import secrets
from urllib.parse import urlsplit

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import settings

logger = logging.getLogger(__name__)

# Browsers POST violation reports here (report-uri). Handled inside the
# middleware, before auth: reports arrive without credentials.
REPORT_PATH = "/csp-report"
_MAX_REPORT_BYTES = 16 * 1024

_HOST_RE = re.compile(r"^[A-Za-z0-9.-]+(:[0-9]{1,5})?$|^\[[0-9A-Fa-f:.]+\](:[0-9]{1,5})?$")

_nonce: contextvars.ContextVar[str] = contextvars.ContextVar("csp_nonce", default="")

SCRIPT_HOSTS = ("https://cdnjs.cloudflare.com",)
TAILWIND_CDN = "https://cdn.tailwindcss.com"
STYLE_HOSTS = ("https://fonts.googleapis.com",)
FONT_HOSTS = ("https://fonts.gstatic.com",)
# Presigned R2 URLs for photos, avatars, logos and documents.
STORAGE_HOSTS = ("https://*.r2.cloudflarestorage.com",)


def get_csp_nonce() -> str:
    """The current request's nonce (empty outside a request)."""
    return _nonce.get()


def _storage_origins() -> list[str]:
    origins = list(STORAGE_HOSTS)
    public = getattr(settings, "r2_public_url", None)
    if public:
        parts = urlsplit(public)
        if parts.scheme in ("http", "https") and parts.netloc:
            origins.append(f"{parts.scheme}://{parts.netloc}")
    return origins


def _tailwind_cdn_in_use() -> bool:
    try:
        from app.utils.static_assets import tailwind_built

        return not tailwind_built()
    except Exception:
        return True


def build_policy(nonce: str, host: str | None, path: str = "") -> str:
    script_src = ["'self'", f"'nonce-{nonce}'", *SCRIPT_HOSTS]
    # The design-showcase prototypes always use the Tailwind CDN.
    if _tailwind_cdn_in_use() or path.startswith("/design-showcase"):
        script_src.append(TAILWIND_CDN)

    connect_src = ["'self'"]
    if host:
        # 'self' covers same-host ws(s) in CSP3; spelled out for older Safari.
        connect_src += [f"wss://{host}", f"ws://{host}"] if settings.is_development else [f"wss://{host}"]

    storage = _storage_origins()
    directives = [
        ("default-src", ["'self'"]),
        ("script-src", script_src),
        ("script-src-attr", ["'none'"]),
        ("style-src", ["'self'", "'unsafe-inline'", *STYLE_HOSTS]),
        ("font-src", ["'self'", "data:", *FONT_HOSTS]),
        ("img-src", ["'self'", "data:", "blob:", *storage]),
        ("media-src", ["'self'", "blob:", *storage]),
        ("connect-src", connect_src),
        ("frame-src", ["'self'", *storage]),
        ("worker-src", ["'self'"]),
        ("manifest-src", ["'self'"]),
        ("object-src", ["'none'"]),
        ("base-uri", ["'self'"]),
        ("form-action", ["'self'"]),
        ("frame-ancestors", ["'none'"]),
    ]
    if settings.is_production:
        directives.append(("upgrade-insecure-requests", []))
    directives.append(("report-uri", [REPORT_PATH]))
    return "; ".join(
        (name + (" " + " ".join(values) if values else "")) for name, values in directives
    )


class CSPMiddleware:
    """Sets the nonce for the request and the CSP header on HTML responses."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        if scope["path"] == REPORT_PATH and scope["method"] == "POST":
            await _record_report(receive)
            await send({"type": "http.response.start", "status": 204, "headers": []})
            await send({"type": "http.response.body", "body": b""})
            return

        nonce = secrets.token_urlsafe(18)
        token = _nonce.set(nonce)
        scope.setdefault("state", {})["csp_nonce"] = nonce

        host = None
        for name, value in scope.get("headers", []):
            if name == b"host":
                candidate = value.decode("latin-1").strip()
                # Only a plain host[:port] goes into the header.
                host = candidate if _HOST_RE.match(candidate) else None
                break
        path = scope.get("path", "")

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                if (
                    headers.get("content-type", "").startswith("text/html")
                    and "content-security-policy" not in headers
                ):
                    headers["Content-Security-Policy"] = build_policy(nonce, host, path)
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            _nonce.reset(token)


async def _record_report(receive: Receive) -> None:
    body = b""
    more = True
    while more and len(body) <= _MAX_REPORT_BYTES:
        message = await receive()
        if message["type"] != "http.request":
            return
        body += message.get("body", b"")
        more = message.get("more_body", False)
    if len(body) > _MAX_REPORT_BYTES:
        return
    try:
        data = json.loads(body or b"{}")
    except ValueError:
        return
    report = data.get("csp-report", data) if isinstance(data, dict) else {}
    if not isinstance(report, dict):
        return

    def _clean(value) -> str:
        # Drop query strings: they can carry tokens or personal data.
        return str(value or "").split("?", 1)[0][:200]

    logger.warning(
        "CSP violation: directive=%s blocked=%s page=%s source=%s:%s",
        _clean(report.get("violated-directive") or report.get("effective-directive")),
        _clean(report.get("blocked-uri")),
        _clean(report.get("document-uri")),
        _clean(report.get("source-file")),
        report.get("line-number", ""),
    )
