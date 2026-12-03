"""Corrections: tell the parent when a promised document or photo failed
(design §15.7).

Trigger: a document/image part ends ``FAILED`` (any reason, including
``UNCERTAIN``) or ``EXPIRED``, or its delivery status settles at ``FAILED``,
while an earlier text part of the same inbound was ``ACCEPTED`` (the parent
read "here's the invoice" and never got it). If the text failed and the
document arrived, there is nothing to correct.

Idempotent by construction:

- the correction is a new part with ``dedupe_key = 'correction:<failed_part_id>'``,
  inserted ``ON CONFLICT DO NOTHING``, so one failed part gets at most one
  correction however often (sync failure, async receipt, concurrent
  workers) the failure is reported;
- at most ``MAX_CORRECTIONS_PER_INBOUND`` per inbound (a per-inbound
  transaction advisory lock serialises the count); the last one allowed
  names every failed attachment of the inbound still uncorrected, and an
  attachment that fails after it was planned is added to it while it is
  still PENDING (it queues behind the inbound's remaining parts), so the
  rest are folded into it;
- a correction queues right after its inbound's parts (it takes the failed
  part's ``created_at``) unless a part for the number may be mid-call;
- only while the 24-hour window is open; a correction is never corrected.

``legacy_correction_reply`` is the Phase 0 equivalent for the legacy
``_send_reply`` path (flag off).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Tenant, User, WhatsAppOutboundMessage
from app.models.whatsapp_outbound import DeliveryStatus, PartState
from app.services.wa_bot.outbound import gates
from app.services.wa_bot.outbound.parts import NOTIFY_SEND_SQL
from app.services.wa_bot.outbound.window import window_closes_at, window_open
from app.services.wa_bot.plan import MEDIA_KINDS, PartKind
from app.services.wa_bot.timing import MAX_CORRECTIONS_PER_INBOUND

logger = logging.getLogger(__name__)

CORRECTION_PREFIX = "correction:"
SUPPORTED_LANGUAGES = ("en", "af")

_TEXT_KINDS = frozenset({
    PartKind.TEXT.value, PartKind.INTERACTIVE_BUTTONS.value, PartKind.INTERACTIVE_LIST.value,
})

# What failed, per language: (noun phrase, retry keyword, web path).
_THINGS: dict[str, dict[str, tuple[str, str, str]]] = {
    "en": {
        "invoice_pdf": ("the invoice PDF", "invoice", "billing"),
        "report_pdf": ("the report PDF", "report", "reports"),
        "photo": ("the photo", "photos", "photos"),
        "document": ("the document", "menu", ""),
        "image": ("the picture", "menu", ""),
    },
    "af": {
        "invoice_pdf": ("die faktuur-PDF", "invoice", "billing"),
        "report_pdf": ("die verslag-PDF", "report", "reports"),
        "photo": ("die foto", "photos", "photos"),
        "document": ("die dokument", "menu", ""),
        "image": ("die prent", "menu", ""),
    },
}
_AND = {"en": " and ", "af": " en "}
_TEMPLATE = {
    "en": "I couldn't send {things} just now. Reply *{keyword}* to try again, or open it at {url}.",
    "af": ("Ek kon nie nou {things} stuur nie. Antwoord *{keyword}* om weer te probeer, "
           "of maak dit oop by {url}."),
}
_SITE = "classup.co.za"


def _language(lang: str | None) -> str:
    code = (lang or "").strip().lower()[:2]
    return code if code in SUPPORTED_LANGUAGES else "en"


def correction_text(failed: list[str], language: str | None) -> str:
    """The fixed, translated correction for the failed attachment(s).

    ``failed`` holds recipe names (``invoice_pdf``, ``report_pdf``,
    ``photo``) or, without a recipe, the part kind (``document``/``image``).
    """
    lang = _language(language)
    things = _THINGS[lang]
    names = [n if n in things else "document" for n in failed] or ["document"]
    seen: list[str] = []
    for n in names:
        if n not in seen:
            seen.append(n)
    phrases = [things[n][0] for n in seen]
    if len(phrases) > 1:
        joined = ", ".join(phrases[:-1]) + _AND[lang] + phrases[-1]
    else:
        joined = phrases[0]
    _noun, keyword, path = things[seen[0]]
    url = f"{_SITE}/{path}" if path else _SITE
    return _TEMPLATE[lang].format(things=joined, keyword=keyword, url=url)


def legacy_correction_reply(failed_kind: str | Sequence[str], locale: str | None):
    """Phase 0: the correction the legacy ``_send_reply`` sends after a
    document or image part failed. ``failed_kind``: ``document`` / ``image``
    (the legacy reply kinds) or a recipe name, or several of them (one
    correction names every failed attachment of a reply). Returns a
    ``TextReply``."""
    from app.services.whatsapp_menu_bot import TextReply

    failed = [failed_kind] if isinstance(failed_kind, str) else list(failed_kind)
    return TextReply(body=correction_text(failed, locale))


def correction_dedupe_key(failed_part_id: uuid.UUID) -> str:
    return f"{CORRECTION_PREFIX}{failed_part_id}"


def _failed_name(part: WhatsAppOutboundMessage) -> str:
    recipe = (part.payload or {}).get("recipe")
    return str(recipe) if recipe else str(part.kind or "document")


def needs_correction(part: WhatsAppOutboundMessage) -> bool:
    """The part is a media part that the parent will not get."""
    if part.kind not in MEDIA_KINDS or part.correction_of_part_id is not None:
        return False
    if part.state in (PartState.FAILED.value, PartState.EXPIRED.value):
        return True
    return (
        part.state == PartState.ACCEPTED.value
        and part.delivery_status == DeliveryStatus.FAILED.value
        and not part.status_conflict
    )


async def _language_for(session: AsyncSession, part: WhatsAppOutboundMessage) -> str:
    user = await session.get(User, part.target_user_id) if part.target_user_id else None
    if user is not None and user.language:
        return _language(user.language)
    tenant = await session.get(Tenant, part.tenant_id) if part.tenant_id else None
    if tenant is not None:
        return _language((tenant.settings or {}).get("language"))
    return "en"


_NAMES_KEY = "names"
_FOLDED_KEY = "folded_part_ids"
# Parts in these states may be mid-call: a correction never queues ahead of them.
_IN_FLIGHT = (PartState.SENDING.value, PartState.UNKNOWN.value)


def _folded_ids(correction: WhatsAppOutboundMessage) -> set[uuid.UUID]:
    out: set[uuid.UUID] = set()
    for raw in (correction.payload or {}).get(_FOLDED_KEY) or ():
        try:
            out.add(uuid.UUID(str(raw)))
        except ValueError:
            continue
    return out


async def _fold_into_last(
    session: AsyncSession,
    corrections: list[WhatsAppOutboundMessage],
    failed_part: WhatsAppOutboundMessage,
    *,
    now: datetime,
) -> uuid.UUID | None:
    """The cap is reached: add ``failed_part`` to the last correction while
    it is still waiting to be sent (it queues behind the inbound's other
    parts, so a later attachment's failure usually lands before it goes).
    Once it has been claimed the failure can no longer be told; logged."""
    last = max(corrections, key=lambda p: (p.part_seq or 0, p.created_at))
    last = (await session.execute(
        select(WhatsAppOutboundMessage)
        .where(WhatsAppOutboundMessage.id == last.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )).scalar_one()
    if failed_part.id == last.correction_of_part_id or failed_part.id in _folded_ids(last):
        return last.id
    if last.state != PartState.PENDING.value:
        logger.info("wa-out: correction cap reached for inbound %s and the last correction "
                    "is %s; failed part %s not told", failed_part.inbound_message_id,
                    last.state, failed_part.id)
        return None
    payload = dict(last.payload or {})
    names = list(payload.get(_NAMES_KEY) or [payload.get("corrects") or "document"])
    names.append(_failed_name(failed_part))
    folded = [str(x) for x in payload.get(_FOLDED_KEY) or []] + [str(failed_part.id)]
    payload[_NAMES_KEY] = names
    payload[_FOLDED_KEY] = folded
    last.payload = payload
    last.body_text = correction_text(names, await _language_for(session, failed_part))
    last.updated_at = now
    await session.flush()
    logger.info("wa-out: failed part %s folded into correction %s", failed_part.id, last.id)
    return last.id


async def _queue_position(
    session: AsyncSession, failed_part: WhatsAppOutboundMessage, *, now: datetime,
) -> datetime:
    """``created_at`` for a new correction. Parts go out per recipient by
    ``(created_at, part_seq)``, so taking the failed part's ``created_at``
    (and the next ``part_seq``) queues the correction right after its own
    inbound's parts, ahead of later inbounds' replies. That is only safe
    while nothing else for the number may be mid-call; otherwise (a
    receipt reported the failure after later parts started) it queues
    now. The per-number lock the claims take makes the check stable."""
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
        {"k": f"wa-out:{failed_part.to_phone}"},
    )
    busy = (await session.execute(
        select(func.count()).select_from(WhatsAppOutboundMessage).where(
            WhatsAppOutboundMessage.to_phone == failed_part.to_phone,
            WhatsAppOutboundMessage.id != failed_part.id,
            WhatsAppOutboundMessage.state.in_(_IN_FLIGHT),
        )
    )).scalar_one()
    if busy or failed_part.created_at is None:
        return now
    return failed_part.created_at


async def maybe_correct(
    session: AsyncSession, failed_part: WhatsAppOutboundMessage, *, now: datetime,
) -> uuid.UUID | None:
    """Insert the correction for ``failed_part`` when one is due (no commit;
    the caller's transaction commits). Returns the correction's id (new or
    existing), or None when no correction applies."""
    if not needs_correction(failed_part) or failed_part.inbound_message_id is None:
        return None
    inbound_id = failed_part.inbound_message_id
    key = correction_dedupe_key(failed_part.id)

    # Serialise corrections per inbound so the cap holds under concurrency.
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
        {"k": f"wa-corr:{inbound_id}"},
    )
    existing = (await session.execute(
        select(WhatsAppOutboundMessage.id).where(WhatsAppOutboundMessage.dedupe_key == key)
    )).scalar_one_or_none()
    if existing is not None:
        return existing

    text_accepted = (await session.execute(
        select(func.count()).select_from(WhatsAppOutboundMessage).where(
            WhatsAppOutboundMessage.inbound_message_id == inbound_id,
            WhatsAppOutboundMessage.kind.in_(_TEXT_KINDS),
            WhatsAppOutboundMessage.part_seq < (failed_part.part_seq or 0),
            WhatsAppOutboundMessage.state == PartState.ACCEPTED.value,
        )
    )).scalar_one()
    if not text_accepted:
        return None

    closes_at = await window_closes_at(session, failed_part.to_phone)
    if not window_open(closes_at, now):
        logger.info("wa-out: no correction for part %s: window closed", failed_part.id)
        return None

    siblings = (await session.execute(
        select(WhatsAppOutboundMessage).where(
            WhatsAppOutboundMessage.inbound_message_id == inbound_id,
        )
    )).scalars().all()
    corrections = [p for p in siblings if p.kind == PartKind.CORRECTION.value]
    if len(corrections) >= MAX_CORRECTIONS_PER_INBOUND:
        return await _fold_into_last(session, corrections, failed_part, now=now)

    corrected = {p.correction_of_part_id for p in corrections}
    for c in corrections:
        corrected.update(_folded_ids(c))
    failed_names = [_failed_name(failed_part)]
    folded_ids: list[str] = []
    if len(corrections) == MAX_CORRECTIONS_PER_INBOUND - 1:
        # The last correction allowed: fold in every other failed attachment.
        for p in sorted(siblings, key=lambda s: s.part_seq or 0):
            if p.id != failed_part.id and p.id not in corrected and needs_correction(p):
                failed_names.append(_failed_name(p))
                folded_ids.append(str(p.id))

    body = correction_text(failed_names, await _language_for(session, failed_part))
    gate = (failed_part.payload or {}).get(gates.GATE_KEY)
    payload: dict[str, Any] = {
        "corrects": _failed_name(failed_part),
        _NAMES_KEY: failed_names,
        _FOLDED_KEY: folded_ids,
    }
    if isinstance(gate, dict):
        payload[gates.GATE_KEY] = gate
    next_seq = max((p.part_seq or 0) for p in siblings) + 1
    created_at = await _queue_position(session, failed_part, now=now)
    new_id = uuid.uuid4()
    inserted = (await session.execute(
        pg_insert(WhatsAppOutboundMessage)
        .values(
            id=new_id,
            tenant_id=failed_part.tenant_id,
            target_user_id=failed_part.target_user_id,
            to_phone=failed_part.to_phone,
            message_type="text",
            body_text=body,
            inbound_message_id=inbound_id,
            state=PartState.PENDING.value,
            delivery_status=DeliveryStatus.NONE.value,
            part_seq=next_seq,
            kind=PartKind.CORRECTION.value,
            dedupe_key=key,
            payload=payload,
            duplicate_tolerant=True,
            deliver_before=closes_at,
            correction_of_part_id=failed_part.id,
            attempts=0,
            created_at=created_at,
            updated_at=now,
        )
        .on_conflict_do_nothing(
            index_elements=["dedupe_key"], index_where=text("dedupe_key IS NOT NULL"),
        )
        .returning(WhatsAppOutboundMessage.id)
    )).scalar_one_or_none()
    if inserted is None:
        return (await session.execute(
            select(WhatsAppOutboundMessage.id).where(WhatsAppOutboundMessage.dedupe_key == key)
        )).scalar_one_or_none()
    await session.execute(NOTIFY_SEND_SQL)
    logger.info("wa-out: correction %s planned for failed part %s (inbound %s)",
                inserted, failed_part.id, inbound_id)
    await _record_retry_shortcut(session, failed_part, closes_at=closes_at, now=now)
    return inserted


# The DELIVERABLE capability a failed recipe is retried with ("Reply
# *invoice* to try again", design §15.7).
_RETRY_CAPABILITY: dict[str, str] = {
    "invoice_pdf": "invoice_pdf",
    "report_pdf": "report_pdf",
    "photo": "photos",
}


async def _record_retry_shortcut(session: AsyncSession, failed_part: WhatsAppOutboundMessage,
                                 *, closes_at: datetime | None, now: datetime) -> None:
    """Store the correction's retry keyword as the parent's pending state
    (``conversation.record_retry_shortcut``). In a savepoint: the
    correction itself matters more than the shortcut, so a failure here
    is logged and the correction still commits."""
    from app.services.wa_bot import conversation
    from app.services.wa_bot.claims import log_failure

    payload = failed_part.payload or {}
    capability = _RETRY_CAPABILITY.get(str(payload.get("recipe")))
    student_id = payload.get("student_id")
    if (capability is None or student_id is None or failed_part.tenant_id is None
            or failed_part.target_user_id is None):
        return
    keywords = {things[str(payload["recipe"])][1] for things in _THINGS.values()}
    try:
        async with session.begin_nested():
            await conversation.record_retry_shortcut(
                session, tenant_id=failed_part.tenant_id, user_id=failed_part.target_user_id,
                capability=capability, student_id=uuid.UUID(str(student_id)),
                keywords=sorted(keywords), now=now, window_closes_at=closes_at,
            )
    except Exception as exc:
        log_failure(logger, f"wa-out: retry shortcut for part {failed_part.id} not recorded",
                    exc)
