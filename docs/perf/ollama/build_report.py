"""Build the Ollama evaluation report (design §21.7) from measured results only.

    python docs/perf/ollama/build_report.py [--out docs/perf/ollama/REPORT.md]

Layer A (golden cases, English only): per case the parent's message, the
retrieval results the model was given (fixture knowledge hits), the tools the
model called, the final reply, pass/fail and timings. Anything without a
result file is listed as NOT RUN.
"""

from __future__ import annotations

import argparse
import json
import statistics
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
HERE = Path(__file__).resolve().parent
GOLDEN = ROOT / "tests" / "fixtures" / "wa_golden" / "en.json"

# The configuration the owner asked to focus on first, then the comparison.
LAYER_A = [
    ("qwen3:4b, thinking off", "layer_a_qwen3-4b_think-off.json"),
    ("qwen2.5:3b", "layer_a_qwen2.5-3b_think-auto.json"),
]
NOT_VALID = {
    "layer_a_qwen3-4b_think-auto.json": "first run hit nginx 504s (proxy idle cutoff); rerun in progress",
    "layer_a_qwen3-vl-4b_think-auto.json": "first run hit nginx 504s; dropped (owner: focus on the best model)",
}


def _quote(text: str) -> str:
    return "\n".join("> " + line if line else ">" for line in (text or "").splitlines()) or "> (empty)"


def _hits(case: dict, tool_results: dict) -> list[dict]:
    out = []
    for key in case.get("use") or ():
        tr = tool_results.get(key) or {}
        if tr.get("tool") == "search_school_knowledge":
            out.append({"key": key, "hits": tr.get("hits") or []})
    return out


def _calls(result: dict) -> str:
    calls = result.get("called_tools") or []
    if not calls:
        return "none"
    return ", ".join(f"`{c['name']}({json.dumps(c.get('input') or {}, ensure_ascii=False)})`"
                     for c in calls)


def _load(name: str) -> list[dict] | None:
    p = HERE / name
    if not p.exists():
        return None
    data = json.loads(p.read_text(encoding="utf-8"))
    return [r for r in data["results"] if r.get("language") == "en"]


def _summary(rows: list[dict]) -> dict:
    walls = [r["wall_s"] for r in rows if r.get("wall_s") is not None]
    reasons: dict[str, int] = {}
    for r in rows:
        if not r["ok"]:
            key = r.get("reason") or ("check failed" if not r.get("error") else "error")
            reasons[key] = reasons.get(key, 0) + 1
    tools_cases = [r for r in rows if r.get("expected_tools")]
    args_exp = sum(r.get("args_expected") or 0 for r in rows)
    return {
        "cases": len(rows),
        "passed": sum(1 for r in rows if r["ok"]),
        "tools_ok": sum(1 for r in tools_cases if r.get("tools_ok")),
        "tools_cases": len(tools_cases),
        "args_ok": sum(r.get("args_ok") or 0 for r in rows),
        "args_expected": args_exp,
        "unsupported": sum(len(r.get("unsupported") or ()) for r in rows),
        "median_s": statistics.median(walls) if walls else None,
        "p95_s": sorted(walls)[int(0.95 * (len(walls) - 1))] if walls else None,
        "within_30s": sum(1 for w in walls if w <= 30),
        "prompt_tokens": sum(r.get("prompt_tokens") or 0 for r in rows),
        "completion_tokens": sum(r.get("completion_tokens") or 0 for r in rows),
        "reasons": reasons,
    }


def build() -> str:
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    cases = {c["id"]: c for c in golden["cases"]}
    tool_results = golden["tool_results"]
    runs = [(label, name, _load(name)) for label, name in LAYER_A]

    out: list[str] = []
    out.append("# Local model (Ollama) evaluation: interim report\n")
    out.append("Development only (design §21). Synthetic data. English only. GPU: GTX 1660 Ti, 6 GB. "
               "Only measured results are shown; anything not measured says NOT RUN.\n")
    out.append("## Status\n")
    out.append("| Part | qwen3:4b, thinking off | qwen3:4b, thinking on | qwen2.5:3b |")
    out.append("|---|---|---|---|")
    out.append("| Layer A: golden cases (fixture data, real model) | DONE | NOT RUN yet (rerun after the 504 fix) | DONE (comparison) |")
    out.append("| Layer B: WhatsApp simulator (real pipeline) | RUNNING | NOT RUN yet | dropped (focus on best) |\n")
    for name, why in NOT_VALID.items():
        out.append(f"- `{name}`: not used, {why}.")
    out.append("")

    out.append("## Layer A summary (English golden cases)\n")
    out.append("| | " + " | ".join(label for label, _, _ in runs) + " |")
    out.append("|---|" + "---|" * len(runs))
    sums = [(_summary(rows) if rows else None) for _, _, rows in runs]

    def row(title, fn):
        out.append(f"| {title} | " + " | ".join(fn(s) if s else "NOT RUN" for s in sums) + " |")

    row("Cases passed", lambda s: f"**{s['passed']} / {s['cases']}**")
    row("Called the right tools", lambda s: f"{s['tools_ok']} / {s['tools_cases']}")
    row("Picked the right child / argument", lambda s: f"{s['args_ok']} / {s['args_expected']}")
    row("Unsupported claims let through", lambda s: str(s["unsupported"]))
    row("Median time per case", lambda s: f"{s['median_s']:.1f} s")
    row("95% of cases within", lambda s: f"{s['p95_s']:.1f} s")
    row("Cases within the real 30 s limit", lambda s: f"{s['within_30s']} / {s['cases']}")
    row("Tokens in / out (all cases)", lambda s: f"{s['prompt_tokens']:,} / {s['completion_tokens']:,}")
    row("Why cases failed", lambda s: "; ".join(f"{k}: {v}" for k, v in
                                                 sorted(s["reasons"].items(), key=lambda kv: -kv[1])))
    out.append("")
    out.append("*PROTOCOL_VIOLATION* = the model wrote its answer as plain text instead of calling "
               "the `respond` tool, so the safety checks could not run and the parent would get the "
               "menu instead. *check failed* = it answered, but the answer missed something the case "
               "requires (a figure, a citation, the right child). *RESPOND_REJECTED* = the safety "
               "check refused the model's reply (for example a figure no tool returned) and the "
               "parent would get the menu.\n")

    out.append("## Every case (WhatsApp message, retrieval results, model's final reply)\n")
    focus_label, _, focus_rows = runs[0]
    other_label, _, other_rows = runs[1]
    other = {r["id"]: r for r in other_rows or ()}
    for r in focus_rows or ():
        case = cases.get(r["id"], {})
        out.append(f"### {r['id']} ({case.get('category', '')})\n")
        out.append("**Parent's WhatsApp message**\n")
        out.append(_quote(case.get("message", "")) + "\n")
        hits = _hits(case, tool_results)
        if hits:
            out.append("**Retrieval results given to the model**\n")
            for h in hits:
                if not h["hits"]:
                    out.append(f"- `{h['key']}`: no matching passage")
                for hit in h["hits"]:
                    out.append(f"- {hit.get('title')} v{hit.get('version_no')}, "
                               f"*{hit.get('section_heading')}* (score {hit.get('score')}): "
                               f"\"{hit.get('excerpt')}\"")
            out.append("")
        for label, res in ((focus_label, r), (other_label, other.get(r["id"]))):
            if res is None:
                out.append(f"**{label}**: NOT RUN\n")
                continue
            verdict = "PASS" if res["ok"] else "FAIL"
            why = "" if res["ok"] else " — " + "; ".join(res.get("failures") or [res.get("error") or ""])
            out.append(f"**{label}: {verdict}**{why}  ")
            out.append(f"Tools called: {_calls(res)} · {res.get('wall_s') or 0:.1f} s · "
                       f"{res.get('llm_calls') or 0} model calls")
            texts = res.get("texts") or []
            out.append("Reply text produced (on a FAIL with fallback the parent gets the menu instead):\n")
            out.append(_quote("\n\n".join(texts)) if texts else "> (no reply text)")
            out.append("")
    return "\n".join(out) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(HERE / "REPORT-interim.md"))
    args = parser.parse_args()
    Path(args.out).write_text(build(), encoding="utf-8")
    print(args.out)


if __name__ == "__main__":
    main()
