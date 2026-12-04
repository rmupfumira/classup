"""Durable conversation state for the v2 pipeline (design §11.2–11.3, §12).

Postgres ``whatsapp_conversations`` is the source of truth for what a
parent's WhatsApp conversation is in the middle of: the active child,
a pending clarification or retry shortcut, and the Contact-the-school
flow. Redis keeps only caches (the AI text history, rebuilt here from the
message logs when it is gone), so a Redis flush mid-conversation loses
nothing.

One turn:

1. ``load`` reads a frozen ``ConversationState`` (tenant-filtered): expired
   ``pending`` / ``flow`` are ignored, and an active child no longer
   linked to the parent (live ``parent_students`` links) is dropped.
2. The pipeline builds the ``TurnContext`` from it (``active_handle``,
   ``pending_state``, ``last_intents``, ``locale``) and works on a
   ``ConversationDraft``. The contact flow reads and writes its state
   through ``draft.flow_store()``.
3. ``draft.to_update()`` is the full state after the turn (or None when
   nothing changed). It travels in ``Plan.conversation`` and
   ``claims.commit_plan`` writes it with ``apply_update`` in the fenced
   plan transaction: a stale worker's state change rolls back with its
   plan.

Writes are optimistic: ``UPDATE … SET …, version = version + 1 WHERE id =
:id AND version = :expected``; an insert (no row yet) races on
``UNIQUE (tenant_id, user_id)``. Losing either race raises
``ConversationConflictError`` (a ``StateConflictError``): the plan rolls
back and the dispatcher re-runs the turn on the new state.

Two writes happen outside a turn's plan, each versioned the same way:

- ``ConversationDraft.checkpoint_flow``: the Contact-the-school *Send*
  records its idempotency marker (``send_key`` = the inbound id) and
  commits it before the thread is created, so a re-run of the same Send
  finds it and never starts a second thread (the marker used to live in
  Redis).
- ``record_retry_shortcut``: a correction ("Reply *invoice* to try
  again", design §15.7) stores the retry shortcut as the pending state.

Tenant safety: every query names ``tenant_id``; the table's composite
foreign keys make a row pointing at another school's user or child
impossible, and the table has the tenant RLS policy.
"""

from __future__ import annotations

import copy
import logging
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import delete, func, null, select, update
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Tenant, User, WhatsAppBotTurn, WhatsAppInboundMessage
from app.models.whatsapp_bot_turn import TurnOutcome
from app.models.whatsapp_conversation import WhatsAppConversation
from app.models.whatsapp_inbound import InboundStatus
from app.models.whatsapp_outbound import WhatsAppOutboundMessage
from app.services.wa_bot import timing
from app.services.wa_bot._frozen import ensure_immutable, freeze, thaw
from app.services.wa_bot.context import ChildRef, PendingKind, PendingState
from app.services.wa_bot.errors import StateConflictError
from app.services.wa_bot.plan import ConversationUpdate

logger = logging.getLogger(__name__)

__all__ = [
    "CLARIFY_KINDS",
    "ConversationConflictError",
    "ConversationDraft",
    "ConversationState",
    "FlowStore",
    "any_active_flow",
    "apply_update",
    "clarification_pending",
    "delete_for_user",
    "load",
    "purge_idle",
    "rebuild_history",
    "record_retry_shortcut",
    "retry_shortcut_pending",
]

# Pending kinds a clarification answer consumes (the next routed turn
# clears them). RETRY_DELIVERY stays until used, replaced or expired.
CLARIFY_KINDS: Final[frozenset[PendingKind]] = frozenset({
    PendingKind.CHILD_CHOICE, PendingKind.INVOICE_CHOICE, PendingKind.FREE_TEXT,
})
# A retry shortcut's request reference: "<capability>:<child handle>".
_RETRY_REF_SEP: Final = ":"
# AI history text limits (same as the AI engine's Redis history).
_HISTORY_TEXT_MAX: Final = 4000
# The slow-reply apology part (pipeline ``SLOW_REPLY_TEXT``) is not an answer.
_LATE_SUFFIX: Final = ":late"
# Reply parts whose text is history: a text answer, or the question of a
# clarification the AI asked (sent with buttons or a list), which the
# parent's next message answers (WA-QA-19b).
_HISTORY_PART_KINDS: Final = ("text", "interactive_buttons", "interactive_list")
_ANSWERED_OUTCOMES: Final = (
    TurnOutcome.REPLIED_AI.value, TurnOutcome.REPLIED_MENU.value,
    TurnOutcome.REPLIED_FLOW.value, TurnOutcome.FALLBACK_MENU.value,
)


class ConversationConflictError(StateConflictError):
    """The conversation row changed since the turn loaded it."""

    def __init__(self, reason: str = "CONVERSATION_VERSION") -> None:
        super().__init__(reason)


def _now(now: datetime | None) -> datetime:
    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    return now


def _aware(ts: datetime | None) -> datetime | None:
    if ts is not None and ts.tzinfo is None:
        return ts.replace(tzinfo=UTC)
    return ts


def _uuid(raw: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(raw))
    except (TypeError, ValueError):
        return None


def _parse_ts(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        return _aware(raw)
    if not isinstance(raw, str):
        return None
    try:
        return _aware(datetime.fromisoformat(raw))
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Snapshot
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class _Stored:
    """The row exactly as read (the baseline a draft diffs against)."""

    active_child_id: uuid.UUID | None = None
    pending: Mapping[str, Any] | None = None
    pending_expires_at: datetime | None = None
    flow: Mapping[str, Any] | None = None
    flow_expires_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ConversationState:
    """One parent's conversation at the start of a turn (frozen).

    ``active_child_id``, ``pending`` and ``flow`` are the *effective*
    values: expired state and a child that is no longer linked are already
    dropped (the next write clears them in the row)."""

    tenant_id: uuid.UUID
    user_id: uuid.UUID
    conversation_id: uuid.UUID | None
    version: int
    active_child_id: uuid.UUID | None
    pending: Mapping[str, Any] | None
    pending_expires_at: datetime | None
    flow: Mapping[str, Any] | None
    flow_expires_at: datetime | None
    linked_student_ids: tuple[uuid.UUID, ...]
    last_intents: tuple[str, ...]
    locale: str
    loaded_at: datetime
    stored: _Stored = field(default_factory=_Stored)

    def __post_init__(self) -> None:
        ensure_immutable(self, "ConversationState")

    @property
    def exists(self) -> bool:
        return self.conversation_id is not None

    def active_handle(self, children: Sequence[ChildRef]) -> str | None:
        """The active child's handle in this turn's context (handles are
        per turn; the row stores the student id)."""
        if self.active_child_id is None:
            return None
        for child in children:
            if child.student_id == self.active_child_id:
                return child.handle
        return None

    @property
    def pending_kind(self) -> PendingKind | None:
        if self.pending is None:
            return None
        try:
            return PendingKind(self.pending.get("kind"))
        except ValueError:
            return None

    def pending_state(self, children: Sequence[ChildRef]) -> PendingState | None:
        """The pending state with this turn's child handles. A pending
        state that names a child no longer linked is dropped."""
        kind = self.pending_kind
        if kind is None or self.pending_expires_at is None:
            return None
        p = self.pending
        created = _parse_ts(p.get("created_at")) or self.loaded_at
        created = min(created, self.pending_expires_at)
        by_student = {c.student_id: c.handle for c in children}
        if kind is PendingKind.RETRY_DELIVERY:
            student_id = _uuid(p.get("student_id"))
            handle = by_student.get(student_id) if student_id else None
            capability = p.get("capability")
            keywords = tuple(str(k) for k in p.get("keywords") or () if isinstance(k, str))
            if handle is None or not isinstance(capability, str) or not keywords:
                return None
            return PendingState(kind=kind, options=keywords, question=None, created_at=created,
                                expires_at=self.pending_expires_at,
                                request_ref=f"{capability}{_RETRY_REF_SEP}{handle}")
        options: tuple[str, ...] = ()
        if kind is PendingKind.CHILD_CHOICE:
            handles = []
            for opt in p.get("options") or ():
                student_id = _uuid(opt.get("student_id")) if isinstance(opt, Mapping) else None
                if student_id in by_student:
                    handles.append(by_student[student_id])
            options = tuple(handles)
        ref = p.get("request_ref")
        return PendingState(kind=kind, options=options, question=None, created_at=created,
                            expires_at=self.pending_expires_at,
                            request_ref=str(ref) if ref else None)

    def resolve_clarify_child(self, asked_handle: str,
                              children: Sequence[ChildRef]) -> tuple[bool, str | None]:
        """Map a ``clarify:child:<handle>`` answer through the pending
        CHILD_CHOICE (the handle is the one shown when the question was
        asked). Returns ``(known, handle now)``: ``known`` False when no
        pending choice names that handle (the caller uses the handle as
        is); ``handle now`` None when that child is no longer linked."""
        if self.pending_kind is not PendingKind.CHILD_CHOICE:
            return False, None
        for opt in self.pending.get("options") or ():
            if isinstance(opt, Mapping) and opt.get("handle") == asked_handle:
                student_id = _uuid(opt.get("student_id"))
                for child in children:
                    if child.student_id == student_id:
                        return True, child.handle
                return True, None
        return False, None


def clarification_pending(kind: str, *, options: Sequence[str], children: Sequence[ChildRef],
                          request_ref: uuid.UUID | str | None,
                          now: datetime) -> tuple[Mapping[str, Any], datetime]:
    """Stored pending state for a clarification the turn asked (``kind``
    from the ``respond`` call; CHILD_CHOICE options are handles, stored
    with their student ids). Returns (pending, expires_at)."""
    pk = PendingKind(kind)
    if pk not in CLARIFY_KINDS:
        raise ValueError(f"{kind} is not a clarification")
    stored_options: list[dict[str, str]] = []
    if pk is PendingKind.CHILD_CHOICE:
        by_handle = {c.handle: c for c in children}
        for handle in options:
            child = by_handle.get(handle)
            if child is not None:
                stored_options.append({"handle": handle, "student_id": str(child.student_id)})
    pending = freeze({
        "kind": pk.value,
        "options": stored_options,
        "request_ref": str(request_ref) if request_ref else None,
        "created_at": now.isoformat(),
    })
    return pending, now + timedelta(seconds=timing.CLARIFY_PENDING_TTL_S)


def retry_shortcut_pending(*, capability: str, student_id: uuid.UUID,
                           keywords: Sequence[str], now: datetime,
                           window_closes_at: datetime | None) -> tuple[Mapping[str, Any], datetime]:
    """Stored RETRY_DELIVERY pending state (design §15.7): replying one of
    ``keywords`` re-runs ``capability`` for that child. Never outlives
    the 24-hour window."""
    expires = now + timedelta(seconds=timing.RETRY_SHORTCUT_TTL_S)
    if window_closes_at is not None:
        expires = min(expires, _aware(window_closes_at))
    pending = freeze({
        "kind": PendingKind.RETRY_DELIVERY.value,
        "keywords": sorted({k.strip().lower() for k in keywords if k and k.strip()}),
        "capability": capability,
        "student_id": str(student_id),
        "created_at": now.isoformat(),
    })
    return pending, expires


# ---------------------------------------------------------------------------
# Load
# ---------------------------------------------------------------------------

async def _linked_student_ids(session: AsyncSession, tenant_id: uuid.UUID,
                              user_id: uuid.UUID) -> tuple[uuid.UUID, ...]:
    """Live links, exactly as the turn's context builds its children."""
    from app.services.parent_dashboard_service import load_children

    rows = await load_children(session, user_id, tenant_id, live_only=True)
    return tuple(r.id for r in rows)


async def _last_intents(session: AsyncSession, tenant_id: uuid.UUID,
                        user_id: uuid.UUID) -> tuple[str, ...]:
    row = (await session.execute(
        select(WhatsAppBotTurn.intents)
        .where(WhatsAppBotTurn.tenant_id == tenant_id,
               WhatsAppBotTurn.user_id == user_id,
               WhatsAppBotTurn.outcome.in_(_ANSWERED_OUTCOMES))
        .order_by(WhatsAppBotTurn.created_at.desc())
        .limit(1)
    )).scalar_one_or_none()
    return tuple(str(i) for i in (row or ()) if isinstance(i, str))


async def _locale(session: AsyncSession, tenant_id: uuid.UUID, user_id: uuid.UUID, *,
                  user: User | None = None, tenant: Tenant | None = None) -> str:
    from app.services.wa_bot.cards import norm_locale

    if (user is not None and "language" not in sa_inspect(user).unloaded
            and user.id == user_id and user.tenant_id == tenant_id):
        language = user.language
    else:
        language = (await session.execute(
            select(User.language).where(User.id == user_id, User.tenant_id == tenant_id)
        )).scalar_one_or_none()
    if not language:
        if (tenant is not None and "settings" not in sa_inspect(tenant).unloaded
                and tenant.id == tenant_id):
            settings = tenant.settings
        else:
            settings = (await session.execute(
                select(Tenant.settings).where(Tenant.id == tenant_id)
            )).scalar_one_or_none()
        language = (settings or {}).get("language")
    return norm_locale(language)


async def load(session: AsyncSession, tenant_id: uuid.UUID, user_id: uuid.UUID, *,
               now: datetime | None = None,
               linked_student_ids: Collection[uuid.UUID] | None = None,
               user: User | None = None, tenant: Tenant | None = None) -> ConversationState:
    """The parent's conversation at the start of a turn (see module doc).
    ``linked_student_ids`` (live links) is loaded when not given. ``user``
    / ``tenant``: the rows the turn already read (this turn's fresh user
    row), used for the locale instead of reading them again."""
    now = _now(now)
    row = (await session.execute(
        select(WhatsAppConversation).where(
            WhatsAppConversation.tenant_id == tenant_id,
            WhatsAppConversation.user_id == user_id,
        ).execution_options(populate_existing=True)
    )).scalar_one_or_none()
    linked = (tuple(linked_student_ids) if linked_student_ids is not None
              else await _linked_student_ids(session, tenant_id, user_id))
    last_intents = await _last_intents(session, tenant_id, user_id)
    locale = await _locale(session, tenant_id, user_id, user=user, tenant=tenant)
    if row is None:
        return ConversationState(
            tenant_id=tenant_id, user_id=user_id, conversation_id=None, version=0,
            active_child_id=None, pending=None, pending_expires_at=None, flow=None,
            flow_expires_at=None, linked_student_ids=linked, last_intents=last_intents,
            locale=locale, loaded_at=now,
        )
    stored = _Stored(
        active_child_id=row.active_child_id,
        pending=freeze(row.pending) if row.pending is not None else None,
        pending_expires_at=_aware(row.pending_expires_at),
        flow=freeze(row.flow) if row.flow is not None else None,
        flow_expires_at=_aware(row.flow_expires_at),
    )
    pending, pending_expires = stored.pending, stored.pending_expires_at
    if pending is None or pending_expires is None or pending_expires <= now:
        pending, pending_expires = None, None
    flow, flow_expires = stored.flow, stored.flow_expires_at
    if flow is None or flow_expires is None or flow_expires <= now:
        flow, flow_expires = None, None
    active = stored.active_child_id if stored.active_child_id in linked else None
    if stored.active_child_id is not None and active is None:
        logger.info("WhatsApp conversation %s: active child no longer linked, cleared",
                    row.id)
    return ConversationState(
        tenant_id=tenant_id, user_id=user_id, conversation_id=row.id, version=int(row.version),
        active_child_id=active, pending=pending, pending_expires_at=pending_expires,
        flow=flow, flow_expires_at=flow_expires, linked_student_ids=linked,
        last_intents=last_intents, locale=locale, loaded_at=now, stored=stored,
    )


# ---------------------------------------------------------------------------
# Write
# ---------------------------------------------------------------------------

def _json(value: Mapping[str, Any] | None):
    return null() if value is None else thaw(value)


async def apply_update(session: AsyncSession, upd: ConversationUpdate) -> int:
    """Write ``upd`` (the full state after a turn) with the optimistic
    version check. Returns the new version. Raises
    ``ConversationConflictError`` when the row changed (or appeared)
    since it was read. No commit: the caller's transaction commits."""
    _row_id, version = await _write(session, upd)
    return version


async def _write(session: AsyncSession, upd: ConversationUpdate) -> tuple[uuid.UUID, int]:
    """``apply_update``; returns (row id, new version)."""
    values = {
        "active_child_id": upd.active_child_id,
        "pending": _json(upd.pending),
        "pending_expires_at": upd.pending_expires_at,
        "flow": _json(upd.flow),
        "flow_expires_at": upd.flow_expires_at,
    }
    conv = WhatsAppConversation
    if upd.conversation_id is None:
        if upd.expected_version != 0:
            raise ConversationConflictError("CONVERSATION_MISSING")
        now = datetime.now(UTC)
        row = (await session.execute(
            pg_insert(conv)
            .values(id=uuid.uuid4(), tenant_id=upd.tenant_id, user_id=upd.user_id,
                    version=1, created_at=now, updated_at=now, **values)
            .on_conflict_do_nothing(constraint="uq_wa_conv_tenant_user")
            .returning(conv.id, conv.version)
        )).first()
        if row is None:
            logger.info("WhatsApp conversation for user %s: created concurrently", upd.user_id)
            raise ConversationConflictError("CONVERSATION_EXISTS")
        return row[0], int(row[1])
    row = (await session.execute(
        update(conv)
        .where(conv.id == upd.conversation_id,
               conv.tenant_id == upd.tenant_id,
               conv.user_id == upd.user_id,
               conv.version == upd.expected_version)
        .values(version=conv.version + 1, updated_at=func.now(), **values)
        .returning(conv.version)
        .execution_options(synchronize_session=False)
    )).first()
    if row is None:
        logger.info("WhatsApp conversation %s: version %d is stale", upd.conversation_id,
                    upd.expected_version)
        raise ConversationConflictError()
    return upd.conversation_id, int(row[0])


async def record_retry_shortcut(session: AsyncSession, *, tenant_id: uuid.UUID,
                                user_id: uuid.UUID, capability: str, student_id: uuid.UUID,
                                keywords: Sequence[str], now: datetime | None = None,
                                window_closes_at: datetime | None = None) -> None:
    """Store the correction's retry shortcut as the pending state (design
    §15.7), bumping the version so a turn planned on the old state
    re-runs. No commit."""
    now = _now(now)
    pending, expires = retry_shortcut_pending(capability=capability, student_id=student_id,
                                              keywords=keywords, now=now,
                                              window_closes_at=window_closes_at)
    if expires <= now:
        return
    conv = WhatsAppConversation
    stmt = pg_insert(conv).values(
        id=uuid.uuid4(), tenant_id=tenant_id, user_id=user_id, version=1,
        pending=thaw(pending), pending_expires_at=expires, created_at=now, updated_at=now,
    )
    await session.execute(stmt.on_conflict_do_update(
        constraint="uq_wa_conv_tenant_user",
        set_={"pending": stmt.excluded.pending,
              "pending_expires_at": stmt.excluded.pending_expires_at,
              "version": conv.version + 1,
              "updated_at": func.now()},
    ))
    logger.info("WhatsApp conversation for user %s: retry shortcut for %s recorded",
                user_id, capability)


# ---------------------------------------------------------------------------
# Draft (one turn's working copy)
# ---------------------------------------------------------------------------

class ConversationDraft:
    """The state a turn is building. ``to_update`` is the full state after
    the turn (None: nothing to write)."""

    def __init__(self, state: ConversationState) -> None:
        self.state = state
        self._conversation_id = state.conversation_id
        self._version = state.version
        self._stored = state.stored
        self.active_child_id = state.active_child_id
        self.pending = state.pending
        self.pending_expires_at = state.pending_expires_at
        self.flow = state.flow
        self.flow_expires_at = state.flow_expires_at

    @property
    def tenant_id(self) -> uuid.UUID:
        return self.state.tenant_id

    @property
    def user_id(self) -> uuid.UUID:
        return self.state.user_id

    @property
    def version(self) -> int:
        return self._version

    def set_active_child(self, student_id: uuid.UUID | None) -> None:
        if student_id is not None and student_id not in self.state.linked_student_ids:
            raise ValueError("the active child must be linked to the parent")
        self.active_child_id = student_id

    def set_pending(self, pending: Mapping[str, Any] | None,
                    expires_at: datetime | None) -> None:
        if (pending is None) != (expires_at is None):
            raise ValueError("pending and its expiry go together")
        self.pending = freeze(dict(pending)) if pending is not None else None
        self.pending_expires_at = expires_at

    def clear_pending(self) -> None:
        self.set_pending(None, None)

    def set_flow(self, flow: Mapping[str, Any] | None, *, now: datetime | None = None) -> None:
        if flow is None:
            self.flow, self.flow_expires_at = None, None
            return
        self.flow = freeze(copy.deepcopy(dict(flow)))
        self.flow_expires_at = _now(now) + timedelta(seconds=timing.CONTACT_FLOW_TTL_S)

    def _changed(self) -> bool:
        s = self._stored
        return (
            self._conversation_id is None and (
                self.active_child_id is not None or self.pending is not None
                or self.flow is not None)
        ) or (
            self._conversation_id is not None and (
                self.active_child_id != s.active_child_id
                or _thawed(self.pending) != _thawed(s.pending)
                or self.pending_expires_at != s.pending_expires_at
                or _thawed(self.flow) != _thawed(s.flow)
                or self.flow_expires_at != s.flow_expires_at)
        )

    def to_update(self, *, force: bool = False) -> ConversationUpdate | None:
        if not force and not self._changed():
            return None
        return ConversationUpdate(
            tenant_id=self.tenant_id, user_id=self.user_id,
            conversation_id=self._conversation_id, expected_version=self._version,
            active_child_id=self.active_child_id,
            pending=self.pending, pending_expires_at=self.pending_expires_at,
            flow=self.flow, flow_expires_at=self.flow_expires_at,
        )

    async def checkpoint_flow(self, session: AsyncSession, flow: Mapping[str, Any],
                              *, now: datetime | None = None) -> None:
        """Set the flow and write the whole state now, committed on
        ``session`` (versioned like a plan commit). For the one step that
        must be durable before a domain write (the contact Send marker)."""
        self.set_flow(flow, now=now)
        upd = self.to_update(force=True)
        try:
            row_id, new_version = await _write(session, upd)
        except ConversationConflictError:
            await session.rollback()
            raise
        await session.commit()
        self._conversation_id, self._version = row_id, new_version
        self._stored = _Stored(
            active_child_id=self.active_child_id, pending=self.pending,
            pending_expires_at=self.pending_expires_at, flow=self.flow,
            flow_expires_at=self.flow_expires_at,
        )

    def flow_store(self) -> FlowStore:
        return FlowStore(self)


def _thawed(value: Mapping[str, Any] | None) -> Any:
    return None if value is None else thaw(value)


class FlowStore:
    """The Contact-the-school session store for one v2 turn, backed by the
    conversation draft (``flow``) instead of Redis. Same interface as
    ``whatsapp_contact_flow.ContactSessionStore``; installed with
    ``whatsapp_contact_flow.use_session_store``."""

    def __init__(self, draft: ConversationDraft) -> None:
        self._draft = draft

    def _check(self, user_id: uuid.UUID) -> None:
        if user_id != self._draft.user_id:
            raise ValueError("the contact flow store serves only this turn's parent")

    async def get(self, user_id: uuid.UUID) -> dict | None:
        self._check(user_id)
        flow = self._draft.flow
        return None if flow is None else thaw(flow)

    async def set(self, user_id: uuid.UUID, data: dict) -> None:
        self._check(user_id)
        self._draft.set_flow(data)

    async def clear(self, user_id: uuid.UUID) -> None:
        self._check(user_id)
        self._draft.set_flow(None)

    async def checkpoint(self, db: AsyncSession, user_id: uuid.UUID, data: dict) -> None:
        self._check(user_id)
        await self._draft.checkpoint_flow(db, data)


# ---------------------------------------------------------------------------
# Reads used outside a turn
# ---------------------------------------------------------------------------

async def any_active_flow(session: AsyncSession, user_ids: Collection[uuid.UUID], *,
                          now: datetime | None = None) -> bool:
    """True when any of these users is part-way through Contact the school
    (an unexpired ``flow``). Used by the backlog rule."""
    if not user_ids:
        return False
    conv = WhatsAppConversation
    found = (await session.execute(
        select(conv.id).where(conv.user_id.in_(list(user_ids)),
                              conv.flow.is_not(None),
                              conv.flow_expires_at > _now(now)).limit(1)
    )).first()
    return found is not None


async def rebuild_history(session: AsyncSession, *, tenant_id: uuid.UUID, user_id: uuid.UUID,
                          max_messages: int, exclude_inbound_id: uuid.UUID | None = None,
                          now: datetime | None = None) -> list[dict[str, Any]]:
    """The AI text history (``[{role, content}]``, oldest first) rebuilt
    from the message logs: the parent's text messages answered by the AI
    in the last 24 hours, each with the first text (or clarification
    question) part of its reply.
    Used when the Redis cache is empty (flushed, expired or down)."""
    if max_messages <= 0:
        return []
    now = _now(now)
    inbound = WhatsAppInboundMessage
    since = now - timedelta(seconds=timing.WINDOW_S)
    q = (
        select(inbound.id, inbound.text, inbound.created_at)
        .where(inbound.tenant_id == tenant_id,
               inbound.matched_user_id == user_id,
               inbound.status == InboundStatus.DONE.value,
               inbound.message_type == "text",
               inbound.created_at >= since,
               select(WhatsAppBotTurn.id).where(
                   WhatsAppBotTurn.inbound_message_id == inbound.id,
                   WhatsAppBotTurn.tenant_id == tenant_id,
                   WhatsAppBotTurn.outcome == TurnOutcome.REPLIED_AI.value,
               ).exists())
        .order_by(inbound.created_at.desc(), inbound.id.desc())
        .limit(max_messages // 2 + 1)
    )
    if exclude_inbound_id is not None:
        q = q.where(inbound.id != exclude_inbound_id)
    rows = list((await session.execute(q)).all())
    if not rows:
        return []
    part = WhatsAppOutboundMessage
    replies: dict[uuid.UUID, str] = {}
    for inbound_id, body in (await session.execute(
        select(part.inbound_message_id, part.body_text)
        .where(part.tenant_id == tenant_id,
               part.inbound_message_id.in_([r.id for r in rows]),
               part.kind.in_(_HISTORY_PART_KINDS),
               part.body_text.is_not(None),
               ~part.dedupe_key.like(f"%{_LATE_SUFFIX}"))
        .order_by(part.inbound_message_id, part.part_seq)
    )).all():
        replies.setdefault(inbound_id, body)
    history: list[dict[str, Any]] = []
    for r in reversed(rows):
        reply = replies.get(r.id)
        if not r.text or not reply:
            continue
        history.append({"role": "user", "content": r.text[:_HISTORY_TEXT_MAX]})
        history.append({"role": "assistant", "content": reply[:_HISTORY_TEXT_MAX]})
    return history[-max_messages:]


# ---------------------------------------------------------------------------
# Retention and orphan clean-up
# ---------------------------------------------------------------------------

async def purge_idle(session: AsyncSession, *, now: datetime | None = None) -> dict[str, int]:
    """Delete conversation rows untouched for ``CONVERSATION_IDLE_PURGE_S``
    (design §11.3). Platform-wide: the caller runs it under the retention
    job's RLS bypass. No commit."""
    cutoff = _now(now) - timedelta(seconds=timing.CONVERSATION_IDLE_PURGE_S)
    result = await session.execute(
        delete(WhatsAppConversation).where(WhatsAppConversation.updated_at < cutoff)
        .execution_options(synchronize_session=False)
    )
    return {"conversations_purged": int(result.rowcount or 0)}


async def delete_for_user(session: AsyncSession, tenant_id: uuid.UUID,
                          user_id: uuid.UUID) -> int:
    """Remove a parent's conversation state (POPIA orphan clean-up). No
    commit."""
    result = await session.execute(
        delete(WhatsAppConversation).where(WhatsAppConversation.tenant_id == tenant_id,
                                           WhatsAppConversation.user_id == user_id)
        .execution_options(synchronize_session=False)
    )
    return int(result.rowcount or 0)
