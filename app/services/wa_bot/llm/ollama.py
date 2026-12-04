"""Ollama adapter for the LLM port — local development and model
evaluation only (design §21.3). Never used in production: settings and
``llm.build_client`` refuse it outside local development.

- Native ``POST /api/chat`` (not the OpenAI-compatible API): only the
  native API reports ``load_duration`` / ``prompt_eval_duration`` /
  ``eval_duration`` and takes ``options.num_ctx`` per request.
- Messages arrive in the port's Anthropic content-block shape and are
  translated both ways: ``tool_use`` ↔ assistant ``tool_calls``,
  ``tool_result`` → ``role: tool`` messages. Ollama gives tool calls no
  ids, so the adapter assigns ``oll_<call>_<n>`` and keeps the order.
- Ollama has no ``tool_choice``. A forced tool (``respond``) is emulated
  by offering only that tool for the call; ``auto`` offers them all.
- Models that report the ``thinking`` capability are run with
  ``think: true`` (``OLLAMA_THINK=auto``): some (qwen3:4b) reason even
  with thinking off and would otherwise put that reasoning in the reply
  text. Thinking is dropped from what is echoed back, and leftover
  ``<think>…</think>`` text is stripped. Thinking tokens count in
  ``eval_count`` (reported as completion tokens).
- Errors map onto ``LLMErrorKind`` so the engine's breaker and fallbacks
  work unchanged.
- ``Usage`` carries Ollama's actual counters (never estimates) plus
  ``provider_metrics`` (load / prompt-eval / eval / total ms).
"""

from __future__ import annotations

import json
import logging
import asyncio
import re
from collections.abc import Mapping, Sequence
from typing import Any, Final

import httpx

from app.services.wa_bot.llm.port import LLMError, LLMErrorKind, LLMResult, ToolCall, Usage

logger = logging.getLogger(__name__)

THINKING_EXTRA_TOKENS: Final = 2048     # room for reasoning on top of max_tokens
KEEP_ALIVE: Final = "30m"
_THINK_RE: Final = re.compile(r"<think>.*?(</think>|$)", re.DOTALL | re.IGNORECASE)

_clients: dict[tuple[str, float], httpx.AsyncClient] = {}
_capabilities: dict[tuple[str, str], frozenset[str]] = {}


def _client(base_url: str, timeout_s: float) -> httpx.AsyncClient:
    key = (base_url, timeout_s)
    client = _clients.get(key)
    if client is None:
        client = httpx.AsyncClient(base_url=base_url.rstrip("/"),
                                   timeout=httpx.Timeout(timeout_s, connect=5.0))
        _clients[key] = client
    return client


def map_error(exc: Exception) -> LLMError:
    if isinstance(exc, LLMError):
        return exc
    if isinstance(exc, httpx.TimeoutException) and not isinstance(exc, httpx.ConnectTimeout):
        return LLMError(LLMErrorKind.TIMEOUT, "timeout")
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.RemoteProtocolError,
                        httpx.ReadError, httpx.WriteError)):
        return LLMError(LLMErrorKind.RETRYABLE, type(exc).__name__)
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code == 429:
            return LLMError(LLMErrorKind.RATE_LIMIT, "429")
        if code in (401, 403):
            return LLMError(LLMErrorKind.AUTH, str(code))
        if code >= 500:
            return LLMError(LLMErrorKind.RETRYABLE, str(code))
        return LLMError(LLMErrorKind.BAD_REQUEST, str(code))
    if isinstance(exc, TimeoutError):
        return LLMError(LLMErrorKind.TIMEOUT, "timeout")
    if isinstance(exc, (ValueError, KeyError, TypeError)):
        # A reply we cannot read (not JSON, no message): the server's fault.
        return LLMError(LLMErrorKind.RETRYABLE, f"bad response: {type(exc).__name__}")
    raise exc


# ---------------------------------------------------------------------------
# Translation
# ---------------------------------------------------------------------------

def tool_to_ollama(tool: Mapping[str, Any]) -> dict[str, Any]:
    return {"type": "function", "function": {
        "name": tool["name"],
        "description": tool.get("description", ""),
        "parameters": tool.get("input_schema") or {"type": "object", "properties": {}},
    }}


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(_text_of(c.get("text") if isinstance(c, Mapping) else c)
                         for c in content if c is not None)
    return "" if content is None else str(content)


def messages_to_ollama(system_blocks: Sequence[str],
                       messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Port messages (Anthropic content blocks or plain strings) → Ollama
    chat messages. ``tool_result`` blocks become ``tool`` messages carrying
    the name of the call they answer."""
    out: list[dict[str, Any]] = []
    system = "\n\n".join(b for b in system_blocks if b)
    if system:
        out.append({"role": "system", "content": system})
    names: dict[str, str] = {}
    for msg in messages:
        role = msg.get("role")
        content = msg.get("content")
        if isinstance(content, str):
            out.append({"role": role, "content": content})
            continue
        texts: list[str] = []
        calls: list[dict[str, Any]] = []
        results: list[dict[str, Any]] = []
        for block in content or ():
            kind = block.get("type")
            if kind == "text":
                texts.append(block.get("text") or "")
            elif kind == "tool_use":
                names[block.get("id", "")] = block.get("name", "")
                calls.append({"function": {"name": block.get("name", ""),
                                           "arguments": dict(block.get("input") or {})}})
            elif kind == "tool_result":
                body = _text_of(block.get("content"))
                if block.get("is_error"):
                    body = body or json.dumps({"ok": False})
                results.append({"role": "tool", "content": body,
                                "tool_name": names.get(block.get("tool_use_id", ""), "")})
        if role == "assistant":
            entry: dict[str, Any] = {"role": "assistant", "content": "\n".join(t for t in texts if t)}
            if calls:
                entry["tool_calls"] = calls
            out.append(entry)
        else:
            out.extend(results)
            if texts:
                out.append({"role": role or "user", "content": "\n".join(texts)})
    return out


def _arguments(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
        except ValueError:
            return {"_invalid_arguments": raw[:200]}
        return dict(value) if isinstance(value, Mapping) else {"_invalid_arguments": raw[:200]}
    return {}


def tool_results_in(messages: Sequence[Mapping[str, Any]], limit: int = 6000) -> list[dict]:
    """The ``tool_result`` blocks of the last message, with the name of the
    call each answers (evaluation traces only)."""
    if not messages:
        return []
    names = {}
    for msg in messages:
        if msg.get("role") == "assistant" and isinstance(msg.get("content"), list):
            for b in msg["content"]:
                if b.get("type") == "tool_use":
                    names[b.get("id")] = b.get("name")
    last = messages[-1].get("content")
    if not isinstance(last, list):
        return []
    out = []
    for b in last:
        if b.get("type") == "tool_result":
            content = _text_of(b.get("content"))
            try:
                parsed: Any = json.loads(content)
            except ValueError:
                parsed = content[:limit]
            if len(content) > limit:
                parsed = content[:limit] + "…"
            out.append({"name": names.get(b.get("tool_use_id")), "is_error": bool(b.get("is_error")),
                        "result": parsed})
    return out


def strip_thinking(text: str) -> str:
    return _THINK_RE.sub("", text or "").strip()


_STOP = {"stop": "end_turn", "length": "max_tokens"}


def merge_stream(chunks: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Fold streamed ``/api/chat`` chunks into one non-streamed reply.

    Content and thinking arrive in pieces, tool calls may arrive in any chunk,
    and the final ``done`` chunk carries the counts and timings.
    """
    if not chunks:
        raise ValueError("empty stream")
    for chunk in chunks:
        if "error" in chunk:
            raise LLMError(LLMErrorKind.RETRYABLE, str(chunk["error"])[:120])
    content: list[str] = []
    thinking: list[str] = []
    tool_calls: list[Any] = []
    for chunk in chunks:
        msg = chunk.get("message") or {}
        content.append(msg.get("content") or "")
        thinking.append(msg.get("thinking") or "")
        tool_calls.extend(msg.get("tool_calls") or ())
    final = dict(chunks[-1])
    if not final.get("done"):
        raise ValueError("stream ended before done")
    final["message"] = {"role": "assistant", "content": "".join(content),
                        "thinking": "".join(thinking), "tool_calls": tool_calls}
    return final


def result_from_ollama(data: Mapping[str, Any], call_no: int) -> LLMResult:
    msg = data["message"]
    calls = tuple(
        ToolCall(id=f"oll_{call_no}_{n}", name=str(c["function"].get("name", "")),
                 input=_arguments(c["function"].get("arguments")))
        for n, c in enumerate(msg.get("tool_calls") or (), start=1)
    )
    text = strip_thinking(msg.get("content") or "")
    blocks: list[dict[str, Any]] = []
    if text and not calls:
        blocks.append({"type": "text", "text": text})
    blocks.extend({"type": "tool_use", "id": c.id, "name": c.name, "input": dict(c.input)}
                  for c in calls)
    ns = 1_000_000
    metrics = {
        "load_ms": data.get("load_duration", 0) / ns,
        "prompt_eval_ms": data.get("prompt_eval_duration", 0) / ns,
        "eval_ms": data.get("eval_duration", 0) / ns,
        "total_ms": data.get("total_duration", 0) / ns,
        "calls": 1,
    }
    stop = "tool_use" if calls else _STOP.get(str(data.get("done_reason") or ""), "end_turn")
    return LLMResult(
        stop=stop, text="" if calls else text, tool_calls=calls,
        usage=Usage(input_tokens=int(data.get("prompt_eval_count") or 0),
                    output_tokens=int(data.get("eval_count") or 0),
                    provider_metrics=metrics),
        assistant_content=tuple(blocks),
    )


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------

class OllamaLLM:
    """``LLMClient`` for a local Ollama server (development only)."""

    def __init__(self, *, base_url: str, model: str, num_ctx: int = 8192,
                 timeout_s: float = 60.0, think: str = "auto", seed: int = 7,
                 trace_path: str | None = None) -> None:
        self.model = model
        self.base_url = base_url
        self.num_ctx = num_ctx
        self.timeout_s = timeout_s
        self.think = think
        self.seed = seed
        self._calls = 0
        # Per-call records for evaluation reports (design §21.7).
        self.records: list[dict[str, Any]] = []
        self.trace_path = trace_path
        self.trace_limit = 6000

    def _record(self, record: dict[str, Any]) -> None:
        self.records.append(record)
        if self.trace_path:
            import time

            try:
                with open(self.trace_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps({"ts": time.time(), **record}, ensure_ascii=False,
                                       default=str) + "\n")
            except OSError:
                logger.warning("Ollama trace file %s not writable", self.trace_path)

    async def capabilities(self) -> frozenset[str]:
        key = (self.base_url, self.model)
        caps = _capabilities.get(key)
        if caps is None:
            try:
                r = await _client(self.base_url, self.timeout_s).post(
                    "/api/show", json={"model": self.model})
                r.raise_for_status()
                caps = frozenset(r.json().get("capabilities") or ())
            except Exception as exc:  # noqa: BLE001 — mapped below
                raise map_error(exc) from exc
            _capabilities[key] = caps
        return caps

    async def _thinking(self) -> bool:
        if self.think == "on":
            return True
        if self.think == "off":
            return False
        return "thinking" in await self.capabilities()

    async def _stream(self, body: Mapping[str, Any]) -> list[dict[str, Any]]:
        chunks: list[dict[str, Any]] = []
        async with _client(self.base_url, self.timeout_s).stream(
                "POST", "/api/chat", json=body) as r:
            if r.status_code >= 400:
                await r.aread()
                r.raise_for_status()
            async for line in r.aiter_lines():
                if line.strip():
                    chunks.append(json.loads(line))
        return chunks

    async def run(
        self,
        *,
        system_blocks: Sequence[str],
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]],
        tool_choice: Mapping[str, str],
        max_tokens: int = 1024,
    ) -> LLMResult:
        self._calls += 1
        offered = list(tools)
        if tool_choice.get("type") == "tool":
            offered = [t for t in tools if t.get("name") == tool_choice.get("name")] or offered
        thinking = await self._thinking()
        body = {
            "model": self.model,
            # Streamed so the connection never sits idle behind a proxy
            # (the dev server's nginx answers 504 after ~60 s of silence,
            # which thinking models easily exceed).
            "stream": True,
            "keep_alive": KEEP_ALIVE,
            "think": thinking,
            "messages": messages_to_ollama(system_blocks, messages),
            "tools": [tool_to_ollama(t) for t in offered],
            "options": {"temperature": 0, "seed": self.seed, "num_ctx": self.num_ctx,
                        "num_predict": max_tokens + (THINKING_EXTRA_TOKENS if thinking else 0)},
        }
        try:
            async with asyncio.timeout(self.timeout_s):
                data = merge_stream(await self._stream(body))
            result = result_from_ollama(data, self._calls)
        except Exception as exc:  # noqa: BLE001 — every failure becomes an LLMError
            err = map_error(exc)
            self._record({"call": self._calls, "model": self.model, "error": err.kind.value,
                          "detail": err.detail})
            raise err from exc
        if result.usage.input_tokens >= 0.95 * self.num_ctx:
            logger.warning("Ollama prompt used %d of num_ctx %d: probably truncated",
                           result.usage.input_tokens, self.num_ctx)
        record = {
            "call": self._calls, "model": self.model, "thinking": thinking,
            # What the model was given back since its last call (capability
            # results, knowledge hits, rejections): for evaluation reports.
            "tool_results": tool_results_in(messages, self.trace_limit),
            "forced": tool_choice.get("type") == "tool",
            "prompt_tokens": result.usage.input_tokens,
            "completion_tokens": result.usage.output_tokens,
            "stop": result.stop, "done_reason": data.get("done_reason"),
            "tool_calls": [{"name": c.name, "input": dict(c.input)} for c in result.tool_calls],
            **{k: round(v, 1) for k, v in result.usage.provider_metrics.items()},
        }
        self._record(record)
        logger.info("wa_llm_call provider=ollama model=%s prompt_tokens=%d completion_tokens=%d "
                    "load_ms=%.0f prompt_eval_ms=%.0f eval_ms=%.0f stop=%s tools=%s",
                    self.model, record["prompt_tokens"], record["completion_tokens"],
                    record["load_ms"], record["prompt_eval_ms"], record["eval_ms"],
                    record["stop"], ",".join(c["name"] for c in record["tool_calls"]) or "-")
        return result
