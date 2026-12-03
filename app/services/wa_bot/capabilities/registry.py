"""Capability registry (design §9.2–9.3).

A capability is the shared unit of bot functionality: typed request →
authorise → validate → call the domain service → typed result (+ facts) →
audit → error taxonomy. The MENU engine calls capabilities directly with a
``ChildRef`` from its own picker; the AI tool adapter maps model-facing
tools onto them (``AIToolSpec`` lives with the adapter).

The registry is a module-level dict filled at import time. Names are
unique: registering a second spec under the same name raises
``DuplicateCapabilityError``.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.services.wa_bot.context import ChildRef, TurnContext

_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,47}$")

CallSource = Literal["AI", "MENU"]


class CapabilityKind(StrEnum):
    READ = "READ"                  # returns data, no side effects
    DELIVERABLE = "DELIVERABLE"    # returns a render recipe; sent by the outbound dispatcher
    DRAFT = "DRAFT"                # prepares a write the parent confirms in a flow step
    KNOWLEDGE = "KNOWLEDGE"        # tenant knowledge search (untrusted text, citations)


class DuplicateCapabilityError(ValueError):
    """A capability with this name is already registered."""


class UnknownCapabilityError(KeyError):
    """No capability with this name is registered."""


@dataclass(frozen=True, slots=True)
class CapabilityCall:
    """One invocation handed to a capability handler.

    ``session`` is the turn's session, already inside the turn's
    ``tenant_scope``; handlers must not commit it (the turn only reads,
    plus audit rows). ``child`` is resolved by the calling layer (picker or
    AI handle) and must be in ``context.children``.
    """

    capability: str
    request: BaseModel
    context: TurnContext
    child: ChildRef | None
    session: AsyncSession
    source: CallSource

    def __post_init__(self) -> None:
        if self.source not in ("AI", "MENU"):
            raise ValueError("source must be 'AI' or 'MENU'")
        if self.child is not None and self.context.child(self.child.handle) != self.child:
            raise ValueError("child is not in the turn context")


Handler = Callable[[CapabilityCall], Awaitable[BaseModel]]


@dataclass(frozen=True, slots=True)
class CapabilitySpec:
    name: str
    kind: CapabilityKind
    request_model: type[BaseModel]       # typed input
    result_model: type[BaseModel]        # typed output; produces Facts
    handler: Handler
    requires_features: frozenset[str] = frozenset()
    child_scoped: bool = False
    timeout_s: float = 5.0
    audit: Literal["hash", "none"] = "hash"

    def __post_init__(self) -> None:
        if not _NAME_RE.match(self.name):
            raise ValueError(f"invalid capability name {self.name!r}")
        if not isinstance(self.kind, CapabilityKind):
            raise TypeError("kind must be a CapabilityKind")
        for attr in ("request_model", "result_model"):
            model = getattr(self, attr)
            if not (isinstance(model, type) and issubclass(model, BaseModel)):
                raise TypeError(f"{attr} must be a pydantic BaseModel subclass")
        if not callable(self.handler):
            raise TypeError("handler must be callable")
        if not isinstance(self.requires_features, frozenset):
            raise TypeError("requires_features must be a frozenset")
        if not (0 < self.timeout_s <= 60):
            raise ValueError("timeout_s must be in (0, 60]")
        if self.audit not in ("hash", "none"):
            raise ValueError("audit must be 'hash' or 'none'")


_REGISTRY: dict[str, CapabilitySpec] = {}


def register(spec: CapabilitySpec) -> CapabilitySpec:
    """Add ``spec``. Raises ``DuplicateCapabilityError`` if the name is taken."""
    if not isinstance(spec, CapabilitySpec):
        raise TypeError("register() takes a CapabilitySpec")
    if spec.name in _REGISTRY:
        raise DuplicateCapabilityError(f"capability {spec.name!r} is already registered")
    _REGISTRY[spec.name] = spec
    return spec


def get(name: str) -> CapabilitySpec:
    """The spec for ``name``. Raises ``UnknownCapabilityError``."""
    try:
        return _REGISTRY[name]
    except KeyError:
        raise UnknownCapabilityError(name) from None


def all_specs() -> tuple[CapabilitySpec, ...]:
    """Every registered spec, sorted by name."""
    return tuple(_REGISTRY[k] for k in sorted(_REGISTRY))


def unregister(name: str) -> None:
    """Remove ``name`` (test teardown only). Missing names are ignored."""
    _REGISTRY.pop(name, None)
