"""Contact the school — a parent's message to the school, as one thread.

A parent writes from the web compose page or the WhatsApp bot. The
message becomes a ``SCHOOL_CONTACT`` root in ``messages`` with one
``MessageRecipient`` per staff member it is routed to:

* the **office team** — ``tenant.settings.office_inbox_user_ids``, or
  every active SCHOOL_ADMIN when that list is empty;
* the child's **class teacher(s)** — ``TeacherClass`` rows on the child's
  class (a subject teacher is not a class teacher) — for every topic
  except Fees and Transport, which go to the office only.

Recipients are always resolved here, on the server. Nothing a client
sends can add or remove one.

Staff reply in ClassUp. The reply reaches the parent in-app and by email
and, when the WhatsApp gate passes, on WhatsApp: the full text inside
the 24-hour customer-service window (with a Reply button), otherwise the
``school_reply`` template with a link to the thread. A per-school
setting forces the link-only path.

Privacy: the parent never sees staff phone numbers or emails, and staff
never see the parent's phone number. Emails carry a 200-character
preview and a "Reply in ClassUp" button.
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from typing import Any, Iterable

from sqlalchemy import Integer, cast, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import noload

from app.exceptions import ClassUpException, ForbiddenException, NotFoundException
from app.models.file_entity import FileCategory, FileEntity
from app.models.message import (
    Message,
    MessageAttachment,
    MessageRecipient,
    MessageSource,
    MessageType,
)
from app.models.parent_access import link_is_live
from app.models.school_class import SchoolClass, TeacherClass
from app.models.student import ParentStudent, Student
from app.models.tenant import Tenant
from app.models.user import Role, User

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Topics + routing (owner ruling 2026-11-28)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Topic:
    code: str
    label: str
    # True → office team AND the child's class teacher(s).
    # False → office team only.
    to_class_teacher: bool


TOPICS: dict[str, Topic] = {
    t.code: t for t in (
        Topic("ABSENCE", "Absence / late", True),
        Topic("LEARNING", "Learning & homework", True),
        Topic("WELLBEING", "Wellbeing / concern", True),
        Topic("FEES", "Fees", False),
        Topic("TRANSPORT", "Transport", False),
        Topic("OTHER", "Other", True),
    )
}
TOPIC_ORDER = ("ABSENCE", "LEARNING", "WELLBEING", "FEES", "TRANSPORT", "OTHER")

FAMILY_PREFIX = "Family · "
MAX_BODY_CHARS = 2000
NEW_THREADS_PER_DAY = 5
MESSAGES_PER_THREAD_PER_DAY = 30
WINDOW = timedelta(hours=24)

# Inbound media rules (JPEG / PNG ≤ 5 MB, PDF ≤ 10 MB).
ALLOWED_MEDIA = {
    "image/jpeg": (5 * 1024 * 1024, FileCategory.PHOTO, ".jpg"),
    "image/png": (5 * 1024 * 1024, FileCategory.PHOTO, ".png"),
    "application/pdf": (10 * 1024 * 1024, FileCategory.DOCUMENT, ".pdf"),
}

DEFAULT_SETTINGS: dict[str, Any] = {
    "enabled": True,
    "include_class_teacher": True,
    "office_hours": {"days": [0, 1, 2, 3, 4], "start": "07:30", "end": "16:00"},
    "reply_expectation_text": "We usually reply within 1 school day.",
    "emergency_phone": "",
    "replies_as_link_only": False,
}

# Safeguarding words: the thread is flagged Urgent for staff and the
# parent is reminded of the emergency number. Nothing is auto-answered.
_SAFEGUARDING = re.compile(
    r"\b(hurt|hurting|hurts|abuse[sd]?|abusing|abusive|bull(y|ied|ies|ying)|unsafe|"
    r"harm(ed|ing)?|self[- ]harm|suicid\w*|kill(ed|ing)?|threat(en|ened|ening|s)?|"
    r"assault(ed)?|violen(t|ce)|molest\w*|rape[d]?|beat(en|ing)?|"
    r"touched (me|him|her|them)|scared to go|afraid to go|in danger)\b",
    re.IGNORECASE,
)


class ContactError(ClassUpException):
    """A parent-facing refusal (rate limit, too long, bad attachment).

    ``message`` is safe to show the parent as-is."""

    def __init__(self, message: str, status_code: int = 400, code: str = "contact_error"):
        super().__init__(message, status_code=status_code)
        self.code = code


def topic_label(code: str | None) -> str:
    t = TOPICS.get((code or "").upper())
    return t.label if t else "Message"


def is_family_thread(root: Message) -> bool:
    return (root.subject or "").startswith(FAMILY_PREFIX)


def detect_urgent(text_value: str | None) -> bool:
    return bool(_SAFEGUARDING.search(text_value or ""))


def contact_settings(tenant: Tenant | None) -> dict[str, Any]:
    """Merged ``tenant.settings.contact_school`` with defaults, plus the
    office team ids (owner: stored at ``tenant.settings.office_inbox_user_ids``)."""
    raw = ((tenant.settings or {}) if tenant else {}) or {}
    stored = raw.get("contact_school") or {}
    merged = {**DEFAULT_SETTINGS, **{k: v for k, v in stored.items() if v is not None}}
    hours = {**DEFAULT_SETTINGS["office_hours"], **(stored.get("office_hours") or {})}
    merged["office_hours"] = hours
    ids = raw.get("office_inbox_user_ids")
    if ids is None:
        ids = stored.get("office_inbox_user_ids") or []
    merged["office_inbox_user_ids"] = [str(i) for i in ids if i]
    if not merged.get("emergency_phone") and tenant is not None:
        merged["emergency_phone"] = tenant.phone or ""
    return merged


def contact_enabled(tenant: Tenant | None) -> bool:
    return bool(tenant is not None and contact_settings(tenant).get("enabled", True))


def whatsapp_contact_enabled(tenant: Tenant | None) -> bool:
    """Bot entry point: the school setting is on and the
    ``features.whatsapp_contact_school`` flag isn't off (default on when
    WhatsApp is enabled — the bot gate already checks that)."""
    if not contact_enabled(tenant):
        return False
    features = ((tenant.settings or {}).get("features") or {})
    return bool(features.get("whatsapp_contact_school", True))


def is_office_open(tenant: Tenant, now: datetime | None = None) -> bool:
    hours = contact_settings(tenant)["office_hours"] or {}
    days = hours.get("days")
    if not days and days != []:
        return True
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(tenant.timezone or "Africa/Harare")
    except Exception:
        tz = timezone.utc
    local = (now or datetime.now(timezone.utc)).astimezone(tz)
    if local.weekday() not in [int(d) for d in (days or [])]:
        return False
    try:
        start = time.fromisoformat(str(hours.get("start") or "00:00"))
        end = time.fromisoformat(str(hours.get("end") or "23:59"))
    except ValueError:
        return True
    return start <= local.time().replace(tzinfo=None) < end


def _name(user: User | None) -> str:
    if user is None:
        return "School staff"
    return f"{user.first_name} {user.last_name}".strip()


# ---------------------------------------------------------------------------
# Recipient resolution
# ---------------------------------------------------------------------------

@dataclass
class Recipients:
    office: list[User] = field(default_factory=list)
    teachers: list[User] = field(default_factory=list)
    # The topic routes to class teachers but the child has none.
    no_class_teacher: bool = False

    @property
    def all(self) -> list[User]:
        seen: set[uuid.UUID] = set()
        out: list[User] = []
        for u in [*self.office, *self.teachers]:
            if u.id not in seen:
                seen.add(u.id)
                out.append(u)
        return out


async def office_team(db: AsyncSession, tenant: Tenant) -> list[User]:
    """Configured office team (active staff of this tenant), else every
    active SCHOOL_ADMIN."""
    ids = []
    for raw in contact_settings(tenant)["office_inbox_user_ids"]:
        try:
            ids.append(uuid.UUID(str(raw)))
        except ValueError:
            continue
    base = select(User).where(
        User.tenant_id == tenant.id,
        User.is_active.is_(True),
        User.deleted_at.is_(None),
    ).order_by(User.first_name, User.last_name)
    if ids:
        rows = list((await db.execute(base.where(
            User.id.in_(ids),
            User.role.in_((Role.SCHOOL_ADMIN.value, Role.TEACHER.value)),
        ))).scalars())
        if rows:
            return rows
    return list((await db.execute(base.where(
        User.role == Role.SCHOOL_ADMIN.value,
    ))).scalars())


async def class_teachers(db: AsyncSession, student: Student) -> list[User]:
    """TeacherClass teachers of the child's class (not subject teachers)."""
    if not student.class_id:
        return []
    return list((await db.execute(
        select(User)
        .join(TeacherClass, TeacherClass.teacher_id == User.id)
        .where(
            TeacherClass.class_id == student.class_id,
            User.tenant_id == student.tenant_id,
            User.is_active.is_(True),
            User.deleted_at.is_(None),
        )
        .order_by(TeacherClass.is_primary.desc(), User.first_name, User.last_name)
    )).scalars().unique())


async def resolve_recipients(
    db: AsyncSession, tenant: Tenant, student: Student, topic: str, *, family: bool = False,
) -> Recipients:
    office = await office_team(db, tenant)
    rec = Recipients(office=office)
    t = TOPICS[topic]
    if family or not t.to_class_teacher:
        return rec
    if not contact_settings(tenant).get("include_class_teacher", True):
        return rec
    teachers = await class_teachers(db, student)
    office_ids = {u.id for u in office}
    rec.teachers = [u for u in teachers if u.id not in office_ids]
    rec.no_class_teacher = not teachers
    return rec


async def is_office_member(db: AsyncSession, tenant: Tenant, user_id: uuid.UUID) -> bool:
    return any(u.id == user_id for u in await office_team(db, tenant))


async def can_see_all_threads(db: AsyncSession, tenant: Tenant, user: User) -> bool:
    if user.role in (Role.SCHOOL_ADMIN.value, Role.SUPER_ADMIN.value):
        return True
    if user.role != Role.TEACHER.value:
        return False
    return await is_office_member(db, tenant, user.id)


# ---------------------------------------------------------------------------
# Parent ↔ child checks
# ---------------------------------------------------------------------------

async def parent_children(db: AsyncSession, parent: User) -> list[Student]:
    """Active children this parent may write about (live link)."""
    return list((await db.execute(
        select(Student)
        .join(ParentStudent, ParentStudent.student_id == Student.id)
        .where(
            ParentStudent.parent_id == parent.id,
            Student.tenant_id == parent.tenant_id,
            Student.deleted_at.is_(None),
            Student.is_active.is_(True),
            link_is_live(),
        )
        .order_by(Student.first_name, Student.last_name)
    )).scalars().unique())


async def child_for_parent(db: AsyncSession, parent: User, student_id: uuid.UUID) -> Student:
    student = (await db.execute(
        select(Student)
        .join(ParentStudent, ParentStudent.student_id == Student.id)
        .where(
            ParentStudent.parent_id == parent.id,
            Student.id == student_id,
            Student.tenant_id == parent.tenant_id,
            Student.deleted_at.is_(None),
            Student.is_active.is_(True),
            link_is_live(),
        )
    )).scalars().first()
    if student is None:
        raise ForbiddenException("You can only message the school about your own children.")
    return student


# ---------------------------------------------------------------------------
# Guardrails
# ---------------------------------------------------------------------------

def _start_of_day_utc() -> datetime:
    now = datetime.now(timezone.utc)
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


async def _redis_daily_counter(key: str, cap: int) -> bool:
    """Phone-digit bucket (normalised like the webhook rate keys). Fails
    open without Redis — the DB count below is authoritative."""
    from app.services.ai_telemetry import _redis_client

    client = await _redis_client()
    if client is None:
        return True
    try:
        current = int(await client.incr(key))
        if current == 1:
            await client.expire(key, 26 * 60 * 60)
        return current <= cap
    except Exception:
        logger.exception("contact rate counter failed")
        return True


def phone_digits(phone: str | None) -> str:
    return "".join(ch for ch in str(phone or "") if ch.isdigit())


async def check_new_thread_allowed(db: AsyncSession, parent: User, *, phone: str | None = None) -> None:
    count = (await db.execute(
        select(func.count(Message.id)).where(
            Message.tenant_id == parent.tenant_id,
            Message.sender_id == parent.id,
            Message.message_type == MessageType.SCHOOL_CONTACT.value,
            Message.parent_message_id.is_(None),
            Message.created_at >= _start_of_day_utc(),
        )
    )).scalar() or 0
    if count >= NEW_THREADS_PER_DAY:
        raise ContactError(
            "You've already started 5 conversations with the school today. "
            "Please add to one of them, or try again tomorrow.",
            status_code=429, code="rate_limited",
        )
    digits = phone_digits(phone)
    if digits:
        day = datetime.now(timezone.utc).strftime("%Y%m%d")
        ok = await _redis_daily_counter(f"wa:contact:new:{digits}:{day}", NEW_THREADS_PER_DAY)
        if not ok:
            raise ContactError(
                "You've already started 5 conversations with the school today. "
                "Please try again tomorrow.", status_code=429, code="rate_limited",
            )


async def check_thread_message_allowed(db: AsyncSession, parent: User, thread_id: uuid.UUID) -> None:
    count = (await db.execute(
        select(func.count(Message.id)).where(
            Message.tenant_id == parent.tenant_id,
            Message.sender_id == parent.id,
            or_(Message.id == thread_id, Message.parent_message_id == thread_id),
            Message.created_at >= _start_of_day_utc(),
        )
    )).scalar() or 0
    if count >= MESSAGES_PER_THREAD_PER_DAY:
        raise ContactError(
            "That's a lot of messages on one conversation today. The school "
            "will read what you've sent; please wait for their reply.",
            status_code=429, code="rate_limited",
        )


def validate_body(body: str | None, *, has_attachment: bool = False) -> str:
    value = (body or "").strip()
    if len(value) > MAX_BODY_CHARS:
        raise ContactError(
            f"Your message is {len(value):,} characters. Please keep it under "
            f"{MAX_BODY_CHARS:,} characters (you can send a second message after).",
            status_code=422, code="too_long",
        )
    if not value and not has_attachment:
        raise ContactError("Please type a message.", status_code=422, code="empty")
    return value


def sniff_mime(content: bytes) -> str | None:
    """Content-based MIME type (python-magic, with a signature fallback)."""
    try:
        import magic  # type: ignore
        detected = magic.from_buffer(content[:2048], mime=True)
        if detected:
            return detected
    except Exception:
        pass
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith(b"%PDF-"):
        return "application/pdf"
    return None


async def store_attachment(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    uploaded_by: uuid.UUID,
    content: bytes,
    filename: str | None,
) -> FileEntity:
    """MIME-check + size-check + store to R2 as a FileEntity (not yet
    linked to a message). Raises ContactError on anything not allowed."""
    mime = sniff_mime(content)
    rule = ALLOWED_MEDIA.get(mime or "")
    if rule is None:
        raise ContactError(
            "Sorry, I can only take a photo (JPEG or PNG) or a PDF.",
            status_code=415, code="bad_type",
        )
    max_bytes, category, ext = rule
    if len(content) > max_bytes:
        limit_mb = max_bytes // (1024 * 1024)
        raise ContactError(
            f"That file is too big. Photos can be up to 5 MB and PDFs up to 10 MB "
            f"(this one is over {limit_mb} MB).",
            status_code=413, code="too_big",
        )
    from app.services.file_service import get_file_service

    svc = get_file_service()
    safe = re.sub(r"[^\w.\- ]", "_", (filename or "").strip())[:120] or f"attachment{ext}"
    if not safe.lower().endswith(ext) and not (ext == ".jpg" and safe.lower().endswith(".jpeg")):
        safe = f"{safe}{ext}"
    storage_path = f"{tenant_id}/{category.value}/contact/{uuid.uuid4()}{ext}"
    await svc.put_object(storage_path, content, mime)
    entity = FileEntity(
        tenant_id=tenant_id,
        storage_path=storage_path,
        original_name=safe,
        content_type=mime,
        file_size=len(content),
        file_category=category.value,
        uploaded_by=uploaded_by,
    )
    db.add(entity)
    await db.flush()
    return entity


async def _attach(
    db: AsyncSession, message: Message, file_ids: Iterable[uuid.UUID], uploader_id: uuid.UUID,
) -> list[FileEntity]:
    """Link uploaded files to ``message``. Only the uploader's own, unlinked,
    allowed-type files on this tenant are accepted."""
    ids = [fid for fid in file_ids if fid]
    if not ids:
        return []
    files = list((await db.execute(
        select(FileEntity).where(
            FileEntity.id.in_(ids),
            FileEntity.tenant_id == message.tenant_id,
            FileEntity.uploaded_by == uploader_id,
            FileEntity.deleted_at.is_(None),
            FileEntity.content_type.in_(tuple(ALLOWED_MEDIA)),
        )
    )).scalars())
    if len(files) != len(set(ids)):
        raise ContactError("That attachment isn't available.", status_code=422, code="bad_attachment")
    already = (await db.execute(
        select(MessageAttachment.file_entity_id).where(MessageAttachment.file_entity_id.in_(ids))
    )).scalars().first()
    if already is not None:
        raise ContactError("That attachment was already sent.", status_code=422, code="bad_attachment")
    for i, f in enumerate(files):
        db.add(MessageAttachment(message_id=message.id, file_entity_id=f.id, display_order=i))
    return files


async def next_reference(db: AsyncSession, tenant_id: uuid.UUID) -> str:
    """Per-tenant ``C-NNNN`` (from C-1001). A transaction-scoped advisory
    lock serialises concurrent sends on one school."""
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
        {"k": f"classup-contact-ref:{tenant_id}"},
    )
    current = (await db.execute(
        select(func.max(cast(func.substr(Message.reference, 3), Integer))).where(
            Message.tenant_id == tenant_id,
            Message.reference.like("C-%"),
        )
    )).scalar()
    return f"C-{(current or 1000) + 1}"


# ---------------------------------------------------------------------------
# Starting a thread
# ---------------------------------------------------------------------------

@dataclass
class ContactResult:
    message: Message
    reference: str
    recipients: Recipients
    ack_text: str
    is_urgent: bool


def _recipient_phrase(rec: Recipients, child_first: str) -> str:
    parts: list[str] = []
    office = rec.office
    if len(office) == 1:
        parts.append(f"{_name(office[0])} (school office)")
    elif office:
        parts.append("the school office")
    for t in rec.teachers[:2]:
        parts.append(f"{_name(t)} ({child_first}'s class teacher)")
    if len(rec.teachers) > 2:
        parts.append("the other class teachers")
    if not parts:
        return "the school"
    if len(parts) == 1:
        return parts[0]
    return ", ".join(parts[:-1]) + " and " + parts[-1]


def build_ack(
    tenant: Tenant, rec: Recipients, *, reference: str, child_first: str,
    is_urgent: bool, now: datetime | None = None, whatsapp: bool = True,
) -> str:
    cfg = contact_settings(tenant)
    tick = "✅ " if whatsapp else ""
    lines = [f"{tick}Sent to {_recipient_phrase(rec, child_first)}. Ref {reference}."]
    if rec.no_class_teacher:
        lines.append(
            f"{child_first}'s class has no class teacher yet, so the school office will reply."
        )
    if not is_office_open(tenant, now):
        lines.append("The school is closed now; we'll reply on the next school day.")
    expectation = (cfg.get("reply_expectation_text") or "").strip()
    if expectation:
        lines.append(expectation)
    phone = (cfg.get("emergency_phone") or "").strip()
    if is_urgent:
        lines.append(
            f"If {child_first} is in danger right now, please call "
            f"{phone or 'the school'} immediately."
        )
    elif phone:
        lines.append(f"For emergencies please call {phone}.")
    return "\n".join(lines)


async def start_thread(
    db: AsyncSession,
    *,
    parent: User,
    student_id: uuid.UUID,
    topic: str,
    body: str,
    source: str = MessageSource.WEB.value,
    family: bool = False,
    subject: str | None = None,
    file_entity_ids: Iterable[uuid.UUID] = (),
    phone: str | None = None,
) -> ContactResult:
    """Create a SCHOOL_CONTACT thread and fan it out to its recipients."""
    if parent.role != Role.PARENT.value:
        raise ForbiddenException("Only parents can contact the school this way.")
    tenant = await db.get(Tenant, parent.tenant_id)
    if tenant is None or not contact_enabled(tenant):
        raise ContactError("Messaging the school isn't available right now.", status_code=403,
                           code="disabled")
    topic = (topic or "").upper()
    if topic not in TOPICS:
        raise ContactError("Please pick a topic.", status_code=422, code="bad_topic")
    file_entity_ids = list(file_entity_ids or [])
    body = validate_body(body, has_attachment=bool(file_entity_ids))

    if family:
        children = await parent_children(db, parent)
        if not children:
            raise ForbiddenException("You can only message the school about your own children.")
        student = children[0]
    else:
        student = await child_for_parent(db, parent, student_id)

    await check_new_thread_allowed(db, parent, phone=phone)

    rec = await resolve_recipients(db, tenant, student, topic, family=family)
    if not rec.all:
        raise ContactError("The school hasn't set up who answers messages yet.",
                           status_code=409, code="no_recipients")

    label = topic_label(topic)
    clean_subject = (subject or "").strip()[:200] or label
    if family:
        clean_subject = f"{FAMILY_PREFIX}{clean_subject}"
    is_urgent = detect_urgent(body) or detect_urgent(clean_subject)
    if not body:
        body = "(attachment)"

    reference = await next_reference(db, tenant.id)
    message = Message(
        tenant_id=tenant.id,
        sender_id=parent.id,
        message_type=MessageType.SCHOOL_CONTACT.value,
        subject=clean_subject[:255],
        body=body,
        student_id=student.id,
        class_id=student.class_id,
        parent_message_id=None,
        status="SENT",
        source=source,
        topic=topic,
        is_urgent=is_urgent,
        reference=reference,
    )
    db.add(message)
    await db.flush()
    for u in rec.all:
        db.add(MessageRecipient(message_id=message.id, user_id=u.id))
    await _attach(db, message, file_entity_ids, parent.id)
    await db.commit()
    logger.info(
        "contact thread %s created tenant=%s source=%s topic=%s urgent=%s recipients=%d",
        reference, tenant.id, source, topic, is_urgent, len(rec.all),
    )

    try:
        await _notify_staff(db, tenant=tenant, root=message, message=message, parent=parent,
                            student=student, staff=rec.all, is_new=True)
    except Exception:
        logger.exception("contact fan-out failed for %s", reference)

    ack = build_ack(
        tenant, rec, reference=reference, child_first=student.first_name,
        is_urgent=is_urgent, whatsapp=(source == MessageSource.WHATSAPP.value),
    )
    return ContactResult(message=message, reference=reference, recipients=rec,
                         ack_text=ack, is_urgent=is_urgent)


def _parent_threads(parent: User, source: str):
    return select(Message).where(
        Message.tenant_id == parent.tenant_id,
        Message.sender_id == parent.id,
        Message.parent_message_id.is_(None),
        Message.message_type == MessageType.SCHOOL_CONTACT.value,
        Message.source == source,
    )


async def count_parent_threads(db: AsyncSession, parent: User, source: str) -> int:
    """How many threads ``parent`` has ever started from ``source``
    (deleted ones included, so the count only grows). The WhatsApp send
    step records it before ``start_thread`` so a replayed Send can tell
    whether the interrupted attempt already created the thread."""
    q = _parent_threads(parent, source).with_only_columns(func.count(Message.id))
    return int((await db.execute(q)).scalar() or 0)


async def ack_for_latest_thread(
    db: AsyncSession, parent: User, source: str, *, family: bool = False,
) -> str | None:
    """The acknowledgement for the newest thread ``parent`` started from
    ``source`` (recipients as they are now), or None when there is none."""
    root = (await db.execute(
        _parent_threads(parent, source).where(Message.deleted_at.is_(None))
        .order_by(Message.created_at.desc(), Message.id.desc()).limit(1)
    )).scalar_one_or_none()
    if root is None:
        return None
    tenant = await db.get(Tenant, parent.tenant_id)
    student = await db.get(Student, root.student_id) if root.student_id else None
    if tenant is None or student is None:
        return None
    topic = (root.topic or "").upper()
    if topic not in TOPICS:
        topic = "OTHER"
    rec = await resolve_recipients(db, tenant, student, topic, family=family)
    return build_ack(tenant, rec, reference=root.reference or "", child_first=student.first_name,
                     is_urgent=bool(root.is_urgent),
                     whatsapp=(source == MessageSource.WHATSAPP.value))


# ---------------------------------------------------------------------------
# Replies
# ---------------------------------------------------------------------------

async def load_root(db: AsyncSession, tenant_id: uuid.UUID, thread_id: uuid.UUID) -> Message:
    root = (await db.execute(
        select(Message).where(
            Message.id == thread_id,
            Message.tenant_id == tenant_id,
            Message.deleted_at.is_(None),
            Message.parent_message_id.is_(None),
            Message.message_type == MessageType.SCHOOL_CONTACT.value,
        )
    )).scalar_one_or_none()
    if root is None:
        raise NotFoundException("Thread")
    return root


async def staff_can_access(db: AsyncSession, tenant: Tenant, user: User, root: Message) -> bool:
    if await can_see_all_threads(db, tenant, user):
        return True
    hit = (await db.execute(
        select(MessageRecipient.id)
        .join(Message, Message.id == MessageRecipient.message_id)
        .where(
            MessageRecipient.user_id == user.id,
            or_(Message.id == root.id, Message.parent_message_id == root.id),
        )
        .limit(1)
    )).first()
    return hit is not None


async def current_staff_set(db: AsyncSession, tenant: Tenant, root: Message) -> list[User]:
    """Who a parent's follow-up goes to now: the routing rule applied to
    today's office team and class teachers."""
    student = await db.get(Student, root.student_id) if root.student_id else None
    if student is None:
        return await office_team(db, tenant)
    rec = await resolve_recipients(db, tenant, student, root.topic or "OTHER",
                                   family=is_family_thread(root))
    return rec.all


async def parent_follow_up(
    db: AsyncSession,
    *,
    parent: User,
    root: Message,
    body: str,
    source: str = MessageSource.WEB.value,
    file_entity_ids: Iterable[uuid.UUID] = (),
) -> Message:
    if root.sender_id != parent.id:
        raise NotFoundException("Thread")
    file_entity_ids = list(file_entity_ids or [])
    body = validate_body(body, has_attachment=bool(file_entity_ids)) or "(attachment)"
    # Orphan cleanup: once the child has left, history stays readable but
    # the thread no longer takes replies.
    if root.student_id:
        try:
            await child_for_parent(db, parent, root.student_id)
        except ForbiddenException:
            raise ContactError(
                "This conversation is closed because the child is no longer at the school.",
                status_code=403, code="closed",
            )
    await check_thread_message_allowed(db, parent, root.id)
    tenant = await db.get(Tenant, parent.tenant_id)
    staff = await current_staff_set(db, tenant, root)
    if not staff:
        raise ContactError("The school hasn't set up who answers messages yet.",
                           status_code=409, code="no_recipients")
    message = Message(
        tenant_id=root.tenant_id, sender_id=parent.id,
        message_type=MessageType.REPLY.value, body=body,
        student_id=root.student_id, class_id=root.class_id,
        parent_message_id=root.id, status="SENT", source=source,
    )
    db.add(message)
    await db.flush()
    for u in staff:
        db.add(MessageRecipient(message_id=message.id, user_id=u.id))
    await _attach(db, message, file_entity_ids, parent.id)
    if detect_urgent(body) and not root.is_urgent:
        root.is_urgent = True
    await db.commit()
    try:
        student = await db.get(Student, root.student_id) if root.student_id else None
        await _notify_staff(db, tenant=tenant, root=root, message=message, parent=parent,
                            student=student, staff=staff, is_new=False)
    except Exception:
        logger.exception("contact follow-up fan-out failed for %s", root.reference)
    return message


async def staff_reply(
    db: AsyncSession,
    *,
    staff: User,
    root: Message,
    body: str,
    file_entity_ids: Iterable[uuid.UUID] = (),
) -> Message:
    tenant = await db.get(Tenant, root.tenant_id)
    if not await staff_can_access(db, tenant, staff, root):
        raise NotFoundException("Thread")
    file_entity_ids = list(file_entity_ids or [])
    body = validate_body(body, has_attachment=bool(file_entity_ids)) or "(attachment)"
    parent = await db.get(User, root.sender_id)
    if parent is None or parent.deleted_at is not None:
        raise ContactError("This parent's account is closed, so replies can't be delivered.",
                           status_code=409, code="closed")
    message = Message(
        tenant_id=root.tenant_id, sender_id=staff.id,
        message_type=MessageType.REPLY.value, body=body,
        student_id=root.student_id, class_id=root.class_id,
        parent_message_id=root.id, status="SENT", source=MessageSource.WEB.value,
    )
    db.add(message)
    await db.flush()
    db.add(MessageRecipient(message_id=message.id, user_id=parent.id))
    files = await _attach(db, message, file_entity_ids, staff.id)
    # "Someone's got it": earlier messages are read for every staff member.
    in_thread = select(Message.id).where(
        or_(Message.id == root.id, Message.parent_message_id == root.id),
        Message.sender_id == root.sender_id,
    )
    await db.execute(
        update(MessageRecipient)
        .where(
            MessageRecipient.message_id.in_(in_thread),
            MessageRecipient.user_id != parent.id,
            MessageRecipient.is_read.is_(False),
        )
        .values(is_read=True, read_at=datetime.now(timezone.utc))
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    try:
        await notify_parent_of_reply(db, tenant=tenant, root=root, reply=message,
                                     parent=parent, staff=staff, files=files)
    except Exception:
        logger.exception("contact reply delivery failed for %s", root.reference)
    return message


# ---------------------------------------------------------------------------
# Labels + status
# ---------------------------------------------------------------------------

async def class_teacher_ids(db: AsyncSession, class_id: uuid.UUID | None) -> set[uuid.UUID]:
    if not class_id:
        return set()
    return set((await db.execute(
        select(TeacherClass.teacher_id).where(TeacherClass.class_id == class_id)
    )).scalars())


def staff_label(user: User | None, teacher_ids: set[uuid.UUID]) -> str:
    """What the parent sees: "Name (class teacher)" / "Name (school office)"."""
    if user is None:
        return "School staff"
    role = "class teacher" if user.id in teacher_ids else "school office"
    return f"{_name(user)} ({role})"


def _ago(delta: timedelta) -> str:
    days = delta.days
    if days >= 1:
        return f"{days} day{'s' if days != 1 else ''}"
    hours = delta.seconds // 3600
    if hours >= 1:
        return f"{hours} h"
    return f"{max(1, delta.seconds // 60)} min"


def thread_status(root_sender_id, last_sender_id, last_sender_name, last_at, now=None) -> dict:
    now = now or datetime.now(timezone.utc)
    if last_sender_id is None or last_sender_id == root_sender_id:
        since = now - last_at if last_at else timedelta(0)
        return {"state": "waiting", "label": f"Waiting for reply · {_ago(since)}",
                "answered_by": None}
    return {"state": "answered", "label": f"Answered by {last_sender_name}",
            "answered_by": last_sender_name}


@dataclass
class ThreadRow:
    thread_id: uuid.UUID
    reference: str | None
    topic: str | None
    topic_label: str
    is_family: bool
    is_urgent: bool
    source: str
    student_name: str
    class_name: str | None
    parent_name: str
    subject: str | None
    last_message_body: str
    last_message_at: datetime
    last_sender_name: str
    status: dict
    unread_count: int

    def as_dict(self) -> dict:
        return {**self.__dict__}


async def list_threads(
    db: AsyncSession,
    *,
    tenant: Tenant,
    viewer: User,
    scope: str = "mine",
    page: int = 1,
    page_size: int = 20,
) -> tuple[list[ThreadRow], int]:
    """Staff contact inbox. ``scope="all"`` is for the office team / admins
    (ForbiddenException otherwise); ``mine`` = threads routed to the viewer."""
    sees_all = await can_see_all_threads(db, tenant, viewer)
    if scope == "all" and not sees_all:
        raise ForbiddenException("Only the school office can see every contact thread.")
    if viewer.role not in (Role.SCHOOL_ADMIN.value, Role.SUPER_ADMIN.value, Role.TEACHER.value):
        raise ForbiddenException("Staff only.")

    thread_expr = func.coalesce(Message.parent_message_id, Message.id)
    activity = (
        select(thread_expr.label("tid"), func.max(Message.created_at).label("last_at"))
        .where(Message.tenant_id == tenant.id, Message.deleted_at.is_(None))
        .group_by(thread_expr)
        .subquery()
    )
    filters = [
        Message.tenant_id == tenant.id,
        Message.deleted_at.is_(None),
        Message.parent_message_id.is_(None),
        Message.message_type == MessageType.SCHOOL_CONTACT.value,
    ]
    if not (scope == "all" and sees_all):
        mine = (
            select(func.coalesce(Message.parent_message_id, Message.id))
            .join(MessageRecipient, MessageRecipient.message_id == Message.id)
            .where(MessageRecipient.user_id == viewer.id, Message.tenant_id == tenant.id)
        )
        filters.append(Message.id.in_(mine))

    total = (await db.execute(select(func.count(Message.id)).where(*filters))).scalar() or 0
    if not total:
        return [], 0

    roots_q = (
        select(Message, activity.c.last_at)
        .options(noload(Message.sender), noload(Message.student), noload(Message.school_class),
                 noload(Message.recipients))
        .join(activity, activity.c.tid == Message.id)
        .where(*filters)
        .order_by(Message.is_urgent.desc(), activity.c.last_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    rows = (await db.execute(roots_q)).all()
    roots = [r[0] for r in rows]
    last_at_map = {r[0].id: r[1] for r in rows}
    ids = [r.id for r in roots]

    # Last message per thread (+ its sender's name) in one statement.
    last_q = (
        select(
            thread_expr.label("tid"), Message.body, Message.sender_id,
            User.first_name, User.last_name,
        )
        .join(User, User.id == Message.sender_id)
        .where(
            Message.tenant_id == tenant.id, Message.deleted_at.is_(None),
            or_(Message.id.in_(ids), Message.parent_message_id.in_(ids)),
        )
        .order_by(thread_expr, Message.created_at.desc())
        .distinct(thread_expr)
    )
    last_map = {r.tid: r for r in (await db.execute(last_q)).all()}

    # Child, class and parent names.
    people_q = (
        select(Message.id, Student.first_name, Student.last_name, SchoolClass.name,
               User.first_name, User.last_name)
        .select_from(Message)
        .outerjoin(Student, Student.id == Message.student_id)
        .outerjoin(SchoolClass, SchoolClass.id == Student.class_id)
        .outerjoin(User, User.id == Message.sender_id)
        .where(Message.id.in_(ids))
    )
    people = {r[0]: r for r in (await db.execute(people_q)).all()}

    unread_q = (
        select(thread_expr.label("tid"), func.count(MessageRecipient.id))
        .join(Message, Message.id == MessageRecipient.message_id)
        .where(
            MessageRecipient.user_id == viewer.id,
            MessageRecipient.is_read.is_(False),
            Message.tenant_id == tenant.id,
            Message.deleted_at.is_(None),
            thread_expr.in_(ids),
        )
        .group_by(thread_expr)
    )
    unread = {r[0]: r[1] for r in (await db.execute(unread_q)).all()}

    out: list[ThreadRow] = []
    now = datetime.now(timezone.utc)
    for root in roots:
        p = people.get(root.id)
        last = last_map.get(root.id)
        last_name = f"{last.first_name} {last.last_name}".strip() if last else ""
        family = is_family_thread(root)
        out.append(ThreadRow(
            thread_id=root.id,
            reference=root.reference,
            topic=root.topic,
            topic_label=topic_label(root.topic),
            is_family=family,
            is_urgent=root.is_urgent,
            source=root.source,
            student_name=("Family" if family else (f"{p[1]} {p[2]}" if p and p[1] else "Unknown")),
            class_name=(None if family else (p[3] if p else None)),
            parent_name=(f"{p[4]} {p[5]}" if p and p[4] else "Parent"),
            subject=root.subject,
            last_message_body=(last.body if last else root.body)[:120],
            last_message_at=last_at_map.get(root.id) or root.created_at,
            last_sender_name=last_name or (f"{p[4]} {p[5]}" if p and p[4] else "Parent"),
            status=thread_status(root.sender_id, last.sender_id if last else None,
                                 last_name, last_at_map.get(root.id), now),
            unread_count=unread.get(root.id, 0),
        ))
    return out, total


async def thread_meta(db: AsyncSession, root: Message, messages: list[Message]) -> dict:
    """Per-thread display data for the thread page."""
    teacher_ids = await class_teacher_ids(db, root.class_id)
    labels = {}
    for m in messages:
        if m.sender_id == root.sender_id:
            continue
        labels[m.sender_id] = staff_label(m.sender, teacher_ids)
    last = messages[-1] if messages else root
    last_name = _name(last.sender) if last.sender_id != root.sender_id else ""
    status = thread_status(root.sender_id, last.sender_id, last_name, last.created_at)
    return {
        "is_contact": True,
        "reference": root.reference,
        "topic_label": topic_label(root.topic),
        "is_family": is_family_thread(root),
        "is_urgent": root.is_urgent,
        "source": root.source,
        "staff_labels": labels,
        "status": status,
    }


# ---------------------------------------------------------------------------
# Notifications — staff side
# ---------------------------------------------------------------------------

def _thread_url(root_id: uuid.UUID) -> str:
    from app.config import get_settings
    base = (get_settings().app_base_url or "").rstrip("/")
    return f"{base}/messages/thread/{root_id}"


async def _notify_staff(
    db: AsyncSession, *, tenant: Tenant, root: Message, message: Message, parent: User,
    student: Student | None, staff: list[User], is_new: bool,
) -> None:
    from app.services.email_service import get_email_service
    from app.services.notification_service import get_notification_service
    from app.services.parent_notifier import can_notify_email

    family = is_family_thread(root)
    child_full = "the family" if family else (
        f"{student.first_name} {student.last_name}" if student else "a pupil")
    who = "a family's parent" if family else f"{child_full}'s parent"
    label = topic_label(root.topic)
    preview = (message.body or "")[:200]
    urgent = root.is_urgent
    title = f"{'Urgent: ' if urgent else ''}New message from {who} ({label})"
    if not is_new:
        title = f"{'Urgent: ' if urgent else ''}New reply from {who} ({label})"

    notif = get_notification_service()
    for u in staff:
        await notif.create_notification(
            db=db, user_id=u.id, title=title[:255],
            body=f"{root.reference} · {preview[:150]}",
            notification_type="MESSAGE_RECEIVED",
            reference_type="message_thread", reference_id=root.id,
            tenant_id=tenant.id, student_id=root.student_id, commit=False,
        )
    await db.commit()

    email = get_email_service()
    from app.config import get_settings
    base_url = get_settings().app_base_url
    for u in staff:
        if not can_notify_email(u, event="messages"):
            continue
        try:
            await email.send(
                to=u.email,
                subject=title,
                template_name="school_contact.html",
                context={
                    "child_name": child_full,
                    "who": who,
                    "topic_label": label,
                    "reference": root.reference,
                    "preview": preview,
                    "truncated": len(message.body or "") > 200,
                    "is_urgent": urgent,
                    "is_new": is_new,
                    "source": root.source,
                    "thread_url": _thread_url(root.id),
                    "tenant_name": tenant.name,
                    "app_name": "ClassUp",
                    "base_url": base_url,
                },
                from_name=tenant.name,
            )
        except Exception:
            logger.exception("contact email to staff %s failed", u.id)

    await _push_realtime(db, tenant_id=tenant.id, user_ids=[u.id for u in staff],
                         message=message, title=title)


async def _push_realtime(db, *, tenant_id, user_ids, message, title) -> None:
    try:
        from app.services.message_service import get_message_service
        from app.services.notification_service import get_notification_service
        from app.services.realtime_service import get_connection_manager

        manager = get_connection_manager()
        msg_svc = get_message_service()
        notif = get_notification_service()
        for uid in user_ids:
            await manager.send_message_received(
                user_id=str(uid), tenant_id=str(tenant_id),
                message_data={"message_id": str(message.id), "sender_name": title,
                              "student_name": "", "body_preview": message.body[:100]},
            )
            await manager.send_unread_count(
                user_id=str(uid), tenant_id=str(tenant_id),
                messages=await msg_svc.get_unread_count(db, user_id=uid),
                notifications=await notif.get_unread_count(db, uid),
            )
    except Exception:
        logger.debug("contact realtime push skipped", exc_info=True)


# ---------------------------------------------------------------------------
# Notifications — parent side (reply delivery)
# ---------------------------------------------------------------------------

async def last_inbound_at(db: AsyncSession, parent: User) -> datetime | None:
    """Time of this parent's last inbound WhatsApp from their current
    WhatsApp number (the 24-hour window is per number, F-02)."""
    from app.models.whatsapp_inbound import WhatsAppInboundMessage

    row = (await db.execute(
        select(WhatsAppInboundMessage.created_at, WhatsAppInboundMessage.from_phone)
        .where(WhatsAppInboundMessage.matched_user_id == parent.id)
        .order_by(WhatsAppInboundMessage.created_at.desc())
        .limit(1)
    )).first()
    if row is None:
        return None
    if phone_digits(row[1])[-9:] != phone_digits(parent.whatsapp_phone)[-9:]:
        return None
    return row[0]


def reply_button_id(thread_id: uuid.UUID) -> str:
    return f"reply:{thread_id}"


async def notify_parent_of_reply(
    db: AsyncSession, *, tenant: Tenant, root: Message, reply: Message, parent: User,
    staff: User, files: list[FileEntity] | None = None,
) -> str:
    """In-app + email always; WhatsApp per the 24 h window / link-only
    setting / gate. Returns ``freeform`` | ``template`` | ``skipped``."""
    from app.services.email_service import get_email_service
    from app.services.notification_service import get_notification_service
    from app.services.parent_notifier import can_notify_email

    student = await db.get(Student, root.student_id) if root.student_id else None
    family = is_family_thread(root)
    child_first = "your family" if family else (student.first_name if student else "your child")
    child_full = "your family" if family else (
        f"{student.first_name} {student.last_name}" if student else "your child")
    teacher_ids = await class_teacher_ids(db, root.class_id)
    label = staff_label(staff, teacher_ids)

    await get_notification_service().create_notification(
        db=db, user_id=parent.id, title=f"Reply from {label}"[:255],
        body=f"About {child_first}: {reply.body[:150]}",
        notification_type="MESSAGE_RECEIVED",
        reference_type="message_thread", reference_id=root.id,
        tenant_id=tenant.id, student_id=root.student_id,
    )

    if can_notify_email(parent, event="messages"):
        from app.config import get_settings
        try:
            await get_email_service().send(
                to=parent.email,
                subject=f"Reply from {tenant.name} about {child_first}",
                template_name="message_received.html",
                context={
                    "sender_name": label,
                    "student_name": child_full,
                    "message_body": reply.body[:300],
                    "tenant_name": tenant.name,
                    "app_name": "ClassUp",
                    "base_url": get_settings().app_base_url,
                    "thread_url": _thread_url(root.id),
                },
                from_name=tenant.name,
            )
        except Exception:
            logger.exception("contact reply email failed for parent %s", parent.id)

    await _push_realtime(db, tenant_id=tenant.id, user_ids=[parent.id], message=reply,
                         title=f"Reply from {label}")

    return await deliver_whatsapp(db, tenant=tenant, root=root, reply=reply, parent=parent,
                                  label=label, child_first=child_first, child_full=child_full,
                                  files=files or [])


async def deliver_whatsapp(
    db: AsyncSession, *, tenant: Tenant, root: Message, reply: Message, parent: User,
    label: str, child_first: str, child_full: str, files: list[FileEntity],
) -> str:
    from app.services import parent_notifier
    from app.services.whatsapp_log import record_outbound
    from app.services.whatsapp_service import get_whatsapp_service_from_db

    if not await parent_notifier._can_notify_whatsapp(db, parent, event="messages"):
        return "skipped"
    cfg = contact_settings(tenant)
    last = await last_inbound_at(db, parent)
    inside = last is not None and datetime.now(timezone.utc) - last < WINDOW

    # Full text (and files) only to a number the parent proved they hold
    # (F-02); otherwise the link-only school_reply template.
    from app.services.whatsapp_verification import is_verified_for
    verified = is_verified_for(parent)
    if inside and verified and not cfg.get("replies_as_link_only"):
        svc = await get_whatsapp_service_from_db(db)
        text_body = f"*{label}* about {child_first}:\n\n{reply.body}\n\nRef {root.reference}"
        buttons = [{"id": reply_button_id(root.id), "title": "Reply"}]
        try:
            if len(text_body) <= 1000:
                resp = await svc.send_interactive_buttons(
                    to_phone=parent.whatsapp_phone, body=text_body, buttons=buttons)
                await record_outbound(db, to_phone=parent.whatsapp_phone,
                                      message_type="interactive_buttons",
                                      body_text=f"{text_body}\n[buttons: Reply]",
                                      tenant_id=tenant.id, target_user_id=parent.id,
                                      sent_by_user_id=reply.sender_id, response=resp,
                                      error=None if resp else "send failed")
            else:
                resp = await svc.send_text_message(to_phone=parent.whatsapp_phone,
                                                   body=text_body[:4000])
                await record_outbound(db, to_phone=parent.whatsapp_phone, message_type="text",
                                      body_text=text_body, tenant_id=tenant.id,
                                      target_user_id=parent.id,
                                      sent_by_user_id=reply.sender_id, response=resp,
                                      error=None if resp else "send failed")
                if resp:
                    await svc.send_interactive_buttons(
                        to_phone=parent.whatsapp_phone,
                        body=f"Tap Reply to answer ({root.reference}).", buttons=buttons)
            if resp:
                await _send_files(db, svc, tenant=tenant, parent=parent, files=files,
                                  sender_id=reply.sender_id)
                await db.commit()
                return "freeform"
        except Exception:
            logger.exception("contact free-form reply failed for %s", root.reference)
        # Free-form refused (e.g. the window closed meanwhile) → template.

    ok = await parent_notifier._send_template(
        db, parent, "send_school_reply",
        school_name=tenant.name, child_name=child_full, thread_id=str(root.id),
        language="en_US",
    )
    await db.commit()
    if not ok:
        logger.info("contact reply %s: school_reply template not delivered "
                    "(not approved yet?) — in-app + email only", root.reference)
    return "template" if ok else "skipped"


async def _send_files(db, svc, *, tenant, parent, files, sender_id) -> None:
    if not files:
        return
    from app.services.file_service import get_file_service
    from app.services.whatsapp_log import record_outbound

    fs = get_file_service()
    for f in files:
        try:
            data = await fs.read_bytes(f)
            if f.content_type.startswith("image/"):
                resp = await svc.send_image_from_bytes(
                    to_phone=parent.whatsapp_phone, image_bytes=data, mime_type=f.content_type)
                kind = "image"
            else:
                resp = await svc.send_document_from_bytes(
                    to_phone=parent.whatsapp_phone, file_bytes=data,
                    mime_type=f.content_type, filename=f.original_name)
                kind = "document"
            await record_outbound(db, to_phone=parent.whatsapp_phone, message_type=kind,
                                  body_text=f"[{kind}: {f.original_name}]", tenant_id=tenant.id,
                                  target_user_id=parent.id, sent_by_user_id=sender_id,
                                  response=resp, error=None if resp else "send failed")
        except Exception:
            logger.exception("contact attachment %s not delivered", f.id)
