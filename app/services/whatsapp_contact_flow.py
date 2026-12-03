"""WhatsApp "Contact the school" flow (MENU bot, also reached from AI mode).

Conversation (state lives in a 30-minute session — Redis, with an
in-process fallback so a missing Redis doesn't break the flow; with
``WA_PIPELINE_V2`` the turn installs a store backed by the durable
``whatsapp_conversations.flow`` instead, see ``use_session_store``):

    menu:contact            → pick the child (skipped with one child)
    pick:contact:<child>    → pick the topic           state contact_topic
    contact:family          → "Whole family" (first child stored, labelled Family)
    contact:topic:<CODE>    → "Type your message…"     state contact_compose
    <text | photo | PDF>    → preview + Send/Edit/Cancel  state contact_confirm
    contact:send            → thread created, acknowledgement
    contact:edit            → back to contact_compose
    contact:cancel / "cancel" → nothing sent, session cleared
    reply:<thread_id>       → next message goes to that thread  state thread_reply

Free text outside these states keeps going to the normal bot, so bot
commands and thread replies never get mixed up.
"""

from __future__ import annotations

import contextvars
import json
import logging
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.exceptions import ForbiddenException, NotFoundException
from app.models import Tenant, User
from app.models.file_entity import FileEntity
from app.models.message import MessageSource
from app.models.user import Role
from app.services import contact_service as cs
from app.services.whatsapp_menu_bot import ButtonReply, ListReply, MenuResponse, TextReply
from app.utils.tenant_context import _current_user_id, _current_user_role, _tenant_id

logger = logging.getLogger(__name__)

SESSION_TTL_SECONDS = 30 * 60

STATE_TOPIC = "contact_topic"
STATE_COMPOSE = "contact_compose"
STATE_CONFIRM = "contact_confirm"
STATE_THREAD_REPLY = "thread_reply"

CONFIRM_BUTTONS = [
    {"id": "contact:send", "title": "Send"},
    {"id": "contact:edit", "title": "Edit"},
    {"id": "contact:cancel", "title": "Cancel"},
]


# ---------------------------------------------------------------------------
# Session store
# ---------------------------------------------------------------------------

class ContactSessionStore:
    """``wa:contact:{user_id}`` → JSON state, 30 min TTL."""

    def __init__(self) -> None:
        self._redis = None
        self._probed = False
        self._memory: dict[str, tuple[float, dict]] = {}

    async def _client(self):
        if self._probed:
            return self._redis
        self._probed = True
        url = get_settings().redis_url
        if not url:
            return None
        try:
            import redis.asyncio as aioredis  # type: ignore
            client = aioredis.from_url(url, encoding="utf-8", decode_responses=True)
            await client.ping()
            self._redis = client
        except Exception:
            logger.warning("contact sessions: Redis unavailable, using in-process store")
            self._redis = None
        return self._redis

    @staticmethod
    def _key(user_id: uuid.UUID) -> str:
        return f"wa:contact:{user_id}"

    async def get(self, user_id: uuid.UUID) -> dict | None:
        key = self._key(user_id)
        client = await self._client()
        if client is not None:
            try:
                raw = await client.get(key)
                return json.loads(raw) if raw else None
            except Exception:
                logger.exception("contact session read failed")
        item = self._memory.get(key)
        if not item:
            return None
        expires, data = item
        if expires < time.monotonic():
            self._memory.pop(key, None)
            return None
        return dict(data)

    async def set(self, user_id: uuid.UUID, data: dict) -> None:
        key = self._key(user_id)
        client = await self._client()
        if client is not None:
            try:
                await client.set(key, json.dumps(data, default=str), ex=SESSION_TTL_SECONDS)
                return
            except Exception:
                logger.exception("contact session write failed")
        self._memory[key] = (time.monotonic() + SESSION_TTL_SECONDS, dict(data))

    async def clear(self, user_id: uuid.UUID) -> None:
        key = self._key(user_id)
        self._memory.pop(key, None)
        client = await self._client()
        if client is not None:
            try:
                await client.delete(key)
            except Exception:
                logger.exception("contact session delete failed")

    async def checkpoint(self, db: AsyncSession, user_id: uuid.UUID, data: dict) -> None:
        """Store ``data`` before a domain write that must find it on a
        replay (the Send marker). Here that is a plain ``set``; the v2
        pipeline's store commits it to Postgres."""
        await self.set(user_id, data)


_store: ContactSessionStore | None = None
# The v2 pipeline keeps the flow in ``whatsapp_conversations``: for the
# duration of a turn it installs a store backed by the conversation draft
# (``wa_bot.conversation.FlowStore``). Unset: the Redis store, as before.
_store_override: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "wa_contact_store_override", default=None
)


def get_contact_session_store() -> ContactSessionStore:
    override = _store_override.get()
    if override is not None:
        return override
    global _store
    if _store is None:
        _store = ContactSessionStore()
    return _store


@contextmanager
def use_session_store(store: Any) -> Iterator[None]:
    """Serve the flow's state from ``store`` inside the block (one v2
    turn). ``store`` has ``get`` / ``set`` / ``clear`` / ``checkpoint``."""
    token = _store_override.set(store)
    try:
        yield
    finally:
        _store_override.reset(token)


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------

def owns_interactive_id(key: str | None) -> bool:
    key = (key or "").strip()
    return (
        key == "menu:contact"
        or key.startswith("pick:contact:")
        or key.startswith("contact:")
        or key.startswith("reply:")
    )


async def has_session(user_id: uuid.UUID) -> bool:
    return (await get_contact_session_store().get(user_id)) is not None


async def handle(
    db: AsyncSession,
    tenant: Tenant | None,
    user: User,
    text: str | None,
    interactive_id: str | None,
    media: dict | None = None,
    *,
    idempotency_key: str | None = None,
) -> MenuResponse | None:
    """Return a reply when this message belongs to the contact flow,
    else None (the normal bot answers).

    ``idempotency_key`` (the inbound message id, v2 pipeline): a replayed
    *Send* for the same inbound message never starts a second thread."""
    key = (interactive_id or "").strip()
    store = get_contact_session_store()
    session = await store.get(user.id)
    if not owns_interactive_id(key) and session is None:
        return None

    tenant_tok = _tenant_id.set(user.tenant_id) if user.tenant_id else None
    user_tok = _current_user_id.set(user.id)
    role_tok = _current_user_role.set(user.role)
    try:
        if user.role != Role.PARENT.value or not cs.whatsapp_contact_enabled(tenant):
            await _discard(db, user, session)
            return TextReply(body=(
                "Messaging the school on WhatsApp isn't available for your account. "
                "Reply *menu* for other options."
            ))
        return await _dispatch(db, tenant, user, (text or "").strip(), key, media, session,
                               idempotency_key)
    finally:
        _current_user_role.reset(role_tok)
        _current_user_id.reset(user_tok)
        if tenant_tok is not None:
            _tenant_id.reset(tenant_tok)


async def cancel(db: AsyncSession, user: User) -> MenuResponse:
    session = await get_contact_session_store().get(user.id)
    await _discard(db, user, session)
    return TextReply(body="Cancelled. Nothing was sent to the school.\n\nReply *menu* for options.")


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------

async def _dispatch(db, tenant, user, text, key, media, session,
                    idempotency_key: str | None = None) -> MenuResponse | None:
    store = get_contact_session_store()

    if key == "contact:cancel":
        return await cancel(db, user)
    if key == "menu:contact":
        await _discard(db, user, session)
        return await _start(db, tenant, user)
    if key.startswith("pick:contact:"):
        try:
            child_id = uuid.UUID(key.split(":", 2)[2])
        except ValueError:
            return await _start(db, tenant, user)
        return await _topic_picker(db, user, child_id=child_id, family=False)
    if key == "contact:family":
        return await _topic_picker(db, user, child_id=None, family=True)
    if key.startswith("contact:topic:"):
        return await _choose_topic(db, user, session, key.rsplit(":", 1)[-1].upper())
    if key == "contact:edit":
        if not session or session.get("state") not in (STATE_CONFIRM, STATE_COMPOSE):
            return await _start(db, tenant, user)
        await _drop_file(db, session)
        session.update(state=STATE_COMPOSE, draft=None, file_id=None, file_kind=None)
        await store.set(user.id, session)
        return _compose_prompt(session)
    if key == "contact:send":
        return await _send(db, tenant, user, session, idempotency_key)
    if key.startswith("reply:"):
        return await _start_thread_reply(db, user, key.split(":", 1)[1])

    if key and session is not None:
        # Some other button (e.g. a main-menu row) while mid-flow: leave
        # the flow quietly and let the normal bot answer.
        await _discard(db, user, session)
        return None

    if session is None:
        return None
    if cs_normal(text) == "menu":
        await _discard(db, user, session)
        return None

    state = session.get("state")
    if state == STATE_COMPOSE:
        return await _capture(db, user, session, text, media)
    if state == STATE_THREAD_REPLY:
        return await _thread_reply(db, user, session, text, media)
    if state == STATE_CONFIRM:
        return ButtonReply(
            body="Please tap *Send* to send your message, *Edit* to change it, or *Cancel*.",
            buttons=CONFIRM_BUTTONS,
        )
    if state == STATE_TOPIC:
        return _topic_list(session.get("child_first") or "your child")
    await _discard(db, user, session)
    return None


def cs_normal(text: str | None) -> str:
    from app.services.whatsapp_bot import _normalise_keyword
    return _normalise_keyword(text)


# ---------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------

async def _start(db, tenant, user) -> MenuResponse:
    try:
        await cs.check_new_thread_allowed(db, user)
    except cs.ContactError as e:
        return TextReply(body=e.message)
    children = await cs.parent_children(db, user)
    if not children:
        return TextReply(body=(
            "You don't have any children linked to your ClassUp account yet. "
            "Please contact the school to have your child added."
        ))
    if len(children) == 1:
        return await _topic_picker(db, user, child_id=children[0].id, family=False)
    rows = [
        {
            "id": f"pick:contact:{c.id}",
            "title": c.first_name[:24],
            "description": (c.school_class.name if c.school_class else "No class")[:72],
        }
        for c in children[:9]
    ]
    rows.append({"id": "contact:family", "title": "Whole family",
                 "description": "About all your children"})
    return ListReply(
        body="Who is your message about?",
        button_text="Pick child",
        sections=[{"title": "Your children", "rows": rows}],
        footer="Send cancel to stop",
    )


def _topic_list(child_first: str) -> MenuResponse:
    rows = []
    for code in cs.TOPIC_ORDER:
        t = cs.TOPICS[code]
        rows.append({
            "id": f"contact:topic:{code}",
            "title": t.label[:24],
            "description": ("Goes to the school office" if not t.to_class_teacher
                            else "School office and class teacher"),
        })
    return ListReply(
        body=f"What is your message about{'' if child_first == 'the family' else ' (' + child_first + ')'}?",
        button_text="Pick topic",
        sections=[{"title": "Topic", "rows": rows}],
        footer="Send cancel to stop",
    )


async def _topic_picker(db, user, *, child_id: uuid.UUID | None, family: bool) -> MenuResponse:
    store = get_contact_session_store()
    if family:
        children = await cs.parent_children(db, user)
        if not children:
            return TextReply(body="You don't have any children linked to your account yet.")
        student = children[0]
        child_first = "the family"
    else:
        try:
            student = await cs.child_for_parent(db, user, child_id)
        except ForbiddenException:
            logger.warning("contact flow: parent %s picked a child they don't own", user.id)
            return TextReply(body="I couldn't find that child on your account. Reply *menu* to start again.")
        child_first = student.first_name
    await store.set(user.id, {
        "state": STATE_TOPIC, "student_id": str(student.id), "family": family,
        "child_first": child_first,
    })
    return _topic_list(child_first)


def _compose_prompt(session: dict) -> MenuResponse:
    who = session.get("recipients") or "the school"
    return TextReply(body=(
        f"Type your message to {who} (you can add one photo or PDF).\n\n"
        "Send *cancel* to stop."
    ))


async def _choose_topic(db, user, session, code) -> MenuResponse:
    if not session or session.get("state") not in (STATE_TOPIC, STATE_COMPOSE, STATE_CONFIRM):
        return TextReply(body="That menu has expired. Reply *menu* and tap *Contact the school* again.")
    if code not in cs.TOPICS:
        return _topic_list(session.get("child_first") or "your child")
    try:
        student = (
            (await cs.parent_children(db, user))[0] if session.get("family")
            else await cs.child_for_parent(db, user, uuid.UUID(session["student_id"]))
        )
    except (ForbiddenException, IndexError, ValueError, KeyError):
        await _discard(db, user, session)
        return TextReply(body="I couldn't find that child on your account. Reply *menu* to start again.")
    tenant = await db.get(Tenant, user.tenant_id)
    rec = await cs.resolve_recipients(db, tenant, student, code, family=bool(session.get("family")))
    session.update(
        state=STATE_COMPOSE, topic=code,
        recipients=cs._recipient_phrase(rec, student.first_name),
        no_class_teacher=rec.no_class_teacher,
    )
    await _drop_file(db, session)
    session.update(draft=None, file_id=None, file_kind=None)
    await get_contact_session_store().set(user.id, session)
    return _compose_prompt(session)


async def _take_media(db, user, media: dict | None) -> tuple[FileEntity | None, str | None]:
    """Download + check + store an inbound photo / PDF. Returns
    (file, error_text)."""
    if not media or not media.get("id"):
        return None, None
    from app.services.whatsapp_service import get_whatsapp_service_from_db

    svc = await get_whatsapp_service_from_db(db)
    got = await svc.download_media(media["id"])
    if got is None:
        return None, "Sorry, I couldn't fetch that file. Please try sending it again."
    content, _declared, size = got
    if content is None:
        return None, ("That file is too big. Photos can be up to 5 MB and PDFs up to 10 MB.")
    try:
        entity = await cs.store_attachment(
            db, tenant_id=user.tenant_id, uploaded_by=user.id,
            content=content, filename=media.get("filename") or None,
        )
    except cs.ContactError as e:
        return None, e.message
    except Exception:
        logger.exception("contact attachment store failed for user %s", user.id)
        return None, "Sorry, I couldn't save that file. Please try again later."
    await db.commit()
    return entity, None


def _unsupported(text: str, media: dict | None) -> bool:
    return not media and text.startswith("[") and text.endswith(" message]")


async def _capture(db, user, session, text, media) -> MenuResponse:
    if _unsupported(text, media):
        return TextReply(body="I can take a typed message, one photo (JPEG/PNG) or one PDF. "
                              "Send *cancel* to stop.")
    try:
        body = cs.validate_body(text, has_attachment=bool(media))
    except cs.ContactError as e:
        return TextReply(body=f"{e.message}\n\nSend *cancel* to stop.")
    entity, error = await _take_media(db, user, media)
    if error:
        return TextReply(body=f"{error}\n\nSend *cancel* to stop.")
    session.update(
        state=STATE_CONFIRM, draft=body,
        file_id=str(entity.id) if entity else None,
        file_kind=("photo" if entity and entity.content_type.startswith("image/") else
                   ("PDF" if entity else None)),
    )
    await get_contact_session_store().set(user.id, session)
    return _confirm(session)


def _confirm(session: dict) -> MenuResponse:
    topic = cs.topic_label(session.get("topic"))
    about = "the family" if session.get("family") else (session.get("child_first") or "your child")
    draft = session.get("draft") or ""
    preview = draft if len(draft) <= 600 else draft[:600] + "…"
    lines = [
        "*Please check your message*",
        f"To: {session.get('recipients') or 'the school'}",
        f"About: {about} · {topic}",
        "",
        preview or "_(no text)_",
    ]
    if session.get("file_kind"):
        lines.append(f"📎 {session['file_kind']} attached")
    return ButtonReply(body="\n".join(lines)[:1024], buttons=CONFIRM_BUTTONS)


async def _send(db, tenant, user, session, idempotency_key: str | None = None) -> MenuResponse:
    store = get_contact_session_store()
    if not session or session.get("state") != STATE_CONFIRM:
        return TextReply(body="There's nothing waiting to send. Reply *menu* and tap "
                              "*Contact the school* to start.")
    if idempotency_key:
        source = MessageSource.WHATSAPP.value
        if session.get("send_key") == idempotency_key:
            # A replay of the same Send (the earlier attempt was cut off
            # before it could clear the session): if it already created
            # the thread, acknowledge that thread instead of a second one.
            if await cs.count_parent_threads(db, user, source) > int(session.get("send_baseline") or 0):
                ack = await cs.ack_for_latest_thread(db, user, source,
                                                     family=bool(session.get("family")))
                await store.clear(user.id)
                logger.info("contact send replayed for user %s — thread already created", user.id)
                return TextReply(body=ack or "✅ Your message was sent to the school.")
        else:
            session.update(send_key=idempotency_key,
                           send_baseline=await cs.count_parent_threads(db, user, source))
            await store.checkpoint(db, user.id, session)
    try:
        result = await cs.start_thread(
            db, parent=user,
            student_id=uuid.UUID(session["student_id"]),
            topic=session.get("topic") or "OTHER",
            body=session.get("draft") or "",
            source=MessageSource.WHATSAPP.value,
            family=bool(session.get("family")),
            file_entity_ids=[uuid.UUID(session["file_id"])] if session.get("file_id") else [],
            phone=user.whatsapp_phone,
        )
    except cs.ContactError as e:
        if e.code == "rate_limited":
            await _discard(db, user, session)
        return TextReply(body=e.message)
    except ForbiddenException:
        await _discard(db, user, session)
        return TextReply(body="I couldn't find that child on your account. Reply *menu* to start again.")
    await store.clear(user.id)
    return TextReply(body=result.ack_text)


async def _start_thread_reply(db, user, raw_id: str) -> MenuResponse:
    try:
        thread_id = uuid.UUID(raw_id)
        root = await cs.load_root(db, user.tenant_id, thread_id)
    except (ValueError, NotFoundException):
        return TextReply(body="That conversation isn't available any more. Reply *menu* for options.")
    if root.sender_id != user.id:
        return TextReply(body="That conversation isn't available any more. Reply *menu* for options.")
    await get_contact_session_store().set(user.id, {
        "state": STATE_THREAD_REPLY, "thread_id": str(root.id), "reference": root.reference,
    })
    return TextReply(body=(
        f"Type your reply to {root.reference} (you can add one photo or PDF).\n\n"
        "Send *cancel* to stop."
    ))


async def _thread_reply(db, user, session, text, media) -> MenuResponse:
    store = get_contact_session_store()
    ref = session.get("reference") or "your conversation"
    if _unsupported(text, media):
        return TextReply(body="I can take a typed message, one photo (JPEG/PNG) or one PDF. "
                              "Send *cancel* to stop.")
    try:
        cs.validate_body(text, has_attachment=bool(media))
        root = await cs.load_root(db, user.tenant_id, uuid.UUID(session["thread_id"]))
        await cs.check_thread_message_allowed(db, user, root.id)
    except cs.ContactError as e:
        if e.code == "rate_limited":
            await store.clear(user.id)
        return TextReply(body=f"{e.message}")
    except (NotFoundException, ValueError, KeyError):
        await store.clear(user.id)
        return TextReply(body="That conversation isn't available any more. Reply *menu* for options.")
    entity, error = await _take_media(db, user, media)
    if error:
        return TextReply(body=f"{error}\n\nSend *cancel* to stop.")
    try:
        await cs.parent_follow_up(
            db, parent=user, root=root, body=text, source=MessageSource.WHATSAPP.value,
            file_entity_ids=[entity.id] if entity else [],
        )
    except cs.ContactError as e:
        await store.clear(user.id)
        return TextReply(body=e.message)
    except NotFoundException:
        await store.clear(user.id)
        return TextReply(body="That conversation isn't available any more. Reply *menu* for options.")
    await store.clear(user.id)
    return TextReply(body=f"✅ Added to {ref}. The school will see it in ClassUp.")


# ---------------------------------------------------------------------------
# AI mode: draft + confirm (the AI never sends on its own)
# ---------------------------------------------------------------------------

async def draft_from_ai(
    db: AsyncSession, user: User, *, child_id: uuid.UUID, topic: str, message: str,
) -> tuple[MenuResponse | None, dict]:
    """Store an AI-drafted message as ``contact_confirm`` and return the
    Send / Edit / Cancel buttons. Returns (reply, tool_result)."""
    tenant = await db.get(Tenant, user.tenant_id)
    if user.role != Role.PARENT.value or not cs.whatsapp_contact_enabled(tenant):
        return None, {"drafted": False, "reason": "not_available"}
    topic = (topic or "").upper()
    if topic not in cs.TOPICS:
        return None, {"drafted": False, "reason": "bad_topic",
                      "allowed_topics": list(cs.TOPIC_ORDER)}
    try:
        body = cs.validate_body(message)
        student = await cs.child_for_parent(db, user, child_id)
        await cs.check_new_thread_allowed(db, user)
    except cs.ContactError as e:
        return None, {"drafted": False, "reason": e.code, "message": e.message}
    rec = await cs.resolve_recipients(db, tenant, student, topic)
    session = {
        "state": STATE_CONFIRM, "student_id": str(student.id), "family": False,
        "child_first": student.first_name, "topic": topic, "draft": body,
        "recipients": cs._recipient_phrase(rec, student.first_name),
        "no_class_teacher": rec.no_class_teacher, "file_id": None, "file_kind": None,
        "via": "ai",
    }
    await get_contact_session_store().set(user.id, session)
    return _confirm(session), {
        "drafted": True,
        "requires_confirmation": True,
        "recipients": session["recipients"],
        "note": ("Nothing has been sent. The parent now sees Send / Edit / Cancel "
                 "buttons under your reply and must tap Send themselves."),
    }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _drop_file(db, session: dict | None) -> None:
    """Soft-delete a captured-but-unsent attachment."""
    if not session or not session.get("file_id"):
        return
    try:
        entity = await db.get(FileEntity, uuid.UUID(session["file_id"]))
        if entity is not None and entity.deleted_at is None:
            from sqlalchemy import select
            from app.models.message import MessageAttachment
            linked = (await db.execute(select(MessageAttachment.id).where(
                MessageAttachment.file_entity_id == entity.id))).first()
            if linked is None:
                entity.deleted_at = datetime.now(timezone.utc)
                await db.commit()
    except Exception:
        logger.exception("could not drop pending contact attachment")


async def _discard(db, user, session) -> None:
    await _drop_file(db, session)
    await get_contact_session_store().clear(user.id)
