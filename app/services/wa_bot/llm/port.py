"""The LLM port (design §20): the AI engine talks to this, never to an SDK.

``LLMClient.run(system_blocks, messages, tools, tool_choice) -> LLMResult``.
One adapter (``llm.anthropic``) keeps the provider specifics: cache
breakpoints, thinking blocks, error mapping. Tests use a fake client that
implements the same protocol, so no test touches the network.

Messages use the Anthropic content-block shape (it is the only provider);
``LLMResult.assistant_content`` is what the engine echoes back as the
assistant turn.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable


class LLMErrorKind(StrEnum):
    RETRYABLE = "RETRYABLE"        # 5xx, connection, overloaded
    BAD_REQUEST = "BAD_REQUEST"    # 400 (e.g. corrupt history)
    AUTH = "AUTH"                  # 401 / 403
    RATE_LIMIT = "RATE_LIMIT"      # 429
    TIMEOUT = "TIMEOUT"            # the per-call timeout


class LLMError(Exception):
    def __init__(self, kind: LLMErrorKind, detail: str | None = None) -> None:
        self.kind = kind
        self.detail = detail
        super().__init__(kind.value if detail is None else f"{kind.value}: {detail}")

    @property
    def counts_for_breaker(self) -> bool:
        """Dependency failures open the circuit breaker; a bad request
        (our own fault) does not."""
        return self.kind in (LLMErrorKind.RETRYABLE, LLMErrorKind.RATE_LIMIT,
                             LLMErrorKind.TIMEOUT, LLMErrorKind.AUTH)


@dataclass(frozen=True, slots=True)
class ToolCall:
    id: str
    name: str
    input: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    # Provider-specific counters (Ollama: load_ms, prompt_eval_ms,
    # eval_ms, total_ms). Empty for Anthropic. Design §21.3.
    provider_metrics: Mapping[str, float] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class LLMResult:
    stop: str                                   # "tool_use" | "end_turn" | "max_tokens" | ...
    text: str
    tool_calls: tuple[ToolCall, ...]
    usage: Usage
    # The assistant turn to echo back (thinking blocks already removed).
    assistant_content: tuple[Mapping[str, Any], ...] = field(default=())


def auto() -> dict[str, str]:
    return {"type": "auto"}


def force_tool(name: str) -> dict[str, str]:
    return {"type": "tool", "name": name}


@runtime_checkable
class LLMClient(Protocol):
    model: str

    async def run(
        self,
        *,
        system_blocks: Sequence[str],
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]],
        tool_choice: Mapping[str, str],
        max_tokens: int = 1024,
    ) -> LLMResult:
        """One model call. Raises ``LLMError``."""
        ...
