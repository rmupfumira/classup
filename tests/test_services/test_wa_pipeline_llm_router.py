"""LLM adapter and router unit tests (no network, no database).

- The Anthropic adapter keeps ``cache_control`` on the system prompt,
  strips thinking blocks from the echoed turn, downgrades a forced
  ``tool_choice`` for models that reject it, and maps SDK errors.
- The router's deterministic order (design §7.1).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from app.services.wa_bot import router
from app.services.wa_bot.context import (
    ChildRef,
    PendingKind,
    PendingState,
    TurnContext,
    WindowState,
)
from app.services.wa_bot.llm import anthropic as adapter
from app.services.wa_bot.llm.port import LLMError, LLMErrorKind, force_tool


class _Messages:
    def __init__(self, response=None, exc=None):
        self.response, self.exc, self.kwargs = response, exc, None

    async def create(self, **kwargs):
        self.kwargs = kwargs
        if self.exc:
            raise self.exc
        return self.response


def _response():
    return SimpleNamespace(
        stop_reason="tool_use",
        content=[
            SimpleNamespace(type="thinking", thinking="…", model_dump=lambda **k: {"type": "thinking"}),
            SimpleNamespace(type="text", text="Looking", model_dump=lambda **k: {"type": "text", "text": "Looking"}),
            SimpleNamespace(type="tool_use", id="t1", name="respond", input={"message": "hi"},
                            model_dump=lambda **k: {"type": "tool_use", "id": "t1", "name": "respond",
                                                    "input": {"message": "hi"}}),
        ],
        usage=SimpleNamespace(input_tokens=10, output_tokens=5, cache_read_input_tokens=7),
    )


@pytest.fixture
def fake_client(monkeypatch):
    messages = _Messages(response=_response())
    monkeypatch.setattr(adapter, "_client", lambda key: SimpleNamespace(messages=messages))
    return messages


async def test_adapter_caches_system_and_strips_thinking(fake_client):
    llm = adapter.AnthropicLLM(api_key="k", model="claude-haiku-4-5")
    res = await llm.run(system_blocks=["stable prompt"], messages=[{"role": "user", "content": "x"}],
                        tools=[], tool_choice=force_tool("respond"))
    assert fake_client.kwargs["system"] == [{"type": "text", "text": "stable prompt",
                                             "cache_control": {"type": "ephemeral"}}]
    assert fake_client.kwargs["tool_choice"] == {"type": "tool", "name": "respond"}
    assert [b["type"] for b in res.assistant_content] == ["text", "tool_use"]
    assert res.tool_calls[0].name == "respond" and res.text == "Looking"
    assert res.usage.cache_read_tokens == 7


async def test_adapter_downgrades_forced_choice_where_unsupported(fake_client):
    llm = adapter.AnthropicLLM(api_key="k", model="claude-opus-5-5")
    await llm.run(system_blocks=["p"], messages=[], tools=[], tool_choice=force_tool("respond"))
    assert fake_client.kwargs["tool_choice"] == {"type": "auto"}


async def test_adapter_sends_effort_when_set(fake_client):
    llm = adapter.AnthropicLLM(api_key="k", model="claude-haiku-5-5", effort="high")
    await llm.run(system_blocks=["p"], messages=[], tools=[], tool_choice={"type": "auto"})
    assert fake_client.kwargs["extra_body"] == {"output_config": {"effort": "high"}}


async def test_adapter_omits_effort_by_default_and_where_rejected(fake_client):
    await adapter.AnthropicLLM(api_key="k", model="claude-sonnet-5").run(
        system_blocks=["p"], messages=[], tools=[], tool_choice={"type": "auto"})
    assert "extra_body" not in fake_client.kwargs
    # Haiku 4.5 400s on effort, and a made-up level is ignored.
    assert adapter.AnthropicLLM(api_key="k", model="claude-haiku-4-5", effort="high").effort is None
    assert adapter.AnthropicLLM(api_key="k", model="claude-haiku-5-5", effort="huge").effort is None


def _status_error(cls, code):
    import anthropic

    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx.Response(code, request=request)
    return getattr(anthropic, cls)("x", response=response, body=None)


@pytest.mark.parametrize("exc, kind", [
    (lambda: _status_error("BadRequestError", 400), LLMErrorKind.BAD_REQUEST),
    (lambda: _status_error("AuthenticationError", 401), LLMErrorKind.AUTH),
    (lambda: _status_error("RateLimitError", 429), LLMErrorKind.RATE_LIMIT),
    (lambda: _status_error("InternalServerError", 500), LLMErrorKind.RETRYABLE),
    (lambda: __import__("anthropic").APITimeoutError(
        request=httpx.Request("POST", "https://api.anthropic.com")), LLMErrorKind.TIMEOUT),
    (lambda: __import__("anthropic").APIConnectionError(
        request=httpx.Request("POST", "https://api.anthropic.com")), LLMErrorKind.RETRYABLE),
])
async def test_adapter_maps_errors(monkeypatch, exc, kind):
    messages = _Messages(exc=exc())
    monkeypatch.setattr(adapter, "_client", lambda key: SimpleNamespace(messages=messages))
    with pytest.raises(LLMError) as info:
        await adapter.AnthropicLLM(api_key="k", model="m").run(
            system_blocks=["p"], messages=[], tools=[], tool_choice={"type": "auto"})
    assert info.value.kind is kind
    assert info.value.counts_for_breaker is (kind is not LLMErrorKind.BAD_REQUEST)


def test_one_client_per_key(monkeypatch):
    adapter._clients.clear()
    a = adapter._client("key-1")
    assert adapter._client("key-1") is a and adapter._client("key-2") is not a
    adapter._clients.clear()


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------

def _ctx(pending=None) -> TurnContext:
    from app.services.whatsapp_bot import BotMode

    tid = uuid.uuid4()
    now = datetime.now(UTC)
    return TurnContext(
        inbound_id=uuid.uuid4(), claim_id=uuid.uuid4(), claim_version=1, tenant_id=tid,
        user_id=uuid.uuid4(), role="PARENT", locale="en", mode=BotMode.AI, features=frozenset(),
        children=(ChildRef(handle="c1", student_id=uuid.uuid4(), tenant_id=tid, first_name="Zaria"),
                  ChildRef(handle="c2", student_id=uuid.uuid4(), tenant_id=tid, first_name="Thabo")),
        active_child=None, pending=pending,
        window=WindowState(last_inbound_at=now, closes_at=now + timedelta(hours=24)),
    )


NOW = datetime.now(UTC)


def test_router_order():
    ctx = _ctx()
    assert router.route(ctx, text="balance?", interactive_id=None, media=None, ai_ready=True,
                        now=NOW).engine == "ai"
    assert router.route(ctx, text="balance?", interactive_id=None, media=None, ai_ready=False,
                        now=NOW).name == "menu"
    r = router.route(ctx, text="Balance", interactive_id="menu:balance", media=None,
                     ai_ready=True, now=NOW)
    assert (r.name, r.engine, r.interactive_id) == ("menu", "menu", "menu:balance")
    r = router.route(ctx, text="[image message]", interactive_id=None, media={"id": "m"},
                     ai_ready=True, now=NOW)
    assert (r.name, r.engine) == ("media", "ai")


def test_router_clarification_answers():
    ctx = _ctx()
    r = router.route(ctx, text="Thabo", interactive_id="clarify:child:c2", media=None,
                     ai_ready=True, now=NOW)
    assert (r.name, r.engine, r.active_child, r.text) == ("clarify", "ai", "c2", "[I mean Thabo.]")
    # A handle that is not on this account is never honoured.
    r = router.route(ctx, text="x", interactive_id="clarify:child:c9", media=None,
                     ai_ready=True, now=NOW)
    assert r.name == "menu" and r.active_child is None
    r = router.route(ctx, text="x", interactive_id="clarify:child:c2", media=None,
                     ai_ready=False, now=NOW)
    assert r.engine == "menu" and r.interactive_id == "menu:main"


def test_router_retry_shortcut():
    pending = PendingState(kind=PendingKind.RETRY_DELIVERY, options=("invoice",),
                           question=None, created_at=NOW, expires_at=NOW + timedelta(hours=1),
                           request_ref="invoice_pdf:c1")
    r = router.route(_ctx(pending), text="Invoice!", interactive_id=None, media=None,
                     ai_ready=True, now=NOW)
    assert (r.name, r.engine, r.request_ref) == ("retry", "flow", "invoice_pdf:c1")
    later = NOW + timedelta(hours=2)
    r = router.route(_ctx(pending), text="invoice", interactive_id=None, media=None,
                     ai_ready=True, now=later)
    assert r.name == "ai"
