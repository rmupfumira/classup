"""T9 security: row-level security on the orchestrator's tables.

- Every new table with a ``tenant_id`` (``whatsapp_bot_turns``,
  ``whatsapp_conversations``, ``knowledge_articles`` (legacy) and the K1
  knowledge tables ``knowledge_documents`` / ``_document_versions`` /
  ``_sections`` / ``_chunks`` / ``_events``) has the
  ``tenant_isolation`` policy with RLS on; the platform tables
  (``whatsapp_outbound_attempts``, ``whatsapp_delivery_events``) carry no
  tenant id at all (no school data to isolate: ids, statuses, timings).
- Connected as a role bound by the policies, a school sees only its own
  turns, conversations and knowledge rows, and cannot write into another's.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from app.models import (
    KnowledgeArticle,
    KnowledgeChunk,
    KnowledgeDocument,
    KnowledgeDocumentVersion,
    KnowledgeEvent,
    KnowledgeSection,
    WhatsAppBotTurn,
    WhatsAppConversation,
)
from app.models.base import Base
from app.utils.rls import tenant_scope
from tests.test_services import wa_c_support as s

NEW_TENANT_TABLES = ("whatsapp_bot_turns", "whatsapp_conversations", "knowledge_articles",
                     "knowledge_documents", "knowledge_document_versions",
                     "knowledge_sections", "knowledge_chunks", "knowledge_events")
KNOWLEDGE_MODELS = (KnowledgeDocument, KnowledgeDocumentVersion, KnowledgeSection,
                    KnowledgeChunk, KnowledgeEvent)
PLATFORM_TABLES = ("whatsapp_outbound_attempts", "whatsapp_delivery_events")


async def test_new_tenant_tables_have_the_policy(db):
    import app.models  # noqa: F401

    for name in NEW_TENANT_TABLES:
        assert "tenant_id" in Base.metadata.tables[name].c
    rows = (await db.execute(text(
        "SELECT c.relname, c.relrowsecurity, p.qual, p.with_check, p.cmd "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "LEFT JOIN pg_policies p ON p.schemaname = 'public' AND p.tablename = c.relname "
        "  AND p.policyname = 'tenant_isolation' "
        "WHERE n.nspname = 'public' AND c.relname = ANY(:t)"
    ), {"t": list(NEW_TENANT_TABLES)})).all()
    found = {r.relname: r for r in rows}
    assert set(found) == set(NEW_TENANT_TABLES)
    for name, r in found.items():
        assert r.relrowsecurity is True, name
        assert r.cmd == "ALL", name
        for clause in (r.qual, r.with_check):
            assert "app.bypass_rls" in clause and "app.tenant_id" in clause, name
            assert "tenant_id" in clause, name


def test_platform_tables_carry_no_tenant_data():
    import app.models  # noqa: F401

    for name in PLATFORM_TABLES:
        cols = set(Base.metadata.tables[name].c.keys())
        assert "tenant_id" not in cols
        assert not cols & {"to_phone", "from_phone", "body_text", "text", "payload"}, name


@pytest_asyncio.fixture
async def two_schools(db):
    fams = [await s.make_family(db, with_data=False) for _ in range(2)]
    from app.services.knowledge_service import get_knowledge_service
    from app.utils.tenant_context import _current_user_id, _current_user_role, _tenant_id

    made = []
    for fam in fams:
        tokens = (_tenant_id.set(fam.tenant_id), _current_user_id.set(fam.admin.id),
                  _current_user_role.set(fam.admin.role))
        try:
            version = await get_knowledge_service().create_authored(
                db, title="Gate times", language="en", body="The gate opens at seven.",
                effective_from=date.today() - timedelta(days=1))
        finally:
            _current_user_role.reset(tokens[2])
            _current_user_id.reset(tokens[1])
            _tenant_id.reset(tokens[0])
        turn = WhatsAppBotTurn(id=uuid.uuid4(), claim_id=uuid.uuid4(), tenant_id=fam.tenant_id,
                               user_id=fam.parent.id, outcome="REPLIED_MENU")
        conv = WhatsAppConversation(id=uuid.uuid4(), tenant_id=fam.tenant_id,
                                    user_id=fam.parent.id)
        db.add_all([turn, conv])
        await db.commit()
        made.append({"tenant_id": fam.tenant_id, "user_id": fam.parent.id,
                     "version": version.id, "document": version.document_id,
                     "turn": turn.id, "conv": conv.id})
    try:
        yield made
    finally:
        for fam in fams:
            await s.cleanup(fam)


async def test_each_school_sees_only_its_own_rows(probe_factory, enforce, two_schools):
    a, b = two_schools
    async with probe_factory() as session:
        with tenant_scope(a["tenant_id"]):
            for model in (*KNOWLEDGE_MODELS, WhatsAppBotTurn, WhatsAppConversation):
                tenants = set((await session.execute(select(model.tenant_id))).scalars())
                assert tenants == {a["tenant_id"]}, model.__tablename__
            assert await session.get(KnowledgeDocumentVersion, b["version"]) is None
            assert await session.get(KnowledgeDocument, b["document"]) is None
            assert await session.get(WhatsAppBotTurn, b["turn"]) is None
            assert await session.get(WhatsAppConversation, b["conv"]) is None
            changed = await session.execute(
                text("UPDATE knowledge_sections SET body = 'hacked' WHERE version_id = :i"),
                {"i": b["version"]})
            assert changed.rowcount == 0
            changed = await session.execute(
                text("UPDATE knowledge_documents SET published_version_id = NULL WHERE id = :i"),
                {"i": b["document"]})
            assert changed.rowcount == 0
            with pytest.raises(DBAPIError, match="row-level security"):
                session.add(WhatsAppBotTurn(id=uuid.uuid4(), claim_id=uuid.uuid4(),
                                            tenant_id=b["tenant_id"], outcome="FAILED"))
                await session.flush()
            await session.rollback()


async def test_no_school_context_sees_nothing(probe_factory, enforce, two_schools):
    async with probe_factory() as session:
        for model in (KnowledgeArticle, *KNOWLEDGE_MODELS, WhatsAppBotTurn,
                      WhatsAppConversation):
            assert (await session.execute(select(func.count(model.id)))).scalar() == 0
