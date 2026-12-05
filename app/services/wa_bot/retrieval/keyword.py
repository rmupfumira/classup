"""``KeywordRetriever``: Postgres full-text search over eligible chunks
(design §9.5; the BUILT article search, ported to chunks).

* The query is reduced to words (stop words and question noise removed by
  the *query* language's rules), then to lexemes with the *document*
  language's text-search configuration (accent folding for Afrikaans).
* Fuzzy: a query word whose lexemes no eligible chunk uses is replaced by
  the closest surface word of the school's eligible chunks (pg_trgm
  trigram similarity, computed in the app).
* A chunk qualifies only when ``ts_rank_cd >= min_rank`` and
  ``matched lexemes / query lexemes >= min_coverage``. Candidates are
  sorted by (coverage, rank); at most one hit per section.
* Languages: the parent's language first, then the school's other allowed
  language (a cross-language hit is marked; the model translates and the
  original excerpt + citation are shown). No qualifying hit → no answer.

Only ``eligibility.eligible_select`` rows are ever read.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date

from sqlalchemy import Text, cast, func, literal_column, select
from sqlalchemy.dialects.postgresql import ARRAY, TSQUERY

from app.services import knowledge_service as ks
from app.services.jurisdiction_service import restrict_language
from app.services.wa_bot.retrieval import eligibility
from app.services.wa_bot.retrieval.eligibility import C, D, S, V
from app.services.wa_bot.retrieval.port import ChunkHit, RetrievalResult

CANDIDATE_ROWS = 40     # chunk rows fetched by rank before coverage / per-section dedupe
CANDIDATE_LIMIT = 20


@dataclass(frozen=True, slots=True)
class Candidate:
    """A matching eligible chunk before thresholds (evaluation)."""

    hit: ChunkHit
    tenant_id: uuid.UUID
    rank: float
    coverage: float
    matched: int
    query_lexemes: int
    density: float = 0.0


class KeywordRetriever:
    strategy = "keyword"

    def __init__(self, configs: dict[str, ks.SearchConfig] | None = None):
        self.configs = configs or ks.SEARCH_CONFIGS

    # ------------------------------------------------------------------ port

    async def retrieve(self, session, *, tenant_id: uuid.UUID, query: str, language: str,
                       languages: tuple[str, ...], today: date,
                       limit: int = ks.MAX_HITS) -> RetrievalResult:
        _check_tenant(tenant_id)
        allowed = tuple(lx for lx in ks.LANGUAGES if lx in (languages or ())) or ("en",)
        lang = restrict_language(ks.normalise_language(language), allowed)
        query = (query or "").strip()[:ks.QUERY_MAX_CHARS]
        order = [lang] + [lx for lx in allowed if lx != lang]
        searched: list[str] = []
        any_words = False
        for doc_lang in order:
            cfg = self.configs[doc_lang]
            candidates, had_words = await self._candidates(
                session, tenant_id, query, lang, doc_lang, cfg, today,
                query_cfg=self.configs[lang])
            any_words = any_words or had_words
            searched.append(doc_lang)
            qualifying = [c.hit for c in candidates
                          if c.rank >= _min_rank(cfg, c.query_lexemes)
                          and c.coverage >= cfg.min_coverage]
            if qualifying:
                cross = doc_lang != lang
                hits = tuple(replace(h, cross_language=cross) for h in qualifying[:limit])
                return RetrievalResult(hits=hits, no_answer=False, reason="OK",
                                       searched_languages=tuple(searched),
                                       strategy=self.strategy, query_language=lang)
        if not any_words:
            reason = "EMPTY_QUERY"
        elif await eligibility.any_eligible(session, tenant_id, tuple(searched), today):
            reason = "BELOW_THRESHOLD"
        else:
            reason = "NO_CONTENT"
        return RetrievalResult(hits=(), no_answer=True, reason=reason,
                               searched_languages=tuple(searched), strategy=self.strategy,
                               query_language=lang)

    async def has_content(self, session, *, tenant_id: uuid.UUID,
                          languages: tuple[str, ...], today: date) -> bool:
        _check_tenant(tenant_id)
        return await eligibility.any_eligible(session, tenant_id, languages, today)

    # ------------------------------------------------------------ evaluation

    async def candidates(self, session, tenant_id: uuid.UUID, query: str, language: str,
                         cfg: ks.SearchConfig, *, today: date,
                         query_language: str | None = None) -> list[Candidate]:
        """Every matching eligible chunk (best per section) with its scores,
        before the thresholds (for evaluation and calibration)."""
        _check_tenant(tenant_id)
        lang = ks.normalise_language(language)
        out, _ = await self._candidates(session, tenant_id, (query or "")[:ks.QUERY_MAX_CHARS],
                                        query_language or lang, lang, cfg, today)
        return out

    # -------------------------------------------------------------- internals

    async def _candidates(self, session, tenant_id: uuid.UUID, query: str, query_language: str,
                          doc_language: str, cfg: ks.SearchConfig, today: date, *,
                          query_cfg: ks.SearchConfig | None = None,
                          ) -> tuple[list[Candidate], bool]:
        qcfg = query_cfg or cfg
        words = ks.query_words(query, query_language, qcfg)
        if words and qcfg is not cfg:
            # Cross-language: drop the query language's dictionary stop
            # words too, then index the rest like the documents.
            own = await _word_lexemes(session, words, qcfg)
            words = [ks.index_text(w, cfg) for w in words if own.get(w)]
        if not words:
            return [], False
        per_word = await _word_lexemes(session, words, cfg)
        if not any(per_word.values()):
            return [], False
        langs = (doc_language,)
        if cfg.fuzzy:
            per_word = await _correct(session, tenant_id, langs, today, per_word, cfg)
        qset = {lx for lexes in per_word.values() for lx in lexes}
        if not qset:
            return [], False
        tsq = cast(ks.tsquery_literal(sorted(qset)), TSQUERY)
        rank = func.ts_rank_cd(C.search, tsq).label("rank")
        # Tie-breaker only (term frequency): equal cover-density ranks are
        # common for short policy texts; without it ties fell to chunk ids.
        density = func.ts_rank(C.search, tsq).label("density")
        rows = (await session.execute(
            eligibility.eligible_select(
                tenant_id, langs, today,
                C.id, C.section_id, C.version_id, C.text, C.page_start, C.page_end, C.language,
                C.tenant_id, V.version_no, V.effective_from, V.document_id, D.title,
                S.heading, rank, density, func.tsvector_to_array(C.search).label("lexemes"),
                with_section=True,
            )
            .where(C.search.op("@@")(tsq))
            .order_by(rank.desc(), density.desc(), V.effective_from.desc(), C.ordinal, C.id)
            .limit(CANDIDATE_ROWS)
        )).all()
        scored: list[Candidate] = []
        for row in rows:
            matched = len(qset & set(row.lexemes or ()))
            coverage = matched / len(qset)
            score = float(row.rank or 0.0)
            hit = ChunkHit(
                chunk_id=row.id, section_id=row.section_id, version_id=row.version_id,
                document_id=row.document_id, version_no=row.version_no, title=row.title,
                section_heading=row.heading, page_start=row.page_start, page_end=row.page_end,
                excerpt=ks.build_excerpt(row.text, qset, cfg), language=row.language,
                effective_from=row.effective_from,
                scores={"keyword": round(score, 6), "coverage": round(coverage, 6)},
            )
            scored.append(Candidate(hit=hit, tenant_id=row.tenant_id, rank=score,
                                    coverage=coverage, matched=matched,
                                    query_lexemes=len(qset), density=float(row.density or 0)))
        # Stable: rows arrive in rank / density / date / position order.
        scored.sort(key=lambda c: (c.coverage, c.rank, c.density), reverse=True)
        seen: set[uuid.UUID] = set()
        out: list[Candidate] = []
        for c in scored:
            if c.hit.section_id in seen:
                continue
            seen.add(c.hit.section_id)
            out.append(c)
        return out[:CANDIDATE_LIMIT], True


# ts_rank_cd sums cover weights, so a one-word query can only reach
# ``min_rank`` when the word is in a heading (weight A = 1.0) or appears
# twice in the body (B = 0.4 each). "What is the school uniform?" reduces
# to the single word "uniform" and missed a body-only "Uniform. Learners
# wear…" passage (Ollama evaluation, 2026-12-05). A single-lexeme query
# needs one body mention instead.
SINGLE_LEXEME_MIN_RANK = 0.4


def _min_rank(cfg: ks.SearchConfig, query_lexemes: int) -> float:
    if query_lexemes <= 1:
        return min(cfg.min_rank, SINGLE_LEXEME_MIN_RANK)
    return cfg.min_rank


def _check_tenant(tenant_id: uuid.UUID) -> None:
    from app.exceptions import ForbiddenException
    from app.utils.tenant_context import get_tenant_id_or_none

    current = get_tenant_id_or_none()
    if current is not None and current != tenant_id:
        raise ForbiddenException("Knowledge search is scoped to the current school.")


async def _word_lexemes(session, words: Sequence[str],
                        cfg: ks.SearchConfig) -> dict[str, tuple[str, ...]]:
    """Each distinct query word → its lexemes under ``cfg`` (empty for a
    dictionary stop word). Words never contain hyphens, so a compound
    counts once."""
    distinct = list(dict.fromkeys(words))
    word = func.unnest(cast(distinct, ARRAY(Text))).column_valued("w")
    rows = (await session.execute(
        select(word, func.tsvector_to_array(func.to_tsvector(ks.regconfig(cfg), word)))
    )).all()
    found = {w: tuple(lexes or ()) for w, lexes in rows}
    return {w: found.get(w, ()) for w in distinct}


async def _correct(session, tenant_id: uuid.UUID, languages: Sequence[str], today: date,
                   per_word: dict[str, tuple[str, ...]],
                   cfg: ks.SearchConfig) -> dict[str, tuple[str, ...]]:
    """Correct typos: a query word whose lexemes no eligible chunk uses is
    replaced by the closest word the chunks do use (trigram similarity on
    surface words, so stemming can't hide a match), then re-lexed."""
    stem_vocab = set((await session.execute(
        eligibility.eligible_select(
            tenant_id, languages, today, func.unnest(func.tsvector_to_array(C.search)))
        .distinct()
    )).scalars().all())
    unknown = [w for w, lexes in per_word.items()
               if lexes and len(w) >= 5 and not w.isdigit() and not set(lexes) <= stem_vocab]
    if not unknown or not stem_vocab:
        return per_word
    raw_text = func.concat_ws(" ", D.title, S.heading, D.category, C.text)
    surface_rows = (await session.execute(
        eligibility.eligible_select(
            tenant_id, languages, today,
            func.unnest(func.tsvector_to_array(
                func.to_tsvector(literal_column("'simple'::regconfig"), raw_text))),
            with_section=True,
        ).distinct()
    )).scalars().all()
    surface = {ks.index_text(w, cfg) for w in surface_rows}
    surface = {w for w in surface if len(w) >= 4 and w not in cfg.stopwords
               and not w.isdigit() and "-" not in w}
    replacements: dict[str, str] = {}
    for word in unknown:
        best, best_sim = None, 0.0
        for cand in sorted(surface):
            if abs(len(cand) - len(word)) > 3:
                continue
            sim = ks.trigram_similarity(word, cand)
            if sim > best_sim:
                best, best_sim = cand, sim
        if best is not None and best_sim >= cfg.fuzzy_min_similarity:
            replacements[word] = best
    if not replacements:
        return per_word
    relexed = await _word_lexemes(session, list(replacements.values()), cfg)
    out = dict(per_word)
    for word, fixed in replacements.items():
        if relexed.get(fixed):
            out[word] = relexed[fixed]
    return out
