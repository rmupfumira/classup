"""Design §21 (DT1): the development-only Ollama adapter and provider switch.

- message / tool translation both ways, tool-call ids and pairing;
- forced ``respond`` emulated by offering only that tool; thinking on for
  models that report it; num_ctx / num_predict sent;
- errors mapped onto ``LLMErrorKind``;
- provider selection: Anthropic unchanged by default; ``ollama`` only in
  local development (settings refuse it elsewhere, the factory re-checks);
  the Anthropic key never reaches the local adapter.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from app.config import Settings, UnsafeConfigError, check_llm_provider
from app.services.ai_config import AIConfig
from app.services.wa_bot import llm as llm_pkg
from app.services.wa_bot.llm import ollama
from app.services.wa_bot.llm.anthropic import AnthropicLLM
from app.services.wa_bot.llm.port import LLMError, LLMErrorKind, force_tool, auto

TOOLS = [
    {"name": "get_fee_balance", "description": "Balance",
     "input_schema": {"type": "object", "properties": {"child": {"type": "string"}},
                      "required": ["child"]}},
    {"name": "respond", "description": "Final answer",
     "input_schema": {"type": "object", "properties": {"message": {"type": "string"}}}},
]


def _reply(**message) -> dict:
    return {"model": "m", "message": {"role": "assistant", "content": "", **message},
            "done": True, "done_reason": "stop", "prompt_eval_count": 120, "eval_count": 30,
            "load_duration": 2_000_000, "prompt_eval_duration": 50_000_000,
            "eval_duration": 400_000_000, "total_duration": 460_000_000}


@pytest.fixture
def server(monkeypatch):
    """A fake Ollama: records request bodies, answers from a queue."""
    state = {"requests": [], "replies": [], "capabilities": ["completion", "tools"]}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        if request.url.path == "/api/show":
            return httpx.Response(200, json={"capabilities": state["capabilities"]})
        state["requests"].append(body)
        reply = state["replies"].pop(0)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, httpx.Response):
            return reply
        return httpx.Response(200, json=reply)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://o")
    monkeypatch.setattr(ollama, "_client", lambda base_url, timeout_s: client)
    ollama._capabilities.clear()
    yield state
    ollama._capabilities.clear()


def _llm(**kw) -> ollama.OllamaLLM:
    return ollama.OllamaLLM(base_url="http://o", model="m", **kw)


# --- translation -----------------------------------------------------------

def test_tools_are_rewrapped_as_functions():
    t = ollama.tool_to_ollama(TOOLS[0])
    assert t == {"type": "function", "function": {
        "name": "get_fee_balance", "description": "Balance",
        "parameters": TOOLS[0]["input_schema"]}}


def test_messages_translate_history_tool_use_and_results():
    msgs = [
        {"role": "user", "content": "earlier question"},
        {"role": "assistant", "content": "earlier answer"},
        {"role": "user", "content": "how much do I owe"},
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "oll_1_1", "name": "get_fee_balance",
             "input": {"child": "c1"}}]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "oll_1_1", "content": '{"ok": true}'},
        ]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "oll_2_1", "content": "", "is_error": True},
            {"type": "text", "text": "Answer by calling the respond tool."},
        ]},
    ]
    out = ollama.messages_to_ollama(["system one", "system two"], msgs)
    assert out[0] == {"role": "system", "content": "system one\n\nsystem two"}
    assert out[1:4] == [{"role": "user", "content": "earlier question"},
                        {"role": "assistant", "content": "earlier answer"},
                        {"role": "user", "content": "how much do I owe"}]
    assert out[4] == {"role": "assistant", "content": "",
                      "tool_calls": [{"function": {"name": "get_fee_balance",
                                                   "arguments": {"child": "c1"}}}]}
    assert out[5] == {"role": "tool", "content": '{"ok": true}', "tool_name": "get_fee_balance"}
    assert out[6]["role"] == "tool" and json.loads(out[6]["content"]) == {"ok": False}
    assert out[7] == {"role": "user", "content": "Answer by calling the respond tool."}


def test_result_assigns_ids_parses_string_arguments_and_reports_usage():
    data = _reply(content="<think>let me see</think>", tool_calls=[
        {"function": {"name": "get_fee_balance", "arguments": {"child": "c1"}}},
        {"function": {"name": "get_fee_balance", "arguments": '{"child": "c2"}'}},
        {"function": {"name": "get_fee_balance", "arguments": "not json"}},
    ])
    r = ollama.result_from_ollama(data, 3)
    assert r.stop == "tool_use" and r.text == ""
    assert [c.id for c in r.tool_calls] == ["oll_3_1", "oll_3_2", "oll_3_3"]
    assert r.tool_calls[1].input == {"child": "c2"}
    assert r.tool_calls[2].input == {"_invalid_arguments": "not json"}
    assert [b["type"] for b in r.assistant_content] == ["tool_use"] * 3   # no reasoning echoed
    assert (r.usage.input_tokens, r.usage.output_tokens, r.usage.cache_read_tokens) == (120, 30, 0)
    assert r.usage.provider_metrics == {"load_ms": 2.0, "prompt_eval_ms": 50.0,
                                        "eval_ms": 400.0, "total_ms": 460.0, "calls": 1}


def test_plain_text_reply_strips_thinking_and_maps_stop():
    r = ollama.result_from_ollama({**_reply(content="<think>x</think> Hello"),
                                   "done_reason": "length"}, 1)
    assert (r.stop, r.text, r.tool_calls) == ("max_tokens", "Hello", ())
    assert r.assistant_content == ({"type": "text", "text": "Hello"},)


# --- the request -----------------------------------------------------------

async def test_auto_offers_every_tool_and_sends_context(server):
    server["replies"].append(_reply(tool_calls=[
        {"function": {"name": "get_fee_balance", "arguments": {"child": "c1"}}}]))
    llm = _llm(num_ctx=8192)
    r = await llm.run(system_blocks=["sys"], messages=[{"role": "user", "content": "hi"}],
                      tools=TOOLS, tool_choice=auto(), max_tokens=1024)
    body = server["requests"][0]
    assert [t["function"]["name"] for t in body["tools"]] == ["get_fee_balance", "respond"]
    assert body["options"]["num_ctx"] == 8192 and body["options"]["num_predict"] == 1024
    assert body["options"]["temperature"] == 0 and body["think"] is False
    assert body["stream"] is True
    assert r.tool_calls[0].name == "get_fee_balance"
    assert llm.records[0]["prompt_tokens"] == 120 and llm.records[0]["forced"] is False


async def test_forced_respond_offers_only_respond(server):
    server["replies"].append(_reply(tool_calls=[
        {"function": {"name": "respond", "arguments": {"message": "Hi"}}}]))
    await _llm().run(system_blocks=[], messages=[{"role": "user", "content": "hi"}],
                     tools=TOOLS, tool_choice=force_tool("respond"))
    assert [t["function"]["name"] for t in server["requests"][0]["tools"]] == ["respond"]


async def test_thinking_models_think_with_extra_room(server):
    server["capabilities"] = ["completion", "tools", "thinking"]
    server["replies"].append(_reply(content="Hello"))
    await _llm().run(system_blocks=[], messages=[{"role": "user", "content": "hi"}],
                     tools=TOOLS, tool_choice=auto(), max_tokens=1024)
    body = server["requests"][0]
    assert body["think"] is True
    assert body["options"]["num_predict"] == 1024 + ollama.THINKING_EXTRA_TOKENS


async def test_think_off_overrides_capability(server):
    server["capabilities"] = ["completion", "tools", "thinking"]
    server["replies"].append(_reply(content="Hello"))
    await _llm(think="off").run(system_blocks=[], messages=[{"role": "user", "content": "hi"}],
                                tools=TOOLS, tool_choice=auto())
    assert server["requests"][0]["think"] is False


@pytest.mark.parametrize("reply, kind", [
    (httpx.Response(500, json={"error": "llama-server process has terminated"}),
     LLMErrorKind.RETRYABLE),
    (httpx.Response(404, json={"error": "model not found"}), LLMErrorKind.BAD_REQUEST),
    (httpx.Response(429, json={}), LLMErrorKind.RATE_LIMIT),
    (httpx.ConnectError("refused"), LLMErrorKind.RETRYABLE),
    (httpx.ReadTimeout("slow"), LLMErrorKind.TIMEOUT),
    (httpx.Response(200, json={"error": "runner crashed"}), LLMErrorKind.RETRYABLE),
    (httpx.Response(200, text="not json"), LLMErrorKind.RETRYABLE),
])
async def test_failures_become_llm_errors(server, reply, kind):
    server["replies"].append(reply)
    llm = _llm()
    with pytest.raises(LLMError) as exc:
        await llm.run(system_blocks=[], messages=[{"role": "user", "content": "hi"}],
                      tools=TOOLS, tool_choice=auto())
    assert exc.value.kind is kind
    assert llm.records[-1]["error"] == kind.value


async def test_streamed_chunks_are_merged(server):
    """Thinking, content and tool calls arrive in pieces; the done chunk has the counts."""
    final = _reply()
    final["message"] = {"role": "assistant", "content": ""}
    lines = [
        {"message": {"role": "assistant", "content": "", "thinking": "Let me "}, "done": False},
        {"message": {"role": "assistant", "content": "", "thinking": "check."}, "done": False},
        {"message": {"role": "assistant", "content": "", "tool_calls": [
            {"function": {"name": "get_fee_balance", "arguments": {"child": "c2"}}}]},
         "done": False},
        final,
    ]
    server["replies"].append(httpx.Response(
        200, text="\n".join(json.dumps(x) for x in lines) + "\n"))
    r = await _llm().run(system_blocks=[], messages=[{"role": "user", "content": "hi"}],
                         tools=TOOLS, tool_choice=auto())
    assert r.stop == "tool_use"
    assert [(c.name, dict(c.input)) for c in r.tool_calls] == [("get_fee_balance", {"child": "c2"})]
    assert (r.usage.input_tokens, r.usage.output_tokens) == (120, 30)


def test_merge_stream_rejects_a_cut_off_stream():
    with pytest.raises(ValueError):
        ollama.merge_stream([{"message": {"content": "Hel"}, "done": False}])
    with pytest.raises(ValueError):
        ollama.merge_stream([])


async def test_overall_deadline_maps_to_timeout(server, monkeypatch):
    async def slow(self, body):
        await asyncio.sleep(1)
        return []
    monkeypatch.setattr(ollama.OllamaLLM, "_stream", slow)
    with pytest.raises(LLMError) as exc:
        await _llm(timeout_s=0.05).run(system_blocks=[], messages=[{"role": "user", "content": "hi"}],
                                       tools=TOOLS, tool_choice=auto())
    assert exc.value.kind is LLMErrorKind.TIMEOUT


# --- provider selection and the guard -----------------------------------------

@pytest.mark.parametrize("env, railway, v2, ok", [
    ("development", None, True, True),
    ("development", None, False, False),
    ("development", "staging", True, False),
    ("staging", None, True, False),
    ("production", None, True, False),
])
def test_check_llm_provider(env, railway, v2, ok):
    assert (check_llm_provider(env, "ollama", railway, v2) == []) is ok
    assert check_llm_provider(env, "anthropic", railway, v2) == []


def test_settings_refuse_ollama_outside_development():
    with pytest.raises(UnsafeConfigError, match="WA_LLM_PROVIDER=ollama"):
        Settings(app_env="staging", wa_llm_provider="ollama", wa_pipeline_v2=True,
                 database_url="postgresql+asyncpg://x/y")


def test_default_provider_is_anthropic():
    assert Settings(database_url="postgresql+asyncpg://x/y").wa_llm_provider == "anthropic"


def _cfg(**kw) -> AIConfig:
    return AIConfig(**{"api_key": "sk-real", "model": "claude-haiku-4-5",
                       "daily_message_cap_per_user": 200, "max_conversation_turns": 10, **kw})


def test_anthropic_default_is_unchanged(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "wa_llm_provider", "anthropic")
    cfg = _cfg()
    assert llm_pkg.effective_config(cfg) is cfg
    client = llm_pkg.build_client(cfg)
    assert isinstance(client, AnthropicLLM) and client.model == "claude-haiku-4-5"


def test_ollama_in_development_drops_the_api_key(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "wa_llm_provider", "ollama")
    monkeypatch.setattr(settings, "app_env", "development")
    monkeypatch.setattr(settings, "railway_environment", None)
    monkeypatch.setattr(settings, "ollama_model", "qwen3:4b")
    cfg = llm_pkg.effective_config(_cfg())
    assert (cfg.provider, cfg.model, cfg.api_key, cfg.configured) == (
        "ollama", "qwen3:4b", "", True)
    client = llm_pkg.build_client(cfg)
    assert isinstance(client, ollama.OllamaLLM) and client.model == "qwen3:4b"
    assert not hasattr(client, "_api_key")


@pytest.mark.parametrize("env, railway", [("staging", None), ("production", None),
                                          ("development", "production")])
def test_factory_refuses_ollama_on_a_deployed_process(monkeypatch, env, railway):
    """Defence in depth: even if settings were mutated after start-up."""
    from app.config import settings

    monkeypatch.setattr(settings, "wa_llm_provider", "ollama")
    monkeypatch.setattr(settings, "app_env", env)
    monkeypatch.setattr(settings, "railway_environment", railway)
    with pytest.raises(llm_pkg.ProviderNotAllowedError):
        llm_pkg.effective_config(_cfg())
    with pytest.raises(llm_pkg.ProviderNotAllowedError):
        llm_pkg.build_client(_cfg(provider="ollama"))


def test_ai_config_configured_rules():
    assert _cfg(api_key="").configured is False
    assert _cfg(api_key="", provider="ollama").configured is True
    assert _cfg(model="", provider="ollama").configured is False


def test_trace_records_what_the_model_was_given_back():
    msgs = [
        {"role": "user", "content": "uniform?"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "oll_1_1",
                                           "name": "search_school_knowledge", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "oll_1_1",
                                      "content": '{"hits": [{"excerpt": "navy jersey"}]}'}]},
    ]
    assert ollama.tool_results_in(msgs) == [{"name": "search_school_knowledge", "is_error": False,
                                             "result": {"hits": [{"excerpt": "navy jersey"}]}}]
    assert ollama.tool_results_in(msgs[:1]) == []


async def test_trace_file_gets_one_line_per_call(server, tmp_path):
    server["replies"].append(_reply(content="Hello"))
    path = tmp_path / "trace.jsonl"
    await _llm(trace_path=str(path)).run(system_blocks=[], messages=[{"role": "user", "content": "hi"}],
                                         tools=TOOLS, tool_choice=auto())
    line = json.loads(path.read_text(encoding="utf-8").strip())
    assert line["prompt_tokens"] == 120 and line["tool_results"] == [] and "ts" in line


# --- the AI loop's time limit ---------------------------------------------------

def test_loop_timeout_is_30s_for_anthropic_and_configurable_for_ollama(monkeypatch):
    from app.config import settings
    from app.services.wa_bot.engines import ai as ai_engine
    from types import SimpleNamespace

    monkeypatch.setattr(settings, "ollama_loop_timeout_s", 75.0)
    assert ai_engine.loop_timeout_s(SimpleNamespace(provider="anthropic")) == 30.0
    assert ai_engine.loop_timeout_s(SimpleNamespace(provider="ollama")) == 75.0
