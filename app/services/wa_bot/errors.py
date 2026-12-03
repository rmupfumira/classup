"""Capability error taxonomy (design §9.4).

Replaces ``whatsapp_bot_tools.ToolErrorCode`` for the orchestrator. Each
code has one fixed, model-visible message: no exception text ever reaches
the model (that was a prompt-injection vector). ``CapabilityError.detail``
is for logs only and must not contain message text, amounts or names.

Business errors are expected outcomes: they don't count toward the LLM
circuit breaker or error-rate alerts. Failures do.
"""

from __future__ import annotations

import logging
from enum import StrEnum
from types import MappingProxyType
from typing import Final


class ErrorCode(StrEnum):
    # Business errors
    NO_DATA = "NO_DATA"
    NOT_FOUND = "NOT_FOUND"
    NOT_ALLOWED = "NOT_ALLOWED"
    FEATURE_DISABLED = "FEATURE_DISABLED"
    INVALID_INPUT = "INVALID_INPUT"
    LIMIT_REACHED = "LIMIT_REACHED"
    # Failures
    DEPENDENCY_UNAVAILABLE = "DEPENDENCY_UNAVAILABLE"
    TIMEOUT = "TIMEOUT"
    RATE_LIMITED = "RATE_LIMITED"
    INTERNAL = "INTERNAL"


BUSINESS_CODES: Final[frozenset[ErrorCode]] = frozenset({
    ErrorCode.NO_DATA,
    ErrorCode.NOT_FOUND,
    ErrorCode.NOT_ALLOWED,
    ErrorCode.FEATURE_DISABLED,
    ErrorCode.INVALID_INPUT,
    ErrorCode.LIMIT_REACHED,
})

FAILURE_CODES: Final[frozenset[ErrorCode]] = frozenset(ErrorCode) - BUSINESS_CODES

# Codes the capability layer may retry once within the turn (after 0.5 s,
# if the turn deadline allows).
RETRY_IN_TURN_CODES: Final[frozenset[ErrorCode]] = frozenset({ErrorCode.DEPENDENCY_UNAVAILABLE})
RETRY_IN_TURN_DELAY_S: Final[float] = 0.5

_TEMPORARY = "A temporary problem stopped this lookup. Try again later."

MODEL_MESSAGES: Final = MappingProxyType({
    ErrorCode.NO_DATA: "Nothing is recorded for this yet.",
    ErrorCode.NOT_FOUND: "No record with that reference was found.",
    ErrorCode.NOT_ALLOWED: "This child or record is not linked to the parent's account.",
    ErrorCode.FEATURE_DISABLED: "The school does not use this feature.",
    ErrorCode.INVALID_INPUT: "The input was not valid for this tool.",
    ErrorCode.LIMIT_REACHED: "The limit for this request has been reached. Try again later.",
    ErrorCode.DEPENDENCY_UNAVAILABLE: _TEMPORARY,
    ErrorCode.TIMEOUT: _TEMPORARY,
    ErrorCode.RATE_LIMITED: _TEMPORARY,
    ErrorCode.INTERNAL: _TEMPORARY,
})

# Log level per code (NOT_ALLOWED also feeds a security counter upstream).
LOG_LEVELS: Final = MappingProxyType({
    ErrorCode.NO_DATA: logging.INFO,
    ErrorCode.NOT_FOUND: logging.INFO,
    ErrorCode.NOT_ALLOWED: logging.WARNING,
    ErrorCode.FEATURE_DISABLED: logging.INFO,
    ErrorCode.INVALID_INPUT: logging.INFO,
    ErrorCode.LIMIT_REACHED: logging.INFO,
    ErrorCode.DEPENDENCY_UNAVAILABLE: logging.WARNING,
    ErrorCode.TIMEOUT: logging.WARNING,
    ErrorCode.RATE_LIMITED: logging.WARNING,
    ErrorCode.INTERNAL: logging.ERROR,
})


def is_business(code: ErrorCode) -> bool:
    return code in BUSINESS_CODES


def model_message(code: ErrorCode) -> str:
    """The fixed text the model sees for ``code``."""
    return MODEL_MESSAGES[code]


class CapabilityError(Exception):
    """A capability outcome other than success.

    ``detail`` is an operator-facing hint for logs (no PII, no message
    text); it is never shown to the model or the parent.
    """

    def __init__(self, code: ErrorCode, detail: str | None = None) -> None:
        if not isinstance(code, ErrorCode):
            raise TypeError(f"code must be an ErrorCode, got {type(code).__name__}")
        self.code: ErrorCode = code
        self.detail: str | None = detail
        super().__init__(code.value if detail is None else f"{code.value}: {detail}")

    @property
    def is_business(self) -> bool:
        return self.code in BUSINESS_CODES

    @property
    def model_message(self) -> str:
        return MODEL_MESSAGES[self.code]

    def __reduce__(self):  # keep pickling (arq, multiprocessing) intact
        return (type(self), (self.code, self.detail))


class StateConflictError(Exception):
    """The state a turn planned against changed before its plan could
    commit: a conversation version conflict, or a LINK code whose outcome
    is no longer the one the reply announces. ``claims.commit_plan``
    raises it inside its transaction, so nothing of the plan is written,
    and the dispatcher re-runs the turn after a short delay.

    ``reason`` is a fixed code for logs (no PII)."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)

    def __reduce__(self):
        return (type(self), (self.reason,))


# Every code has a message and a log level.
if not set(MODEL_MESSAGES) == set(ErrorCode) == set(LOG_LEVELS):
    raise RuntimeError("wa_bot.errors: every ErrorCode needs a model message and a log level")
