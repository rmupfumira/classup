"""Knowledge documents (K1, design §9.6–9.8): the version state machine,
approval rule with self-approval and countersign, publish = pointer swap
+ supersede, replacement kept live until published, scheduled publishing,
withdraw / archive / renew, section edits re-chunk, the lifecycle job,
source deletion, eligibility, language rule, tenant isolation (incl. RLS)
and the events audit."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select, update

from app import jobs
from app.database import async_session_factory
from app.exceptions import ConflictException, ForbiddenException, ValidationException
from app.models import Tenant, User
from app.models.file_entity import FileCategory, FileEntity
from app.models.knowledge import (
    KnowledgeChunk,
    KnowledgeDocument,
    KnowledgeDocumentVersion,
    KnowledgeEvent,
    KnowledgeSection,
)
from app.models.notification import Notification
from app.models.user import Role
from app.services import knowledge_service as ks
from app.services.knowledge_service import get_knowledge_service
from app.services.wa_bot.retrieval.keyword import KeywordRetriever
from app.utils.rls import tenant_scope
from app.utils.security import hash_password
from app.utils.tenant_dates import tenant_today
from tests.knowledge_helpers import acting_as, publish_authored
from tests.test_rls import enforce, probe_factory  # noqa: F401  (fixtures)

svc = get_knowledge_service()


@pytest_asyncio.fixture
async def za(db, test_tenant):
    """The test school in South Africa (Afrikaans is only offered there)."""
    from sqlalchemy.orm.attributes import flag_modified

    tenant = await db.get(Tenant, test_tenant.id)
    tenant.settings = {**(tenant.settings or {}), "country": "ZA"}
    flag_modified(tenant, "settings")
    await db.commit()
    return test_tenant


async def _admin(db, tenant_id, *, active=True) -> User:
    user = User(id=uuid.uuid4(), tenant_id=tenant_id, email=f"kb-{uuid.uuid4().hex[:10]}@test.local",
                password_hash=hash_password("x-Password-1"), first_name="Second", last_name="Admin",
                role=Role.SCHOOL_ADMIN.value, is_active=active, language="en")
    db.add(user)
    await db.commit()
    return user


async def _today(db, tenant_id):
    return tenant_today(await db.get(Tenant, tenant_id))


async def _fresh(version_id) -> KnowledgeDocumentVersion:
    async with async_session_factory() as s:
        return await s.get(KnowledgeDocumentVersion, version_id)


async def _doc(document_id) -> KnowledgeDocument:
    async with async_session_factory() as s:
        return await s.get(KnowledgeDocument, document_id)


async def _search(db, tenant_id, query, language="en", **kw):
    from app.services.wa_bot import retrieval

    languages, today = await retrieval.school_scope(db, tenant_id)
    return await KeywordRetriever().retrieve(
        db, tenant_id=tenant_id, query=query, language=language,
        languages=kw.pop("languages", languages), today=kw.pop("today", today), **kw)


async def _events(version_id) -> list[str]:
    async with async_session_factory() as s:
        return list((await s.execute(
            select(KnowledgeEvent.event).where(KnowledgeEvent.version_id == version_id)
            .order_by(KnowledgeEvent.created_at, KnowledgeEvent.id)
        )).scalars().all())


async def _set_ai_feature(db, tenant_id, on: bool) -> None:
    from sqlalchemy.orm.attributes import flag_modified

    tenant = await db.get(Tenant, tenant_id)
    settings = dict(tenant.settings or {})
    settings["features"] = {**settings.get("features", {}), "whatsapp_ai_enabled": on}
    tenant.settings = settings
    flag_modified(tenant, "settings")
    await db.commit()


@pytest_asyncio.fixture
async def other_school(db):
    """A second tenant with its own admin (cleaned up afterwards)."""
    tid = uuid.uuid4()
    slug = f"kb-other-{tid.hex[:8]}"
    db.add(Tenant(id=tid, name="Other School", slug=slug, email=f"a@{slug}.test",
                  education_type="PRIMARY_SCHOOL", settings={"features": {}},
                  is_active=True, onboarding_completed=True))
    await db.commit()
    admin = await _admin(db, tid)
    try:
        yield admin
    finally:
        await db.rollback()
        await db.execute(delete(Tenant).where(Tenant.id == tid))
        await db.commit()


# ---------------------------------------------------------------------------
# State machine
# ---------------------------------------------------------------------------

async def test_authored_document_lifecycle_and_events(db, test_tenant, test_admin):
    v1 = await svc.create_authored(db, title="Sick child policy", language="en",
                                   body="Children with a fever stay at home for 24 hours.",
                                   category="Health")
    assert v1.status == "EXTRACTED" and v1.version_no == 1 and v1.index_generation == 1
    [section] = await svc.sections(db, v1.id)
    assert section.heading is None and section.page_start is None
    assert await svc.chunk_count(db, v1) == 1
    # Not searchable before approval and publishing.
    assert (await _search(db, test_tenant.id, "fever")).no_answer

    with pytest.raises(ConflictException):
        await svc.approve(db, v1.id)                 # not in review
    await svc.submit(db, v1.id)
    with pytest.raises(ConflictException):
        await svc.submit(db, v1.id)
    with pytest.raises(ConflictException):
        await svc.publish(db, v1.id)                 # not approved
    await svc.return_to_author(db, v1.id, reason="Fix the hours")
    assert (await _fresh(v1.id)).status == "EXTRACTED"
    await svc.submit(db, v1.id)
    approved = await svc.approve(db, v1.id)
    assert approved.status == "APPROVED" and approved.self_approved is True
    assert (await _search(db, test_tenant.id, "fever")).no_answer   # approved ≠ published
    published = await svc.publish(db, v1.id)
    assert published.status == "PUBLISHED" and published.published_at is not None
    assert (await _doc(v1.document_id)).published_version_id == v1.id
    hits = (await _search(db, test_tenant.id, "fever stay home")).hits
    assert [h.version_id for h in hits] == [v1.id] and hits[0].version_no == 1

    assert await _events(v1.id) == ["CREATED", "SUBMITTED", "RETURNED", "SUBMITTED",
                                    "APPROVED", "PUBLISHED"]
    async with async_session_factory() as s:
        returned = (await s.execute(select(KnowledgeEvent).where(
            KnowledgeEvent.version_id == v1.id, KnowledgeEvent.event == "RETURNED"))).scalar_one()
    assert returned.actor_user_id == test_admin.id and returned.detail == {"reason": "Fix the hours"}


async def test_validation(db, test_tenant, test_admin):
    with pytest.raises(ValidationException):
        await svc.create_authored(db, title="", body="x", language="en")
    with pytest.raises(ValidationException):
        await svc.create_authored(db, title="T", body="x" * 8001, language="en")
    with pytest.raises(ValidationException):
        await svc.create_authored(db, title="T", body="x", language="fr")
    today = await _today(db, test_tenant.id)
    with pytest.raises(ValidationException):
        await svc.create_authored(db, title="T", body="x", language="en",
                                  effective_from=today, effective_to=today - timedelta(days=1))


async def test_replacement_keeps_old_version_served_until_published(db, test_tenant, test_admin):
    v1 = await publish_authored(db, test_admin, title="Uniform policy",
                                body="Learners wear a navy blazer with grey trousers.")
    v2 = await svc.new_authored_version(db, v1.document_id,
                                        body="Learners wear a green blazer with grey trousers.")
    assert v2.version_no == 2 and v2.status == "EXTRACTED"
    with pytest.raises(ConflictException):           # one open version at a time
        await svc.new_authored_version(db, v1.document_id, body="third")
    # v1 keeps answering through review and approval of v2.
    for step in (svc.submit, svc.approve):
        await step(db, v2.id)
        hits = (await _search(db, test_tenant.id, "uniform blazer")).hits
        assert [h.version_id for h in hits] == [v1.id] and "navy" in hits[0].excerpt
    await svc.publish(db, v2.id)
    hits = (await _search(db, test_tenant.id, "uniform blazer")).hits
    assert [h.version_id for h in hits] == [v2.id] and "green" in hits[0].excerpt
    old = await _fresh(v1.id)
    assert old.status == "SUPERSEDED" and old.superseded_at is not None
    assert "SUPERSEDED" in await _events(v1.id)


async def test_new_version_copies_sections_of_the_published_version(db, test_tenant, test_admin):
    v1 = await publish_authored(db, test_admin, title="Hours", body="The office opens at 07:00.")
    v2 = await svc.new_authored_version(db, v1.document_id)
    assert [s.body for s in await svc.sections(db, v2.id)] == ["The office opens at 07:00."]
    assert v2.effective_from >= v1.effective_from


async def test_future_dated_version_is_published_by_the_lifecycle_job(db, test_tenant, test_admin):
    await _set_ai_feature(db, test_tenant.id, True)
    today = await _today(db, test_tenant.id)
    v1 = await publish_authored(db, test_admin, title="Term dates",
                                body="Term one starts on the second Wednesday of January.")
    v2 = await svc.new_authored_version(db, v1.document_id,
                                        body="Term one starts on the third Wednesday of January.",
                                        effective_from=today + timedelta(days=3))
    await svc.submit(db, v2.id)
    await svc.approve(db, v2.id)
    with pytest.raises(ConflictException, match="published automatically"):
        await svc.publish(db, v2.id)
    # Not before its date: the old version keeps answering.
    assert await svc.run_lifecycle(db, test_tenant.id, today=today) is None
    assert (await _fresh(v2.id)).status == "APPROVED"
    hits = (await _search(db, test_tenant.id, "term starts wednesday")).hits
    assert [h.version_id for h in hits] == [v1.id]
    # On its date: published (pointer swap + supersede), once.
    later = today + timedelta(days=3)
    assert await svc.run_lifecycle(db, test_tenant.id, today=later) == {
        "published": 1, "review_overdue": 0, "source_deleted": 0}
    assert await svc.run_lifecycle(db, test_tenant.id, today=later) is None
    assert (await _fresh(v2.id)).status == "PUBLISHED"
    assert (await _fresh(v1.id)).status == "SUPERSEDED"
    hits = (await _search(db, test_tenant.id, "term starts wednesday", today=later)).hits
    assert [h.version_id for h in hits] == [v2.id]
    async with async_session_factory() as s:
        published = (await s.execute(select(KnowledgeEvent).where(
            KnowledgeEvent.version_id == v2.id, KnowledgeEvent.event == "PUBLISHED"))).scalar_one()
    assert published.actor_user_id is None and published.detail["scheduled"] is True


async def test_withdraw_now_and_archive(db, test_tenant, test_admin):
    v1 = await publish_authored(db, test_admin, title="Trip consent",
                                body="Parents sign the consent form before each excursion.")
    with pytest.raises(ValidationException):
        await svc.withdraw(db, v1.id, reason="  ")
    withdrawn = await svc.withdraw(db, v1.id, reason="Legal review")
    assert withdrawn.status == "WITHDRAWN" and withdrawn.withdraw_reason == "Legal review"
    assert (await _doc(v1.document_id)).published_version_id is None
    assert (await _search(db, test_tenant.id, "consent excursion")).no_answer

    v2 = await publish_authored(db, test_admin, title="Hats", body="Hats are worn at break.")
    open_v = await svc.new_authored_version(db, v2.document_id, body="Hats always.")
    doc = await svc.archive_document(db, v2.document_id)
    assert doc.archived_at is not None and doc.published_version_id is None
    assert (await _fresh(v2.id)).status == "ARCHIVED"
    assert (await _fresh(open_v.id)).status == "ARCHIVED"
    assert (await _search(db, test_tenant.id, "hats break")).no_answer
    with pytest.raises(ConflictException):
        await svc.archive_document(db, v2.document_id)


async def test_delete_unapproved_version(db, test_tenant, test_admin):
    v1 = await svc.create_authored(db, title="Draft only", body="Draft text.", language="en")
    await svc.delete_version(db, v1.id)
    assert (await _doc(v1.document_id)).deleted_at is not None
    v2 = await publish_authored(db, test_admin, title="Live", body="Live text.")
    with pytest.raises(ConflictException):
        await svc.delete_version(db, v2.id)


async def test_section_edit_rechunks_as_a_new_generation(db, test_tenant, test_admin):
    v1 = await svc.create_authored(db, title="Swimming", body="Swimming lessons are on Mondays.",
                                   language="en")
    [section] = await svc.sections(db, v1.id)
    edited = await svc.edit_section(db, v1.id, section.id, body="Swimming lessons are on Fridays.")
    assert edited.edited_by == test_admin.id and edited.edited_at is not None
    version = await _fresh(v1.id)
    assert version.index_generation == 2
    async with async_session_factory() as s:
        gens = (await s.execute(select(KnowledgeChunk.generation, KnowledgeChunk.text).where(
            KnowledgeChunk.version_id == v1.id).order_by(KnowledgeChunk.generation))).all()
    # The old generation stays until the sweep; the live one has the edit.
    assert [(g, "Fridays" in t) for g, t in gens] == [(1, False), (2, True)]
    assert "SECTION_EDITED" in await _events(v1.id)
    await svc.submit(db, v1.id)
    with pytest.raises(ConflictException):           # no edits in review
        await svc.edit_section(db, v1.id, section.id, body="Saturdays")


async def test_renaming_a_document_reindexes_its_chunks(db, test_tenant, test_admin):
    v1 = await publish_authored(db, test_admin, title="Misc", body="Bring a water bottle daily.")
    assert (await _search(db, test_tenant.id, "hydration")).no_answer
    await svc.update_document(db, v1.document_id, title="Hydration")
    assert [h.title for h in (await _search(db, test_tenant.id, "hydration bottle")).hits] == [
        "Hydration"]


# ---------------------------------------------------------------------------
# Approval rule (design §9.8, option C)
# ---------------------------------------------------------------------------

async def test_single_admin_self_approval_is_recorded_and_countersigned_later(
        db, test_tenant, test_admin):
    v1 = await publish_authored(db, test_admin, title="Hours", body="Open at seven.")
    assert v1.self_approved is True
    with pytest.raises(ForbiddenException):          # the approver can't countersign
        await svc.countersign(db, v1.id)
    second = await _admin(db, test_tenant.id)
    views = await svc.list_documents(db, needs_countersign=True)
    assert [v.document.id for v in views] == [v1.document_id]
    with acting_as(second):
        signed = await svc.countersign(db, v1.id)
        assert signed.countersigned_by == second.id
        with pytest.raises(ConflictException):
            await svc.countersign(db, v1.id)
    assert await svc.list_documents(db, needs_countersign=True) == []
    assert "COUNTERSIGNED" in await _events(v1.id)


async def test_second_admin_must_approve_when_two_admins(db, test_tenant, test_admin):
    second = await _admin(db, test_tenant.id)
    v1 = await svc.create_authored(db, title="Fees policy text", body="Pay by the 7th.",
                                   language="en")
    await svc.submit(db, v1.id)
    rule = await svc.approval_rule(db)
    assert rule["active_admins"] == 2 and rule["second_approver_required"] is True
    with pytest.raises(ForbiddenException):
        await svc.approve(db, v1.id)
    with acting_as(second):
        approved = await svc.approve(db, v1.id)
    assert approved.approved_by == second.id and approved.self_approved is False
    await svc.publish(db, v1.id)
    # An admin who edited a section counts as an author too.
    v2 = await svc.new_authored_version(db, v1.document_id, body="Pay by the 10th.")
    [section] = await svc.sections(db, v2.id)
    with acting_as(second):
        await svc.edit_section(db, v2.id, section.id, body="Pay by the 9th.")
        await svc.submit(db, v2.id)
    with acting_as(second), pytest.raises(ForbiddenException):
        await svc.approve(db, v2.id)


async def test_settings_off_and_inactive_admins(db, test_tenant, test_admin):
    await _admin(db, test_tenant.id, active=False)   # inactive admins don't count
    v1 = await svc.create_authored(db, title="A", body="Alpha text.", language="en")
    await svc.submit(db, v1.id)
    assert (await svc.approve(db, v1.id)).self_approved is True
    await _admin(db, test_tenant.id)
    await svc.update_settings(db, require_second_approver=False)
    v2 = await svc.create_authored(db, title="B", body="Beta text.", language="en")
    await svc.submit(db, v2.id)
    assert (await svc.approve(db, v2.id)).self_approved is True
    # allow_self_approval = false forces a second person, whatever the count.
    await svc.update_settings(db, allow_self_approval=False)
    assert (await svc.approval_rule(db))["second_approver_required"] is True
    v3 = await svc.create_authored(db, title="C", body="Gamma text.", language="en")
    await svc.submit(db, v3.id)
    with pytest.raises(ForbiddenException, match="self-approval is off"):
        await svc.approve(db, v3.id)


# ---------------------------------------------------------------------------
# Eligibility (§9.6)
# ---------------------------------------------------------------------------

async def test_only_eligible_versions_are_served(db, test_tenant, test_admin):
    word = "zebracrossing"
    today = await _today(db, test_tenant.id)
    body = f"The {word} rules: walk at the {word}. Always use the {word} with a teacher."

    eligible = await publish_authored(db, test_admin, title=f"{word.title()} safety", body=body)
    extracted = await svc.create_authored(db, title=f"{word} draft", body=body, language="en")
    in_review = await svc.create_authored(db, title=f"{word} review", body=body, language="en")
    await svc.submit(db, in_review.id)
    approved = await svc.create_authored(db, title=f"{word} approved", body=body, language="en")
    await svc.submit(db, approved.id)
    await svc.approve(db, approved.id)
    withdrawn = await publish_authored(db, test_admin, title=f"{word} withdrawn", body=body)
    await svc.withdraw(db, withdrawn.id, reason="wrong")
    archived = await publish_authored(db, test_admin, title=f"{word} archived", body=body)
    await svc.archive_document(db, archived.document_id)
    future = await svc.create_authored(db, title=f"{word} future", body=body, language="en",
                                       effective_from=today + timedelta(days=5))
    await svc.submit(db, future.id)
    await svc.approve(db, future.id)
    # An expired version can't be published, so its dates are moved after.
    expired = await publish_authored(db, test_admin, title=f"{word} expired", body=body)
    overdue = await publish_authored(db, test_admin, title=f"{word} overdue", body=body)
    stale = await publish_authored(db, test_admin, title=f"{word} stale", body=body)
    old_gen = await publish_authored(db, test_admin, title=f"{word} generation", body=body)
    kdv = KnowledgeDocumentVersion
    await db.execute(update(kdv).where(kdv.id == expired.id).values(
        effective_from=today - timedelta(days=60), effective_to=today - timedelta(days=1)))
    await db.execute(update(kdv).where(kdv.id == overdue.id)
                     .values(review_due_at=today - timedelta(days=1)))
    await db.execute(update(kdv).where(kdv.id == stale.id).values(stale_reason="SOURCE_DELETED"))
    # Chunks of a generation that is not the live one are never read.
    await db.execute(update(kdv).where(kdv.id == old_gen.id).values(index_generation=7))
    await db.commit()

    result = await _search(db, test_tenant.id, f"{word} rules")
    assert [h.version_id for h in result.hits] == [eligible.id]
    hit = result.hits[0]
    assert hit.title == f"{word.title()} safety" and hit.version_no == 1
    assert hit.effective_from == eligible.effective_from and word in hit.excerpt
    assert not result.no_answer and result.reason == "OK" and not result.cross_language
    never = {extracted.id, in_review.id, approved.id, withdrawn.id, archived.id, future.id,
             expired.id, overdue.id, stale.id, old_gen.id}
    candidates = await KeywordRetriever().candidates(
        db, test_tenant.id, word, "en", ks.SEARCH_CONFIGS["en"], today=today)
    assert never.isdisjoint({c.hit.version_id for c in candidates})
    assert await svc.has_servable_documents(db, test_tenant.id)


async def test_uploaded_version_needs_its_file(db, test_tenant, test_admin):
    """An upload's version is served only while its file exists."""
    v1 = await publish_authored(db, test_admin, title="Gate times",
                                body="The gate closes at 07:45 sharp.")
    file = FileEntity(id=uuid.uuid4(), tenant_id=test_tenant.id, storage_path="k/b.pdf",
                      original_name="b.pdf", content_type="application/pdf", file_size=1,
                      file_category=FileCategory.DOCUMENT.value, uploaded_by=test_admin.id)
    db.add(file)
    await db.commit()
    kdv = KnowledgeDocumentVersion
    await db.execute(update(kdv).where(kdv.id == v1.id).values(
        source_file_id=file.id, mime_type="application/pdf"))
    await db.commit()
    assert (await _search(db, test_tenant.id, "gate closes")).hits
    # Soft-deleted without the hook: the eligibility check alone stops it.
    await db.execute(update(FileEntity).where(FileEntity.id == file.id)
                     .values(deleted_at=ks.datetime.now(ks.UTC)))
    await db.commit()
    assert (await _search(db, test_tenant.id, "gate closes")).no_answer


async def test_deleting_the_source_file_marks_versions_stale(db, test_tenant, test_admin):
    from app.services.file_service import get_file_service

    v1 = await publish_authored(db, test_admin, title="Gate times",
                                body="The gate closes at 07:45 sharp.")
    file = FileEntity(id=uuid.uuid4(), tenant_id=test_tenant.id, storage_path="k/c.pdf",
                      original_name="c.pdf", content_type="application/pdf", file_size=1,
                      file_category=FileCategory.DOCUMENT.value, uploaded_by=test_admin.id)
    db.add(file)
    await db.commit()
    await db.execute(update(KnowledgeDocumentVersion).where(KnowledgeDocumentVersion.id == v1.id)
                     .values(source_file_id=file.id, mime_type="application/pdf"))
    await db.commit()
    await get_file_service().delete_file(db, file.id)
    await db.commit()
    assert (await _fresh(v1.id)).stale_reason == "SOURCE_DELETED"
    assert "MARKED_STALE" in await _events(v1.id)
    assert (await _search(db, test_tenant.id, "gate closes")).no_answer
    with pytest.raises(ConflictException):
        await svc.renew_review(db, v1.id)


async def test_lifecycle_job_marks_and_notifies_once(db, test_tenant, test_admin):
    today = await _today(db, test_tenant.id)
    overdue = await publish_authored(db, test_admin, title="Overdue", body="Old rule text here.")
    fresh = await publish_authored(db, test_admin, title="Fresh", body="Current rule text here.")
    sourced = await publish_authored(db, test_admin, title="From PDF", body="Handbook rule.")
    file = FileEntity(id=uuid.uuid4(), tenant_id=test_tenant.id, storage_path="k/a.pdf",
                      original_name="a.pdf", content_type="application/pdf", file_size=1,
                      file_category=FileCategory.DOCUMENT.value, uploaded_by=test_admin.id,
                      deleted_at=ks.datetime.now(ks.UTC))
    db.add(file)
    await db.commit()
    kdv = KnowledgeDocumentVersion
    await db.execute(update(kdv).where(kdv.id == overdue.id)
                     .values(review_due_at=today - timedelta(days=1)))
    await db.execute(update(kdv).where(kdv.id == sourced.id)
                     .values(source_file_id=file.id, mime_type="application/pdf"))
    await db.commit()

    token = jobs._only_tenant.set(test_tenant.id)
    try:
        # Without the AI assistant the school is skipped: no marks, no nagging.
        assert await jobs.run_now("knowledge_lifecycle") == {}
        assert (await _fresh(overdue.id)).stale_reason is None
        await _set_ai_feature(db, test_tenant.id, True)
        first = await jobs.run_now("knowledge_lifecycle")
        second = await jobs.run_now("knowledge_lifecycle")
    finally:
        jobs._only_tenant.reset(token)
    assert first == {str(test_tenant.id): {"published": 0, "review_overdue": 1,
                                           "source_deleted": 1}}
    assert second == {}  # idempotent
    assert (await _fresh(overdue.id)).stale_reason == "REVIEW_OVERDUE"
    assert (await _fresh(sourced.id)).stale_reason == "SOURCE_DELETED"
    assert (await _fresh(fresh.id)).stale_reason is None
    async with async_session_factory() as s:
        notes = (await s.execute(select(Notification).where(
            Notification.tenant_id == test_tenant.id,
            Notification.notification_type == ks.NOTIFICATION_TYPE))).scalars().all()
    assert [n.user_id for n in notes] == [test_admin.id]
    assert "2" in notes[0].body and notes[0].reference_url.startswith("/settings/knowledge/")

    renewed = await svc.renew_review(db, overdue.id)
    assert renewed.stale_reason is None and renewed.review_due_at > today
    assert "REVIEW_RENEWED" in await _events(overdue.id)
    assert (await _search(db, test_tenant.id, "old rule text")).hits


# ---------------------------------------------------------------------------
# Search behaviour carried over from the article model
# ---------------------------------------------------------------------------

async def test_no_answer_reasons(db, test_tenant, test_admin, za):
    assert (await _search(db, test_tenant.id, "head lice")).reason == "NO_CONTENT"
    await publish_authored(db, test_admin, title="Head lice",
                           body="Children with head lice are treated before returning.")
    result = await _search(db, test_tenant.id, "When is the swimming gala at the aquarium?")
    assert result.no_answer and result.hits == () and result.reason == "BELOW_THRESHOLD"
    assert result.searched_languages == ("en", "af")
    empty = await _search(db, test_tenant.id, "what is the policy please")
    assert empty.no_answer and empty.reason == "EMPTY_QUERY"
    weak = await _search(db, test_tenant.id,
                         "returning library books parking tuckshop menu prices")
    assert weak.no_answer


async def test_one_word_topic_mentioned_once_in_the_body_is_found(db, test_tenant, test_admin):
    """"What is the school uniform?" reduces to "uniform"; a document whose
    title and headings don't say "uniform" and whose body mentions it once
    must still answer (Ollama evaluation finding, 2026-12-05)."""
    await publish_authored(
        db, test_admin, title="Parent Handbook",
        body="School hours. Gates open at 07:00 and classes run until 14:00. "
             "Uniform. Learners wear the navy school jersey, grey trousers or skirt and "
             "black school shoes. Lunch boxes. Please label lunch boxes.")
    result = await _search(db, test_tenant.id, "What is the school uniform?")
    assert [h.title for h in result.hits] == ["Parent Handbook"]
    assert "navy" in result.hits[0].excerpt
    # Two-word questions keep the stricter bar: one weak mention each is not enough.
    weak = await _search(db, test_tenant.id, "swimming uniform")
    assert weak.hits == () or weak.hits[0].title == "Parent Handbook"


def test_single_lexeme_queries_need_one_body_mention():
    from app.services.wa_bot.retrieval import keyword

    en = ks.SEARCH_CONFIGS["en"]
    assert keyword._min_rank(en, 1) == keyword.SINGLE_LEXEME_MIN_RANK == 0.4
    assert keyword._min_rank(en, 2) == en.min_rank == 0.75


async def test_afrikaans_search_folds_accents_and_corrects_typos(db, test_tenant, test_admin, za):
    await publish_authored(db, test_admin, title="Skooldrag", language="af",
                           body="Leerders dra 'n vlootblou baadjie en swart skoolskoene. "
                                "Reëls vir hare: netjies.")
    for q in ("Watter skooldrag moet leerders dra?", "skooldrag reels", "skoldrag"):
        result = await _search(db, test_tenant.id, q, "af")
        assert [h.title for h in result.hits] == ["Skooldrag"], q
        assert result.hits[0].language == "af"


async def test_cross_language_fallback(db, test_tenant, test_admin, za):
    await publish_authored(db, test_admin, title="Eisteddfod", language="af",
                           body="Alle leerders neem deel aan die eisteddfod in die tweede kwartaal.")
    result = await _search(db, test_tenant.id, "When is the eisteddfod?", "en")
    assert len(result.hits) == 1 and result.cross_language
    assert result.hits[0].cross_language and result.searched_languages == ("en", "af")
    assert result.query_language == "en"


async def test_one_hit_per_section_and_page_citations(db, test_tenant, test_admin):
    long_body = " ".join(f"Rule {i}: the library opens for reading at break on day {i}."
                         for i in range(60))
    v1 = await publish_authored(db, test_admin, title="Library", body=long_body)
    assert await svc.chunk_count(db, v1) > 2
    hits = (await _search(db, test_tenant.id, "library reading break")).hits
    assert len(hits) == 1 and hits[0].section_id is not None


async def test_conflicting_documents_both_cited_never_merged(db, test_tenant, test_admin):
    """Two published documents disagree: each hit is its own excerpt with
    its own document and version (the reviewer resolves it; §10.7)."""
    a = await publish_authored(db, test_admin, title="Uniform letter 2025",
                               body="Learners may wear sneakers on Fridays.")
    b = await publish_authored(db, test_admin, title="Parent Handbook uniform",
                               body="Learners never wear sneakers; black school shoes only.")
    hits = (await _search(db, test_tenant.id, "uniform sneakers rule")).hits
    assert {h.document_id for h in hits} == {a.document_id, b.document_id}
    assert all(h.excerpt and h.title for h in hits)


# ---------------------------------------------------------------------------
# Language rule and tenant isolation
# ---------------------------------------------------------------------------

async def test_afrikaans_refused_outside_south_africa(db, test_tenant, test_admin):
    with pytest.raises(ValidationException):
        await svc.create_authored(db, title="Skooldrag", body="Leerders dra baadjies.",
                                  language="af")


async def test_tenant_isolation(db, test_tenant, test_admin, other_school):
    word = "quokkaexcursion"
    mine = await publish_authored(db, test_admin, title=f"{word} trip",
                                  body=f"The {word} leaves at nine.")
    theirs = await publish_authored(db, other_school, title=f"{word} trip",
                                    body=f"The {word} leaves at ten.")
    with acting_as(other_school):
        other_result = await _search(db, other_school.tenant_id, word)
    assert [h.version_id for h in other_result.hits] == [theirs.id]
    result = await _search(db, test_tenant.id, word)
    assert [h.version_id for h in result.hits] == [mine.id]
    with pytest.raises(ForbiddenException):           # another school's id: refused
        await _search(db, other_school.tenant_id, word)
    with pytest.raises(Exception):
        await svc.get_version(db, theirs.id)
    with pytest.raises(Exception):
        await svc.submit(db, theirs.id)


async def test_rls_hides_other_schools_knowledge(db, test_tenant, test_admin, other_school,
                                                 probe_factory, enforce):  # noqa: F811
    word = "wombatfieldtrip"
    mine = await publish_authored(db, test_admin, title=word, body=f"The {word} is on Friday.")
    theirs = await publish_authored(db, other_school, title=word, body=f"The {word} is on Monday.")
    async with probe_factory() as s:
        with tenant_scope(test_tenant.id):
            # No tenant filter at all: RLS alone keeps the other school out.
            counts = {}
            for model in (KnowledgeDocument, KnowledgeDocumentVersion, KnowledgeSection,
                          KnowledgeChunk, KnowledgeEvent):
                tenants = set((await s.execute(select(model.tenant_id))).scalars().all())
                counts[model.__tablename__] = tenants
            versions = set((await s.execute(select(KnowledgeDocumentVersion.id))).scalars().all())
            result = await _search(s, test_tenant.id, word)
    assert all(t == {test_tenant.id} for t in counts.values()), counts
    assert mine.id in versions and theirs.id not in versions
    assert [h.version_id for h in result.hits] == [mine.id]


async def test_composite_keys_refuse_cross_school_links(db, test_tenant, test_admin, other_school):
    """A chunk / section / version can never point at another school's row."""
    from sqlalchemy.exc import IntegrityError

    tid = test_tenant.id
    theirs = await publish_authored(db, other_school, title="Theirs", body="Their text here.")
    theirs_id = theirs.id
    db.add(KnowledgeSection(id=uuid.uuid4(), tenant_id=tid, version_id=theirs_id,
                            ordinal=9, body="smuggled"))
    with pytest.raises(IntegrityError):
        await db.commit()
    await db.rollback()
    doc = KnowledgeDocument(id=uuid.uuid4(), tenant_id=tid, title="Mine",
                            language="en", origin="AUTHORED", published_version_id=theirs_id)
    db.add(doc)
    with pytest.raises(IntegrityError):
        await db.commit()
    await db.rollback()


async def test_duplicate_sha_is_unique_per_school_only(db, test_tenant, test_admin, other_school):
    from sqlalchemy.exc import IntegrityError

    sha = "a" * 64
    today = await _today(db, test_tenant.id)

    async def add(tenant_id, user_id):
        doc = KnowledgeDocument(id=uuid.uuid4(), tenant_id=tenant_id, title="Handbook",
                                language="en", origin="UPLOAD", created_by=user_id)
        db.add(doc)
        await db.flush()
        db.add(KnowledgeDocumentVersion(id=uuid.uuid4(), tenant_id=tenant_id, document_id=doc.id,
                                        version_no=1, status="UPLOADED", content_sha256=sha,
                                        effective_from=today, review_due_at=today))
        await db.commit()

    await add(test_tenant.id, test_admin.id)
    await add(other_school.tenant_id, other_school.id)      # another school: fine
    with pytest.raises(IntegrityError, match="uq_kdv_sha256"):
        await add(test_tenant.id, test_admin.id)
    await db.rollback()
    async with async_session_factory() as s:
        n = (await s.execute(select(func.count()).select_from(KnowledgeDocumentVersion).where(
            KnowledgeDocumentVersion.content_sha256 == sha))).scalar_one()
    assert n == 2
