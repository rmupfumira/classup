"""Concurrency (K1, design §9.7, §14.2): a publish (pointer swap +
supersede) and a re-index (generation swap) racing searches. Every search
must see the old content or the new content: never a mix, never nothing."""

from __future__ import annotations

import asyncio

from sqlalchemy import select

from app.database import async_session_factory
from app.models.knowledge import KnowledgeChunk
from app.services.knowledge_service import get_knowledge_service
from app.services.wa_bot import retrieval
from app.utils.rls import tenant_scope
from tests.knowledge_helpers import acting_as, publish_authored

svc = get_knowledge_service()
HOLD_S = 2.0          # how long the writer keeps its transaction open


async def _search_loop(tenant_id, query: str, stop: asyncio.Event) -> list:
    """Search continuously in fresh sessions until ``stop``; returns every
    result's hits."""
    seen = []
    while not stop.is_set():
        async with async_session_factory() as s:
            with tenant_scope(tenant_id):
                languages, today = await retrieval.school_scope(s, tenant_id)
                result = await retrieval.get_retriever().retrieve(
                    s, tenant_id=tenant_id, query=query, language="en",
                    languages=languages, today=today)
        seen.append(result.hits)
        await asyncio.sleep(0.02)
    return seen


async def test_publish_vs_search_sees_old_or_new(db, test_tenant, test_admin):
    v1 = await publish_authored(db, test_admin, title="Uniform policy",
                                body="Uniform policy: learners wear a navy blazer daily.")
    v2 = await svc.new_authored_version(db, v1.document_id,
                                        body="Uniform policy: learners wear a green blazer daily.")
    await svc.submit(db, v2.id)
    await svc.approve(db, v2.id)

    stop = asyncio.Event()
    searcher = asyncio.create_task(_search_loop(test_tenant.id, "uniform policy blazer", stop))
    await asyncio.sleep(0.2)
    async with async_session_factory() as s:
        with acting_as(test_admin):
            version, doc = await svc._locked_version(s, v2.id)
            await svc._do_publish(s, doc, version, test_admin.id, scheduled=False)
            await asyncio.sleep(HOLD_S)          # uncommitted pointer swap + supersede
            await s.commit()
    await asyncio.sleep(0.2)
    stop.set()
    seen = await searcher

    assert len(seen) >= 4
    versions = [{h.version_id for h in hits} for hits in seen]
    assert all(v in ({v1.id}, {v2.id}) for v in versions), versions   # never empty, never both
    first_new = next(i for i, v in enumerate(versions) if v == {v2.id})
    assert all(v == {v1.id} for v in versions[:first_new])
    assert all(v == {v2.id} for v in versions[first_new:])            # no flip back


async def test_reindex_vs_search_sees_one_generation(db, test_tenant, test_admin):
    body = " ".join(f"Rule {i}: library books return on Monday morning {i}." for i in range(40))
    v1 = await publish_authored(db, test_admin, title="Library", body=body)

    async def chunk_generations(ids) -> set[int]:
        async with async_session_factory() as s:
            return set((await s.execute(select(KnowledgeChunk.generation).where(
                KnowledgeChunk.id.in_(list(ids))))).scalars().all())

    stop = asyncio.Event()
    searcher = asyncio.create_task(_search_loop(test_tenant.id, "library books monday", stop))
    await asyncio.sleep(0.2)
    async with async_session_factory() as s:
        with acting_as(test_admin):
            version, doc = await svc._locked_version(s, v1.id)
            await svc._reindex_locked(s, doc, version, actor=None, reason="test")
            await asyncio.sleep(HOLD_S)          # generation 2 written, switch uncommitted
            await s.commit()
    await asyncio.sleep(0.2)
    stop.set()
    seen = await searcher

    assert len(seen) >= 4 and all(seen)                               # never nothing
    gens = [await chunk_generations({h.chunk_id for h in hits}) for hits in seen]
    assert all(g in ({1}, {2}) for g in gens), gens                    # never a mix
    assert gens[0] == {1} and gens[-1] == {2}
