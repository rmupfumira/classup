"""Deep-immutability helpers for the orchestrator's contract dataclasses.

``freeze`` turns JSON-like data (dict/list/set) into read-only equivalents
(``MappingProxyType`` over a private copy, tuples, frozensets).
``thaw`` turns it back into plain JSON-ready dicts and lists (for JSONB
columns). ``ensure_immutable`` is called from every contract dataclass's
``__post_init__`` so a mutable value can't be smuggled into a frozen
object.
"""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import Mapping
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from types import MappingProxyType
from typing import Any

# Leaf types that are immutable values.
IMMUTABLE_SCALARS: tuple[type, ...] = (
    type(None), bool, int, float, str, bytes, Decimal, uuid.UUID,
    date, datetime, time, timedelta, Enum,
)


def freeze(value: Any) -> Any:
    """Read-only deep copy of JSON-like ``value``.

    dict/Mapping → ``MappingProxyType`` over a new dict, list/tuple → tuple,
    set/frozenset → frozenset; scalars and frozen dataclasses pass through.
    Raises ``TypeError`` for anything else.
    """
    if isinstance(value, IMMUTABLE_SCALARS):
        return value
    if isinstance(value, Mapping):
        return MappingProxyType({_key(k): freeze(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(freeze(v) for v in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(freeze(v) for v in value)
    if _is_frozen_dataclass(value):
        ensure_immutable(value)
        return value
    raise TypeError(f"cannot freeze value of type {type(value).__name__}")


def thaw(value: Any) -> Any:
    """Plain, mutable, JSON-ready copy of frozen data.

    ``MappingProxyType``/Mapping → dict, tuple/list → list, frozenset/set →
    sorted list (by ``str``), UUID/Decimal/date/datetime → str, Enum → value.
    """
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Enum):
        return thaw(value.value)
    if isinstance(value, (uuid.UUID, Decimal)):
        return str(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(k): thaw(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [thaw(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted((thaw(v) for v in value), key=str)
    raise TypeError(f"cannot thaw value of type {type(value).__name__}")


def ensure_immutable(value: Any, path: str = "value") -> None:
    """Raise ``TypeError`` unless ``value`` is deeply immutable."""
    if isinstance(value, IMMUTABLE_SCALARS):
        return
    if isinstance(value, MappingProxyType):
        for k, v in value.items():
            ensure_immutable(k, f"{path} key")
            ensure_immutable(v, f"{path}[{k!r}]")
        return
    if isinstance(value, (tuple, frozenset)):
        for i, v in enumerate(value):
            ensure_immutable(v, f"{path}[{i}]")
        return
    if _is_frozen_dataclass(value):
        for f in dataclasses.fields(value):
            ensure_immutable(getattr(value, f.name), f"{path}.{f.name}")
        return
    raise TypeError(
        f"{path} must be immutable (tuple, frozenset, MappingProxyType, frozen "
        f"dataclass or scalar), got {type(value).__name__}"
    )


def _is_frozen_dataclass(value: Any) -> bool:
    return (
        dataclasses.is_dataclass(value)
        and not isinstance(value, type)
        and value.__dataclass_params__.frozen  # type: ignore[union-attr]
    )


def _key(k: Any) -> Any:
    if not isinstance(k, IMMUTABLE_SCALARS):
        raise TypeError(f"mapping key must be a scalar, got {type(k).__name__}")
    return k
