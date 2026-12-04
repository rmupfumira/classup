"""The retrieval port (design §9.5): what knowledge search looks like to
the ``knowledge_search`` capability, the admin search preview, citations
and evaluation. ``KeywordRetriever`` (Postgres FTS over chunks) is the only
implementation; a hybrid retriever can be added behind the same contract.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date
from typing import Literal, Protocol

Reason = Literal["OK", "EMPTY_QUERY", "BELOW_THRESHOLD", "NO_CONTENT"]


@dataclass(frozen=True, slots=True)
class ChunkHit:
    chunk_id: uuid.UUID
    section_id: uuid.UUID
    version_id: uuid.UUID
    document_id: uuid.UUID
    version_no: int
    title: str
    section_heading: str | None
    page_start: int | None
    page_end: int | None
    excerpt: str                 # sanitised, capped (EXCERPT_MAX_CHARS)
    language: str
    effective_from: date
    scores: dict[str, float]     # {"keyword": …, "coverage": …} (+ "semantic", "fused" later)
    cross_language: bool = False

    @property
    def score(self) -> float:
        return self.scores.get("fused", self.scores.get("keyword", 0.0))


@dataclass(frozen=True, slots=True)
class RetrievalResult:
    hits: tuple[ChunkHit, ...]
    no_answer: bool
    reason: Reason
    searched_languages: tuple[str, ...]
    strategy: str                # "keyword" | "hybrid"
    # The language the query was read in (the parent's, restricted to the
    # school's languages). Addition to the §9.5 sketch: callers need it for
    # the citation language.
    query_language: str = "en"

    @property
    def cross_language(self) -> bool:
        return bool(self.hits) and self.hits[0].cross_language


class Retriever(Protocol):
    strategy: str

    async def retrieve(self, session, *, tenant_id: uuid.UUID, query: str,
                       language: str, languages: tuple[str, ...],
                       today: date, limit: int = 3) -> RetrievalResult: ...

    async def has_content(self, session, *, tenant_id: uuid.UUID,
                          languages: tuple[str, ...], today: date) -> bool: ...


def get_retriever() -> Retriever:
    """The configured retriever (keyword only for now)."""
    from app.services.wa_bot.retrieval.keyword import KeywordRetriever

    return KeywordRetriever()


async def school_scope(session, tenant_id: uuid.UUID) -> tuple[tuple[str, ...], date]:
    """(the school's knowledge languages, today in the school's timezone)."""
    from sqlalchemy import select

    from app.models.tenant import Tenant
    from app.services.knowledge_service import get_knowledge_service
    from app.utils.tenant_dates import tenant_today

    tenant = (await session.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one()
    languages = await get_knowledge_service().languages_for(session, tenant)
    return languages, tenant_today(tenant)
