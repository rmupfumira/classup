"""Anthropic adapter for the LLM port (``anthropic==0.42.0``).

- One ``AsyncAnthropic`` client per (process, API key), with the same
  per-call timeout and single SDK retry as the legacy bot
  (``max_retries=1``: the SDK's default of 2 could turn one iteration
  into three billed calls).
- The system prompt is sent as text blocks; the last block carries
  ``cache_control: ephemeral`` so the stable prefix (tools + system) is
  cached across turns.
- Thinking blocks are stripped from the echoed assistant turn (the
  pinned SDK can't disable thinking; the round-trip is what breaks).
- Some models reject a forced ``tool_choice`` (``tool`` / ``any``) with a
  400. For those the adapter sends ``auto`` instead; the AI engine treats
  a plain-text stop as a protocol violation and asks again.
- SDK errors map to ``LLMErrorKind`` (most specific class first).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any, Final

from app.services.wa_bot.llm.port import LLMError, LLMErrorKind, LLMResult, ToolCall, Usage

logger = logging.getLogger(__name__)

PER_CALL_TIMEOUT_S: Final = 15.0
SDK_MAX_RETRIES: Final = 1

# Models that answer a forced tool_choice with 400 (they only accept
# "auto" / "none").
_NO_FORCED_TOOL_CHOICE: Final = (
    "claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-1", "claude-fable-5-2",
    "claude-mythos-5-1", "claude-mythos-5-2",
)

_clients: dict[str, Any] = {}

EFFORT_LEVELS: Final = ("low", "medium", "high", "xhigh", "max")
# Models that reject ``output_config.effort`` (it 400s there).
_NO_EFFORT: Final = ("claude-haiku-4-5", "claude-sonnet-4-5", "claude-3")


def supports_effort(model: str) -> bool:
    return not any(model.startswith(prefix) for prefix in _NO_EFFORT)


def supports_forced_tool_choice(model: str) -> bool:
    return not any(model.startswith(prefix) for prefix in _NO_FORCED_TOOL_CHOICE)


def _client(api_key: str):
    client = _clients.get(api_key)
    if client is None:
        from anthropic import AsyncAnthropic

        client = AsyncAnthropic(api_key=api_key, timeout=PER_CALL_TIMEOUT_S,
                                max_retries=SDK_MAX_RETRIES)
        _clients[api_key] = client
    return client


def map_error(exc: Exception) -> LLMError:
    import anthropic

    if isinstance(exc, anthropic.BadRequestError):
        return LLMError(LLMErrorKind.BAD_REQUEST, "400")
    if isinstance(exc, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
        return LLMError(LLMErrorKind.AUTH, type(exc).__name__)
    if isinstance(exc, anthropic.RateLimitError):
        return LLMError(LLMErrorKind.RATE_LIMIT, "429")
    if isinstance(exc, anthropic.APITimeoutError):
        return LLMError(LLMErrorKind.TIMEOUT, "timeout")
    if isinstance(exc, (anthropic.APIConnectionError, anthropic.InternalServerError)):
        return LLMError(LLMErrorKind.RETRYABLE, type(exc).__name__)
    if isinstance(exc, anthropic.APIStatusError):
        kind = LLMErrorKind.RETRYABLE if exc.status_code >= 500 else LLMErrorKind.BAD_REQUEST
        return LLMError(kind, str(exc.status_code))
    if isinstance(exc, TimeoutError):
        return LLMError(LLMErrorKind.TIMEOUT, "timeout")
    raise exc


def _block_dict(block: Any) -> dict[str, Any]:
    if hasattr(block, "model_dump"):
        return block.model_dump(exclude_none=True)
    return dict(block)


class AnthropicLLM:
    """``LLMClient`` for Anthropic's Messages API."""

    def __init__(self, *, api_key: str, model: str, effort: str | None = None) -> None:
        self.model = model
        self._api_key = api_key
        # Reasoning effort (``output_config.effort``); None = the model's
        # default. Ignored for models that reject it.
        self.effort = effort if effort in EFFORT_LEVELS and supports_effort(model) else None

    async def run(
        self,
        *,
        system_blocks: Sequence[str],
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]],
        tool_choice: Mapping[str, str],
        max_tokens: int = 1024,
    ) -> LLMResult:
        system = [{"type": "text", "text": text} for text in system_blocks]
        if system:
            # Cache breakpoint on the stable prefix (tools render first,
            # then system), ~90% off input tokens once warm.
            system[-1]["cache_control"] = {"type": "ephemeral"}
        choice = dict(tool_choice)
        if choice.get("type") in ("tool", "any") and not supports_forced_tool_choice(self.model):
            choice = {"type": "auto"}
        try:
            # The pinned SDK predates ``output_config``: send it raw.
            extra = {"extra_body": {"output_config": {"effort": self.effort}}} if self.effort else {}
            resp = await _client(self._api_key).messages.create(
                model=self.model, max_tokens=max_tokens, system=system,
                tools=list(tools), tool_choice=choice, messages=list(messages), **extra,
            )
        except Exception as exc:
            raise map_error(exc) from exc

        content = [b for b in resp.content if getattr(b, "type", None) != "thinking"]
        calls = tuple(
            ToolCall(id=b.id, name=b.name, input=dict(b.input or {}))
            for b in content if getattr(b, "type", None) == "tool_use"
        )
        text = "\n".join(b.text for b in content if getattr(b, "type", None) == "text").strip()
        usage = getattr(resp, "usage", None)
        return LLMResult(
            stop=str(resp.stop_reason or ""),
            text=text,
            tool_calls=calls,
            usage=Usage(
                input_tokens=int(getattr(usage, "input_tokens", 0) or 0),
                output_tokens=int(getattr(usage, "output_tokens", 0) or 0),
                cache_read_tokens=int(getattr(usage, "cache_read_input_tokens", 0) or 0),
            ),
            assistant_content=tuple(_block_dict(b) for b in content),
        )
