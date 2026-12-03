"""``photos`` (DELIVERABLE) and ``contact_school`` (DRAFT).

photos: ``photo_service.get_photo_shares`` under the parent's viewer
context (class shares while the child was in the class, plus shares
the child is tagged in). Returns one ``photo`` recipe per image (at most
10); the outbound dispatcher downloads and uploads at send time, so no
bytes or signed URLs live in the plan.

contact_school: the AI drafts, the parent confirms. It calls
``whatsapp_contact_flow.draft_from_ai`` — the same draft + Send / Edit /
Cancel flow the legacy AI path uses (it stores the 30-minute contact
session); nothing reaches the school until the parent taps Send.
"""

from __future__ import annotations

import uuid
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.services.wa_bot.capabilities import _common as c
from app.services.wa_bot.capabilities.registry import (
    CapabilityCall,
    CapabilityKind,
    CapabilitySpec,
    register,
)
from app.services.wa_bot.capabilities.runtime import CapabilityResult, Deliverable, FactSpec
from app.services.wa_bot.errors import CapabilityError, ErrorCode
from app.services.wa_bot.plan import photo_recipe

PHOTO_TYPES = ("image/jpeg", "image/png")
MAX_PHOTOS = 10
CAPTION_MAX = 200


class PhotosRequest(BaseModel):
    model_config = c.STRICT

    limit: int = Field(default=3, ge=1, le=MAX_PHOTOS)


class PhotoItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    file_entity_id: uuid.UUID
    student_id: uuid.UUID
    caption: str | None
    recipe: Any


class PhotosResult(CapabilityResult):
    photos: tuple[PhotoItem, ...]

    def facts(self, locale: str) -> tuple[FactSpec, ...]:
        return (c.count_fact("photo_count", len(self.photos)),)

    def deliverables(self) -> tuple[Deliverable, ...]:
        return tuple(Deliverable(part_kind="image", recipe=p.recipe, caption=p.caption)
                     for p in self.photos)


async def _photos(call: CapabilityCall) -> PhotosResult:
    from sqlalchemy import select

    from app.models import Student
    from app.services.photo_service import get_photo_service

    limit = call.request.limit
    shares, _total = await get_photo_service().get_photo_shares(call.session, page=1, page_size=5)
    by_class: dict[uuid.UUID, uuid.UUID] = {}
    for ref in call.context.children:
        class_id = (await call.session.execute(
            select(Student.class_id).where(Student.id == ref.student_id,
                                           Student.tenant_id == call.context.tenant_id)
        )).scalar_one_or_none()
        if class_id is not None:
            by_class.setdefault(class_id, ref.student_id)
    own = {ref.student_id for ref in call.context.children}
    photos: list[PhotoItem] = []
    for share in shares:
        # The child this share is for: a tagged child of this parent, else
        # the child in the share's class, else the first child (visibility
        # was already decided by the service).
        tagged = next((t.student_id for t in (share.tags or []) if t.student_id in own), None)
        student_id = tagged or by_class.get(share.class_id) or (
            call.context.children[0].student_id if call.context.children else None)
        if student_id is None:
            break
        caption = (share.caption or "")[:CAPTION_MAX] or None
        for psf in share.files or []:
            if len(photos) >= limit:
                break
            fe = psf.file_entity
            # A teacher may remove one photo from a share (e.g. no photo
            # consent): soft-deleted files are never sent.
            if fe is None or fe.deleted_at is not None or fe.content_type not in PHOTO_TYPES:
                continue
            photos.append(PhotoItem(
                file_entity_id=fe.id, student_id=student_id, caption=caption,
                recipe=photo_recipe(student_id=student_id, file_entity_id=fe.id,
                                    parent_id=call.context.user_id,
                                    tenant_id=call.context.tenant_id, caption=caption),
            ))
        if len(photos) >= limit:
            break
    if not photos:
        raise CapabilityError(ErrorCode.NO_DATA, "no recent photos")
    return PhotosResult(photos=tuple(photos))


TOPICS = ("ABSENCE", "LEARNING", "WELLBEING", "FEES", "TRANSPORT", "OTHER")


class ContactRequest(BaseModel):
    model_config = c.STRICT

    topic: Literal["ABSENCE", "LEARNING", "WELLBEING", "FEES", "TRANSPORT", "OTHER"]
    message: str = Field(min_length=1, max_length=2000)


class ContactDraftResult(CapabilityResult):
    drafted: bool
    reason: str | None
    recipients: str | None
    draft_reply: Any = None          # ButtonReply with Send / Edit / Cancel

    def model_summary(self) -> dict[str, Any]:
        if self.drafted:
            return {"drafted": True, "requires_confirmation": True,
                    "note": "Nothing has been sent. The parent must tap Send."}
        return {"drafted": False, "reason": self.reason}


async def _contact_school(call: CapabilityCall) -> ContactDraftResult:
    from app.models import User
    from app.services import whatsapp_contact_flow

    parent = await call.session.get(User, call.context.user_id)
    if parent is None:
        raise CapabilityError(ErrorCode.NOT_ALLOWED, "parent missing")
    confirm, result = await whatsapp_contact_flow.draft_from_ai(
        call.session, parent, child_id=call.child.student_id,
        topic=call.request.topic, message=call.request.message,
    )
    if confirm is None:
        reason = str(result.get("reason") or "not_available")
        if reason == "not_available":
            raise CapabilityError(ErrorCode.FEATURE_DISABLED, "contact the school off")
        if reason == "rate_limited":
            raise CapabilityError(ErrorCode.LIMIT_REACHED, "contact rate limit")
        return ContactDraftResult(drafted=False, reason=reason, recipients=None)
    return ContactDraftResult(drafted=True, reason=None, recipients=result.get("recipients"),
                              draft_reply=confirm)


PHOTOS = register(CapabilitySpec(
    name="photos", kind=CapabilityKind.DELIVERABLE, request_model=PhotosRequest,
    result_model=PhotosResult, handler=_photos,
))
CONTACT_SCHOOL = register(CapabilitySpec(
    name="contact_school", kind=CapabilityKind.DRAFT, request_model=ContactRequest,
    result_model=ContactDraftResult, handler=_contact_school, child_scoped=True,
))
