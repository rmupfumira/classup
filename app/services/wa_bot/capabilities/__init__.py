"""Shared capability layer (design §9): one registry used by the MENU
engine (direct calls) and the AI tool adapter (via child handles).

Capability modules register themselves with ``registry.register(spec)`` at
import time.
"""

from app.services.wa_bot.capabilities.registry import (
    CapabilityCall,
    CapabilityKind,
    CapabilitySpec,
    DuplicateCapabilityError,
    UnknownCapabilityError,
    all_specs,
    get,
    register,
)

__all__ = [
    "CapabilityCall",
    "CapabilityKind",
    "CapabilitySpec",
    "DuplicateCapabilityError",
    "UnknownCapabilityError",
    "all_specs",
    "get",
    "register",
]
