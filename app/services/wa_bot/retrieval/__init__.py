"""Knowledge retrieval behind a port (design §9.5)."""

from app.services.wa_bot.retrieval.port import (
    ChunkHit,
    RetrievalResult,
    Retriever,
    get_retriever,
    school_scope,
)

__all__ = ["ChunkHit", "RetrievalResult", "Retriever", "get_retriever", "school_scope"]
