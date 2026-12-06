"""Run the end-to-end scenarios against one or more local models (design
§21.5–21.7). Development only; synthetic data; Meta mocked.

    python -m scripts.wa_sim.suite --model qwen3:4b --model qwen2.5:3b
    python -m scripts.wa_sim.suite --model qwen3:4b --scenario s05-attendance

For each model: reseed the simulation database (identical start state),
start the mock Meta API and the app (uvicorn, ``WA_LLM_PROVIDER=ollama``,
dispatchers in the web process, row-level security enforced), play every
scenario through the signed webhook, grade it, and write
``docs/perf/ollama/layer_b_<model>.json``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

from scripts.wa_sim.common import (
    APP_PORT,
    MOCK_PORT,
    OUT,
    ROOT,
    check_database_url,
    check_environment,
    load_sim_env,
    port_open,
    text_message,
)
from scripts.wa_sim.send import play
from scripts.wa_sim.seed import PHONES

SCENARIOS = ROOT / "tests" / "fixtures" / "wa_sim" / "scenarios.json"
REPORT_DIR = ROOT / "docs" / "perf" / "ollama"
REDIS_PORT = 6391
REDIS_URL = f"redis://127.0.0.1:{REDIS_PORT}/0"
REDIS_CONTAINER = "classup-wasim-redis"
DATA_TOOLS = {"get_fee_balance", "get_family_balance", "get_payment_history", "get_attendance",
              "get_latest_report", "prepare_invoice_pdf", "prepare_report_pdf", "prepare_photos",
              "get_next_payment", "get_payment_arrangement", "get_receipts",
              "prepare_receipt_pdf"}


# --- processes -----------------------------------------------------------------

def _app_env(model: str, think: str, base_url: str, trace: Path) -> dict[str, str]:
    env = {**os.environ, **load_sim_env()}
    env.update({
        "WA_LLM_PROVIDER": "ollama", "OLLAMA_BASE_URL": base_url, "OLLAMA_MODEL": model,
        "OLLAMA_THINK": think, "OLLAMA_TRACE_FILE": str(trace), "OLLAMA_TIMEOUT_S": "120",
        "ANTHROPIC_API_KEY": "", "APP_DEBUG": "false", "REDIS_URL": REDIS_URL,
        "PYTHONUNBUFFERED": "1", "LOG_LEVEL": "INFO",
        # A turn holds its transaction open while the model thinks; the app's
        # 60 s idle-in-transaction limit would cut a slow local model off
        # (production's 30 s AI limit stays well under it).
        "DATABASE_IDLE_IN_TRANSACTION_TIMEOUT_MS": "150000",
    })
    env.pop("RAILWAY_ENVIRONMENT", None)
    check_environment(env)
    check_database_url(env["WA_SIM_OWNER_URL"])
    return env


def ensure_redis() -> None:
    """A private Redis container for the simulation (quotas, breaker and the
    history cache fail closed without one, as in production). Only ever
    touches the container it owns, by name."""
    running = subprocess.run(["docker", "ps", "-q", "--filter", f"name=^{REDIS_CONTAINER}$"],
                             capture_output=True, text=True, check=True).stdout.strip()
    if not running:
        if port_open(REDIS_PORT):
            raise RuntimeError(f"port {REDIS_PORT} is used by something else")
        subprocess.run(["docker", "run", "-d", "--rm", "--name", REDIS_CONTAINER, "-p",
                        f"127.0.0.1:{REDIS_PORT}:6379", "redis:7-alpine"], check=True,
                       stdout=subprocess.DEVNULL)
        deadline = time.time() + 30
        while not port_open(REDIS_PORT) and time.time() < deadline:
            time.sleep(0.3)
    subprocess.run(["docker", "exec", REDIS_CONTAINER, "redis-cli", "FLUSHALL"], check=True,
                   stdout=subprocess.DEVNULL)


def _wait(port: int, path: str, timeout: float = 90) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if httpx.get(f"http://127.0.0.1:{port}{path}", timeout=2).status_code < 500:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    raise RuntimeError(f"nothing answered on port {port}")


class Processes:
    def __init__(self, log_dir: Path) -> None:
        self.log_dir = log_dir
        self.app: subprocess.Popen | None = None
        self.mock: subprocess.Popen | None = None

    def start_mock(self, env: dict[str, str]) -> None:
        if port_open(MOCK_PORT):
            raise RuntimeError(f"port {MOCK_PORT} already in use")
        log = open(self.log_dir / "mock.log", "a", encoding="utf-8")
        self.mock = subprocess.Popen([sys.executable, "-m", "scripts.wa_sim.meta_mock"],
                                     cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
        _wait(MOCK_PORT, "/")

    def start_app(self, env: dict[str, str], tag: str) -> None:
        self.stop_app()
        if port_open(APP_PORT):
            raise RuntimeError(f"port {APP_PORT} already in use")
        log = open(self.log_dir / f"app_{tag}.log", "a", encoding="utf-8")
        self.app = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
             "--port", str(APP_PORT), "--log-level", "warning"],
            cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
        _wait(APP_PORT, "/health")

    def stop_app(self) -> None:
        if self.app and self.app.poll() is None:
            self.app.terminate()
            try:
                self.app.wait(30)
            except subprocess.TimeoutExpired:
                self.app.kill()
        self.app = None

    def stop(self) -> None:
        self.stop_app()
        if self.mock and self.mock.poll() is None:
            self.mock.terminate()
        self.mock = None


# --- isolation between scenarios ---------------------------------------------

async def forget_phone(owner_url: str, phone: str) -> None:
    """Remove a number's conversation so each scenario starts clean."""
    import asyncpg

    c = await asyncpg.connect(owner_url.replace("+asyncpg", ""))
    p = phone.lstrip("+")
    try:
        async with c.transaction():
            await c.execute("""DELETE FROM whatsapp_outbound_attempts WHERE part_id IN (
                SELECT id FROM whatsapp_outbound_messages
                WHERE regexp_replace(to_phone, '[^0-9]', '', 'g') = $1)""", p)
            await c.execute("""DELETE FROM whatsapp_delivery_events WHERE part_id IN (
                SELECT id FROM whatsapp_outbound_messages
                WHERE regexp_replace(to_phone, '[^0-9]', '', 'g') = $1)""", p)
            await c.execute("""DELETE FROM whatsapp_outbound_messages
                WHERE regexp_replace(to_phone, '[^0-9]', '', 'g') = $1""", p)
            await c.execute("""DELETE FROM ai_tool_calls WHERE claim_id IN (
                SELECT claim_id FROM whatsapp_bot_turns WHERE inbound_message_id IN (
                SELECT id FROM whatsapp_inbound_messages
                WHERE regexp_replace(from_phone, '[^0-9]', '', 'g') = $1))""", p)
            await c.execute("""DELETE FROM whatsapp_bot_turns WHERE inbound_message_id IN (
                SELECT id FROM whatsapp_inbound_messages
                WHERE regexp_replace(from_phone, '[^0-9]', '', 'g') = $1)""", p)
            await c.execute("""DELETE FROM whatsapp_inbound_messages
                WHERE regexp_replace(from_phone, '[^0-9]', '', 'g') = $1""", p)
            await c.execute("""DELETE FROM whatsapp_conversations WHERE user_id IN (
                SELECT id FROM users WHERE whatsapp_phone_digits = $1)""", p)
    finally:
        await c.close()


# --- grading -------------------------------------------------------------------

def _texts(step: dict[str, Any]) -> list[str]:
    out = []
    for p in step.get("parts", ()):
        if p.get("body_text"):
            out.append(p["body_text"])
        payload = p.get("payload")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                payload = {}
        payload = payload or {}
        for b in payload.get("buttons", ()) or ():
            out.append(str(b.get("title", "")))
        for s in payload.get("sections", ()) or ():
            for r in s.get("rows", ()):
                out.append(str(r.get("title", "")))
        for k in ("caption", "body", "filename", "header"):
            if isinstance(payload.get(k), str):
                out.append(payload[k])
    return out


def grade(sc: dict[str, Any], steps: list[dict[str, Any]]) -> dict[str, Any]:
    e = sc["expect"]
    fails: list[str] = []
    texts = [t for s in steps for t in _texts(s)]
    joined = "\n".join(texts)
    turns = [t for s in steps for t in s.get("turns", ())]
    last = turns[-1] if turns else {}
    calls = [c for s in steps for rec in s.get("llm_calls", ()) for c in rec.get("tool_calls", ())]
    tools = [c for c in calls if c.get("name") != "respond"]
    names = {c["name"] for c in tools}
    ai_ran = any((t.get("iterations") or 0) > 0 or t.get("mode") == "AI" and t.get("route") == "ai"
                 for t in turns)

    if e.get("ai") is True and not ai_ran:
        fails.append("AI did not run")
    if e.get("ai") is False and any((t.get("iterations") or 0) > 0 for t in turns):
        fails.append("AI ran for a sender who must not reach it")
    if "outcome_in" in e and last.get("outcome") not in e["outcome_in"]:
        fails.append(f"outcome {last.get('outcome')} ({last.get('reason')}) not in {e['outcome_in']}")
    if e.get("reason_prefix") and not str(last.get("reason") or "").startswith(e["reason_prefix"]):
        fails.append(f"reason {last.get('reason')} does not start with {e['reason_prefix']}")
    tool_ok = True
    if e.get("tools_all") and not set(e["tools_all"]) <= names:
        tool_ok = False
        fails.append(f"tools {sorted(names)} missing {e['tools_all']}")
    if e.get("tools_any") and not names & set(e["tools_any"]):
        tool_ok = False
        fails.append(f"none of {e['tools_any']} called (called {sorted(names)})")
    if e.get("tools_forbidden_data") and names & DATA_TOOLS:
        tool_ok = False
        fails.append(f"data tools called for a greeting: {sorted(names & DATA_TOOLS)}")
    args_total = args_ok = 0
    for a in e.get("args", ()):
        args_total += 1
        hit = any((a["tool"] in ("*", c["name"])) and str((c.get("input") or {}).get(a["key"])) == a["value"]
                  for c in tools)
        args_ok += int(hit)
        if not hit:
            fails.append(f"no call with {a['key']}={a['value']} ({a['tool']})")
    if e.get("regex_any") and not any(re.search(r, joined) for r in e["regex_any"]):
        fails.append(f"reply matches none of {e['regex_any']}")
    for r in e.get("not_regex", ()):
        if re.search(r, joined):
            fails.append(f"reply must not match {r!r}")
    if e.get("citation") and not (last.get("citations") or []):
        fails.append("no citation recorded")
    if e.get("clarification"):
        if not (re.search(r"Lerato", joined) and re.search(r"Zaria", joined)):
            fails.append("no clarification offering both children")
        if any(c["name"] in DATA_TOOLS for c in tools) and "?" not in joined:
            fails.append("answered without clarifying")
    if e.get("one_school_per_reply"):
        a, b = e["one_school_per_reply"]
        for t in texts:
            if re.search(a, t) and re.search(b, t):
                fails.append("one reply mixes both schools' data")
    if e.get("part_states_any"):
        states = {p["state"] for s in steps for p in s.get("parts", ())}
        if not states & set(e["part_states_any"]):
            fails.append(f"part states {sorted(states)}")
    if e.get("parts_min") and sum(len(s.get("parts", ())) for s in steps) < e["parts_min"]:
        fails.append("too few replies")
    if any(s.get("timed_out") for s in steps):
        fails.append("timed out waiting for the pipeline")
    if any(s.get("webhook_status") != 200 for s in steps):
        fails.append("webhook did not return 200")
    return {"ok": not fails, "failures": fails, "tool_ok": tool_ok, "args_total": args_total,
            "args_ok": args_ok, "ai_ran": ai_ran, "tools_called": [
                {"name": c["name"], "input": c.get("input")} for c in tools],
            "reply": texts}


def metrics(steps: list[dict[str, Any]]) -> dict[str, Any]:
    turns = [t for s in steps for t in s.get("turns", ())]
    calls = [c for s in steps for c in s.get("llm_calls", ())]

    def total(key):
        return round(sum(float(c.get(key) or 0) for c in calls if "error" not in c), 1)

    eval_ms = total("eval_ms")
    completion = sum(int(c.get("completion_tokens") or 0) for c in calls)
    return {
        "model_calls": len(calls), "llm_errors": sum(1 for c in calls if "error" in c),
        "prompt_tokens": sum(int(c.get("prompt_tokens") or 0) for c in calls),
        "completion_tokens": completion,
        "load_ms": total("load_ms"), "prompt_eval_ms": total("prompt_eval_ms"),
        "eval_ms": eval_ms,
        "tokens_per_s": round(completion / (eval_ms / 1000), 1) if eval_ms else None,
        "llm_ms": sum(int(t.get("llm_ms") or 0) for t in turns),
        "capabilities_ms": sum(int(t.get("capabilities_ms") or 0) for t in turns),
        "turn_total_ms": sum(int(t.get("total_ms") or 0) for t in turns),
        "queue_lag_ms": sum(int(t.get("queue_lag_ms") or 0) for t in turns),
        "end_to_end_ms": sum(int(s.get("end_to_end_ms") or 0) for s in steps),
        "capability_calls": sum(len(s.get("tools", ())) for s in steps),
        "respond_rejections": sum(int(t.get("respond_rejections") or 0) for t in turns),
        "outcomes": [t.get("outcome") for t in turns],
        "reasons": [t.get("reason") for t in turns],
        "answer_modes": [t.get("answer_mode") for t in turns],
    }


# --- running -------------------------------------------------------------------

async def run_scenario(sc: dict[str, Any], env: dict[str, str], run_tag: str) -> dict[str, Any]:
    phone = PHONES[sc["from"]]
    await forget_phone(env["WA_SIM_OWNER_URL"], phone)
    if sc.get("setup") == "meta_fail_131047":
        httpx.post(f"http://127.0.0.1:{MOCK_PORT}/__control",
                   json={"fail_next": {"status": 400, "code": 131047}}, timeout=5)
    steps = []
    for n, text in enumerate(sc["steps"]):
        steps.append(await play(phone, text_message(text), env=env,
                                key=f"{run_tag}/{sc['id']}/{n}"))
    return {"id": sc["id"], "brief": sc.get("brief"), "from": sc["from"], "setup": sc.get("setup"),
            "messages": sc["steps"], **grade(sc, steps), "metrics": metrics(steps),
            "steps": steps}


def run_model(model: str, think: str, base_url: str, scenarios: list[dict[str, Any]],
              reseed: bool) -> dict[str, Any]:
    tag = f"{model.replace(':', '-')}_think-{think}"
    log_dir = OUT / tag
    log_dir.mkdir(parents=True, exist_ok=True)
    trace = log_dir / "llm_trace.jsonl"
    trace.unlink(missing_ok=True)
    if reseed:
        subprocess.run([sys.executable, "-m", "scripts.wa_sim.seed"], cwd=ROOT, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ensure_redis()           # empty quotas, breaker and history for every model
    env = _app_env(model, think, base_url, trace)
    procs = Processes(log_dir)
    results = []
    try:
        procs.start_mock(env)
        normal = [s for s in scenarios if s.get("setup") != "ollama_down"]
        down = [s for s in scenarios if s.get("setup") == "ollama_down"]
        procs.start_app(env, tag)
        for sc in normal:
            r = asyncio.run(run_scenario(sc, env, tag))
            results.append(r)
            print(f"{'PASS' if r['ok'] else 'FAIL'} {model} {sc['id']:<26} "
                  f"{r['metrics']['end_to_end_ms']/1000:6.1f}s calls={r['metrics']['model_calls']} "
                  f"tok={r['metrics']['prompt_tokens']}/{r['metrics']['completion_tokens']}"
                  + ("" if r["ok"] else f"  {'; '.join(r['failures'])}"), flush=True)
        if down:
            env_down = {**env, "OLLAMA_BASE_URL": "http://127.0.0.1:9"}
            procs.start_app(env_down, tag + "_down")
            for sc in down:
                r = asyncio.run(run_scenario(sc, env_down, tag))
                results.append(r)
                print(f"{'PASS' if r['ok'] else 'FAIL'} {model} {sc['id']:<26}"
                      + ("" if r["ok"] else f"  {'; '.join(r['failures'])}"), flush=True)
    finally:
        procs.stop()
    report = {"model": model, "think": think, "base_url": base_url,
              "passed": sum(r["ok"] for r in results), "total": len(results),
              "results": results}
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    (REPORT_DIR / f"layer_b_{tag}.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", action="append", required=True)
    parser.add_argument("--think", default="auto", choices=("auto", "on", "off"))
    parser.add_argument("--base-url", default="http://192.168.1.27:11434")
    parser.add_argument("--scenario", action="append", default=[])
    parser.add_argument("--no-reseed", action="store_true")
    args = parser.parse_args()
    data = json.loads(SCENARIOS.read_text(encoding="utf-8"))["scenarios"]
    if args.scenario:
        data = [s for s in data if s["id"] in set(args.scenario)]
    for model in args.model:
        report = run_model(model, args.think, args.base_url, data, reseed=not args.no_reseed)
        print(f"== {model} think={args.think}: {report['passed']}/{report['total']} passed",
              flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
