"""Request IDs, log context, structured logging and optional Sentry.

* ``RequestIDMiddleware`` gives every HTTP request an ID: a well-formed
  inbound ``X-Request-ID`` is kept (so a proxy's ID carries through),
  anything else is replaced with a fresh one. The ID is returned in the
  ``X-Request-ID`` response header.
* ``RequestContextFilter`` stamps ``request_id``, ``tenant_id`` and
  ``user_id`` on every log record from the current context, so a log line
  can be traced to a request and a school. Background work adds its own
  correlation fields with ``log_context`` / ``set_log_fields`` (a WhatsApp
  turn: ``inbound_id``, ``claim_id``, ``tenant_id``, ``route``; a send:
  ``part_id``, ``attempt_id``, ``inbound_id``); they are appended to the
  text line as ``key=value``, merged into JSON lines and set as Sentry
  tags. Ids and codes only, never message text, names or phone numbers.
* ``configure_logging`` sets up the root logger: ``key=value`` text by
  default, one JSON object per line with ``LOG_FORMAT=json``.
* ``init_sentry`` turns on Sentry only when ``SENTRY_DSN`` is set, and
  scrubs cookies, auth headers, emails and phone numbers before sending.
* ``report_job_failures`` logs a scheduled job's per-school failures at
  ERROR (and to Sentry) so alerts catch them.
"""

from __future__ import annotations

import json
import logging
import re
import sys
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

REQUEST_ID_HEADER = "X-Request-ID"

_request_id: ContextVar[str | None] = ContextVar("classup_request_id", default=None)

# Letters, digits and - _ . : only, 8..128 chars. Anything else (spaces,
# newlines, quotes) could forge log lines, so it gets replaced.
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9\-_.:]{8,128}$")

_sentry_enabled = False

# Correlation fields for background work (see ``log_context``). The dict
# is shared with tasks started inside the scope, so ``set_log_fields``
# from a child task (a turn learning its school) shows on the parent's
# later lines too (its heartbeat, the plan commit).
_log_fields: ContextVar[dict[str, str] | None] = ContextVar("classup_log_fields", default=None)
# Only these keys are accepted: correlation ids and codes, nothing free-form.
LOG_FIELD_KEYS = frozenset({
    "inbound_id", "claim_id", "tenant_id", "route", "part_id", "attempt_id",
})


def get_request_id() -> str | None:
    return _request_id.get()


def is_valid_request_id(value: str | None) -> bool:
    return bool(value) and bool(_REQUEST_ID_RE.match(value))


def new_request_id() -> str:
    return uuid.uuid4().hex


@contextmanager
def request_id_scope(value: str) -> Iterator[None]:
    """Use ``value`` as the request id for the block (background work:
    a WhatsApp turn uses its inbound message id, so every log line of
    one turn carries the same id). An invalid value gets a fresh id."""
    token = _request_id.set(value if is_valid_request_id(value) else new_request_id())
    try:
        yield
    finally:
        _request_id.reset(token)


def _clean_fields(fields: dict[str, Any]) -> dict[str, str | None]:
    out: dict[str, str | None] = {}
    for key, value in fields.items():
        if key not in LOG_FIELD_KEYS:
            raise ValueError(f"unknown log field {key!r}")
        out[key] = None if value is None else str(value)[:64]
    return out


@contextmanager
def log_context(**fields: Any) -> Iterator[dict[str, str]]:
    """Correlation fields for every log line (and Sentry event) in the
    block, on top of any outer ``log_context``. ``None`` values are left
    out."""
    merged = dict(_log_fields.get() or {})
    for key, value in _clean_fields(fields).items():
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = value
    token = _log_fields.set(merged)
    try:
        yield merged
    finally:
        _log_fields.reset(token)


def set_log_fields(**fields: Any) -> None:
    """Add or change fields of the innermost ``log_context`` (no-op
    outside one). ``None`` removes a field."""
    current = _log_fields.get()
    if current is None:
        return
    for key, value in _clean_fields(fields).items():
        if value is None:
            current.pop(key, None)
        else:
            current[key] = value


def get_log_fields() -> dict[str, str]:
    return dict(_log_fields.get() or {})


# ---------------------------------------------------------------------------
# Middleware
# ---------------------------------------------------------------------------


class RequestIDMiddleware:
    """Pure ASGI: sets the request-ID contextvar for HTTP and WebSocket
    scopes and echoes it on HTTP responses."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        inbound = Headers(scope=scope).get(REQUEST_ID_HEADER)
        request_id = inbound if is_valid_request_id(inbound) else new_request_id()
        scope.setdefault("state", {})["request_id"] = request_id
        token = _request_id.set(request_id)

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers[REQUEST_ID_HEADER] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            _request_id.reset(token)


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------


def _context_ids() -> tuple[str | None, str | None]:
    try:
        from app.utils.tenant_context import _current_user_id, _tenant_id
    except Exception:  # pragma: no cover - only during interpreter shutdown
        return None, None
    tenant = _tenant_id.get()
    user = _current_user_id.get()
    return (str(tenant) if tenant else None, str(user) if user else None)


class RequestContextFilter(logging.Filter):
    """Adds request_id / tenant_id / user_id attributes to every record."""

    def filter(self, record: logging.LogRecord) -> bool:
        tenant_id, user_id = _context_ids()
        fields = get_log_fields()
        if not hasattr(record, "request_id"):
            record.request_id = get_request_id() or "-"
        if not hasattr(record, "tenant_id"):
            # The school from the request / tenant scope, else the one a
            # background job learned (a WhatsApp turn before its scope).
            record.tenant_id = tenant_id or fields.get("tenant_id") or "-"
        if not hasattr(record, "user_id"):
            record.user_id = user_id or "-"
        fields.pop("tenant_id", None)  # already its own column
        if not hasattr(record, "ctx_fields"):
            record.ctx_fields = fields
        if not hasattr(record, "ctx"):
            record.ctx = "".join(f" {k}={v}" for k, v in sorted(fields.items()))
        return True


TEXT_FORMAT = (
    "%(asctime)s %(levelname)s %(name)s "
    "request_id=%(request_id)s tenant_id=%(tenant_id)s user_id=%(user_id)s%(ctx)s "
    "- %(message)s"
)


class JsonFormatter(logging.Formatter):
    """One JSON object per line (``LOG_FORMAT=json``)."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": getattr(record, "request_id", "-"),
            "tenant_id": getattr(record, "tenant_id", "-"),
            "user_id": getattr(record, "user_id", "-"),
        }
        for key, value in (getattr(record, "ctx_fields", None) or {}).items():
            payload.setdefault(key, value)
        event = getattr(record, "event_fields", None)
        if isinstance(event, dict):
            for key, value in event.items():
                payload.setdefault(key, value)
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def build_formatter(log_format: str) -> logging.Formatter:
    if (log_format or "").strip().lower() == "json":
        return JsonFormatter()
    return logging.Formatter(TEXT_FORMAT)


def configure_logging(level: int, log_format: str = "text") -> None:
    """Replace root handlers with one stream handler carrying the context
    filter. The filter sits on the handler so records from every logger
    (uvicorn, sqlalchemy, arq) get the fields."""
    root = logging.getLogger()
    for handler in list(root.handlers):
        # Keep pytest's capture handlers; replace ours / basicConfig's.
        if type(handler).__module__.startswith("_pytest"):
            continue
        root.removeHandler(handler)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(build_formatter(log_format))
    handler.addFilter(RequestContextFilter())
    root.addHandler(handler)
    root.setLevel(level)
    logging.getLogger("app").setLevel(level)


# ---------------------------------------------------------------------------
# Sentry (optional)
# ---------------------------------------------------------------------------

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
# International / local phone numbers: 9+ digits with optional + and separators.
_PHONE_RE = re.compile(r"\+?\d[\d\s\-()]{7,}\d")
_SENSITIVE_HEADERS = {"cookie", "authorization", "set-cookie", "x-hub-signature-256",
                      "x-paystack-signature", "proxy-authorization"}
_SENSITIVE_KEYS = ("password", "secret", "token", "authorization", "cookie", "phone",
                   "email", "api_key", "apikey", "access_key")


def scrub_text(value: str) -> str:
    return _PHONE_RE.sub("[phone]", _EMAIL_RE.sub("[email]", value))


def _scrub(value: Any, depth: int = 0) -> Any:
    if depth > 8:
        return value
    if isinstance(value, str):
        return scrub_text(value)
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if isinstance(key, str) and any(s in key.lower() for s in _SENSITIVE_KEYS):
                out[key] = "[Filtered]"
            else:
                out[key] = _scrub(item, depth + 1)
        return out
    if isinstance(value, list | tuple):
        return [_scrub(item, depth + 1) for item in value]
    return value


def scrub_event(event: dict, hint: dict | None = None) -> dict:
    """Sentry ``before_send``: drop cookies, auth headers, user PII; mask
    emails and phone numbers anywhere in the event."""
    request = event.get("request")
    if isinstance(request, dict):
        request.pop("cookies", None)
        request.pop("data", None)  # bodies can hold anything
        headers = request.get("headers")
        if isinstance(headers, dict):
            request["headers"] = {
                k: ("[Filtered]" if k.lower() in _SENSITIVE_HEADERS else v)
                for k, v in headers.items()
            }
        if isinstance(request.get("query_string"), str):
            request["query_string"] = "[Filtered]"
    user = event.get("user")
    if isinstance(user, dict):
        event["user"] = {"id": user["id"]} if user.get("id") else {}
    for key in ("message", "logentry", "exception", "breadcrumbs", "extra", "contexts"):
        if key in event:
            event[key] = _scrub(event[key])
    return event


def before_send(event: dict, hint: dict | None = None) -> dict:
    """Tag the event with the current request / tenant / user IDs (read from
    context at capture time), then scrub it."""
    tenant_id, user_id = _context_ids()
    tags = event.setdefault("tags", {})
    if isinstance(tags, dict):
        if tenant_id:
            tags["tenant_id"] = tenant_id
        request_id = get_request_id()
        if request_id:
            tags["request_id"] = request_id
        # WhatsApp correlation (inbound / claim / route / part / attempt).
        for key, value in get_log_fields().items():
            tags.setdefault(key, value)
    if user_id:
        event["user"] = {"id": user_id}
    return scrub_event(event, hint)


def init_sentry(dsn: str | None, environment: str, traces_sample_rate: float = 0.0) -> bool:
    """Start Sentry when a DSN is configured. Returns whether it is on."""
    global _sentry_enabled
    if not dsn:
        return False
    try:
        import sentry_sdk
        from sentry_sdk.integrations.logging import LoggingIntegration
    except ImportError:  # pragma: no cover - sentry-sdk is in requirements.txt
        logging.getLogger(__name__).warning("SENTRY_DSN set but sentry-sdk is not installed")
        return False
    sentry_sdk.init(
        dsn=dsn,
        environment=environment,
        send_default_pii=False,
        traces_sample_rate=traces_sample_rate,
        before_send=before_send,
        before_send_transaction=before_send,
        integrations=[LoggingIntegration(level=logging.INFO, event_level=logging.ERROR)],
    )
    _sentry_enabled = True
    return True


def capture_message(message: str, level: str = "error", **tags: str) -> None:
    if not _sentry_enabled:
        return
    import sentry_sdk

    with sentry_sdk.new_scope() as scope:
        for key, value in tags.items():
            scope.set_tag(key, value)
        sentry_sdk.capture_message(message, level=level)


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------

job_logger = logging.getLogger("app.jobs.summary")


def report_job_failures(job_name: str, results: dict[str, Any] | None) -> int:
    """Log a per-school run's failures at ERROR (and to Sentry) and an INFO
    summary otherwise. Returns the number of failed schools."""
    results = results or {}
    failed = sorted(k for k, v in results.items() if v == "failed")
    if failed:
        job_logger.error(
            "Job %s: %d school(s) failed: %s", job_name, len(failed), ", ".join(failed)
        )
        capture_message(
            f"Job {job_name}: {len(failed)} school(s) failed", level="error", job=job_name
        )
    else:
        job_logger.info("Job %s finished: %d school(s) with work, 0 failed",
                        job_name, len(results))
    return len(failed)
