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
  names every failed attachment of the inbound still uncorrected, so the
  rest are folded into it;
- only while the 24-hour window is open; a correction is never corrected.

``legacy_correction_reply`` is the Phase 0 equivalent for the legacy
``_send_reply`` path (flag off).
"""

from __future__ import annotations

import logging
import uuid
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


def legacy_correction_reply(failed_kind: str, locale: str | None):
    """Phase 0: the correction the legacy ``_send_reply`` sends after a
    document or image part failed. ``failed_kind``: ``document`` / ``image``
    (the legacy reply kinds) or a recipe name. Returns a ``TextReply``."""
    from app.services.whatsapp_menu_bot import TextReply

    return TextReply(body=correction_text([failed_kind], locale))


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
        logger.info("wa-out: correction cap reached for inbound %s (part %s folded)",
                    inbound_id, failed_part.id)
        return None

    corrected = {p.correction_of_part_id for p in corrections}
    failed_names = [_failed_name(failed_part)]
    if len(corrections) == MAX_CORRECTIONS_PER_INBOUND - 1:
        # The last correction allowed: fold in every other failed attachment.
        for p in sorted(siblings, key=lambda s: s.part_seq or 0):
            if p.id != failed_part.id and p.id not in corrected and needs_correction(p):
                failed_names.append(_failed_name(p))

    body = correction_text(failed_names, await _language_for(session, failed_part))
    gate = (failed_part.payload or {}).get(gates.GATE_KEY)
    payload: dict[str, Any] = {"corrects": _failed_name(failed_part)}
    if isinstance(gate, dict):
        payload[gates.GATE_KEY] = gate
    next_seq = max((p.part_seq or 0) for p in siblings) + 1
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
            created_at=now,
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
    return inserted
