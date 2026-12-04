"""The eligibility predicate (design §9.6): the only knowledge content
retrieval can return.

A chunk is eligible when, for this school:

* its document is not deleted or archived, and the document's
  ``published_version_id`` is the chunk's version;
* that version is ``PUBLISHED``, not deleted, ``stale_reason`` null,
  ``effective_from <= today <= coalesce(effective_to, ∞)`` and
  ``review_due_at >= today`` (``today`` = the school's local date);
* the chunk's ``generation`` is the version's ``index_generation``;
* the source file, for an uploaded version, still exists;
* the chunk's language is one the school may use.

Every condition carries ``tenant_id = :tenant_id`` on every table (RLS is
the second control, composite foreign keys the third).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import date

from sqlalchemy import and_, exists, or_, select

from app.models.file_entity import FileEntity
from app.models.knowledge import (
    KnowledgeChunk,
    KnowledgeDocument,
    KnowledgeDocumentVersion,
    KnowledgeSection,
    VersionStatus,
)

C, V, D, S = KnowledgeChunk, KnowledgeDocumentVersion, KnowledgeDocument, KnowledgeSection


def eligible_select(tenant_id: uuid.UUID, languages: Sequence[str], today: date, *columns,
                    with_section: bool = False):
    """``SELECT columns FROM chunks JOIN versions JOIN documents [JOIN
    sections] WHERE <eligible>``."""
    query = (
        select(*columns).select_from(C)
        .join(V, and_(V.tenant_id == C.tenant_id, V.id == C.version_id,
                      V.index_generation == C.generation))
        .join(D, and_(D.tenant_id == V.tenant_id, D.published_version_id == V.id))
    )
    if with_section:
        query = query.join(S, and_(S.tenant_id == C.tenant_id, S.id == C.section_id))
    return query.where(*conditions(tenant_id, languages, today))


def conditions(tenant_id: uuid.UUID, languages: Sequence[str], today: date) -> list:
    return [
        C.tenant_id == tenant_id,
        V.tenant_id == tenant_id,
        D.tenant_id == tenant_id,
        C.language.in_(list(languages)),
        D.deleted_at.is_(None),
        D.archived_at.is_(None),
        V.deleted_at.is_(None),
        V.status == VersionStatus.PUBLISHED.value,
        V.stale_reason.is_(None),
        V.effective_from <= today,
        or_(V.effective_to.is_(None), V.effective_to >= today),
        V.review_due_at >= today,
        or_(
            # Authored: no file. An upload whose file row was removed
            # (FK set null) keeps its mime type and is not served.
            and_(V.source_file_id.is_(None), V.mime_type.is_(None)),
            exists().where(FileEntity.tenant_id == tenant_id,
                           FileEntity.id == V.source_file_id,
                           FileEntity.deleted_at.is_(None)),
        ),
    ]


async def any_eligible(session, tenant_id: uuid.UUID, languages: Sequence[str],
                       today: date) -> bool:
    row = (await session.execute(
        eligible_select(tenant_id, languages, today, C.id).limit(1)
    )).first()
    return row is not None
