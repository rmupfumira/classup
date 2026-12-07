"""The per-turn context (design §11.1): frozen and deep-immutable.

- No ``dict``, ``list`` or ``set`` fields: nested values are frozen
  dataclasses, tuples, frozensets or scalars. Every ``__post_init__``
  verifies that, so a mutable value can't be smuggled in.
- Child lookup is a method over the tuple; no mapping is exposed.
- A state change (e.g. a new active child) builds a **new** context with
  ``dataclasses.replace``; nothing mutates. Python can bypass ``frozen``
  with ``object.__setattr__``; code review forbids that in ``wa_bot``.
- ``children`` is rebuilt every turn from live ``parent_students`` links;
  history or stored state can never add a child.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING

from app.services.wa_bot._frozen import ensure_immutable

if TYPE_CHECKING:
    from app.services.whatsapp_bot import BotMode

CHILD_HANDLE_RE = re.compile(r"^c[1-9][0-9]*$")


def child_handle(index: int) -> str:
    """Handle for the ``index``-th child (0-based): ``c1``, ``c2``, ..."""
    if index < 0:
        raise ValueError("child index must be >= 0")
    return f"c{index + 1}"


class PendingKind(StrEnum):
    """What a pending clarification is waiting for (design §10.3)."""

    CHILD_CHOICE = "CHILD_CHOICE"
    INVOICE_CHOICE = "INVOICE_CHOICE"
    FREE_TEXT = "FREE_TEXT"
    # Correction shortcut: "Reply *invoice* to try again" (design §15.7).
    RETRY_DELIVERY = "RETRY_DELIVERY"


def _aware(name: str, value: datetime | None) -> None:
    if value is not None and (value.tzinfo is None or value.utcoffset() is None):
        raise ValueError(f"{name} must be timezone-aware")


@dataclass(frozen=True, slots=True)
class ChildRef:
    handle: str                 # "c1"
    student_id: uuid.UUID
    tenant_id: uuid.UUID
    first_name: str             # escaped for prompts by the caller
    class_name: str | None = None

    def __post_init__(self) -> None:
        if not CHILD_HANDLE_RE.match(self.handle):
            raise ValueError(f"invalid child handle {self.handle!r}")
        if not isinstance(self.student_id, uuid.UUID) or not isinstance(self.tenant_id, uuid.UUID):
            raise TypeError("student_id and tenant_id must be UUIDs")
        ensure_immutable(self, "ChildRef")


@dataclass(frozen=True, slots=True)
class PendingState:
    """A clarification the parent still has to answer (from
    ``whatsapp_conversations.pending``; ignored once expired)."""

    kind: PendingKind
    options: tuple[str, ...]         # child handles or fact ids
    question: str | None
    created_at: datetime
    expires_at: datetime
    # Reference to the original request (e.g. the inbound id), never its text.
    request_ref: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, PendingKind):
            raise TypeError("kind must be a PendingKind")
        _aware("created_at", self.created_at)
        _aware("expires_at", self.expires_at)
        if self.expires_at < self.created_at:
            raise ValueError("expires_at is before created_at")
        ensure_immutable(self, "PendingState")

    def is_expired(self, now: datetime) -> bool:
        return now >= self.expires_at


@dataclass(frozen=True, slots=True)
class WindowState:
    """Meta's 24-hour customer-service window for this number (§15.8)."""

    last_inbound_at: datetime | None
    closes_at: datetime | None

    def __post_init__(self) -> None:
        _aware("last_inbound_at", self.last_inbound_at)
        _aware("closes_at", self.closes_at)

    def is_open(self, now: datetime) -> bool:
        return self.closes_at is not None and now < self.closes_at


@dataclass(frozen=True, slots=True)
class TurnContext:
    inbound_id: uuid.UUID
    claim_id: uuid.UUID
    claim_version: int
    tenant_id: uuid.UUID
    user_id: uuid.UUID
    role: str
    locale: str
    mode: BotMode
    features: frozenset[str]                    # plan ∩ tenant, resolved once
    children: tuple[ChildRef, ...]              # ordered, immutable
    active_child: str | None                    # handle
    pending: PendingState | None
    window: WindowState
    terminology: tuple[tuple[str, str], ...] = field(default=())
    # Capabilities the parent's previous answered turn used (conversation
    # snapshot, from ``whatsapp_bot_turns``), oldest first.
    last_intents: tuple[str, ...] = field(default=())
    # Languages the school may use (jurisdiction rule: Afrikaans only in
    # South Africa). ``locale`` is always one of these.
    languages: tuple[str, ...] = field(default=("en",))
    # The parent's schools on this number (``whatsapp_school_switch.
    # SchoolOption``), only when it is verified for several parent
    # accounts; empty otherwise. The AI sees names and refs, never ids.
    schools: tuple = field(default=())
    # This message just switched school (the menu confirms it).
    school_switched: bool = False

    def __post_init__(self) -> None:
        if isinstance(self.features, (set, list, tuple)):
            raise TypeError("features must be a frozenset")
        if not isinstance(self.children, tuple):
            raise TypeError("children must be a tuple of ChildRef")
        seen: set[str] = set()
        for child in self.children:
            if not isinstance(child, ChildRef):
                raise TypeError("children must contain ChildRef values")
            if child.handle in seen:
                raise ValueError(f"duplicate child handle {child.handle!r}")
            if child.tenant_id != self.tenant_id:
                raise ValueError("a child from another tenant cannot be in the context")
            seen.add(child.handle)
        if self.active_child is not None and self.active_child not in seen:
            raise ValueError("active_child must be the handle of a child in the context")
        for pair in self.terminology:
            if not (isinstance(pair, tuple) and len(pair) == 2):
                raise TypeError("terminology must be a tuple of (key, value) pairs")
        if not isinstance(self.last_intents, tuple) or not all(
            isinstance(i, str) for i in self.last_intents
        ):
            raise TypeError("last_intents must be a tuple of strings")
        if not isinstance(self.schools, tuple):
            raise TypeError("schools must be a tuple")
        ensure_immutable(self, "TurnContext")

    @property
    def multi_school(self) -> bool:
        return len(self.schools) > 1

    def school_session(self):
        """The schools as the menus read them."""
        from app.services.whatsapp_school_switch import SchoolSession

        return SchoolSession(self.schools, self.school_switched)

    def child(self, handle: str) -> ChildRef | None:
        """The child with this handle, or None (lookup over the tuple)."""
        for c in self.children:
            if c.handle == handle:
                return c
        return None

    def child_by_student(self, student_id: uuid.UUID) -> ChildRef | None:
        for c in self.children:
            if c.student_id == student_id:
                return c
        return None

    @property
    def handles(self) -> tuple[str, ...]:
        return tuple(c.handle for c in self.children)

    def has_feature(self, name: str) -> bool:
        return name in self.features

    def term(self, key: str, default: str) -> str:
        for k, v in self.terminology:
            if k == key:
                return v
        return default

    def with_active_child(self, handle: str | None) -> TurnContext:
        """A new context with ``handle`` as the active child."""
        return replace(self, active_child=handle)
