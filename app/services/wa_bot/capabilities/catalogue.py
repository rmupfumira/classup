"""Import every capability module so its ``register`` calls run.

Registration happens at import; Python's module cache makes ``load()``
idempotent. ``knowledge`` (WS-E) is loaded when it exists.
"""

from __future__ import annotations

import importlib
import importlib.util

_MODULES = (
    "app.services.wa_bot.capabilities.billing",
    "app.services.wa_bot.capabilities.attendance",
    "app.services.wa_bot.capabilities.reports",
    "app.services.wa_bot.capabilities.school",
    "app.services.wa_bot.capabilities.media",
)
_OPTIONAL = ("app.services.wa_bot.capabilities.knowledge",)


def load() -> None:
    for name in _MODULES:
        importlib.import_module(name)
    for name in _OPTIONAL:
        if importlib.util.find_spec(name) is not None:
            importlib.import_module(name)
