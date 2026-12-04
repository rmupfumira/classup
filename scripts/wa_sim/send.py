"""Send one synthetic WhatsApp message through the real webhook and follow
it to the (mocked) Meta API (design §21.5).

    python -m scripts.wa_sim.send --from 27820000101 "how much do i owe"
    python -m scripts.wa_sim.send --from 27820000101 --button BTN_ID

Needs the app running with ``scripts/wa_sim/out/sim.env`` (``suite.py``
starts it; or start it yourself) and ``meta_mock.py``. Prints the lifecycle:
webhook → queue → turn (mode, route, outcome, model calls, tokens, timings,
capabilities) → outbound parts → what the mock Meta API received.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
import uuid
from typing import Any

import httpx

from scripts.wa_sim.common import (
    APP_PORT,
    OUT,
    UnsafeSimulation,
    button_message,
    check_database_url,
    check_environment,
    list_message,
    load_sim_env,
    sign,
    text_message,
    webhook_payload,
)

META_LOG = OUT / "meta.jsonl"
TERMINAL = {"DONE", "SKIPPED", "DEAD"}


def _meta_since(ts: float, to: str) -> list[dict]:
    if not META_LOG.exists():
        return []
    out = []
    for line in META_LOG.read_text(encoding="utf-8").splitlines():
        e = json.loads(line)
        if e["ts"] >= ts and (e.get("body") or {}).get("to") in (to, f"+{to}"):
            out.append(e)
    return out


def _trace_since(path: str | None, ts: float) -> list[dict]:
    if not path:
        return []
    try:
        lines = open(path, encoding="utf-8").read().splitlines()
    except OSError:
        return []
    return [r for r in (json.loads(x) for x in lines) if r.get("ts", 0) >= ts]


async def _db_state(owner_url: str, meta_id: str) -> dict[str, Any]:
    import asyncpg

    c = await asyncpg.connect(owner_url.replace("+asyncpg", ""))
    try:
        inbound = await c.fetchrow(
            "SELECT id, status, tenant_id, matched_user_id, attempts, last_error_class, "
            "created_at, processed_at FROM whatsapp_inbound_messages WHERE meta_message_id=$1",
            meta_id)
        if inbound is None:
            return {"inbound": None}
        turns = await c.fetch(
            "SELECT * FROM whatsapp_bot_turns WHERE inbound_message_id=$1 ORDER BY created_at",
            inbound["id"])
        parts = await c.fetch(
            "SELECT part_seq, kind, state, delivery_status, failure_reason, meta_message_id, "
            "body_text, payload, created_at, updated_at FROM whatsapp_outbound_messages "
            "WHERE inbound_message_id=$1 ORDER BY part_seq", inbound["id"])
        claim_ids = [t["claim_id"] for t in turns]
        tools = await c.fetch(
            "SELECT tool_name, outcome, duration_ms, error_class, source FROM ai_tool_calls "
            "WHERE claim_id = ANY($1::uuid[]) ORDER BY created_at", claim_ids) if claim_ids else []
    finally:
        await c.close()

    def row(r):
        return {k: (str(v) if isinstance(v, (uuid.UUID,)) else v) for k, v in dict(r).items()}

    return {"inbound": row(inbound), "turns": [row(t) for t in turns],
            "parts": [row(p) for p in parts], "tools": [row(t) for t in tools]}


async def play(from_phone: str, message: dict, *, env: dict[str, str], key: str,
               timeout_s: float = 240.0) -> dict[str, Any]:
    """Post one signed message and wait until its inbound row is final and
    every planned part has left the outbound queue. Returns the lifecycle."""
    meta_id = f"wamid.SIMIN-{uuid.uuid5(uuid.NAMESPACE_URL, key).hex}"
    ts = int(time.time())
    body = webhook_payload(from_phone, message, message_id=meta_id, ts=ts)
    started = time.time()
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.post(f"http://127.0.0.1:{APP_PORT}/api/v1/whatsapp/webhook",
                              content=body, headers={
                                  "Content-Type": "application/json",
                                  "X-Hub-Signature-256": sign(body, env["WHATSAPP_APP_SECRET"])})
    webhook_ms = int((time.time() - started) * 1000)
    state: dict[str, Any] = {}
    deadline = started + timeout_s
    while time.time() < deadline:
        await asyncio.sleep(0.5)
        state = await _db_state(env["WA_SIM_OWNER_URL"], meta_id)
        inbound = state.get("inbound")
        if inbound and inbound["status"] in TERMINAL:
            pending = [p for p in state["parts"] if p["state"] in ("PLANNED", "SENDING",
                                                                  "RETRY_WAIT")]
            if not pending:
                break
    finished = time.time()
    meta = _meta_since(started, from_phone)
    last_meta = max((e["ts"] for e in meta), default=None)
    return {
        "key": key, "from": from_phone, "message": message, "meta_message_id": meta_id,
        "webhook_status": r.status_code, "webhook_ms": webhook_ms,
        "end_to_end_ms": int(((last_meta or finished) - started) * 1000),
        "timed_out": finished >= deadline,
        **state,
        "meta_requests": meta,
        "llm_calls": _trace_since(env.get("OLLAMA_TRACE_FILE"), started),
    }


def render(result: dict[str, Any]) -> str:
    lines = [f"→ {result['from']}: {json.dumps(result['message'], ensure_ascii=False)}",
             f"  webhook {result['webhook_status']} in {result['webhook_ms']} ms"]
    inbound = result.get("inbound")
    if not inbound:
        lines.append("  (no inbound row: refused or ignored)")
    else:
        lines.append(f"  inbound {inbound['status']} attempts={inbound['attempts']} "
                     f"tenant={inbound['tenant_id']} user={inbound['matched_user_id']}")
    for t in result.get("turns", ()):
        lines.append(
            f"  turn mode={t['mode']} route={t['route']} outcome={t['outcome']} "
            f"reason={t['reason']} answer_mode={t['answer_mode']} model={t['model']}")
        lines.append(
            f"       model_calls={t['iterations']} tokens={t['input_tokens']}/{t['output_tokens']} "
            f"llm_ms={t['llm_ms']} capabilities_ms={t['capabilities_ms']} "
            f"total_ms={t['total_ms']} queue_lag_ms={t['queue_lag_ms']} "
            f"rejections={t['respond_rejections']} citations={len(t['citations'] or [])}")
    for c in result.get("llm_calls", ()):
        tools = ", ".join(f"{x['name']}({json.dumps(x['input'], ensure_ascii=False)})"
                          for x in c.get("tool_calls", ())) or c.get("error") or "text"
        lines.append(f"  llm#{c.get('call')} {c.get('prompt_tokens')}/{c.get('completion_tokens')} "
                     f"tok load={c.get('load_ms')} eval={c.get('eval_ms')} ms → {tools}")
    for t in result.get("tools", ()):
        lines.append(f"  capability {t['tool_name']} {t['outcome']} {t['duration_ms']} ms")
    for p in result.get("parts", ()):
        text = (p["body_text"] or "").replace("\n", " ⏎ ")
        lines.append(f"  part {p['part_seq']} {p['kind']} {p['state']}: {text[:200]}")
    lines.append(f"  mock Meta received {len(result['meta_requests'])} request(s); "
                 f"end-to-end {result['end_to_end_ms']} ms"
                 + (" (TIMED OUT)" if result["timed_out"] else ""))
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--from", dest="from_phone", required=True, help="digits, e.g. 27820000101")
    parser.add_argument("text", nargs="?")
    parser.add_argument("--button")
    parser.add_argument("--list-row")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    env = load_sim_env()
    check_environment(env)
    check_database_url(env["WA_SIM_OWNER_URL"])
    if args.button:
        message = button_message(args.button)
    elif args.list_row:
        message = list_message(args.list_row)
    elif args.text:
        message = text_message(args.text)
    else:
        raise UnsafeSimulation("give a text, --button or --list-row")
    result = asyncio.run(play(args.from_phone, message, env=env, key=f"cli/{uuid.uuid4()}"))
    print(json.dumps(result, default=str, indent=2) if args.json else render(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
