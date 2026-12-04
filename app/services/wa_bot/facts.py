"""Typed facts (design §10.1): the only way a value reaches the parent.

Every READ capability result produces facts. The model sees each fact's
``id``, ``kind``, ``child`` and ``display`` and may reference it as a
``{fN}`` placeholder; the app substitutes ``display``. A turn that didn't
call a capability has no facts to reference, so it can't state a balance,
due date or status.

``FactTable`` is immutable: ``add`` returns a new table plus the new fact.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum, StrEnum

from app.services.wa_bot._frozen import ensure_immutable
from app.services.wa_bot.context import CHILD_HANDLE_RE

FACT_ID_RE = re.compile(r"^f[1-9][0-9]*$")
PLACEHOLDER_RE = re.compile(r"\{(f[1-9][0-9]*)\}")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


class FactKind(StrEnum):
    MONEY = "MONEY"
    DATE = "DATE"
    DATETIME = "DATETIME"
    INVOICE_REF = "INVOICE_REF"
    STATUS = "STATUS"                # enum value from the service
    COUNT = "COUNT"
    PERCENT = "PERCENT"
    NAME = "NAME"
    NO_DATA = "NO_DATA"
    UNTRUSTED_TEXT = "UNTRUSTED_TEXT"  # teacher note, announcement body, knowledge excerpt
    # App-rendered provenance of a knowledge excerpt ("— Handbook, v2, p. 4
    # (effective …)"); value = the provenance JSON. Holds a staff-written
    # title, so it is shown to the model as untrusted too.
    CITATION = "CITATION"


@dataclass(frozen=True, slots=True)
class Money:
    amount: Decimal
    currency: str                    # ISO 4217, e.g. "ZAR"

    def __post_init__(self) -> None:
        if not isinstance(self.amount, Decimal):
            raise TypeError("Money.amount must be a Decimal")
        if not self.amount.is_finite():
            raise ValueError("Money.amount must be finite")
        if not _CURRENCY_RE.match(self.currency or ""):
            raise ValueError("Money.currency must be an ISO 4217 code")


def _check_value(kind: FactKind, value: object) -> None:
    ok: bool
    if kind is FactKind.MONEY:
        ok = isinstance(value, Money)
    elif kind is FactKind.DATE:
        ok = isinstance(value, date) and not isinstance(value, datetime)
    elif kind is FactKind.DATETIME:
        ok = isinstance(value, datetime) and value.tzinfo is not None
    elif kind is FactKind.STATUS:
        ok = isinstance(value, (Enum, str))
    elif kind is FactKind.COUNT:
        ok = isinstance(value, int) and not isinstance(value, bool) and value >= 0
    elif kind is FactKind.PERCENT:
        ok = isinstance(value, (Decimal, int)) and not isinstance(value, bool)
    elif kind in (FactKind.INVOICE_REF, FactKind.NAME, FactKind.UNTRUSTED_TEXT,
                  FactKind.CITATION):
        ok = isinstance(value, str)
    else:  # NO_DATA
        ok = value is None
    if not ok:
        raise TypeError(f"value of type {type(value).__name__} is not valid for a {kind.value} fact")


@dataclass(frozen=True, slots=True)
class Fact:
    id: str                  # "f1".. unique within the turn
    kind: FactKind
    child: str | None        # handle
    value: object            # typed, from the service (Money, date, enum, int, ...)
    display: str             # rendered by the app (locale, currency)
    source: str              # capability name

    def __post_init__(self) -> None:
        if not FACT_ID_RE.match(self.id):
            raise ValueError(f"invalid fact id {self.id!r}")
        if not isinstance(self.kind, FactKind):
            raise TypeError("kind must be a FactKind")
        if self.child is not None and not CHILD_HANDLE_RE.match(self.child):
            raise ValueError(f"invalid child handle {self.child!r}")
        if not isinstance(self.display, str):
            raise TypeError("display must be a str")
        if not self.source:
            raise ValueError("source (capability name) is required")
        _check_value(self.kind, self.value)
        ensure_immutable(self, "Fact")

    @property
    def untrusted(self) -> bool:
        return self.kind in (FactKind.UNTRUSTED_TEXT, FactKind.CITATION)

    def model_view(self) -> dict[str, str | None]:
        """What the model receives for this fact (never ``value``)."""
        return {"id": self.id, "kind": self.kind.value, "child": self.child,
                "display": self.display}


@dataclass(frozen=True, slots=True)
class FactTable:
    """Immutable, ordered facts for one turn."""

    facts: tuple[Fact, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.facts, tuple):
            raise TypeError("facts must be a tuple")
        ids: set[str] = set()
        for f in self.facts:
            if not isinstance(f, Fact):
                raise TypeError("facts must contain Fact values")
            if f.id in ids:
                raise ValueError(f"duplicate fact id {f.id!r}")
            ids.add(f.id)

    def next_id(self) -> str:
        highest = max((int(f.id[1:]) for f in self.facts), default=0)
        return f"f{highest + 1}"

    def add(
        self, kind: FactKind, child: str | None, value: object, display: str, source: str,
    ) -> tuple[FactTable, Fact]:
        """A new table with one more fact, and that fact."""
        fact = Fact(id=self.next_id(), kind=kind, child=child, value=value,
                    display=display, source=source)
        return FactTable(self.facts + (fact,)), fact

    def merge(self, other: FactTable) -> FactTable:
        """Append ``other``'s facts, renumbering them after this table's."""
        table = self
        for f in other.facts:
            table, _ = table.add(f.kind, f.child, f.value, f.display, f.source)
        return table

    def get(self, fact_id: str) -> Fact | None:
        for f in self.facts:
            if f.id == fact_id:
                return f
        return None

    def for_child(self, handle: str | None) -> tuple[Fact, ...]:
        return tuple(f for f in self.facts if f.child == handle)

    def from_source(self, source: str) -> tuple[Fact, ...]:
        return tuple(f for f in self.facts if f.source == source)

    def ids(self) -> frozenset[str]:
        return frozenset(f.id for f in self.facts)

    def __iter__(self) -> Iterator[Fact]:
        return iter(self.facts)

    def __len__(self) -> int:
        return len(self.facts)

    def __contains__(self, fact_id: object) -> bool:
        return isinstance(fact_id, str) and self.get(fact_id) is not None


def placeholders(message: str) -> tuple[str, ...]:
    """Fact ids referenced as ``{fN}`` in ``message``, in order."""
    return tuple(PLACEHOLDER_RE.findall(message))
