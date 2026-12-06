"""What a turn decided, committed atomically by the fenced plan commit.

A turn (``pipeline.run_turn``) never sends anything. It returns a ``Plan``:
the outbound parts to deliver, the turn record (``whatsapp_bot_turns``),
the conversation-state update and the flow-step effects (STOP / START,
LINK redemption). ``claims.commit_plan`` writes all of it in
one transaction with the inbound ``DONE`` transition; a stale worker's plan
rolls back (design §14.2).

Payloads are read-only (``MappingProxyType``, tuples). ``thaw`` them for
JSONB. Media parts carry a **recipe** (internal ids, never LLM-supplied);
the outbound dispatcher renders it at send time (design §15.3).
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Final, TypedDict

from app.models.whatsapp_bot_turn import DeliverySummary, TurnOutcome
from app.services.wa_bot._frozen import ensure_immutable, freeze, thaw

__all__ = [
    "DEDUPE_KEY_MAX",
    "DeliverySummary",
    "MEDIA_KINDS",
    "PART_KINDS",
    "ConversationUpdate",
    "HISTORY_ROLES",
    "HistoryUpdate",
    "InvoicePdfRecipe",
    "LinkRedemption",
    "OptInChange",
    "PartKind",
    "PhotoRecipe",
    "Plan",
    "PlannedPart",
    "RECIPE_KINDS",
    "ReceiptPdfRecipe",
    "ReportPdfRecipe",
    "TurnEffects",
    "TurnOutcome",
    "TurnRecord",
    "invoice_pdf_recipe",
    "part_dedupe_key",
    "photo_recipe",
    "receipt_pdf_recipe",
    "report_pdf_recipe",
    "thaw",
    "validate_recipe",
]


class PartKind(StrEnum):
    TEXT = "text"
    INTERACTIVE_BUTTONS = "interactive_buttons"
    INTERACTIVE_LIST = "interactive_list"
    DOCUMENT = "document"
    IMAGE = "image"
    CORRECTION = "correction"
    APOLOGY = "apology"


PART_KINDS: Final[frozenset[str]] = frozenset(k.value for k in PartKind)
MEDIA_KINDS: Final[frozenset[str]] = frozenset({PartKind.DOCUMENT.value, PartKind.IMAGE.value})
# Kinds whose ``body`` is required.
_BODY_KINDS: Final[frozenset[str]] = frozenset({
    PartKind.TEXT.value, PartKind.INTERACTIVE_BUTTONS.value, PartKind.INTERACTIVE_LIST.value,
    PartKind.CORRECTION.value, PartKind.APOLOGY.value,
})

# whatsapp_outbound_messages.dedupe_key is varchar(160).
DEDUPE_KEY_MAX: Final[int] = 160
_SUFFIX_RE = re.compile(r"^[A-Za-z0-9_:.\-]{1,100}$")


def part_dedupe_key(inbound_id: uuid.UUID, dedupe_suffix: str) -> str:
    """``in:<inbound_id>:<suffix>`` — one part per (inbound, suffix)."""
    if not _SUFFIX_RE.match(dedupe_suffix):
        raise ValueError(f"invalid dedupe suffix {dedupe_suffix!r}")
    key = f"in:{inbound_id}:{dedupe_suffix}"
    if len(key) > DEDUPE_KEY_MAX:
        raise ValueError("dedupe key too long")
    return key


# ---------------------------------------------------------------------------
# Recipes (ids are stored as strings so the payload is JSON-ready)
# ---------------------------------------------------------------------------

class InvoicePdfRecipe(TypedDict):
    recipe: str            # "invoice_pdf"
    student_id: str
    invoice_id: str
    parent_id: str
    tenant_id: str


class ReportPdfRecipe(TypedDict):
    recipe: str            # "report_pdf"
    student_id: str
    report_id: str
    parent_id: str
    tenant_id: str


class ReceiptPdfRecipe(TypedDict):
    recipe: str            # "receipt_pdf"
    student_id: str
    payment_id: str
    parent_id: str
    tenant_id: str


class PhotoRecipe(TypedDict):
    recipe: str            # "photo"
    student_id: str
    file_entity_id: str
    parent_id: str
    tenant_id: str
    caption: str | None


_RECIPE_IDS: Final = MappingProxyType({
    "invoice_pdf": ("student_id", "invoice_id", "parent_id", "tenant_id"),
    "report_pdf": ("student_id", "report_id", "parent_id", "tenant_id"),
    "photo": ("student_id", "file_entity_id", "parent_id", "tenant_id"),
    "receipt_pdf": ("student_id", "payment_id", "parent_id", "tenant_id"),
})
RECIPE_KINDS: Final[frozenset[str]] = frozenset(_RECIPE_IDS)
_RECIPE_PART_KIND: Final = MappingProxyType({
    "invoice_pdf": PartKind.DOCUMENT.value,
    "report_pdf": PartKind.DOCUMENT.value,
    "photo": PartKind.IMAGE.value,
    "receipt_pdf": PartKind.DOCUMENT.value,
})


def validate_recipe(recipe: Mapping[str, Any]) -> str:
    """Check a recipe's shape; return its name. Raises ``ValueError``."""
    name = recipe.get("recipe")
    if name not in _RECIPE_IDS:
        raise ValueError(f"unknown recipe {name!r}")
    allowed = {"recipe", *_RECIPE_IDS[name]} | ({"caption"} if name == "photo" else set())
    extra = set(recipe) - allowed
    if extra:
        raise ValueError(f"unexpected recipe keys: {sorted(extra)}")
    for key in _RECIPE_IDS[name]:
        raw = recipe.get(key)
        try:
            uuid.UUID(str(raw))
        except (ValueError, TypeError) as exc:
            raise ValueError(f"recipe {name}: {key} must be a UUID") from exc
    caption = recipe.get("caption")
    if caption is not None and not isinstance(caption, str):
        raise ValueError("recipe photo: caption must be a string")
    return name


def _ids(**ids: uuid.UUID) -> dict[str, str]:
    out = {}
    for k, v in ids.items():
        if not isinstance(v, uuid.UUID):
            raise TypeError(f"{k} must be a UUID")
        out[k] = str(v)
    return out


def invoice_pdf_recipe(*, student_id: uuid.UUID, invoice_id: uuid.UUID,
                       parent_id: uuid.UUID, tenant_id: uuid.UUID) -> Mapping[str, Any]:
    return freeze({"recipe": "invoice_pdf", **_ids(student_id=student_id, invoice_id=invoice_id,
                                                   parent_id=parent_id, tenant_id=tenant_id)})


def report_pdf_recipe(*, student_id: uuid.UUID, report_id: uuid.UUID,
                      parent_id: uuid.UUID, tenant_id: uuid.UUID) -> Mapping[str, Any]:
    return freeze({"recipe": "report_pdf", **_ids(student_id=student_id, report_id=report_id,
                                                  parent_id=parent_id, tenant_id=tenant_id)})


def receipt_pdf_recipe(*, student_id: uuid.UUID, payment_id: uuid.UUID,
                       parent_id: uuid.UUID, tenant_id: uuid.UUID) -> Mapping[str, Any]:
    return freeze({"recipe": "receipt_pdf", **_ids(student_id=student_id, payment_id=payment_id,
                                                   parent_id=parent_id, tenant_id=tenant_id)})


def photo_recipe(*, student_id: uuid.UUID, file_entity_id: uuid.UUID, parent_id: uuid.UUID,
                 tenant_id: uuid.UUID, caption: str | None = None) -> Mapping[str, Any]:
    return freeze({"recipe": "photo", "caption": caption,
                   **_ids(student_id=student_id, file_entity_id=file_entity_id,
                          parent_id=parent_id, tenant_id=tenant_id)})


# ---------------------------------------------------------------------------
# Plan
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class PlannedPart:
    kind: str                       # a PartKind value
    body: str | None                # rendered text (text/interactive/caption)
    # MappingProxyType. interactive: {"buttons": [...]} /
    # {"button_text": .., "sections": [...]}; document/image: a recipe.
    payload: Mapping[str, Any]
    dedupe_suffix: str              # unique within the inbound: "p0", "correction:<id>", "apology"
    duplicate_tolerant: bool = True

    def __post_init__(self) -> None:
        if self.kind not in PART_KINDS:
            raise ValueError(f"unknown part kind {self.kind!r}")
        if not isinstance(self.payload, MappingProxyType):
            raise TypeError("payload must be a MappingProxyType (use freeze())")
        if not _SUFFIX_RE.match(self.dedupe_suffix):
            raise ValueError(f"invalid dedupe suffix {self.dedupe_suffix!r}")
        if self.kind in _BODY_KINDS and not (self.body and self.body.strip()):
            raise ValueError(f"a {self.kind} part needs a body")
        if self.kind == PartKind.INTERACTIVE_BUTTONS.value and not self.payload.get("buttons"):
            raise ValueError("an interactive_buttons part needs payload['buttons']")
        if self.kind == PartKind.INTERACTIVE_LIST.value and not self.payload.get("sections"):
            raise ValueError("an interactive_list part needs payload['sections']")
        if self.kind in MEDIA_KINDS:
            name = validate_recipe(self.payload)
            if _RECIPE_PART_KIND[name] != self.kind:
                raise ValueError(f"recipe {name} cannot be sent as a {self.kind} part")
        ensure_immutable(self, "PlannedPart")

    @property
    def is_media(self) -> bool:
        return self.kind in MEDIA_KINDS

    def dedupe_key(self, inbound_id: uuid.UUID) -> str:
        return part_dedupe_key(inbound_id, self.dedupe_suffix)

    def payload_json(self) -> dict[str, Any]:
        return thaw(self.payload)


@dataclass(frozen=True, slots=True)
class TurnRecord:
    """The ``whatsapp_bot_turns`` row (minus ids, written by commit_plan)."""

    outcome: TurnOutcome
    reason: str | None = None
    mode: str | None = None
    route: str | None = None
    intents: tuple[str, ...] = ()
    model: str | None = None
    iterations: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    capability_calls: int = 0
    capability_errors: int = 0
    respond_rejections: int = 0
    prose_check_failed: bool = False
    knowledge_hits: int = 0
    knowledge_no_answer: bool = False
    queue_lag_ms: int | None = None
    llm_ms: int | None = None
    capabilities_ms: int | None = None
    total_ms: int | None = None
    prompt_version: str | None = None
    # Knowledge citations (design §8.3): ids only; frozen mappings. With
    # answer modes on, only the hits the reply showed (P1).
    citations: tuple[Any, ...] = ()
    # Answer mode of an AI reply (design §10.5): DATA | KNOWLEDGE | MIXED |
    # CONVERSATIONAL | NO_ANSWER; None for MENU / flow / no-reply turns.
    answer_mode: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.outcome, TurnOutcome):
            raise TypeError("outcome must be a TurnOutcome")
        if self.reason is not None and len(self.reason) > 40:
            raise ValueError("reason is limited to 40 characters")
        for name in ("mode", "route", "answer_mode"):
            value = getattr(self, name)
            if value is not None and len(value) > 16:
                raise ValueError(f"{name} is limited to 16 characters")
        if not all(isinstance(i, str) for i in self.intents):
            raise TypeError("intents must be strings")
        ensure_immutable(self, "TurnRecord")

    def columns(self) -> dict[str, Any]:
        """Column values for ``whatsapp_bot_turns``."""
        return {
            "outcome": self.outcome.value,
            "reason": self.reason,
            "mode": self.mode,
            "route": self.route,
            "intents": list(self.intents),
            "model": self.model,
            "iterations": self.iterations,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "capability_calls": self.capability_calls,
            "capability_errors": self.capability_errors,
            "respond_rejections": self.respond_rejections,
            "prose_check_failed": self.prose_check_failed,
            "knowledge_hits": self.knowledge_hits,
            "knowledge_no_answer": self.knowledge_no_answer,
            "queue_lag_ms": self.queue_lag_ms,
            "llm_ms": self.llm_ms,
            "capabilities_ms": self.capabilities_ms,
            "total_ms": self.total_ms,
            "prompt_version": self.prompt_version,
            "citations": thaw(self.citations),
            "answer_mode": self.answer_mode,
        }


@dataclass(frozen=True, slots=True)
class ConversationUpdate:
    """The conversation row's state *after* the turn (full state, not a
    delta). Applied with an optimistic version check in the plan commit:
    ``UPDATE … SET …, version = version + 1 WHERE id = :id AND version =
    :expected_version``; ``conversation_id=None`` inserts a new row."""

    tenant_id: uuid.UUID
    user_id: uuid.UUID
    conversation_id: uuid.UUID | None
    expected_version: int
    active_child_id: uuid.UUID | None
    pending: Mapping[str, Any] | None = None
    pending_expires_at: datetime | None = None
    flow: Mapping[str, Any] | None = None
    flow_expires_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.expected_version < 0:
            raise ValueError("expected_version must be >= 0")
        for name in ("pending", "flow"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, MappingProxyType):
                raise TypeError(f"{name} must be a MappingProxyType (use freeze())")
        if (self.pending is None) != (self.pending_expires_at is None):
            raise ValueError("pending and pending_expires_at go together")
        if (self.flow is None) != (self.flow_expires_at is None):
            raise ValueError("flow and flow_expires_at go together")
        ensure_immutable(self, "ConversationUpdate")


HISTORY_ROLES: Final[frozenset[str]] = frozenset({"user", "assistant"})


@dataclass(frozen=True, slots=True)
class HistoryUpdate:
    """The AI text history (the Redis cache, design §11.2) after the turn:
    the full list to store, oldest first. ``claims.commit_plan`` saves it
    only after the fenced transaction committed, so an answer whose plan
    rolled back (DB error, lost claim, stale worker) never enters the
    history the next attempt's model reads (WA-QA-16)."""

    user_id: uuid.UUID
    messages: tuple[Mapping[str, str], ...]

    def __post_init__(self) -> None:
        if not isinstance(self.user_id, uuid.UUID):
            raise TypeError("user_id must be a UUID")
        if not isinstance(self.messages, tuple) or not self.messages:
            raise ValueError("messages must be a non-empty tuple")
        for m in self.messages:
            if not isinstance(m, MappingProxyType):
                raise TypeError("history messages must be MappingProxyType (use freeze())")
            if m.get("role") not in HISTORY_ROLES or not isinstance(m.get("content"), str):
                raise ValueError("history messages are {role: user|assistant, content: str}")
        ensure_immutable(self, "HistoryUpdate")

    def as_list(self) -> list[dict[str, str]]:
        return [dict(m) for m in self.messages]


@dataclass(frozen=True, slots=True)
class OptInChange:
    """STOP / START: ``whatsapp_opted_in`` for every account on the
    sending number (F-04). Applied by the plan commit, under the fence,
    only to accounts whose WhatsApp number is still the claimed sender's."""

    user_ids: tuple[uuid.UUID, ...]
    opted_in: bool

    def __post_init__(self) -> None:
        if not isinstance(self.user_ids, tuple) or not self.user_ids:
            raise ValueError("user_ids must be a non-empty tuple")
        if not all(isinstance(u, uuid.UUID) for u in self.user_ids):
            raise TypeError("user_ids must be UUIDs")
        if not isinstance(self.opted_in, bool):
            raise TypeError("opted_in must be a bool")
        ensure_immutable(self, "OptInChange")


@dataclass(frozen=True, slots=True)
class LinkRedemption:
    """LINK CLASSUP <code>: redeemed by the plan commit, under the fence.

    ``expected_user_id`` is who the turn's (read-only) check said the code
    links (None: the code fails). The reply announces that outcome, so a
    commit that finds a different one raises ``StateConflictError`` and
    the turn re-runs. The code never appears in ``repr`` or logs."""

    code: str = field(repr=False)
    expected_user_id: uuid.UUID | None

    def __post_init__(self) -> None:
        if not isinstance(self.code, str) or not self.code or len(self.code) > 32:
            raise ValueError("invalid link code")
        if self.expected_user_id is not None and not isinstance(self.expected_user_id, uuid.UUID):
            raise TypeError("expected_user_id must be a UUID")
        ensure_immutable(self, "LinkRedemption")


@dataclass(frozen=True, slots=True)
class TurnEffects:
    """Domain effects a deterministic flow step decided (design §12),
    written by ``claims.commit_plan`` in the plan's transaction and only
    while the claim's fence holds: a stale worker's effects roll back
    with its plan."""

    opt_in: OptInChange | None = None
    link: LinkRedemption | None = None
    # Drop the LINK code from the stored inbound text and payload.
    redact_link_code: bool = False

    def __post_init__(self) -> None:
        if self.link is not None and not self.redact_link_code:
            raise ValueError("a LINK redemption always redacts the stored code")
        ensure_immutable(self, "TurnEffects")

    @property
    def empty(self) -> bool:
        return self.opt_in is None and self.link is None and not self.redact_link_code


@dataclass(frozen=True, slots=True)
class Plan:
    parts: tuple[PlannedPart, ...]
    turn: TurnRecord
    conversation: ConversationUpdate | None
    tenant_id: uuid.UUID | None
    user_id: uuid.UUID | None
    to_phone: str
    # Free-form metadata for logs (no PII).
    notes: tuple[str, ...] = field(default=())
    # Flow-step effects (STOP / START, LINK), applied under the fence.
    effects: TurnEffects | None = None
    # The AI text history to cache once the plan has committed.
    history: HistoryUpdate | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.parts, tuple) or not all(
            isinstance(p, PlannedPart) for p in self.parts
        ):
            raise TypeError("parts must be a tuple of PlannedPart")
        suffixes = [p.dedupe_suffix for p in self.parts]
        if len(suffixes) != len(set(suffixes)):
            raise ValueError("dedupe suffixes must be unique within a plan")
        if not self.to_phone:
            raise ValueError("to_phone is required")
        if self.conversation is not None and (
            self.conversation.tenant_id != self.tenant_id
            or self.conversation.user_id != self.user_id
        ):
            raise ValueError("conversation update belongs to another tenant or user")
        if self.turn.outcome is TurnOutcome.NO_REPLY and self.parts:
            raise ValueError("a NO_REPLY turn has no parts")
        if self.effects is not None:
            if not isinstance(self.effects, TurnEffects):
                raise TypeError("effects must be TurnEffects")
            link = self.effects.link
            if link is not None and link.expected_user_id is not None and (
                link.expected_user_id != self.user_id
            ):
                raise ValueError("a LINK plan is for the user the code links")
        if self.history is not None:
            if not isinstance(self.history, HistoryUpdate):
                raise TypeError("history must be a HistoryUpdate")
            if self.history.user_id != self.user_id:
                raise ValueError("history belongs to another user")
            if not self.parts:
                raise ValueError("history is saved only for a plan that replies")
        ensure_immutable(self, "Plan")

    @property
    def delivery_summary(self) -> DeliverySummary:
        """Initial ``whatsapp_bot_turns.delivery_summary``."""
        return DeliverySummary.PENDING if self.parts else DeliverySummary.NONE
