"""Evaluate knowledge search configurations (design §9.5, §14.3; K1 chunks).

Seeds two throw-away schools (South Africa, so both languages are allowed)
with the documents in ``tests/fixtures/knowledge_eval.json`` (one
published authored document per fixture article, indexed as chunks), asks
every question through the retrieval port and reports, per language and
configuration:

- **hit@3**: answerable questions whose expected document is in the top 3
  qualifying hits;
- **answer precision**: questions that got an answer whose top hit is a
  right document;
- **no-answer precision**: declined questions that really had no answer;
- **no-answer recall**: unanswerable questions that were declined;
- **cross-tenant hits**: hits from the other school (must be 0).

Phase 1 compares the candidate configurations per language (in-language
questions only, no fallback) and calibrates ``min_rank`` / ``min_coverage``
on a grid: the best hit@3 with no-answer recall >= 0.9 (ties: answer
precision, then the stricter thresholds). It also reports a 2-fold
cross-validated hit@3 so over-fitting shows. Phase 2 runs the real
``KeywordRetriever.retrieve`` (with cross-language fallback) using the
configurations in ``SEARCH_CONFIGS`` (or, with ``--use-best``, the phase 1
winners) over every question.

Results on chunks (K1, 2026-12-05), unchanged from the article model: en
hit@3 0.943, no-answer precision 0.850, recall 0.944; af 0.889 / 0.773 /
0.944; cross-tenant hits 0 (details in design §9.5 and
``knowledge_service.SEARCH_CONFIGS``.

The Postgres extensions ``unaccent`` and ``pg_trgm`` are only *reported*
(``pg_available_extensions``); the candidates fold accents and compute
trigram similarity in the app, so nothing needs installing.

``--handbook`` seeds one multi-section document per school and language
instead (one section per fixture article, heading = its title), so the
ranking and the per-section dedupe run inside one document.

Usage::

    python scripts/eval_knowledge_search.py [--fixture PATH] [--json OUT] [--use-best]
                                            [--handbook]

The schools are deleted afterwards (also on failure).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import delete, text  # noqa: E402

from app.database import async_session_factory  # noqa: E402
from app.models import Tenant, User  # noqa: E402
from app.models.knowledge import (  # noqa: E402
    DocumentOrigin,
    KnowledgeDocument,
    KnowledgeDocumentVersion,
    KnowledgeSection,
    VersionStatus,
)
from app.models.user import Role  # noqa: E402
from app.services import knowledge_ingest  # noqa: E402
from app.services.knowledge_service import (  # noqa: E402
    AF_STOPWORDS,
    LANGUAGES,
    SEARCH_CONFIGS,
    SearchConfig,
)
from app.services.wa_bot.retrieval.keyword import KeywordRetriever  # noqa: E402
from app.utils.rls import tenant_scope  # noqa: E402
from app.utils.security import hash_password  # noqa: E402
from app.utils.tenant_dates import tenant_today  # noqa: E402

DEFAULT_FIXTURE = ROOT / "tests" / "fixtures" / "knowledge_eval.json"

CANDIDATES: dict[str, dict[str, SearchConfig]] = {
    "en": {
        "english": SearchConfig("english"),
        "english+fuzzy": SearchConfig("english", fuzzy=True),
    },
    "af": {
        "simple (no stop list)": SearchConfig("simple"),
        "simple": SearchConfig("simple", stopwords=AF_STOPWORDS),
        "dutch": SearchConfig("dutch", stopwords=AF_STOPWORDS),
        "simple+unaccent": SearchConfig("simple", fold_accents=True, stopwords=AF_STOPWORDS),
        "dutch+unaccent": SearchConfig("dutch", fold_accents=True, stopwords=AF_STOPWORDS),
        "simple+unaccent+trgm": SearchConfig("simple", fold_accents=True,
                                             stopwords=AF_STOPWORDS, fuzzy=True),
        "dutch+unaccent+trgm": SearchConfig("dutch", fold_accents=True,
                                            stopwords=AF_STOPWORDS, fuzzy=True),
    },
}

RANK_GRID = (0.0, 0.05, 0.1, 0.2, 0.3, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0)
COVERAGE_GRID = (0.25, 0.34, 0.5, 0.6, 0.67, 0.75, 1.0)
MIN_NO_ANSWER_RECALL = 0.9


@dataclass
class Scored:
    """One question's raw candidates: (key, tenant_key, rank, coverage)."""

    question: dict
    candidates: list[tuple[str, str, float, float]]


def metrics(rows: list[tuple[dict, list[str], int]]) -> dict:
    """rows: (question, returned keys in order, cross-tenant hit count)."""
    answerable = [r for r in rows if r[0]["expect"]]
    unanswerable = [r for r in rows if not r[0]["expect"]]
    answered = [r for r in rows if r[1]]
    declined = [r for r in rows if not r[1]]
    hit3 = sum(1 for q, keys, _ in answerable if set(keys[:3]) & set(q["expect"]))
    precise = sum(1 for q, keys, _ in answered if keys[0] in q["expect"])
    declined_right = sum(1 for q, _, _ in declined if not q["expect"])

    def ratio(a: int, b: int) -> float | None:
        return round(a / b, 3) if b else None

    return {
        "questions": len(rows),
        "hit@3": ratio(hit3, len(answerable)),
        "answer_precision": ratio(precise, len(answered)),
        "no_answer_precision": ratio(declined_right, len(declined)),
        "no_answer_recall": ratio(declined_right, len(unanswerable)),
        "cross_tenant_hits": sum(r[2] for r in rows),
        "answerable": len(answerable),
        "unanswerable": len(unanswerable),
    }


def apply_thresholds(scored: list[Scored], min_rank: float, min_cov: float):
    rows = []
    for s in scored:
        keys = [k for k, _, rank, cov in s.candidates if rank >= min_rank and cov >= min_cov]
        cross = sum(1 for _, tk, _, _ in s.candidates if tk != s.question["tenant"])
        rows.append((s.question, keys, cross))
    return rows


def _objective(m: dict, min_rank: float, min_cov: float):
    ok = (m["no_answer_recall"] or 0) >= MIN_NO_ANSWER_RECALL
    return (ok, m["hit@3"] or 0, m["answer_precision"] or 0, min_cov, min_rank)


def calibrate(scored: list[Scored]) -> tuple[float, float, dict]:
    best = None
    for r in RANK_GRID:
        for c in COVERAGE_GRID:
            m = metrics(apply_thresholds(scored, r, c))
            key = _objective(m, r, c)
            if best is None or key > best[0]:
                best = (key, r, c, m)
    return best[1], best[2], best[3]


def cross_validated_hit3(scored: list[Scored]) -> float | None:
    """2-fold: calibrate on even questions, score odd, and the reverse."""
    folds = [scored[0::2], scored[1::2]]
    hits = total = 0
    for i in (0, 1):
        r, c, _ = calibrate(folds[i])
        rows = apply_thresholds(folds[1 - i], r, c)
        for q, keys, _ in rows:
            if q["expect"]:
                total += 1
                hits += bool(set(keys[:3]) & set(q["expect"]))
    return round(hits / total, 3) if total else None


HANDBOOK_TITLES = {"en": "Parent Handbook", "af": "Ouerhandleiding"}


async def seed(fixture: dict, *, handbook: bool = False, untitled: bool = False) -> dict:
    """Two schools with an admin each and every fixture article published
    as an authored document (one section), then indexed as chunks.

    ``handbook``: instead, one document per school and language ("Parent
    Handbook") with one section per article (heading = the article
    title), so ranking runs across sections of the same document."""
    made: dict[str, dict] = {}
    async with async_session_factory() as db:
        for key in ("A", "B"):
            tid = uuid.uuid4()
            slug = f"kb-eval-{key.lower()}-{tid.hex[:8]}"
            tenant = Tenant(id=tid, name=f"Knowledge Eval {key}", slug=slug,
                            email=f"eval@{slug}.test", education_type="PRIMARY_SCHOOL",
                            settings={"features": {}, "timezone": "Africa/Johannesburg",
                                      "country": "ZA"},
                            is_active=True, onboarding_completed=True)
            db.add(tenant)
            await db.flush()
            admin = User(id=uuid.uuid4(), tenant_id=tid, email=f"admin-{tid.hex[:8]}@eval.test",
                         password_hash=hash_password(uuid.uuid4().hex), first_name="Eval",
                         last_name=key, role=Role.SCHOOL_ADMIN.value, is_active=True)
            db.add(admin)
            await db.flush()
            made[key] = {"tenant_id": tid, "admin_id": admin.id, "tenant": tenant, "keys": {}}
        today = tenant_today(made["A"]["tenant"])

        async def new_document(school: dict, title: str, category, language: str):
            doc = KnowledgeDocument(id=uuid.uuid4(), tenant_id=school["tenant_id"], title=title,
                                    category=category, language=language,
                                    origin=DocumentOrigin.AUTHORED.value,
                                    created_by=school["admin_id"])
            db.add(doc)
            await db.flush()
            version = KnowledgeDocumentVersion(
                id=uuid.uuid4(), tenant_id=school["tenant_id"], document_id=doc.id,
                version_no=1, status=VersionStatus.PUBLISHED.value,
                effective_from=today - timedelta(days=30),
                review_due_at=today + timedelta(days=365), created_by=school["admin_id"],
                approved_by=school["admin_id"])
            db.add(version)
            await db.flush()
            doc.published_version_id = version.id
            return version

        handbooks: dict[tuple[str, str], tuple] = {}
        for art in fixture["articles"]:
            school = made[art["tenant"]]
            if handbook or untitled:
                slot = (art["tenant"], art["language"])
                if slot not in handbooks:
                    handbooks[slot] = (await new_document(
                        school, HANDBOOK_TITLES[art["language"]], None, art["language"]), [0])
                version, counter = handbooks[slot]
                counter[0] += 1
                # untitled: no section heading, so the topic word is only in
                # the body (plain-text documents, PDFs without headings).
                section = KnowledgeSection(id=uuid.uuid4(), tenant_id=school["tenant_id"],
                                           version_id=version.id, ordinal=counter[0],
                                           heading=None if untitled else art["title"],
                                           body=art["body"])
            else:
                version = await new_document(school, art["title"], art.get("category"),
                                             art["language"])
                section = KnowledgeSection(id=uuid.uuid4(), tenant_id=school["tenant_id"],
                                           version_id=version.id, ordinal=1, body=art["body"])
            db.add(section)
            school["keys"][section.id] = art["key"]
        await db.commit()
    for school in made.values():
        school["today"] = today
        await knowledge_ingest.reindex_tenant(school["tenant_id"], reason="eval")
    return made


async def cleanup(made: dict) -> None:
    async with async_session_factory() as db:
        for school in made.values():
            await db.execute(delete(Tenant).where(Tenant.id == school["tenant_id"]))
        await db.commit()


async def reindex_language(made: dict, language: str, cfg: SearchConfig) -> None:
    configs = dict(SEARCH_CONFIGS)
    configs[language] = cfg
    for school in made.values():
        await knowledge_ingest.reindex_tenant(school["tenant_id"], configs=configs,
                                              reason="eval")


def _tenant_key(made: dict, tenant_id: uuid.UUID) -> str:
    for key, school in made.items():
        if school["tenant_id"] == tenant_id:
            return key
    return "?"


async def score_config(made: dict, questions: list[dict], language: str,
                       cfg: SearchConfig) -> list[Scored]:
    retriever = KeywordRetriever()
    keymap = {k: v for s in made.values() for k, v in s["keys"].items()}
    out = []
    async with async_session_factory() as db:
        for q in questions:
            school = made[q["tenant"]]
            with tenant_scope(school["tenant_id"]):
                cands = await retriever.candidates(
                    db, school["tenant_id"], q["q"], language, cfg, today=school["today"])
            out.append(Scored(q, [
                (keymap.get(c.hit.section_id, "?"), _tenant_key(made, c.tenant_id),
                 c.rank, c.coverage) for c in cands
            ]))
    return out


async def run_full(made: dict, questions: list[dict], configs: dict[str, SearchConfig]):
    """Phase 2: the production retriever (thresholds + fallback)."""
    retriever = KeywordRetriever(configs)
    keymap = {k: v for s in made.values() for k, v in s["keys"].items()}
    rows = []
    async with async_session_factory() as db:
        for q in questions:
            school = made[q["tenant"]]
            with tenant_scope(school["tenant_id"]):
                result = await retriever.retrieve(
                    db, tenant_id=school["tenant_id"], query=q["q"], language=q["language"],
                    languages=LANGUAGES, today=school["today"])
            keys = [keymap.get(h.section_id, "?") for h in result.hits]
            cross = sum(1 for h in result.hits if h.section_id not in made[q["tenant"]]["keys"])
            rows.append((q, keys, cross))
    return rows


async def extensions() -> dict:
    async with async_session_factory() as db:
        rows = (await db.execute(text(
            "SELECT name, default_version, installed_version FROM pg_available_extensions "
            "WHERE name IN ('unaccent', 'pg_trgm', 'vector')"
        ))).all()
    return {r.name: {"available": r.default_version, "installed": r.installed_version}
            for r in rows}


def _fmt(m: dict) -> str:
    def f(v):
        return "  -  " if v is None else f"{v:.3f}"
    return (f"hit@3 {f(m['hit@3'])}  ans.prec {f(m['answer_precision'])}  "
            f"no-ans.prec {f(m['no_answer_precision'])}  no-ans.recall "
            f"{f(m['no_answer_recall'])}  x-tenant {m['cross_tenant_hits']}")


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--fixture", type=Path, default=DEFAULT_FIXTURE)
    parser.add_argument("--json", type=Path, default=None, help="write the full report here")
    parser.add_argument("--untitled", action="store_true",
                        help="one document per school/language whose sections have no "
                             "heading: the topic word appears only in the body")
    parser.add_argument("--handbook", action="store_true",
                        help="one multi-section document per school and language")
    parser.add_argument("--use-best", action="store_true",
                        help="phase 2 uses the phase 1 winners instead of SEARCH_CONFIGS")
    args = parser.parse_args(argv)

    import logging
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
    from app.database import engine
    engine.sync_engine.echo = False  # the dev config logs every statement

    fixture = json.loads(args.fixture.read_text(encoding="utf-8"))
    report: dict = {"extensions": await extensions(), "phase1": {}, "phase2": {}}
    print("Extensions:", report["extensions"])
    made = await seed(fixture, handbook=args.handbook, untitled=args.untitled)
    try:
        best: dict[str, SearchConfig] = {}
        for language in LANGUAGES:
            in_lang = [q for q in fixture["questions"]
                       if q["language"] == language and q["type"] != "cross_language"]
            print(f"\n== Phase 1: {language} ({len(in_lang)} in-language questions)")
            winner = None
            for name, cfg in CANDIDATES[language].items():
                await reindex_language(made, language, cfg)
                scored = await score_config(made, in_lang, language, cfg)
                r, c, m = calibrate(scored)
                cv = cross_validated_hit3(scored)
                raw = metrics(apply_thresholds(scored, 0.0, 0.0))
                report["phase1"].setdefault(language, {})[name] = {
                    "min_rank": r, "min_coverage": c, "calibrated": m,
                    "cv_hit@3": cv, "no_threshold": raw,
                }
                print(f"  {name:24s} rank>={r:<5} cov>={c:<5} {_fmt(m)}  cv-hit@3 {cv}")
                key = _objective(m, r, c)
                if winner is None or key[:3] > winner[0][:3]:
                    winner = (key, name, replace(cfg, min_rank=r, min_coverage=c))
            best[language] = winner[2]
            report["phase1"][language]["_winner"] = winner[1]
            print(f"  -> best: {winner[1]}")
            await reindex_language(made, language, SEARCH_CONFIGS[language])

        configs = best if args.use_best else SEARCH_CONFIGS
        if args.use_best:
            for language in LANGUAGES:
                await reindex_language(made, language, configs[language])
        print("\n== Phase 2: production search with fallback "
              f"({'phase 1 winners' if args.use_best else 'SEARCH_CONFIGS'})")
        rows = await run_full(made, fixture["questions"], configs)
        for language in LANGUAGES:
            lang_rows = [r for r in rows if r[0]["language"] == language]
            m = metrics(lang_rows)
            report["phase2"][language] = {"all": m}
            print(f"  {language} all ({m['questions']:3d}) {_fmt(m)}")
            for qtype in ("direct", "paraphrase", "misspelt", "cross_language", "unanswerable"):
                sub = [r for r in lang_rows if r[0]["type"] == qtype]
                if sub:
                    sm = metrics(sub)
                    report["phase2"][language][qtype] = sm
                    print(f"     {qtype:15s} ({sm['questions']:3d}) {_fmt(sm)}")
            misses = [{"q": q["q"], "tenant": q["tenant"], "expect": q["expect"], "got": keys}
                      for q, keys, _ in lang_rows
                      if (q["expect"] and not set(keys[:3]) & set(q["expect"]))
                      or (not q["expect"] and keys)]
            report["phase2"][language]["misses"] = misses
        report["cross_tenant_hits_total"] = sum(r[2] for r in rows)
        print(f"\nCross-tenant hits (all questions): {report['cross_tenant_hits_total']}")
    finally:
        await cleanup(made)
    if args.json:
        args.json.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
        print(f"Report written to {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
