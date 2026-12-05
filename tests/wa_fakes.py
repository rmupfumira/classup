"""Test doubles for the WhatsApp orchestrator (QA, tracker T10).

Everything here stands in for something *outside* ClassUp, never for
ClassUp's own production code:

- ``MetaMock``: Meta's Graph API behind ``httpx.MockTransport``. Each
  ``/messages`` and ``/media`` request takes the next scripted action
  (default: accept). It records every request it saw and every message
  Meta actually *created* (``accepted``), so a test can count what the
  parent would have received, including the copies a timeout hid from us.
- Signed webhook builders: inbound messages and delivery receipts, signed
  with HMAC-SHA256 over the raw body exactly as Meta does; the app
  verifies them with its real ``verify_webhook_signature``.
- ``FakeLLM``: implements the app's ``LLMClient`` port (scriptable tool
  calls, plain-text stops, timeouts / rate limits as ``LLMError``, slow
  calls via ``Sleep``). No network.
- ``MemoryRedis`` / ``FailingRedis`` + ``use_redis``: point every Redis
  user in the app at an in-memory Redis (that a test can clear) or at
  one whose every command raises ``redis.exceptions.ConnectionError``.
- ``DBFailure``: injects a connection failure into the next SQL
  statement(s) matching a predicate (SQLAlchemy ``before_cursor_execute``).
"""

from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import hmac
import json
import random
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx

from app.services.wa_bot.llm.port import LLMError, LLMErrorKind, LLMResult, ToolCall, Usage

NUMBER_ID = "1555000"
APP_SECRET = "meta-app-secret-qa"
WEBHOOK_PATH = "/api/v1/whatsapp/webhook"


def new_phone() -> str:
    """A random South African number, digits only (unique per test)."""
    return "27" + "".join(random.choice("0123456789") for _ in range(9))


# ---------------------------------------------------------------------------
# Meta Graph API mock
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Act:
    """One scripted Meta behaviour for one request."""

    kind: str                      # ok | error | timeout_before | timeout_after | conn_reset
    status: int = 200
    code: int | None = None
    processed: bool = False        # error but Meta created the message anyway (5xx)
    retry_after: float | None = None
    delay_s: float = 0.0


OK = Act("ok")
RATE_429 = Act("error", status=429, code=130429)
PAIR_RATE_131056 = Act("error", status=400, code=131056)
SERVER_5XX = Act("error", status=503)                       # not processed
SERVER_5XX_PROCESSED = Act("error", status=500, processed=True)
TIMEOUT_BEFORE_SEND = Act("timeout_before")                 # ConnectTimeout: never reached Meta
TIMEOUT_AFTER_SEND = Act("timeout_after")                   # Meta created it; we never heard
WINDOW_CLOSED_131047 = Act("error", status=400, code=131047)


def rejected(code: int = 131026, status: int = 400) -> Act:
    return Act("error", status=status, code=code)


def slow(act: Act, seconds: float) -> Act:
    return Act(act.kind, act.status, act.code, act.processed, act.retry_after, seconds)


# Media upload behaviours.
MEDIA_OK = Act("ok")
MEDIA_5XX = Act("error", status=503)
MEDIA_REJECTED = Act("error", status=400, code=131053)
MEDIA_TIMEOUT = Act("timeout_before")


@dataclass
class Accepted:
    """A message Meta created (the parent gets it)."""

    wamid: str
    to: str
    type: str
    body: dict
    attempt_id: str | None
    at: float


AcceptHook = Callable[[Accepted], Awaitable[None]]


class MetaMock:
    """Scriptable Meta Cloud API.

    ``script`` / ``media_script`` are consumed one item per request; when
    empty, ``chooser`` (if set) picks the action (e.g. random 429s for a
    load test), else the request is accepted. ``latency_s`` (or a
    ``(lo, hi)`` range) is added to every request. ``on_accept`` hooks run
    after Meta created a message and *before* the HTTP response goes back
    (e.g. a delivery receipt that beats the response)."""

    def __init__(self, *, latency_s: float | tuple[float, float] = 0.0,
                 chooser: Callable[[dict], Act] | None = None,
                 rng: random.Random | None = None) -> None:
        self.tag = uuid.uuid4().hex[:10]
        self.script: list[Act] = []
        self.media_script: list[Act] = []
        self.latency_s = latency_s
        self.chooser = chooser
        self.rng = rng or random.Random()
        self.requests: list[dict] = []
        self.accepted: list[Accepted] = []
        self.uploads = 0
        self.media_ok = 0
        self.on_accept: list[AcceptHook] = []
        self._n = 0

    # -- helpers ------------------------------------------------------------

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    def wamid(self, n: int) -> str:
        return f"wamid.{self.tag}.{n}"

    def accepted_to(self, phone: str) -> list[Accepted]:
        digits = "".join(ch for ch in phone if ch.isdigit())
        return [a for a in self.accepted if a.to.lstrip("+") == digits]

    def texts_to(self, phone: str) -> list[str]:
        return [message_text(a.body) for a in self.accepted_to(phone)]

    async def _latency(self, act: Act) -> None:
        lat = self.latency_s
        if isinstance(lat, tuple):
            lat = self.rng.uniform(*lat)
        total = float(lat or 0) + act.delay_s
        if total > 0:
            await asyncio.sleep(total)

    # -- transport ------------------------------------------------------------

    async def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/media"):
            return await self._media(request)
        body = json.loads(request.content)
        self.requests.append(body)
        if self.script:
            act = self.script.pop(0)
        elif self.chooser is not None:
            act = self.chooser(body)
        else:
            act = OK
        await self._latency(act)
        if act.kind == "timeout_before":
            raise httpx.ConnectTimeout("injected: connect timeout", request=request)
        if act.kind == "ok":
            wamid = await self._create(body)
            return httpx.Response(200, json={"messaging_product": "whatsapp",
                                             "contacts": [{"wa_id": body.get("to")}],
                                             "messages": [{"id": wamid}]})
        if act.kind == "timeout_after":
            await self._create(body)
            raise httpx.ReadTimeout("injected: read timeout after send", request=request)
        if act.kind == "error":
            if act.processed:
                await self._create(body)
            headers = {}
            if act.retry_after is not None:
                headers["Retry-After"] = str(act.retry_after)
            err: dict[str, Any] = {"message": "injected", "type": "OAuthException"}
            if act.code is not None:
                err["code"] = act.code
            return httpx.Response(act.status, json={"error": err}, headers=headers)
        raise AssertionError(f"unknown Meta action {act!r}")

    async def _create(self, body: dict) -> str:
        self._n += 1
        rec = Accepted(wamid=self.wamid(self._n), to=str(body.get("to") or ""),
                       type=str(body.get("type") or ""), body=body,
                       attempt_id=body.get("biz_opaque_callback_data"), at=time.monotonic())
        self.accepted.append(rec)
        for hook in list(self.on_accept):
            await hook(rec)
        return rec.wamid

    async def _media(self, request: httpx.Request) -> httpx.Response:
        self.uploads += 1
        act = self.media_script.pop(0) if self.media_script else MEDIA_OK
        await self._latency(act)
        if act.kind == "timeout_before":
            raise httpx.ConnectTimeout("injected: media connect timeout", request=request)
        if act.kind == "ok":
            self.media_ok += 1
            return httpx.Response(200, json={"id": f"media-{self.tag}-{self.uploads}"})
        err: dict[str, Any] = {"message": "injected"}
        if act.code is not None:
            err["code"] = act.code
        return httpx.Response(act.status, json={"error": err})


def message_text(body: dict) -> str:
    """The visible text of a Meta message payload (text, interactive body,
    media caption)."""
    t = body.get("type")
    if t == "text":
        return str((body.get("text") or {}).get("body") or "")
    if t == "interactive":
        return str(((body.get("interactive") or {}).get("body") or {}).get("text") or "")
    if t in ("document", "image"):
        return str((body.get(t) or {}).get("caption") or "")
    return ""


def wa_service(meta: MetaMock | None = None, *, app_secret: str = APP_SECRET):
    """A configured ``WhatsAppService`` whose HTTP goes to ``meta``."""
    from app.services.whatsapp_service import WhatsAppConfig, WhatsAppService

    svc = WhatsAppService(WhatsAppConfig(
        phone_number_id=NUMBER_ID, business_account_id="999", access_token="EAAG-qa",
        verify_token="vt", app_secret=app_secret,
    ))
    if meta is not None:
        svc.http_transport = meta.transport()
    return svc


def service_factory(meta: MetaMock):
    """``OutboundDispatcher(service_factory=...)`` for ``meta``."""
    async def _factory(_session):
        return wa_service(meta)
    return _factory


def patch_legacy_http(monkeypatch, meta: MetaMock) -> None:
    """The legacy (flag off) sender opens ``httpx.AsyncClient`` itself:
    give every client created in ``whatsapp_service`` the Meta mock as
    its transport (explicit transports, e.g. the ASGI test client, are
    left alone)."""
    from app.services import whatsapp_service as ws

    real = httpx.AsyncClient

    class _Client(real):  # type: ignore[misc, valid-type]
        def __init__(self, *args, **kwargs):
            kwargs.setdefault("transport", meta.transport())
            super().__init__(*args, **kwargs)

    class _HttpxProxy:
        def __getattr__(self, name):
            if name == "AsyncClient":
                return _Client
            return getattr(httpx, name)

    monkeypatch.setattr(ws, "httpx", _HttpxProxy())


# ---------------------------------------------------------------------------
# Webhooks (signed like Meta signs them)
# ---------------------------------------------------------------------------

def sign(raw: bytes, secret: str = APP_SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


def _envelope(value: dict, display: str = "+27 21 555 0100") -> dict:
    return {"object": "whatsapp_business_account", "entry": [{"id": "waba", "changes": [{
        "field": "messages", "value": {
            "messaging_product": "whatsapp",
            "metadata": {"phone_number_id": NUMBER_ID,
                         "display_phone_number": display},
            **value,
        }}]}]}


def inbound_message(phone: str, *, text: str | None = "hi", ts: int | None = None,
                    msg_id: str | None = None, button_id: str | None = None,
                    list_id: str | None = None) -> dict:
    m: dict[str, Any] = {"from": phone, "id": msg_id or f"wamid.QAIN{uuid.uuid4().hex}",
                         "timestamp": str(ts if ts is not None else int(time.time()))}
    if button_id is not None:
        m["type"] = "interactive"
        m["interactive"] = {"type": "button_reply",
                            "button_reply": {"id": button_id, "title": "x"}}
    elif list_id is not None:
        m["type"] = "interactive"
        m["interactive"] = {"type": "list_reply", "list_reply": {"id": list_id, "title": "x"}}
    else:
        m["type"] = "text"
        m["text"] = {"body": text or ""}
    return m


def inbound_body(*messages: dict, display: str = "+27 21 555 0100") -> dict:
    return _envelope({"contacts": [{"wa_id": messages[0]["from"]}], "messages": list(messages)},
                     display)


@dataclass(frozen=True)
class Receipt:
    wamid: str
    status: str                       # sent | delivered | read | failed
    attempt_id: str | None = None     # biz_opaque_callback_data
    ts: int | None = None
    error_code: int | None = None
    recipient: str | None = None


def status_body(*receipts: Receipt) -> dict:
    statuses = []
    for r in receipts:
        st: dict[str, Any] = {"id": r.wamid, "status": r.status,
                              "timestamp": str(r.ts or int(time.time())),
                              "recipient_id": r.recipient or ""}
        if r.attempt_id:
            st["biz_opaque_callback_data"] = str(r.attempt_id)
        if r.error_code is not None:
            st["errors"] = [{"code": r.error_code, "title": "Message failed"}]
        statuses.append(st)
    return _envelope({"statuses": statuses})


async def post_webhook(body: dict, *, secret: str = APP_SECRET,
                       raw: bytes | None = None) -> httpx.Response:
    """POST ``body`` to the app's real webhook route, signed."""
    from app.main import app

    raw = raw if raw is not None else json.dumps(body).encode()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://testserver") as client:
        return await client.post(WEBHOOK_PATH, content=raw,
                                 headers={"X-Hub-Signature-256": sign(raw, secret),
                                          "Content-Type": "application/json"})


def receipts_for(accepted: Iterable[Accepted], status: str, **kw) -> list[Receipt]:
    return [Receipt(a.wamid, status, attempt_id=a.attempt_id, recipient=a.to.lstrip("+"), **kw)
            for a in accepted]


# ---------------------------------------------------------------------------
# Fake LLM (the app's LLM port)
# ---------------------------------------------------------------------------

def tool_use(name: str, tool_input: dict, call_id: str | None = None) -> ToolCall:
    return ToolCall(id=call_id or f"toolu_{uuid.uuid4().hex[:10]}", name=name, input=tool_input)


def llm_result(*calls: ToolCall, text: str = "", input_tokens: int = 120,
               output_tokens: int = 30) -> LLMResult:
    content: list[dict] = []
    if text:
        content.append({"type": "text", "text": text})
    content += [{"type": "tool_use", "id": c.id, "name": c.name, "input": dict(c.input)}
                for c in calls]
    return LLMResult(stop="tool_use" if calls else "end_turn", text=text,
                     tool_calls=tuple(calls),
                     usage=Usage(input_tokens=input_tokens, output_tokens=output_tokens),
                     assistant_content=tuple(content))


def respond(**fields) -> LLMResult:
    return llm_result(tool_use("respond", fields))


@dataclass(frozen=True)
class Sleep:
    """A model call that takes ``seconds`` (then returns ``then``)."""

    seconds: float
    then: Any = None


def llm_timeout() -> LLMError:
    return LLMError(LLMErrorKind.TIMEOUT, "injected per-call timeout")


def llm_rate_limited() -> LLMError:
    return LLMError(LLMErrorKind.RATE_LIMIT, "injected 429")


Step = Any  # LLMResult | LLMError | Sleep | Callable[[dict], LLMResult]


class FakeLLM:
    """Scripted ``LLMClient``: each ``run`` consumes one step. A callable
    step receives the request (system, messages, tools, tool_choice) and
    returns the result, so it can build an answer from the tool results
    the model has seen. Every request is recorded."""

    def __init__(self, steps: Sequence[Step], model: str = "claude-haiku-4-5") -> None:
        self.model = model
        self.steps = list(steps)
        self.requests: list[dict] = []

    async def run(self, *, system_blocks, messages, tools, tool_choice, max_tokens=1024):
        request = {"system_blocks": list(system_blocks),
                   "messages": json.loads(json.dumps(list(messages), default=str)),
                   "tools": list(tools), "tool_choice": dict(tool_choice)}
        self.requests.append(request)
        if not self.steps:
            raise AssertionError("FakeLLM: no scripted step left")
        step = self.steps.pop(0)
        while isinstance(step, Sleep):
            await asyncio.sleep(step.seconds)
            step = step.then
        if isinstance(step, LLMError):
            raise step
        if callable(step) and not isinstance(step, LLMResult):
            return step(request)
        return step

    def all_text(self) -> str:
        return json.dumps(self.requests, default=str)


def last_tool_results(request: dict) -> dict[str, dict]:
    """tool_use_id → parsed tool result, from the request's last user turn."""
    out = {}
    content = request["messages"][-1]["content"]
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                out[block["tool_use_id"]] = json.loads(block["content"])
    return out


def respond_from(build: Callable[[dict[str, dict]], dict]) -> Callable[[dict], LLMResult]:
    """A step that answers with ``respond(**build(tool_results))``."""
    def step(request: dict) -> LLMResult:
        return respond(**build(last_tool_results(request)))
    return step


def fact_id(results: dict, call_id: str, label: str) -> str:
    return next(f["id"] for f in results[call_id]["facts"] if f["label"] == label)


# ---------------------------------------------------------------------------
# Redis: in-memory, or down
# ---------------------------------------------------------------------------

class MemoryRedis:
    """The subset of ``redis.asyncio.Redis`` the app uses, in memory.
    ``flushall()`` simulates Redis losing its data (restart, eviction)."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}
        self.expiry: dict[str, float] = {}

    def _alive(self, key: str) -> bool:
        exp = self.expiry.get(key)
        if exp is not None and exp <= time.monotonic():
            self.data.pop(key, None)
            self.expiry.pop(key, None)
        return key in self.data

    async def ping(self):
        return True

    async def get(self, key):
        return self.data.get(key) if self._alive(key) else None

    async def set(self, key, value, ex=None, px=None, nx=False, xx=False, **_):
        alive = self._alive(key)
        if (nx and alive) or (xx and not alive):
            return None
        self.data[key] = value if isinstance(value, (str, bytes)) else str(value)
        if ex is not None:
            self.expiry[key] = time.monotonic() + float(ex)
        elif px is not None:
            self.expiry[key] = time.monotonic() + float(px) / 1000
        else:
            self.expiry.pop(key, None)
        return True

    async def delete(self, *keys):
        n = 0
        for k in keys:
            if self._alive(k):
                n += 1
            self.data.pop(k, None)
            self.expiry.pop(k, None)
        return n

    async def exists(self, *keys):
        return sum(1 for k in keys if self._alive(k))

    async def expire(self, key, seconds):
        if not self._alive(key):
            return False
        self.expiry[key] = time.monotonic() + float(seconds)
        return True

    async def ttl(self, key):
        if not self._alive(key):
            return -2
        exp = self.expiry.get(key)
        return -1 if exp is None else int(exp - time.monotonic())

    async def incrby(self, key, amount=1):
        value = int(self.data.get(key, 0) if self._alive(key) else 0) + int(amount)
        self.data[key] = str(value)
        return value

    async def incr(self, key, amount=1):
        return await self.incrby(key, amount)

    async def eval(self, script, numkeys, *args):
        # The identity lock release: delete KEYS[1] if it holds ARGV[1].
        key, token = args[0], args[1]
        if self._alive(key) and self.data.get(key) == token:
            await self.delete(key)
            return 1
        return 0

    async def zadd(self, key, mapping, **_):
        z = self.data.get(key) if self._alive(key) else None
        if not isinstance(z, dict):
            z = {}
        added = sum(1 for m in mapping if m not in z)
        z.update({m: float(s) for m, s in mapping.items()})
        self.data[key] = z
        return added

    async def zcard(self, key):
        z = self.data.get(key) if self._alive(key) else None
        return len(z) if isinstance(z, dict) else 0

    async def zremrangebyscore(self, key, lo, hi):
        z = self.data.get(key) if self._alive(key) else None
        if not isinstance(z, dict):
            return 0
        lo_f = float("-inf") if lo in ("-inf",) else float(lo)
        hi_f = float("inf") if hi in ("+inf", "inf") else float(hi)
        gone = [m for m, s in z.items() if lo_f <= s <= hi_f]
        for m in gone:
            del z[m]
        return len(gone)

    def keys_matching(self, pattern: str) -> list[str]:
        return [k for k in list(self.data) if self._alive(k) and fnmatch.fnmatch(k, pattern)]

    async def flushall(self):
        self.data.clear()
        self.expiry.clear()
        return True

    async def aclose(self):
        return None

    async def close(self):
        return None


class FailingRedis:
    """A Redis that is down: every command raises ``ConnectionError``."""

    def __init__(self) -> None:
        self.calls = 0

    def __getattr__(self, name: str):
        from redis.exceptions import ConnectionError as RedisConnectionError

        if name.startswith("__"):
            raise AttributeError(name)

        async def _down(*_a, **_k):
            self.calls += 1
            raise RedisConnectionError("injected: Redis is unavailable")

        if name == "pipeline":
            return lambda *a, **k: _FailingPipeline(_down)
        return _down


class _FailingPipeline:
    def __init__(self, fail) -> None:
        self._fail = fail

    def __getattr__(self, name):
        if name == "execute":
            return self._fail
        return lambda *a, **k: self


def reset_redis_caches() -> None:
    """Forget every lazily created Redis client in the app."""
    from app import redis as shared_redis
    from app.services import (
        bot_session_store,
        notification_rate_limit,
        whatsapp_contact_flow,
        whatsapp_identity,
    )

    # The shared per-process client (app/redis.py) would otherwise keep
    # the previous backend after use_redis() switches it.
    shared_redis.reset_redis_clients()

    bot_session_store._store = None
    whatsapp_contact_flow._store = None
    whatsapp_identity._redis = None
    whatsapp_identity._redis_probed_at = None
    notification_rate_limit._redis_client = None
    notification_rate_limit._redis_probed = False


def _real_clients() -> dict:
    from app.services import ai_telemetry, whatsapp_identity

    return {"ai_telemetry": ai_telemetry._redis_client,
            "whatsapp_identity": whatsapp_identity._redis_client}


# Captured at import (before any test patches them).
_REAL_CLIENTS = _real_clients()


def use_redis(monkeypatch, backend: MemoryRedis | FailingRedis | None) -> None:
    """Point every Redis user in the app at ``backend`` (None: no Redis
    configured at all). Undone by ``monkeypatch``; call ``reset_redis_caches()``
    at teardown so no cached client outlives the test."""
    import redis.asyncio as aioredis

    from app.config import settings
    from app.services import ai_telemetry, whatsapp_identity

    reset_redis_caches()
    monkeypatch.setattr(whatsapp_identity, "_memory", {})
    if backend is None:
        monkeypatch.setattr(settings, "redis_url", None)

        async def _none():
            return None

        monkeypatch.setattr(ai_telemetry, "_redis_client", _none)
        monkeypatch.setattr(whatsapp_identity, "_redis_client", _none)
    else:
        monkeypatch.setattr(settings, "redis_url", "redis://qa-fake-redis:6379/0")
        monkeypatch.setattr(aioredis, "from_url", lambda *a, **k: backend)
        # Undo an earlier "no Redis" patch in the same test.
        for module, real in ((ai_telemetry, _REAL_CLIENTS["ai_telemetry"]),
                             (whatsapp_identity, _REAL_CLIENTS["whatsapp_identity"])):
            monkeypatch.setattr(module, "_redis_client", real)


# ---------------------------------------------------------------------------
# Database failure injection
# ---------------------------------------------------------------------------

@dataclass
class DBFailure:
    """Fail the next ``times`` SQL statements matching ``match`` with a
    connection error, as if Postgres dropped the connection.

    ``match``: a substring of the SQL (case-insensitive) or a predicate
    on the statement. Install with ``with DBFailure(...):`` (or
    ``install()`` / ``remove()``). ``hits`` counts injected failures.

    ``server_error=True`` instead sends Postgres a statement it rejects
    (``SELECT 1/0, $1…``), so the failure is a real server-side error:
    the transaction is aborted exactly as by a unique violation or a
    statement timeout, and SQLAlchemy wraps it as it would a real one."""

    match: str | Callable[[str], bool]
    times: int = 1
    server_error: bool = False
    hits: int = 0
    seen: list[str] = field(default_factory=list)

    def _matches(self, statement: str) -> bool:
        if callable(self.match):
            return bool(self.match(statement))
        return self.match.lower() in statement.lower()

    def _hook(self, conn, cursor, statement, parameters, context, executemany):
        if self.hits < self.times and self._matches(statement):
            self.hits += 1
            self.seen.append(statement[:200])
            if self.server_error:
                n = len(parameters) if isinstance(parameters, (list, tuple)) else 0
                bad = "SELECT 1/0" + "".join(f", ${i}" for i in range(1, n + 1))
                return bad, parameters
            from sqlalchemy.exc import OperationalError

            raise OperationalError(statement, None,
                                   ConnectionResetError("injected: connection reset by peer"))
        return statement, parameters

    def install(self) -> DBFailure:
        from sqlalchemy import event

        from app.database import engine

        event.listen(engine.sync_engine, "before_cursor_execute", self._hook, retval=True)
        return self

    def remove(self) -> None:
        from sqlalchemy import event

        from app.database import engine

        if event.contains(engine.sync_engine, "before_cursor_execute", self._hook):
            event.remove(engine.sync_engine, "before_cursor_execute", self._hook)

    def __enter__(self) -> DBFailure:
        return self.install()

    def __exit__(self, *exc) -> None:
        self.remove()


def utcnow() -> datetime:
    return datetime.now(UTC)
