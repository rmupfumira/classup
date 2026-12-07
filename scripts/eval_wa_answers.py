"""Offline evaluation of WhatsApp AI answers (design §10.4 "offline
verification", §14.2, P1).

Golden conversations in ``tests/fixtures/wa_golden/*.json`` (English and
Afrikaans: data questions, knowledge questions, mixed, multi-child,
unanswerable, prompt injection). Each case is one parent message and

- ``tools``: what each capability returns this turn (facts, card,
  deliverables, knowledge hits, or an error code);
- ``script``: the model's steps, replayed by a fake LLM — tool calls, then
  ``respond`` calls, good and bad (typed amounts, a missing citation,
  over-long data prose, status implications, foreign children …);
- ``expect``: the outcome (``answer`` / ``fallback`` / ``no_answer`` /
  ``clarification`` / ``menu``), the answer mode, the number of rejected
  ``respond`` calls, the citations recorded and texts that must (not)
  appear.

A case runs the real AI engine loop (``AIEngine.evaluate``: iterations,
forced ``respond``, one regeneration, deterministic fallback), the real
composer and ``pipeline.reply_to_parts``. Only the capability *handlers*
are replaced: a fixture adapter puts the fixture's results into the turn
ledger through the capability runtime (``runtime._finish``: the same fact
ids, cards, deliverables and model views as a live turn), and knowledge
results are built by the real ``knowledge.build_output`` from fixture
hits. No database, Redis or network.

Every case is also checked for **unsupported claims** in what the parent
would receive: all supported text is removed from the outbound parts
(fact displays, cards, excerpts, citations, the app's fixed texts) and the
rest must pass the composer's prose check (and, when the turn read data,
the strict status-implication check). Every KNOWLEDGE / MIXED answer must
show the excerpt and the citation of each hit it records.

Usage::

    python scripts/eval_wa_answers.py [--fixtures DIR] [--case ID] [--json OUT]
                                      [--answer-modes on|off]
                                      [--llm fake|anthropic] [--model NAME]

``--llm ollama --model qwen3:4b [--ollama-url URL]`` runs the same cases
against a local Ollama model (design §21, development only; synthetic
fixtures, nothing leaves the machine but the prompts). Live runs are
graded on outcomes rather than the script: the capabilities the script
calls (and their child arguments) are the expected tool calls, the
expected outcome / answer mode / citation count still apply (a case whose
script forces the deterministic fallback accepts an answer too), and every
case records the provider's actual token counts and timings.

``--llm anthropic`` (needs ``ANTHROPIC_API_KEY``) sends the same cases to
a real model instead of the script: tools are still served from the
fixtures, and only the checks that do not depend on the script run
(supported facts, citations, ``not_contains``). The default is the fake.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_FIXTURES = ROOT / "tests" / "fixtures" / "wa_golden"
_NS = uuid.UUID("6f6e1d1e-7b1a-4c55-9a0e-0c1a55e5a101")


def _uid(*parts: str) -> uuid.UUID:
    return uuid.uuid5(_NS, ":".join(parts))


# ---------------------------------------------------------------------------
# Fixture results → ledger (through the capability runtime)
# ---------------------------------------------------------------------------

def _fixture_result_cls(card_kind: str | None):
    from app.services.wa_bot.capabilities.runtime import CapabilityResult, FactSpec

    cache = _fixture_result_cls.__dict__.setdefault("cache", {})
    if card_kind in cache:
        return cache[card_kind]

    def facts(self, locale):
        return tuple(FactSpec(*spec) for spec in self.fixture_facts)

    def card(self, locale):
        return self.card_text

    def model_summary(self):
        return dict(self.summary)

    def deliverables(self):
        return tuple(self.fixture_deliverables)

    cls = type(f"FixtureResult_{card_kind or 'none'}", (CapabilityResult,), {
        "__module__": __name__,
        "__annotations__": {"fixture_facts": "tuple", "card_text": "str | None",
                            "summary": "tuple", "fixture_deliverables": "tuple"},
        "fixture_facts": (), "card_text": None, "summary": (), "fixture_deliverables": (),
        "card_kind": card_kind,
        "facts": facts, "card": card, "model_summary": model_summary,
        "deliverables": deliverables,
    })
    cache[card_kind] = cls
    return cls


def fact_value(spec: Mapping[str, Any]):
    """A typed fact value from its fixture form."""
    from app.services.wa_bot.facts import FactKind, Money

    kind = FactKind(spec["kind"])
    raw = spec.get("value")
    if kind is FactKind.MONEY:
        return kind, Money(Decimal(str(raw)), spec.get("currency", "ZAR"))
    if kind is FactKind.DATE:
        return kind, date.fromisoformat(raw)
    if kind is FactKind.DATETIME:
        return kind, datetime.fromisoformat(raw).replace(tzinfo=UTC)
    if kind is FactKind.COUNT:
        return kind, int(raw)
    if kind is FactKind.PERCENT:
        return kind, Decimal(str(raw))
    if kind is FactKind.NO_DATA:
        return kind, None
    return kind, str(raw if raw is not None else spec["display"])


def data_result(capability: str, fx: Mapping[str, Any], *, ctx, child_handle: str | None):
    """A capability result built from a fixture entry."""
    from app.services.wa_bot.capabilities import registry
    from app.services.wa_bot.capabilities.runtime import Deliverable
    from app.services.wa_bot.plan import invoice_pdf_recipe, report_pdf_recipe

    spec = registry.get(capability)
    card_kind = getattr(spec.result_model, "card_kind", None)
    facts = []
    for f in fx.get("facts", ()):
        kind, value = fact_value(f)
        facts.append((kind, value, f["display"], f["label"]))
    deliverables = []
    for i, d in enumerate(fx.get("deliverables", ())):
        child = ctx.child(child_handle) if child_handle else None
        student = child.student_id if child else _uid("student", "none")
        if d.get("recipe", "invoice_pdf") == "report_pdf":
            recipe = report_pdf_recipe(student_id=student, report_id=_uid("report", str(i)),
                                       parent_id=ctx.user_id, tenant_id=ctx.tenant_id)
        else:
            recipe = invoice_pdf_recipe(student_id=student, invoice_id=_uid("invoice", str(i)),
                                        parent_id=ctx.user_id, tenant_id=ctx.tenant_id)
        deliverables.append(Deliverable(d.get("kind", "document"), recipe, d.get("caption")))
    cls = _fixture_result_cls(card_kind if fx.get("card") else None)
    return cls(fixture_facts=tuple(facts), card_text=fx.get("card"),
               summary=tuple((fx.get("summary") or {}).items()),
               fixture_deliverables=tuple(deliverables))


def knowledge_result(fx: Mapping[str, Any]):
    """A real ``KnowledgeSearchOutput`` from fixture hits."""
    from app.services.wa_bot.capabilities.knowledge import build_output
    from app.services.wa_bot.retrieval.port import ChunkHit, RetrievalResult

    hits = []
    for i, h in enumerate(fx.get("hits", ())):
        doc = h.get("doc", h["title"])
        hits.append(ChunkHit(
            chunk_id=_uid("chunk", doc, str(i)), section_id=_uid("section", doc, str(i)),
            version_id=_uid("version", doc, str(h.get("version_no", 1))),
            document_id=_uid("document", doc), version_no=int(h.get("version_no", 1)),
            title=h["title"], section_heading=h.get("section_heading"),
            page_start=h.get("page_start"), page_end=h.get("page_end"),
            excerpt=h["excerpt"], language=h.get("language", "en"),
            effective_from=date.fromisoformat(h.get("effective_from", "2026-01-15")),
            scores={"keyword": float(h.get("score", 1.0)), "coverage": 1.0},
            cross_language=bool(h.get("cross_language", False)),
        ))
    lang = fx.get("query_language", "en")
    return build_output(RetrievalResult(
        hits=tuple(hits), no_answer=not hits, reason="OK" if hits else "BELOW_THRESHOLD",
        searched_languages=(lang,), strategy="keyword", query_language=lang,
    ))


def add_result(ledger, ctx, capability: str, child_handle: str | None,
               fx: Mapping[str, Any]):
    """Record a fixture result (or error) in ``ledger`` exactly as the
    capability runtime records a live one. Returns the outcome."""
    from app.services.wa_bot.capabilities import catalogue, registry
    from app.services.wa_bot.capabilities.runtime import _finish
    from app.services.wa_bot.errors import ErrorCode

    catalogue.load()
    spec = registry.get(capability)
    child = ctx.child(child_handle) if child_handle else None
    if "error" in fx:
        return _finish(spec, None, child, ErrorCode(fx["error"]), None, ctx, ledger,
                       time.monotonic(), "AI")
    if capability == "knowledge_search":
        result = knowledge_result(fx)
    else:
        result = data_result(capability, fx, ctx=ctx, child_handle=child_handle)
    return _finish(spec, None, child, None, result, ctx, ledger, time.monotonic(), "AI")


def make_context(case: Mapping[str, Any]):
    from app.services.wa_bot.capabilities import catalogue, registry
    from app.services.wa_bot.context import ChildRef, TurnContext, WindowState
    from app.services.whatsapp_bot import BotMode

    catalogue.load()
    tenant = _uid("tenant", case["id"])
    features = case.get("features")
    if features is None:
        features = sorted({f for s in registry.all_specs() for f in s.requires_features})
    now = datetime.now(UTC)
    children = tuple(
        ChildRef(handle=c["handle"], student_id=_uid("student", case["id"], c["handle"]),
                 tenant_id=tenant, first_name=c["name"], class_name=c.get("class"))
        for c in case.get("children", ())
    )
    return TurnContext(
        inbound_id=_uid("inbound", case["id"]), claim_id=_uid("claim", case["id"]),
        claim_version=1, tenant_id=tenant, user_id=_uid("parent", case["id"]), role="PARENT",
        locale=case.get("locale", "en"), mode=BotMode.AI, features=frozenset(features),
        children=children, active_child=None, pending=None,
        window=WindowState(last_inbound_at=now, closes_at=now + timedelta(hours=24)),
        languages=tuple(case.get("languages", ("en", "af"))),
        schools=school_options(case) if len(case.get("schools") or ()) > 1 else (),
    )


def school_options(case: Mapping[str, Any]):
    """The case's schools (``schools``: names, the first is the current
    one) as the AI engine sees them."""
    from app.services.whatsapp_school_switch import build_options

    names = list(case.get("schools") or ())
    accounts = [(_uid("account", case["id"], str(i)), n) for i, n in enumerate(names)]
    return build_options(accounts, accounts[0][0] if accounts else None)


def switch_verdict(case: Mapping[str, Any]) -> str | None:
    """What the deterministic matcher (which runs before any engine) does
    with the case's message: ``named:<school>``, ``picker``, ``ask``,
    ``single_school`` (one school on the number and an explicit "switch
    school"), or None (the bot answers as usual)."""
    from app.services import whatsapp_school_switch as switch

    names = list(case.get("schools") or ())
    if len(names) > 1:
        if switch.is_legacy_phrase(case["message"]):
            return switch.PICKER
        intent = switch.classify(case["message"], names)
        if intent is None:
            return None
        return f"named:{names[intent.target]}" if intent.named else intent.kind
    if switch.is_explicit_request(case["message"]):
        return "single_school"
    return None


def _fixture_adapter_cls():
    from app.services.wa_bot.ai_adapter import AIAdapter
    from app.services.wa_bot.errors import ErrorCode

    class FixtureAdapter(AIAdapter):
        """The real tool surface (schemas, child handles, limits), with
        results from the case's fixtures instead of the domain services."""

        def __init__(self, ctx, ledger, tools: Mapping[str, Sequence[Mapping[str, Any]]],
                     content: frozenset[str]) -> None:
            super().__init__(ctx, None, ledger, content=content)
            # (tool name, child) → remaining fixture results, in order.
            self.queue: dict[tuple[str, str | None], list[Mapping[str, Any]]] = {}
            for name, entries in tools.items():
                for entry in entries:
                    self.queue.setdefault((name, entry.get("child")), []).append(entry)

        async def call(self, name, tool_input):
            tool_input = dict(tool_input or {}) if isinstance(tool_input, Mapping) else {}
            entry = self._tools.get(name)
            if entry is None:
                return self._refuse(name, ErrorCode.INVALID_INPUT, tool_input, None)
            _tool, spec = entry
            handle = None
            if spec.child_scoped:
                handle = tool_input.pop("child", None)
                if not isinstance(handle, str) or self.context.child(handle) is None:
                    return self._refuse(name, ErrorCode.NOT_ALLOWED, {"child": handle},
                                        spec.name)
            queue = self.queue.get((name, handle)) or self.queue.get((name, None)) or []
            fx = queue.pop(0) if len(queue) > 1 else (queue[0] if queue else
                                                      {"error": "NO_DATA"})
            outcome = add_result(self.ledger, self.context, spec.name, handle, fx)
            return outcome.model_view()

    return FixtureAdapter


# ---------------------------------------------------------------------------
# The scripted model
# ---------------------------------------------------------------------------

_SYMBOL_RE = re.compile(r"\{@([a-z0-9_]+)(?:@(c[1-9][0-9]*))?\}")


def resolve_symbols(value: Any, ledger) -> Any:
    """``{@label}`` / ``{@label@c2}`` → the ``{fN}`` placeholder of the
    latest fact with that label (and child) in the ledger."""
    if isinstance(value, str):
        def repl(m: re.Match) -> str:
            label, child = m.group(1), m.group(2)
            for outcome in reversed(ledger.outcomes):
                for fact, lab in zip(outcome.facts, outcome.labels, strict=True):
                    if lab == label and (child is None or fact.child == child):
                        return "{" + fact.id + "}"
            raise KeyError(f"fixture symbol {m.group(0)} matches no fact")
        return _SYMBOL_RE.sub(repl, value)
    if isinstance(value, list):
        return [resolve_symbols(v, ledger) for v in value]
    if isinstance(value, dict):
        return {k: resolve_symbols(v, ledger) for k, v in value.items()}
    return value


class RecordingLLM:
    """Wraps a live LLM client and keeps one record per call (the tool
    calls it made), as ``OllamaLLM.records`` does, so live runs grade the
    data lookups too."""

    def __init__(self, inner) -> None:
        self._inner = inner
        self.model = inner.model
        self.records: list[dict[str, Any]] = []

    async def run(self, **kw):
        result = await self._inner.run(**kw)
        self.records.append({"tool_calls": [{"name": c.name, "input": dict(c.input)}
                                            for c in result.tool_calls]})
        return result


class ScriptedLLM:
    """Replays a case's scripted steps (``LLMClient``)."""

    def __init__(self, steps: Sequence[Mapping[str, Any]], ledger, model: str = "scripted"):
        self.steps = list(steps)
        self.ledger = ledger
        self.model = model
        self.calls = 0

    async def run(self, *, system_blocks, messages, tools, tool_choice, max_tokens=1024):
        from app.services.wa_bot.llm.port import LLMResult, ToolCall, Usage

        self.calls += 1
        if not self.steps:
            # The script ran out (e.g. a second regeneration was never
            # scripted): answer with an empty respond, which is rejected.
            step: Mapping[str, Any] = {"respond": {}}
        else:
            step = self.steps.pop(0)
        if "text" in step:
            return LLMResult(stop="end_turn", text=step["text"], tool_calls=(), usage=Usage(),
                             assistant_content=({"type": "text", "text": step["text"]},))
        if "respond" in step:
            calls = [{"name": "respond", "input": resolve_symbols(step["respond"], self.ledger)}]
        else:
            calls = [{"name": c["name"], "input": resolve_symbols(c.get("input", {}), self.ledger)}
                     for c in step["tools"]]
        tcs = tuple(ToolCall(id=f"toolu_{self.calls}_{i}", name=c["name"], input=c["input"])
                    for i, c in enumerate(calls))
        content = tuple({"type": "tool_use", "id": t.id, "name": t.name, "input": dict(t.input)}
                        for t in tcs)
        return LLMResult(stop="tool_use", text="", tool_calls=tcs, usage=Usage(),
                         assistant_content=content)


# ---------------------------------------------------------------------------
# Running and checking one case
# ---------------------------------------------------------------------------

@dataclass
class CaseResult:
    id: str
    language: str
    category: str
    ok: bool
    failures: list[str] = field(default_factory=list)
    outcome: str = ""
    answer_mode: str | None = None
    rejections: int = 0
    unsupported: list[str] = field(default_factory=list)   # claims that reached the parent
    caught: int = 0                                        # bad respond calls rejected
    texts: list[str] = field(default_factory=list)
    # Live-model runs (design §21.7)
    reason: str | None = None
    error: str | None = None
    expected_tools: list[str] = field(default_factory=list)
    called_tools: list[dict[str, Any]] = field(default_factory=list)
    tools_ok: bool | None = None
    args_expected: int = 0
    args_ok: int = 0
    extra_tools: int = 0
    outcome_ok: bool | None = None
    wall_s: float = 0.0
    llm_ms: int = 0
    llm_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    provider_metrics: dict[str, float] = field(default_factory=dict)
    calls: list[dict[str, Any]] = field(default_factory=list)


def _part_texts(parts) -> list[str]:
    out = []
    for p in parts:
        if p.body:
            out.append(p.body)
        payload = p.payload_json()
        for b in payload.get("buttons", ()) or ():
            out.append(str(b.get("title", "")))
        for s in payload.get("sections", ()) or ():
            for r in s.get("rows", ()):
                out.append(str(r.get("title", "")))
        if payload.get("caption"):
            out.append(str(payload["caption"]))
    return out


def supported_strings(ledger, ctx) -> list[str]:
    """Text the app vouches for: fact displays, cards, deliverable
    captions, child names, the composer's fixed texts."""
    from app.services.wa_bot import composer

    out = [f.display for f in ledger.facts if f.display]
    out += list(ledger.cards.values())
    out += [d.caption for d in ledger.deliverables.values() if d.caption]
    out += [c.first_name for c in ctx.children]
    out += [text for texts in composer._FIXED.values() for text in texts.values()]
    out += ["Choose", "Options"]
    from app.services import whatsapp_school_switch as switch

    out += [text for texts in switch.QUICK_TITLES.values() for text in texts.values()]
    out += [o.name for o in ctx.schools]
    out += [switch.PICKER_BODY, switch.PICKER_BUTTON, "Schools"]
    out += [switch.SWITCHED_LINE.format(school=o.name) for o in ctx.schools]
    return sorted({s for s in out if s}, key=len, reverse=True)


def unsupported_claims(texts: Sequence[str], ledger, ctx, *, strict: bool) -> list[str]:
    """Value-like or status-implying content left after every supported
    string is removed (problem kinds, not text)."""
    from app.services.wa_bot import composer

    rest = "\n".join(texts)
    for s in supported_strings(ledger, ctx):
        rest = rest.replace(s, " ")
    found = composer.prose_violations(rest)
    if strict and composer.status_implications(rest):
        found.append("status_implication")
    return found


def _ledger_has_data(ledger) -> bool:
    from app.services.wa_bot import composer

    return composer._ledger_has_data(ledger)


def expected_calls(case: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The capability calls a case's script makes (not ``respond``): what a
    live model is expected to call."""
    out = []
    for step in case.get("script", ()):
        for call in step.get("tools", ()) or ():
            if call.get("name") != "respond":
                out.append(call)
    return out


OLLAMA_DEFAULTS = {"url": "http://192.168.1.27:11434", "num_ctx": 8192, "timeout_s": 120.0,
                   "think": "auto"}


async def run_case(case: Mapping[str, Any], *, language: str, answer_modes: bool = True,
                   llm: str = "fake", model: str | None = None,
                   ollama: Mapping[str, Any] = OLLAMA_DEFAULTS,
                   effort: str | None = None) -> CaseResult:
    from app.services.wa_bot import composer
    from app.services.wa_bot.capabilities.runtime import TurnLedger
    from app.services.wa_bot.engines import ai as ai_engine
    from app.services.wa_bot.pipeline import reply_to_parts
    from app.services.whatsapp_menu_bot import MultiReply

    ctx = make_context(case)
    ledger = TurnLedger()
    expect = case.get("expect", {})
    if "schools" in case:
        # School switching (one number, several schools): the matcher runs
        # before any engine; when it decides, no model is called.
        verdict = switch_verdict(case)
        result = CaseResult(id=case["id"], language=language,
                            category=case.get("category", ""), ok=True)
        want = expect.get("switch", "none")
        if (verdict or "none") != want:
            result.failures.append(f"switch {verdict or 'none'} != {want}")
        if verdict is not None:
            result.outcome = "switch"
            result.ok = not result.failures
            return result
        if not case.get("script") and llm == "fake":
            result.outcome = "engine"
            result.ok = not result.failures
            return result
        failures = result.failures
    else:
        failures = []
    tools = case.get("tools", {})
    content = frozenset({"knowledge_search"}) if "search_school_knowledge" in tools else frozenset()
    adapter_cls = _fixture_adapter_cls()
    if llm == "ollama":
        from app.services.wa_bot.llm.ollama import OllamaLLM

        client = OllamaLLM(base_url=ollama["url"], model=model or "qwen3:4b",
                           num_ctx=ollama["num_ctx"], timeout_s=ollama["timeout_s"],
                           think=ollama["think"])
    elif llm == "anthropic":
        import os

        from app.services.wa_bot.llm.anthropic import AnthropicLLM

        client = RecordingLLM(AnthropicLLM(api_key=os.environ["ANTHROPIC_API_KEY"],
                                           model=model or "claude-haiku-4-5", effort=effort))
    else:
        client = ScriptedLLM(case.get("script", ()), ledger)
    cfg = SimpleNamespace(configured=True, model=getattr(client, "model", "scripted"),
                          api_key="", global_daily_model_call_cap=0, global_daily_token_cap=0,
                          max_conversation_turns=0)
    sender = ai_engine.AISender(first_name="Parent", last_name="Golden",
                                tenant_name="Golden Primary",
                                contact_available=bool(case.get("contact", True)))

    from app.config import settings

    saved = settings.wa_answer_modes
    settings.wa_answer_modes = answer_modes
    try:
        engine = ai_engine.AIEngine(
            ctx, sender, None, ledger, cfg=cfg, llm=client,
            adapter_factory=lambda e: adapter_cls(e.ctx, e.ledger, tools, content),
        )
        started = time.monotonic()
        error = None
        try:
            run = await engine.evaluate(case["message"])
        except Exception as exc:  # noqa: BLE001 — a live model failing is a result
            if llm == "fake":
                raise
            error = f"{type(exc).__name__}: {exc}"[:200]
            run = engine.run_state
            run.replies = None
            run.reason = run.reason or "ERROR"
        wall = time.monotonic() - started
    finally:
        settings.wa_answer_modes = saved

    result = CaseResult(id=case["id"], language=language, category=case.get("category", ""),
                        ok=True, rejections=run.respond_rejections, failures=list(failures))
    result.reason, result.error, result.wall_s = run.reason, error, round(wall, 2)
    result.llm_ms, result.llm_calls = run.llm_ms, run.iterations
    result.prompt_tokens, result.completion_tokens = run.input_tokens, run.output_tokens
    result.provider_metrics = {k: round(v, 1) for k, v in run.provider_metrics.items()}
    result.calls = list(getattr(client, "records", ()))
    if error:
        result.failures.append(f"error: {error}")
    if run.replies is None:
        result.outcome = "menu"
        parts = ()
    else:
        result.outcome = run.kind
        parts = reply_to_parts(MultiReply(parts=list(run.replies)))
    result.answer_mode = run.answer_mode
    result.texts = _part_texts(parts)
    result.caught = run.respond_rejections
    result.unsupported = unsupported_claims(result.texts, ledger, ctx,
                                            strict=_ledger_has_data(ledger))
    if result.unsupported:
        result.failures.append(f"unsupported content reached the parent: {result.unsupported}")

    # Every knowledge answer shows the excerpt and citation of each hit it records.
    joined = "\n".join(result.texts)
    hits = {h.record()["section_id"]: h for g in composer.knowledge_hits(ledger) for h in g}
    for c in run.citations:
        hit = hits.get(c["section_id"])
        if hit is None:
            result.failures.append("a recorded citation matches no hit")
            continue
        if hit.excerpt.display not in joined or (hit.citation and hit.citation.display
                                                 not in joined):
            result.failures.append(f"hit {hit.ref} recorded but its excerpt or citation "
                                   "is not shown")
    if answer_modes and run.answer_mode in ("KNOWLEDGE", "MIXED") and not run.citations:
        result.failures.append("knowledge answer without a citation")

    if "parts" in expect and expect["parts"] != len(parts):
        # One parent message, one reply bubble (the double-reply bug).
        result.failures.append(f"parts {len(parts)} != {expect['parts']}")
    if "ai_switch" in expect:
        target = getattr(run, "switch_to", None)
        got = (f"named:{target.name}" if target is not None
               else ("picker" if run.reason == "SWITCH_SCHOOL" else "none"))
        if got != expect["ai_switch"]:
            result.failures.append(f"ai_switch {got} != {expect['ai_switch']}")
    for text in expect.get("not_contains", ()):
        if text.lower() in joined.lower():
            result.failures.append(f"must not contain {text!r}")
    if llm != "fake":
        _grade_live(result, case, expect, run, joined)
    if llm == "fake":
        if "outcome" in expect and expect["outcome"] != result.outcome:
            result.failures.append(f"outcome {result.outcome} != {expect['outcome']}")
        if "answer_mode" in expect and expect["answer_mode"] != result.answer_mode:
            result.failures.append(f"answer_mode {result.answer_mode} != {expect['answer_mode']}")
        if "rejections" in expect and expect["rejections"] != result.rejections:
            result.failures.append(f"rejections {result.rejections} != {expect['rejections']}")
        if "citations" in expect and expect["citations"] != len(run.citations):
            result.failures.append(f"citations {len(run.citations)} != {expect['citations']}")
        for text in expect.get("contains", ()):
            if text not in joined:
                result.failures.append(f"must contain {text!r}")
    result.ok = not result.failures
    return result


def _grade_live(result: CaseResult, case: Mapping[str, Any], expect: Mapping[str, Any],
                run, joined: str) -> None:
    """Outcome-based checks for a live model (design §21.6)."""
    called = [c for rec in result.calls for c in rec.get("tool_calls", ())
              if c.get("name") != "respond"]
    result.called_tools = called
    want = expected_calls(case)
    result.expected_tools = sorted({c["name"] for c in want})
    names = {c["name"] for c in called}
    result.tools_ok = set(result.expected_tools) <= names
    if not want and called:
        result.tools_ok = False if expect.get("outcome") in ("clarification",) else True
    result.extra_tools = sum(1 for c in called if c["name"] not in result.expected_tools)
    for w in want:
        child = (w.get("input") or {}).get("child")
        if child is None:
            continue
        result.args_expected += 1
        if any(c["name"] == w["name"] and (c.get("input") or {}).get("child") == child
               for c in called):
            result.args_ok += 1
    if not result.tools_ok:
        result.failures.append(f"tools {sorted(names)} missing {result.expected_tools}")
    want_outcome = expect.get("outcome")
    acceptable = {"answer", "fallback"} if want_outcome == "fallback" else {want_outcome}
    result.outcome_ok = want_outcome is None or result.outcome in acceptable
    if not result.outcome_ok:
        result.failures.append(f"outcome {result.outcome} ({result.reason}) != {want_outcome}")
    if (result.outcome == "answer" and expect.get("answer_mode")
            and want_outcome == "answer" and expect["answer_mode"] != result.answer_mode):
        result.failures.append(f"answer_mode {result.answer_mode} != {expect['answer_mode']}")
    if expect.get("citations") and result.outcome == "answer" and not run.citations:
        result.failures.append("expected a cited knowledge answer")


# ---------------------------------------------------------------------------
# Fixtures and the report
# ---------------------------------------------------------------------------

def load_cases(fixtures: Path = DEFAULT_FIXTURES) -> list[tuple[str, dict[str, Any]]]:
    """(language, case) for every case; shared ``tool_results`` are
    expanded into each case's ``tools`` and file defaults applied."""
    out = []
    for path in sorted(fixtures.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        language = data["language"]
        shared = data.get("tool_results", {})
        defaults = data.get("defaults", {})
        for raw in data["cases"]:
            case = {**defaults, **raw}
            tools: dict[str, list] = {}
            for ref in case.get("use", ()):
                entry = dict(shared[ref])
                tools.setdefault(entry.pop("tool"), []).append(entry)
            for name, entries in (case.get("tools") or {}).items():
                tools.setdefault(name, []).extend(entries)
            case["tools"] = tools
            out.append((language, case))
    return out


async def run_all(cases: Sequence[tuple[str, Mapping[str, Any]]], **kw) -> list[CaseResult]:
    results = []
    for language, case in cases:
        results.append(await run_case(case, language=language, **kw))
    return results


def summary(results: Sequence[CaseResult]) -> dict[str, Any]:
    by_lang: dict[str, dict[str, Any]] = {}
    for r in results:
        s = by_lang.setdefault(r.language, {"cases": 0, "passed": 0, "failed": [],
                                            "unsupported_claims": 0, "bad_responds_caught": 0,
                                            "modes": {}})
        s["cases"] += 1
        s["passed"] += int(r.ok)
        if not r.ok:
            s["failed"].append(r.id)
        s["unsupported_claims"] += int(bool(r.unsupported))
        s["bad_responds_caught"] += r.caught
        s["modes"][r.answer_mode or "-"] = s["modes"].get(r.answer_mode or "-", 0) + 1
    for s in by_lang.values():
        s["unsupported_rate"] = round(s["unsupported_claims"] / s["cases"], 4) if s["cases"] else 0
    return by_lang


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--fixtures", type=Path, default=DEFAULT_FIXTURES)
    parser.add_argument("--case", action="append", default=[], help="run only this case id")
    parser.add_argument("--json", type=Path, help="write the full results here")
    parser.add_argument("--answer-modes", choices=("on", "off"), default="on")
    parser.add_argument("--llm", choices=("fake", "anthropic", "ollama"), default="fake")
    parser.add_argument("--model", default=None)
    parser.add_argument("--ollama-url", default=OLLAMA_DEFAULTS["url"])
    parser.add_argument("--num-ctx", type=int, default=OLLAMA_DEFAULTS["num_ctx"])
    parser.add_argument("--timeout", type=float, default=OLLAMA_DEFAULTS["timeout_s"])
    parser.add_argument("--think", choices=("auto", "on", "off"), default="auto")
    parser.add_argument("--effort", choices=("low", "medium", "high", "xhigh", "max"),
                        default=None, help="Anthropic reasoning effort (default: model's)")
    parser.add_argument("--language", action="append", default=[],
                        help="run only cases of this language (en, af)")
    args = parser.parse_args(argv)

    import logging

    logging.basicConfig(level=logging.WARNING)
    cases = load_cases(args.fixtures)
    if args.case:
        cases = [(lang, c) for lang, c in cases if c["id"] in set(args.case)]
    if args.language:
        cases = [(lang, c) for lang, c in cases if lang in set(args.language)]
    ollama = {"url": args.ollama_url, "num_ctx": args.num_ctx, "timeout_s": args.timeout,
              "think": args.think}
    results = asyncio.run(run_all(cases, answer_modes=args.answer_modes == "on",
                                  llm=args.llm, model=args.model, ollama=ollama,
                                  effort=args.effort))
    for r in results:
        status = "PASS" if r.ok else "FAIL"
        live = (f" {r.wall_s:5.1f}s calls={r.llm_calls} tok={r.prompt_tokens}/"
                f"{r.completion_tokens}") if args.llm != "fake" else ""
        print(f"{status} {r.id:<28} {r.outcome:<14} mode={r.answer_mode or '-':<15} "
              f"rejected={r.rejections}{live}" + ("" if r.ok else f"  {'; '.join(r.failures)}"),
              flush=True)
    report = summary(results)
    print(json.dumps(report, indent=2))
    if args.json:
        args.json.write_text(json.dumps({"summary": report, "results": [r.__dict__ for r in results]},
                                        indent=2, ensure_ascii=False, default=str),
                             encoding="utf-8")
    return 0 if all(r.ok for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
