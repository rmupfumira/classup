"""WhatsApp webhook API endpoints.

Inbound flow — the webhook only acknowledges; the worker answers (F-13):

  Webhook (request):
  1. Verified via HMAC-SHA256 of the raw body (X-Hub-Signature-256)
     using the Meta app secret configured in /admin/whatsapp-settings
     (or the WHATSAPP_APP_SECRET env var). Fails closed: no secret, no
     header or a bad signature is a 403.
  2. Messages not addressed to our configured ``phone_number_id`` are
     ignored (F-16).
  3. Stored in whatsapp_inbound_messages and COMMITTED, deduplicated on
     Meta's message id (or a hash of sender + timestamp + text when Meta
     sent none). A Meta retry hits the unique index and is dropped.
  4. ``enqueue("whatsapp_inbound", inbound_id=…)`` — the arq worker runs
     it, or this process does when Redis is missing / down. 200 returned.

  With ``WA_PIPELINE_V2`` (design §14, §16): step 3 also stores Meta's
  timestamp (``provider_ts``) and runs ``NOTIFY wa_work`` in the same
  transaction; step 4 is gone (nothing depends on Redis). The worker's
  inbound dispatcher (``app.services.wa_bot.inbound_dispatcher``) claims
  the row. Delivery receipts are stored for the outbound dispatcher
  instead of being discarded. Rows answered by the job below get
  ``status`` DONE / SKIPPED along with ``processed_at`` either way.

  Job (``process_stored_inbound``):
  5. Per-sender lock (``wa:lock:<digits>``) so two quick messages are
     handled in order, one at a time; the row is claimed (processed_at)
     so it is answered at most once.
  6. Sender matched EXACTLY on the digits of users.whatsapp_phone
     (app.services.whatsapp_identity): verified parent wins, several
     verified parents get a "Which school?" picker, staff get a neutral
     parent-only reply, STOP / START apply to every matched account.
  7. Dispatched to the bot (OFF / MENU / AI, app.services.whatsapp_bot)
     and the reply sent with bounded retries; auto_replied is only true
     when Meta returned a message id.
"""

import hashlib
import hmac
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db, get_db_context
from app.models import Tenant, User, WhatsAppInboundMessage
from app.models.whatsapp_inbound import InboundStatus
from app.services import whatsapp_identity as wa_identity
from app.services.wa_bot import claims as wa_claims
from app.services.wa_bot import notify as wa_notify
from app.services import whatsapp_verification as wa_verify
from app.utils.rls import rls_bypass, tenant_scope, without_bypass
from app.services.whatsapp_bot import BotMode, _is_start, _is_stop, handle_inbound_message
from app.services.whatsapp_menu_bot import (
    ButtonReply, DocumentReply, ImageReply, ListReply, MultiReply, TextReply,
)
from app.services.whatsapp_service import (
    get_config,
    get_whatsapp_service_from_db,
    mask_phone,
    parse_webhook_messages,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/whatsapp", tags=["whatsapp"])

INBOUND_JOB = "whatsapp_inbound"
# Earlier unanswered messages from the same number that a job also
# handles (in order) before its own — older ones are left alone.
CATCH_UP_WINDOW = timedelta(hours=1)
# Catching up on a backlog answers only the newest message; older ones
# that are just menu taps / greetings are marked skipped with this reason.
SUPERSEDED = "superseded by a newer message"
# A reply this much later than the parent's message opens with an apology.
SLOW_REPLY_AFTER = timedelta(minutes=2)
SLOW_REPLY_TEXT = "Sorry for the slow reply."
# A job that can't get the sender lock is queued again this many times.
MAX_LOCK_RETRIES = 5
LOCK_RETRY_DEFER_SECONDS = 5.0


@router.get("/webhook")
async def verify_webhook(
    hub_mode: str = Query(None, alias="hub.mode"),
    hub_verify_token: str = Query(None, alias="hub.verify_token"),
    hub_challenge: str = Query(None, alias="hub.challenge"),
    db: AsyncSession = Depends(get_db),
):
    """Meta webhook verification handshake.

    When the super admin registers our webhook URL in the Meta Developer
    Console, Meta hits this endpoint with a `hub.verify_token` value that
    must match what's saved in /admin/whatsapp-settings. If it does, we
    echo the `hub.challenge` back verbatim.
    """
    cfg = await get_config(db)
    token_matches = bool(cfg.verify_token) and hmac.compare_digest(
        (hub_verify_token or "").encode(), cfg.verify_token.encode(),
    )
    if hub_mode == "subscribe" and token_matches:
        logger.info("WhatsApp webhook verified successfully")
        return Response(content=hub_challenge or "", media_type="text/plain")

    logger.warning(
        "WhatsApp webhook verification failed: mode=%s token_matches=%s "
        "token_configured=%s",
        hub_mode, token_matches, bool(cfg.verify_token),
    )
    raise HTTPException(status_code=403, detail="Verification failed")


@router.post("/webhook")
async def receive_webhook(request: Request, db: AsyncSession = Depends(get_db)):
    """Receive inbound events from Meta (messages + delivery receipts).

    Only verifies, stores and queues — the bot runs in the worker. Returns
    200 once every message is stored; a storage failure returns 503 so
    Meta retries (the unique index makes the retry safe).
    """
    service = await get_whatsapp_service_from_db(db)

    # Get raw body for signature verification
    body_bytes = await request.body()

    # Verify the HMAC signature Meta puts in X-Hub-Signature-256. This is
    # the ONLY thing proving the request came from Meta (the route is
    # exempt from auth), so it fails closed: no app secret configured,
    # no header, or a wrong signature all get a 403 before anything is
    # parsed or stored.
    if not service.app_secret:
        logger.warning(
            "WhatsApp webhook rejected: no Meta app secret configured "
            "(set it at /admin/whatsapp-settings)"
        )
        raise HTTPException(status_code=403, detail="Webhook not configured")
    signature = request.headers.get("X-Hub-Signature-256") or ""
    if not signature or not service.verify_webhook_signature(body_bytes, signature):
        logger.warning(
            "WhatsApp webhook rejected: %s signature",
            "missing" if not signature else "invalid",
        )
        raise HTTPException(status_code=403, detail="Invalid signature")

    # Parse the exact bytes we verified (not a second read of the request).
    try:
        body = json.loads(body_bytes)
    except Exception as e:
        logger.error(f"Failed to parse WhatsApp webhook body: {e}")
        raise HTTPException(status_code=400, detail="Invalid JSON")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Invalid JSON")

    # Meta also fires webhooks for delivery / read receipts — those don't
    # have "messages" set, only "statuses". parse_webhook_message returns []
    # for those, which is exactly what we want (no-op).
    v2 = settings.wa_pipeline_v2
    storage_failed = False
    # WA_PIPELINE_V2: delivery receipts are stored (deduplicated) for the
    # outbound dispatcher. Without the flag they are discarded as before.
    receipts_body = _receipts_for_us(body, service.phone_number_id) if v2 else None
    if receipts_body is not None:
        try:
            stored = await _ingest_receipts(receipts_body)
            logger.info("Stored %d WhatsApp delivery receipt(s)", stored)
        except Exception:
            logger.exception("Could not store WhatsApp delivery receipts")
            storage_failed = True

    messages = service.parse_webhook_message(body)
    if not messages:
        if storage_failed:
            raise HTTPException(status_code=503, detail="Could not store receipts")
        return {"status": "ok"}

    from app.jobs import enqueue

    logger.info(f"Received {len(messages)} WhatsApp message(s)")
    for msg in messages:
        if not _addressed_to_us(msg, service.phone_number_id):
            continue
        try:
            inbound_id = await ingest_inbound_message(msg, body)
        except Exception:
            logger.exception(
                "Could not store WhatsApp message from %s", mask_phone(msg.get("from_phone")),
            )
            storage_failed = True
            continue
        # With WA_PIPELINE_V2 the insert already NOTIFYed the dispatcher
        # (same transaction): nothing is queued in Redis.
        if inbound_id is not None and not v2:
            await enqueue(INBOUND_JOB, inbound_id=str(inbound_id))

    if storage_failed:
        raise HTTPException(status_code=503, detail="Could not store message")
    return {"status": "ok"}


def _has_statuses(body: dict) -> bool:
    """True when the webhook body carries delivery receipts."""
    for entry in body.get("entry") or []:
        if not isinstance(entry, dict):
            continue
        for change in entry.get("changes") or []:
            value = (change or {}).get("value") if isinstance(change, dict) else None
            if isinstance(value, dict) and value.get("statuses"):
                return True
    return False


def _receipts_for_us(body: dict, configured_id: str | None) -> dict | None:
    """The webhook body cut down to the delivery receipts for our
    configured business number (``value.metadata.phone_number_id``), or
    None when there are none. Receipts for another number on the same
    Meta app are dropped, as its messages are (``_addressed_to_us``)."""
    if not _has_statuses(body):
        return None
    entries: list[dict] = []
    dropped = 0
    for entry in body.get("entry") or []:
        if not isinstance(entry, dict):
            continue
        changes = []
        for change in entry.get("changes") or []:
            value = (change or {}).get("value") if isinstance(change, dict) else None
            if not isinstance(value, dict) or not value.get("statuses"):
                continue
            target = (value.get("metadata") or {}).get("phone_number_id")
            if configured_id and target and str(target) == str(configured_id):
                changes.append(change)
            else:
                dropped += len(value.get("statuses") or [])
        if changes:
            entries.append({**entry, "changes": changes})
    if dropped:
        logger.warning("Ignoring %d WhatsApp delivery receipt(s) for an unexpected "
                       "business number", dropped)
    if not entries:
        return None
    return {**body, "entry": entries}


async def _ingest_receipts(body: dict) -> int:
    """Hand receipts to the outbound side (WS-B ``receipts``), which
    stores them deduplicated and NOTIFYs ``wa_send``."""
    from app.services.wa_bot.outbound import receipts

    # Receipts are matched to parts by Meta's message id, across schools.
    with rls_bypass("whatsapp: store delivery receipts"):
        return await receipts.ingest_status_payload(body)


def provider_timestamp(msg: dict) -> datetime | None:
    """Meta's message timestamp (epoch seconds) as a datetime, if sane."""
    raw = msg.get("timestamp")
    try:
        seconds = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if seconds <= 0:
        return None
    try:
        return datetime.fromtimestamp(seconds, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _addressed_to_us(msg: dict, configured_id: str | None) -> bool:
    """True when Meta delivered this message to our configured business
    number. Anything else (another number on the same Meta app, or no
    metadata at all) is logged and ignored."""
    target = msg.get("phone_number_id")
    if configured_id and target and str(target) == str(configured_id):
        return True
    logger.warning(
        "Ignoring WhatsApp message from %s to an unexpected business number (%s)",
        mask_phone(msg.get("from_phone")), mask_phone(target),
    )
    return False


# ---------------------------------------------------------------------------
# Step 1: store (in the request)
# ---------------------------------------------------------------------------

def dedupe_key(msg: dict) -> str | None:
    """Meta's message id, or — when Meta sent none — a stable hash of
    (sender digits, timestamp, text) so a retry is still recognised."""
    if msg.get("message_id"):
        return str(msg["message_id"])[:128]
    digits = wa_identity.phone_digits(msg.get("from_phone"))
    if not digits:
        return None
    raw = f"{digits}|{msg.get('timestamp') or ''}|{msg.get('text') or ''}"
    return "local:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:48]


async def ingest_inbound_message(msg: dict, raw_body: dict) -> uuid.UUID | None:
    """Store one inbound message and commit it. Returns the row id, or
    None when it was dropped (no sender, over the per-phone rate limit)
    or is a duplicate of a stored message (Meta retry)."""
    from_phone = msg.get("from_phone")
    if not from_phone:
        logger.warning("Inbound WhatsApp message with no from_phone; skipping")
        return None

    # Per-phone rate limit — added 2026-10-08 (Principal AI review).
    # 30 inbound messages / minute per phone is generous for a human
    # and still bounds the attack surface for a probe trying to burn
    # Claude tokens. Over the cap, drop silently.
    from app.services import ai_telemetry

    if not await ai_telemetry.check_phone_rate_limit(from_phone, max_per_minute=30):
        logger.warning(
            "Dropping inbound from %s — over 30/min rate limit",
            mask_phone(from_phone),
        )
        return None

    key = dedupe_key(msg)
    text = msg.get("text") or ""
    # The sender's school isn't known yet (the row's tenant_id is NULL).
    with rls_bypass("whatsapp: store inbound message"):
        return await _store_inbound(msg, raw_body, from_phone, key, text)


async def _store_inbound(msg: dict, raw_body: dict, from_phone: str, key, text: str):
    async with get_db_context() as db:
        if key:
            existing = (await db.execute(
                select(WhatsAppInboundMessage.id).where(
                    WhatsAppInboundMessage.meta_message_id == key
                )
            )).scalar_one_or_none()
            if existing is not None:
                logger.info(
                    "Skipping duplicate WhatsApp message %s from %s",
                    key, mask_phone(from_phone),
                )
                return None
        now = datetime.now(timezone.utc)
        record = WhatsAppInboundMessage(
            id=uuid.uuid4(),
            from_phone=from_phone,
            message_type=msg.get("message_type") or "unknown",
            text=text[:8000] if text else None,
            meta_message_id=key,
            raw_payload=raw_body,
            created_at=now,
            # Sender order for the work queue: Meta's timestamp, else ours.
            provider_ts=provider_timestamp(msg) or now,
        )
        db.add(record)
        try:
            if settings.wa_pipeline_v2:
                await db.flush()
                # Delivered only if this insert commits.
                await wa_notify.notify(db, wa_notify.WA_WORK)
            await db.commit()
        except IntegrityError:
            # A retry raced us between the SELECT and the INSERT.
            await db.rollback()
            logger.info(
                "Skipping duplicate WhatsApp message %s from %s",
                key, mask_phone(from_phone),
            )
            return None
        return record.id


async def process_inbound_message(msg: dict, raw_body: dict) -> uuid.UUID | None:
    """Store + handle one message in this process, waiting for it.
    The webhook queues instead; this is for scripts and tests."""
    inbound_id = await ingest_inbound_message(msg, raw_body)
    if inbound_id is not None:
        await process_stored_inbound(inbound_id)
    return inbound_id


# ---------------------------------------------------------------------------
# Step 2: answer (the ``whatsapp_inbound`` job)
# ---------------------------------------------------------------------------

async def process_stored_inbound(inbound_id, *, lock_attempt: int = 0) -> None:
    """Handle a stored inbound message: lock the sender, then answer
    every unanswered message from that number up to and including this
    one, oldest first. Safe to run twice (claimed rows are skipped)."""
    inbound_id = uuid.UUID(str(inbound_id))
    if settings.wa_pipeline_v2:
        # The inbound dispatcher owns every message now (a job queued
        # before the switch, or a stray re-run): just wake it up.
        logger.info("WhatsApp inbound %s: WA_PIPELINE_V2 on, left to the dispatcher",
                    inbound_id)
        await _wake_dispatcher()
        return
    # The inbound pipeline (message log, sender matching across schools) is
    # platform-level; the bot itself runs scoped to the parent's school
    # (see _process_one).
    with wa_claims.correlation_scope(inbound_id), \
            rls_bypass("whatsapp: inbound pipeline (message log, sender matching)"):
        await _process_stored(inbound_id, lock_attempt)


async def _wake_dispatcher() -> None:
    async with get_db_context() as db:
        await wa_notify.notify(db, wa_notify.WA_WORK)


async def _process_stored(inbound_id: uuid.UUID, lock_attempt: int) -> None:
    async with get_db_context() as db:
        record = await db.get(WhatsAppInboundMessage, inbound_id)
        if record is None or record.processed_at is not None:
            return
        from_phone = record.from_phone
        created_at = record.created_at

    try:
        async with wa_identity.sender_lock(from_phone):
            async with get_db_context() as db:
                since = created_at - CATCH_UP_WINDOW
                ids = (await db.execute(
                    select(WhatsAppInboundMessage.id)
                    .where(
                        WhatsAppInboundMessage.from_phone == from_phone,
                        WhatsAppInboundMessage.processed_at.is_(None),
                        or_(
                            WhatsAppInboundMessage.id == inbound_id,
                            (WhatsAppInboundMessage.created_at <= created_at)
                            & (WhatsAppInboundMessage.created_at >= since),
                        ),
                    )
                    .order_by(WhatsAppInboundMessage.created_at, WhatsAppInboundMessage.id)
                )).scalars().all()
                skip = await _superseded_ids(db, from_phone, ids)
                if skip:
                    now = datetime.now(timezone.utc)
                    for row in (await db.execute(
                        select(WhatsAppInboundMessage).where(WhatsAppInboundMessage.id.in_(skip))
                    )).scalars():
                        row.processed_at = now
                        row.status = InboundStatus.SKIPPED.value
                        row.auto_reply_error = SUPERSEDED
                    await db.commit()
                    logger.info(
                        "WhatsApp backlog from %s: %d older message(s) skipped, answering the newest",
                        mask_phone(from_phone), len(skip),
                    )
            for row_id in ids:
                if row_id in skip:
                    continue
                try:
                    await _process_one(row_id, caught_up=bool(skip) and row_id == ids[-1])
                except Exception:
                    logger.exception("WhatsApp inbound %s failed", row_id)
    except wa_identity.SenderBusy:
        if lock_attempt >= MAX_LOCK_RETRIES:
            logger.error(
                "WhatsApp inbound %s from %s: sender stayed locked; giving up",
                inbound_id, mask_phone(from_phone),
            )
            return
        from app.jobs import enqueue

        logger.warning(
            "WhatsApp inbound %s from %s: sender busy, retrying",
            inbound_id, mask_phone(from_phone),
        )
        await enqueue(
            INBOUND_JOB, inbound_id=str(inbound_id), lock_attempt=lock_attempt + 1,
            _defer_seconds=LOCK_RETRY_DEFER_SECONDS,
        )


def _parsed_message(record: WhatsAppInboundMessage) -> dict:
    """The parsed form of a stored message (re-parsed from raw_payload,
    matched on the stored dedupe key); falls back to the stored columns."""
    try:
        for msg in parse_webhook_messages(record.raw_payload or {}):
            if dedupe_key(msg) == record.meta_message_id:
                return msg
    except Exception:
        logger.exception("Could not re-parse stored WhatsApp message %s", record.id)
    return {
        "from_phone": record.from_phone,
        "message_type": record.message_type,
        "text": record.text,
        "message_id": record.meta_message_id,
        "interactive_id": None,
    }


def _redact_link_code(record: WhatsAppInboundMessage) -> None:
    """Drop the LINK CLASSUP code from the stored text and raw payload."""
    record.text = "LINK CLASSUP ******"
    raw = record.raw_payload
    if not isinstance(raw, dict):
        return
    raw = json.loads(json.dumps(raw))
    for entry in raw.get("entry") or []:
        for change in entry.get("changes") or []:
            for m in (change.get("value") or {}).get("messages") or []:
                body = (m.get("text") or {}).get("body")
                if body and wa_verify.parse_link_message(body) is not None:
                    m["text"]["body"] = "LINK CLASSUP ******"
    record.raw_payload = raw


async def _superseded_ids(
    db: AsyncSession, from_phone: str, ids: list[uuid.UUID],
) -> set[uuid.UUID]:
    """Of a sender's unanswered backlog (oldest first), the older messages
    that can be skipped so only the newest gets an answer.

    Never skipped: system events, link codes, STOP/START, photos and
    files, and anything belonging to "Contact the school". If the parent
    is part-way through writing to the school, nothing is skipped — those
    messages must all reach the school, in order.
    """
    if len(ids) < 2:
        return set()
    from app.services import whatsapp_contact_flow as contact

    for user in await wa_identity.find_users_by_whatsapp_phone(db, from_phone):
        if await contact.has_session(user.id):
            return set()

    rows = {
        r.id: r for r in (await db.execute(
            select(WhatsAppInboundMessage).where(WhatsAppInboundMessage.id.in_(ids[:-1]))
        )).scalars()
    }
    skip: set[uuid.UUID] = set()
    for row_id in ids[:-1]:
        row = rows.get(row_id)
        if row is None:
            continue
        kind = backlog_kind(row)
        if kind == BACKLOG_CONTACT:
            return set()  # a contact-the-school step: keep the whole backlog
        if kind == BACKLOG_SKIPPABLE:
            skip.add(row_id)
    return skip


# What a stored message is when it sits in a sender's backlog.
BACKLOG_CONTACT = "contact"      # a "Contact the school" step: keep the whole backlog
BACKLOG_KEEP = "keep"            # flow-critical: never skipped
BACKLOG_SKIPPABLE = "skippable"  # a menu tap / greeting / question: may be superseded


def backlog_kind(row: WhatsAppInboundMessage) -> str:
    """Classify one stored message for the backlog rules. Never skipped:
    system events, link codes, STOP/START, photos and files."""
    from app.services import whatsapp_contact_flow as contact

    msg = _parsed_message(row)
    text = (msg.get("text") or "").strip()
    message_type = msg.get("message_type") or row.message_type
    if contact.owns_interactive_id(msg.get("interactive_id")):
        return BACKLOG_CONTACT
    if (
        message_type not in ("text", "interactive", "button")
        or msg.get("media")
        or wa_verify.parse_link_message(text) is not None
        or (text and (_is_stop(text) or _is_start(text)))
    ):
        return BACKLOG_KEEP
    return BACKLOG_SKIPPABLE


def _with_apology(reply):
    """Open a late reply with a short apology, sent just before it."""
    if isinstance(reply, MultiReply):
        return MultiReply(parts=[TextReply(body=SLOW_REPLY_TEXT), *reply.parts])
    return MultiReply(parts=[TextReply(body=SLOW_REPLY_TEXT), reply])


async def _process_one(inbound_id: uuid.UUID, *, caught_up: bool = False) -> None:
    """Answer one stored message. Caller holds the sender lock.

    ``caught_up``: older messages from this sender were just skipped, so
    the reply opens with an apology (as it does for any reply sent more
    than ``SLOW_REPLY_AFTER`` after the parent wrote).

    Every log line and tool-call row of this answer carries the inbound
    id (``request_id`` / ``ai_tool_calls.whatsapp_message_id``)."""
    with wa_claims.correlation_scope(inbound_id):
        await _answer_one(inbound_id, caught_up=caught_up)


async def _answer_one(inbound_id: uuid.UUID, *, caught_up: bool) -> None:
    async with get_db_context() as db:
        record = await db.get(WhatsAppInboundMessage, inbound_id)
        if record is None or record.processed_at is not None:
            return
        created = record.created_at
        if created is not None and created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        late = caught_up or (
            created is not None and datetime.now(timezone.utc) - created > SLOW_REPLY_AFTER
        )
        # Claim first: a crash below leaves the row answered at most once.
        record.processed_at = datetime.now(timezone.utc)
        record.status = InboundStatus.DONE.value
        await db.commit()

        msg = _parsed_message(record)
        from_phone = record.from_phone
        text = msg.get("text") or ""
        message_type = msg.get("message_type") or record.message_type
        interactive_id = msg.get("interactive_id")

        # Learn the business number from Meta's metadata so the profile's
        # "Connect WhatsApp" button can open a chat with it.
        await _remember_business_number(db, msg.get("business_display_phone"))

        # Meta system events (number / identity changed): end the link
        # for every user on the old number. Never dispatched to the bot.
        if message_type == "system":
            system = msg.get("system") or {}
            if system.get("type") in wa_verify.NUMBER_CHANGE_TYPES:
                users = await wa_identity.find_users_by_whatsapp_phone(
                    db, from_phone, include_inactive=True,
                )
                await wa_verify.handle_number_change(
                    db, from_phone, system.get("type"), users,
                )
            await db.commit()
            return

        svc = await get_whatsapp_service_from_db(db)

        # "LINK CLASSUP <code>" — the parent proving they hold this number
        # (F-02). Handled before anything else; the reply is neutral and
        # names nobody. The code is redacted from the stored message.
        link_code = wa_verify.parse_link_message(text)
        if link_code is not None:
            _redact_link_code(record)
            linked = await wa_verify.redeem(db, from_phone, link_code)
            if linked is not None:
                record.matched_user_id = linked.id
                record.tenant_id = linked.tenant_id
            await db.commit()
            body = wa_verify.LINK_OK_TEXT if linked else wa_verify.LINK_FAIL_TEXT
            result = await _send_reply(
                svc, from_phone, TextReply(body=body), db=db,
                tenant_id=(linked.tenant_id if linked else None),
                target_user_id=(linked.id if linked else None),
                inbound_message_id=record.id,
            )
            _record_result(record, result)
            await db.commit()
            return

        users = await wa_identity.find_users_by_whatsapp_phone(db, from_phone)

        # Nobody has this exact WhatsApp number. If it matches someone's
        # regular phone, send the one-time "connect your number" prompt
        # (it names nobody and shows no data); otherwise stay silent.
        if not users:
            onboarding_user = await _find_user_by_regular_phone(db, from_phone)
            if onboarding_user is not None:
                record.tenant_id = onboarding_user.tenant_id
                record.matched_user_id = onboarding_user.id
                try:
                    await _send_onboarding_if_new(
                        from_phone=from_phone, user=onboarding_user, db=db, record=record,
                    )
                except Exception as e:
                    logger.exception(
                        "Onboarding prompt failed for %s", mask_phone(from_phone),
                    )
                    record.auto_reply_error = str(e)[:500]
            else:
                logger.info(
                    "WhatsApp bot dispatch: tenant=- user=- mode=OFF "
                    "off_reason=no-tenant-match"
                )
            await db.commit()
            return

        resolution = await wa_identity.resolve_sender(
            db, users, from_phone, text=text, interactive_id=interactive_id,
        )
        user = resolution.user
        keyword = bool(text.strip()) and (_is_stop(text) or _is_start(text))
        if user is None and keyword:
            # STOP / START work for anyone matched to the number.
            user = next((u for u in users if wa_identity._is_parent(u)), users[0])
        record.matched_user_id = (user or users[0]).id
        record.tenant_id = (user or users[0]).tenant_id

        # Second rate bucket keyed on the matched user, so a sender can't
        # dodge the per-phone cap by varying how the number is spelt.
        from app.services import ai_telemetry

        if not await ai_telemetry.check_user_rate_limit(record.matched_user_id, max_per_minute=30):
            logger.warning(
                "Dropping inbound for user %s — over 30/min rate limit",
                record.matched_user_id,
            )
            record.auto_reply_error = "rate limited"
            await db.commit()
            return

        reply = None
        tenant = None
        try:
            if user is None and resolution.kind == "picker":
                reply = resolution.reply
            elif user is None:
                logger.info(
                    "WhatsApp message from staff number %s — parent-only reply",
                    mask_phone(from_phone),
                )
                reply = TextReply(body=wa_identity.STAFF_TEXT)
            else:
                if user.tenant_id:
                    tenant = await db.get(Tenant, user.tenant_id)
                # Store the match now (bypassed); the bot then runs with RLS
                # scoped to this parent's school, like a request would.
                await db.flush()
                with without_bypass(), tenant_scope(user.tenant_id):
                    mode, reply = await handle_inbound_message(
                        db=db,
                        tenant=tenant,
                        user=user,
                        from_phone=from_phone,
                        text=text,
                        interactive_id=resolution.interactive_id or interactive_id,
                        media=msg.get("media"),
                        all_users=users,
                    )
                if mode is BotMode.OFF and not keyword:
                    reply = None
        except Exception as e:
            logger.exception(
                "Bot dispatch failed for %s (message %s)",
                mask_phone(from_phone), record.meta_message_id,
            )
            record.auto_reply_error = str(e)[:500]
            reply = None

        if reply is not None:
            if late:
                reply = _with_apology(reply)
            result = await _send_reply(
                svc, from_phone, reply,
                db=db,
                tenant_id=(user.tenant_id if user else None),
                target_user_id=(user.id if user else None),
                inbound_message_id=record.id,
            )
            _record_result(record, result)
        await db.commit()


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------

@dataclass
class SendResult:
    """``sent``: Meta returned a message id for at least one part.
    ``error``: why a part failed (first failure), else None."""

    sent: bool = False
    error: str | None = None

    def merge(self, other: "SendResult") -> None:
        self.sent = self.sent or other.sent
        if self.error is None:
            self.error = other.error


def _record_result(record: WhatsAppInboundMessage, result: "SendResult") -> None:
    record.auto_replied = bool(result.sent)
    if result.error:
        record.auto_reply_error = result.error[:500]


def _meta_id(response) -> str | None:
    if not isinstance(response, dict):
        return None
    try:
        messages = response.get("messages") or []
        if messages and isinstance(messages, list):
            return (messages[0] or {}).get("id")
    except (AttributeError, IndexError, TypeError):
        pass
    return None


def _send_error(svc, response) -> str:
    err = getattr(svc, "last_send_error", None)
    if isinstance(err, str) and err:
        return err
    return "send failed: Meta returned no message id"


async def _send_reply(
    svc,
    from_phone: str,
    reply,
    *,
    db=None,
    tenant_id=None,
    target_user_id=None,
    inbound_message_id=None,
) -> SendResult:
    """Dispatch one bot reply through the right WhatsApp API method.

    MultiReply recurses so a caller can chain multiple parts (e.g.
    "here's Sarah's balance" text + the invoice PDF) without knowing the
    wire-level details. Never raises.

    When ``db`` is provided, each part is also persisted to
    ``whatsapp_outbound_messages`` linked back to the inbound that
    triggered it, with the error when Meta didn't accept it.
    """
    from app.services.whatsapp_log import record_outbound

    async def _call(message_type: str, body_text: str | None, send) -> SendResult:
        try:
            resp = await send()
        except Exception as e:
            resp = None
            error = f"{type(e).__name__}: {str(e)[:300]}"
            logger.exception(
                "WhatsApp %s reply to %s failed", message_type, mask_phone(from_phone),
            )
        else:
            error = None if _meta_id(resp) else _send_error(svc, resp)
        if db is not None:
            await record_outbound(
                db,
                to_phone=from_phone,
                message_type=message_type,
                body_text=body_text,
                tenant_id=tenant_id,
                target_user_id=target_user_id,
                inbound_message_id=inbound_message_id,
                response=resp if isinstance(resp, dict) else None,
                error=error,
            )
        return SendResult(sent=error is None, error=error)

    if isinstance(reply, TextReply):
        return await _call(
            "text", reply.body,
            lambda: svc.send_text_message(to_phone=from_phone, body=reply.body),
        )
    if isinstance(reply, ButtonReply):
        btn_titles = ", ".join(b.get("title", "") for b in reply.buttons)
        return await _call(
            "interactive_buttons", f"{reply.body}\n[buttons: {btn_titles}]",
            lambda: svc.send_interactive_buttons(
                to_phone=from_phone, body=reply.body, buttons=reply.buttons,
                header=reply.header, footer=reply.footer,
            ),
        )
    if isinstance(reply, ListReply):
        row_titles = [
            r.get("title", "") for sec in reply.sections for r in sec.get("rows", [])
        ]
        return await _call(
            "interactive_list", f"{reply.body}\n[list: {', '.join(row_titles)}]",
            lambda: svc.send_interactive_list(
                to_phone=from_phone, body=reply.body, button_text=reply.button_text,
                sections=reply.sections, header=reply.header, footer=reply.footer,
            ),
        )
    if isinstance(reply, DocumentReply):
        return await _call(
            "document",
            f"[document: {reply.filename}]{(' — ' + reply.caption) if reply.caption else ''}",
            lambda: svc.send_document_from_bytes(
                to_phone=from_phone, file_bytes=reply.file_bytes,
                mime_type=reply.mime_type, filename=reply.filename, caption=reply.caption,
            ),
        )
    if isinstance(reply, ImageReply):
        return await _call(
            "image",
            f"[image]{(' — ' + reply.caption) if reply.caption else ''}",
            lambda: svc.send_image_from_bytes(
                to_phone=from_phone, image_bytes=reply.image_bytes,
                mime_type=reply.mime_type, caption=reply.caption,
            ),
        )
    if isinstance(reply, MultiReply):
        # Send each part in sequence — order matters (text intro → doc).
        # If one part fails the others still go out.
        result = SendResult()
        for part in reply.parts:
            result.merge(await _send_reply(
                svc, from_phone, part,
                db=db, tenant_id=tenant_id,
                target_user_id=target_user_id,
                inbound_message_id=inbound_message_id,
            ))
        return result
    logger.warning("Unknown reply type %s — silently skipped", type(reply).__name__)
    return SendResult(error=f"unknown reply type {type(reply).__name__}")


# ---------------------------------------------------------------------------
# Onboarding (regular phone matches, WhatsApp number not set)
# ---------------------------------------------------------------------------

def _digits(s: str | None) -> str:
    return "".join(ch for ch in (s or "") if ch.isdigit())


async def _remember_business_number(db: AsyncSession, display: str | None) -> None:
    """Store Meta's display number for the business line the first time
    we see it (or when it changes). Best-effort."""
    if not display or not _digits(display):
        return
    try:
        from app.services.whatsapp_service import save_config

        cfg = await get_config(db)
        if _digits(cfg.display_phone_number) != _digits(display):
            await save_config(db, {"display_phone_number": display})
    except Exception:
        logger.exception("Could not store the WhatsApp business display number")


def _same_number(a: str | None, b: str | None) -> bool:
    """Loose phone equality (digits + ZA/ZW local-vs-international swap).
    ONLY for the onboarding prompt, which reveals nothing — never used to
    pick whose data the bot serves."""
    da, db_ = _digits(a), _digits(b)
    if not da or not db_:
        return False
    if da == db_:
        return True
    # ZA
    if da.startswith("0") and db_.startswith("27") and da[1:] == db_[2:]:
        return True
    if db_.startswith("0") and da.startswith("27") and db_[1:] == da[2:]:
        return True
    # ZW
    if da.startswith("0") and db_.startswith("263") and da[1:] == db_[3:]:
        return True
    if db_.startswith("0") and da.startswith("263") and db_[1:] == da[3:]:
        return True
    return False


async def _find_user_by_regular_phone(
    db: AsyncSession, from_phone: str
) -> User | None:
    """Onboarding lookup: does this WhatsApp number match ANY user's regular
    ``phone`` field? Loose matching is fine here — the only thing it can
    trigger is the neutral "connect your number" prompt.

    Never returns a user who ALSO has a different whatsapp_phone — that
    would mean they deliberately chose a different number.
    """
    incoming_digits = _digits(from_phone)
    if not incoming_digits:
        return None

    # Narrow the scan with a suffix match so unmatched inbound messages
    # don't pull the whole users table into Python.
    suffix = incoming_digits[-9:] if len(incoming_digits) >= 9 else incoming_digits[-7:]
    result = await db.execute(
        select(User).where(
            User.phone.is_not(None),
            User.phone.like(f"%{suffix}%"),
            User.is_active.is_(True),
            User.deleted_at.is_(None),
        )
        .order_by(User.created_at, User.id)
        .limit(20)
    )
    for u in result.scalars().all():
        if not _same_number(u.phone, from_phone):
            continue
        # Don't shadow an explicit whatsapp_phone the user picked.
        if u.whatsapp_phone and not _same_number(u.whatsapp_phone, from_phone):
            continue
        return u
    return None


async def _send_onboarding_if_new(
    from_phone: str, user: User, db: AsyncSession, record: WhatsAppInboundMessage | None = None,
) -> bool:
    """Send the "please opt in" message, at most once per 24h per number.

    Dedupe via Redis: key ``whatsapp:onboard-sent:{digits}``, TTL 24h.
    If Redis is down we still send (better to double-message than to
    stay silent). Returns True if we tried to send, False if suppressed.
    The send outcome is recorded on ``record`` when given.
    """
    normalized = _digits(from_phone)
    dedupe_key_ = f"whatsapp:onboard-sent:{normalized}"

    # Check Redis first.
    redis_client = None
    try:
        import redis.asyncio as aioredis
        from app.config import get_settings as _get_settings
        if _get_settings().redis_url:
            redis_client = aioredis.from_url(
                _get_settings().redis_url,
                encoding="utf-8", decode_responses=True,
            )
            already = await redis_client.get(dedupe_key_)
            if already:
                logger.info(
                    "Onboarding prompt already sent to %s in the last 24h",
                    mask_phone(from_phone),
                )
                return False
    except Exception:
        logger.exception("Redis check failed for onboarding dedupe — proceeding")

    svc = await get_whatsapp_service_from_db(db)
    # Neutral greeting: no name. Whoever holds this number (it may be a
    # recycled SIM) must not learn who the account belongs to.
    body = (
        "Hi 👋\n\n"
        "This WhatsApp number is linked to a ClassUp account, but "
        "WhatsApp chat isn't turned on for it yet.\n\n"
        "To use ClassUp on WhatsApp:\n"
        "1. Log in at https://classup.co.za\n"
        "2. Go to *Profile → WhatsApp → Connect*\n"
        "3. Send the code it gives you from this number\n"
        "4. Message us again — I'll be ready to help!"
    )
    if record is not None:
        result = await _send_reply(
            svc, from_phone, TextReply(body=body), db=db,
            tenant_id=user.tenant_id, target_user_id=user.id,
            inbound_message_id=record.id,
        )
        _record_result(record, result)
    else:
        await svc.send_text_message(to_phone=from_phone, body=body)

    # Mark as sent so we don't repeat.
    if redis_client is not None:
        try:
            await redis_client.set(dedupe_key_, "1", ex=24 * 60 * 60)
        except Exception:
            logger.exception("Redis write failed for onboarding dedupe")

    logger.info(
        "Sent onboarding prompt to %s (user %s)",
        mask_phone(from_phone), user.id,
    )
    return True
