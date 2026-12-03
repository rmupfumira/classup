"""Capability execution contract (design §9.3).

``execute`` is the one way a capability runs, whoever calls it (MENU
engine with a picker ``ChildRef``, AI adapter with a resolved handle):

    validate → authorise (parent, active, opted in, verified, features,
    child in context, ``_verify_parent_owns_child``) → run the handler
    under ``asyncio.wait_for(timeout_s)`` with the parent's tenant / user /
    role context → typed result + facts → error taxonomy → audit row.

The turn keeps a ``TurnLedger``: the immutable ``FactTable`` (replaced on
every add), every outcome, the cards and deliverables built this turn,
and the pending ``ai_tool_calls`` audit rows. ``flush_audit`` writes those
rows in their own short transaction, so a failed or fenced-out turn still
leaves its audit trail and the turn's read session is never committed.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import time
import uuid
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, ClassVar

from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import ForbiddenException, NotFoundException
from app.services.wa_bot import errors
from app.services.wa_bot.capabilities.registry import (
    CallSource,
    CapabilityCall,
    CapabilityKind,
    CapabilitySpec,
    get,
)
from app.services.wa_bot.context import ChildRef, TurnContext
from app.services.wa_bot.errors import CapabilityError, ErrorCode
from app.services.wa_bot.facts import Fact, FactKind, FactTable

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class FactSpec:
    """A fact a result produces; the ledger assigns its id."""

    kind: FactKind
    value: object
    display: str
    label: str            # what the value is ("total_outstanding", "invoice_number"), for the model


@dataclass(frozen=True, slots=True)
class Deliverable:
    """A media part a DELIVERABLE capability prepared (recipe, not bytes)."""

    part_kind: str                 # "document" | "image"
    recipe: Mapping[str, Any]      # frozen recipe from wa_bot.plan
    caption: str | None


class CapabilityResult(BaseModel):
    """Base for capability result models.

    ``facts`` returns the typed facts (the only values the model may
    reference); ``card`` the deterministic card text (None: no card);
    ``model_summary`` value-free context for the model (counts, flags);
    ``deliverables`` the recipes a DELIVERABLE capability prepared.
    """

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    card_kind: ClassVar[str | None] = None

    def facts(self, locale: str) -> tuple[FactSpec, ...]:
        return ()

    def card(self, locale: str) -> str | None:
        return None

    def model_summary(self) -> dict[str, Any]:
        return {}

    def deliverables(self) -> tuple[Deliverable, ...]:
        return ()


@dataclass(frozen=True, slots=True)
class CapabilityOutcome:
    capability: str
    child: str | None
    result: BaseModel | None
    error: ErrorCode | None
    facts: tuple[Fact, ...]
    labels: tuple[str, ...]                 # FactSpec.label per fact, same order
    deliverable_ids: tuple[str, ...]
    card_ref: str | None
    duration_ms: int
    source: str

    @property
    def ok(self) -> bool:
        return self.error is None

    def model_view(self) -> dict[str, Any]:
        """What the model sees: no ids, no raw values, fixed error text."""
        if self.error is not None:
            return {"ok": False, "error": self.error.value,
                    "message": errors.model_message(self.error)}
        view: dict[str, Any] = {"ok": True}
        if self.facts:
            view["facts"] = [
                {**f.model_view(), "label": label,
                 **({"trust": "untrusted_staff_text"} if f.untrusted else {})}
                for f, label in zip(self.facts, self.labels, strict=True)
            ]
        if self.card_ref:
            view["card"] = self.card_ref
        if self.deliverable_ids:
            view["deliverables"] = list(self.deliverable_ids)
        if isinstance(self.result, CapabilityResult):
            summary = self.result.model_summary()
            if summary:
                view["summary"] = summary
        return view


# ---------------------------------------------------------------------------
# Ledger
# ---------------------------------------------------------------------------

@dataclass
class TurnLedger:
    """Per-turn working state (not part of the frozen context)."""

    facts: FactTable = field(default_factory=FactTable)
    outcomes: list[CapabilityOutcome] = field(default_factory=list)
    cards: dict[str, str] = field(default_factory=dict)          # ref → rendered text
    card_children: dict[str, str | None] = field(default_factory=dict)
    deliverables: dict[str, Deliverable] = field(default_factory=dict)  # "d1" → item
    deliverable_children: dict[str, str | None] = field(default_factory=dict)
    drafts: list[Any] = field(default_factory=list)              # MenuResponse (contact draft buttons)
    audit_rows: list[dict[str, Any]] = field(default_factory=list)
    capabilities_ms: int = 0

    def add_facts(self, specs: Sequence[FactSpec], child: str | None,
                  source: str) -> tuple[tuple[Fact, ...], tuple[str, ...]]:
        added: list[Fact] = []
        for spec in specs:
            self.facts, fact = self.facts.add(spec.kind, child, spec.value, spec.display, source)
            added.append(fact)
        return tuple(added), tuple(s.label for s in specs)

    def add_deliverable(self, item: Deliverable, child: str | None) -> str:
        ref = f"d{len(self.deliverables) + 1}"
        self.deliverables[ref] = item
        self.deliverable_children[ref] = child
        return ref

    @property
    def errors(self) -> int:
        return sum(1 for o in self.outcomes if not o.ok)

    def intents(self) -> tuple[str, ...]:
        seen: list[str] = []
        for o in self.outcomes:
            if o.capability not in seen:
                seen.append(o.capability)
        return tuple(seen)


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------

# Failures that mean "a dependency was unreachable" (retried once).
def _is_dependency_error(exc: BaseException) -> bool:
    import httpx
    from sqlalchemy.exc import DisconnectionError, InterfaceError, OperationalError
    from sqlalchemy.exc import TimeoutError as PoolTimeout

    return isinstance(exc, (
        OperationalError, InterfaceError, DisconnectionError, PoolTimeout,
        httpx.TransportError, ConnectionError,
    ))


@contextlib.contextmanager
def parent_context(context: TurnContext) -> Iterator[None]:
    """The parent's tenant / user / role, as a request would set them, so
    the domain services' viewer scoping applies to the bot too."""
    from app.utils.tenant_context import _current_user_id, _current_user_role, _tenant_id

    t1 = _tenant_id.set(context.tenant_id)
    t2 = _current_user_id.set(context.user_id)
    t3 = _current_user_role.set(context.role)
    try:
        yield
    finally:
        _current_user_role.reset(t3)
        _current_user_id.reset(t2)
        _tenant_id.reset(t1)


def args_hash(name: str, request: BaseModel | None, child: ChildRef | None) -> str:
    payload = request.model_dump(mode="json") if request is not None else {}
    if child is not None:
        payload = {**payload, "_child": str(child.student_id)}
    raw = json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha256(f"{name}:{raw}".encode()).hexdigest()


async def _authorise(spec: CapabilitySpec, context: TurnContext, child: ChildRef | None,
                     session: AsyncSession) -> None:
    from app.models import User
    from app.services import whatsapp_verification as wa_verify
    from app.services.whatsapp_bot_tools import _verify_parent_owns_child

    row = (await session.execute(
        select(User.role, User.tenant_id, User.is_active, User.deleted_at,
               User.whatsapp_opted_in, User.whatsapp_verified_at, User.whatsapp_phone)
        .where(User.id == context.user_id)
    )).one_or_none()
    if (
        row is None
        or str(row.role).upper() != "PARENT"
        or row.tenant_id != context.tenant_id
        or not row.is_active
        or row.deleted_at is not None
    ):
        raise CapabilityError(ErrorCode.NOT_ALLOWED, "not an active parent of this tenant")
    if not row.whatsapp_opted_in:
        raise CapabilityError(ErrorCode.NOT_ALLOWED, "opted out")
    if not wa_verify.is_verified_for(SimpleNamespace(
        whatsapp_verified_at=row.whatsapp_verified_at, whatsapp_phone=row.whatsapp_phone,
    )):
        raise CapabilityError(ErrorCode.NOT_ALLOWED, "number not verified")
    missing = spec.requires_features - context.features
    if missing:
        raise CapabilityError(ErrorCode.FEATURE_DISABLED, ",".join(sorted(missing)))
    if spec.child_scoped:
        if child is None:
            raise CapabilityError(ErrorCode.INVALID_INPUT, "child required")
        if context.child(child.handle) != child or child.tenant_id != context.tenant_id:
            raise CapabilityError(ErrorCode.NOT_ALLOWED, "child not in context")
        try:
            await _verify_parent_owns_child(
                session, context.user_id, child.student_id, context.tenant_id,
            )
        except ForbiddenException:
            raise CapabilityError(ErrorCode.NOT_ALLOWED, "no live parent link") from None


def _classify(exc: BaseException) -> ErrorCode:
    if isinstance(exc, CapabilityError):
        return exc.code
    if isinstance(exc, TimeoutError):
        return ErrorCode.TIMEOUT
    if isinstance(exc, ForbiddenException):
        return ErrorCode.NOT_ALLOWED
    if isinstance(exc, NotFoundException):
        return ErrorCode.NOT_FOUND
    if _is_dependency_error(exc):
        return ErrorCode.DEPENDENCY_UNAVAILABLE
    return ErrorCode.INTERNAL


def _log_failure(name: str, source: Any, error: ErrorCode, exc: BaseException) -> None:
    """Log a capability failure. A SQL statement error's message and
    traceback carry the bound parameters (child and parent ids, names)
    and the driver's DETAIL (key values), so only the exception classes
    and the SQLSTATE are logged for those, with no traceback (T9-06).
    Other INTERNAL errors are bugs and keep their traceback."""
    from sqlalchemy.exc import StatementError

    level = errors.LOG_LEVELS[error]
    if isinstance(exc, StatementError):
        orig = getattr(exc, "orig", None)
        cause = getattr(orig, "__cause__", None)
        sqlstate = (getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
                    or getattr(cause, "sqlstate", None))
        driver = type(cause if cause is not None else orig).__name__ if orig is not None else "-"
        logger.log(level, "capability %s (%s) → %s (%s from %s, sqlstate %s)", name, source,
                   error.value, type(exc).__name__, driver, sqlstate or "-")
        return
    logger.log(
        level, "capability %s (%s) → %s%s", name, source, error.value,
        f" ({exc.detail})" if isinstance(exc, CapabilityError) and exc.detail else "",
        exc_info=(error is ErrorCode.INTERNAL),
    )


async def _reset_session(session: AsyncSession) -> None:
    """After a timeout or a failed statement the session's transaction is
    unusable; roll it back (the turn only reads, audit rows are separate)."""
    try:
        await session.rollback()
    except Exception:
        logger.exception("capability: session rollback failed")
        raise


async def execute(
    name: str,
    raw_request: BaseModel | Mapping[str, Any] | None,
    *,
    context: TurnContext,
    child: ChildRef | None,
    session: AsyncSession,
    source: CallSource,
    ledger: TurnLedger,
    deadline: float | None = None,
) -> CapabilityOutcome:
    """Run capability ``name`` (see module docstring). Never raises for a
    capability failure: the outcome carries the ``ErrorCode``."""
    from app.services.wa_bot.capabilities import catalogue

    catalogue.load()
    spec = get(name)
    started = time.monotonic()
    request: BaseModel | None = None
    try:
        if isinstance(raw_request, spec.request_model):
            request = raw_request
        else:
            request = spec.request_model.model_validate(dict(raw_request or {}))
    except ValidationError:
        return _finish(spec, None, child, ErrorCode.INVALID_INPUT, None, context,
                       ledger, started, source)

    error: ErrorCode | None = None
    result: BaseModel | None = None
    attempt = 0
    while True:
        attempt += 1
        try:
            with parent_context(context):
                await _authorise(spec, context, child, session)
                call = CapabilityCall(capability=name, request=request, context=context,
                                      child=child, session=session, source=source)
                result = await asyncio.wait_for(spec.handler(call), timeout=spec.timeout_s)
            if not isinstance(result, spec.result_model):
                raise TypeError(f"{name} returned {type(result).__name__}")
            error = None
        except Exception as exc:  # classified below; nothing reaches the model
            error = _classify(exc)
            _log_failure(name, source, error, exc)
            if error in (ErrorCode.TIMEOUT, ErrorCode.DEPENDENCY_UNAVAILABLE, ErrorCode.INTERNAL):
                await _reset_session(session)
            if (
                error in errors.RETRY_IN_TURN_CODES
                and attempt == 1
                and (deadline is None or time.monotonic() + errors.RETRY_IN_TURN_DELAY_S
                     + spec.timeout_s < deadline)
            ):
                await asyncio.sleep(errors.RETRY_IN_TURN_DELAY_S)
                continue
        break
    return _finish(spec, request, child, error, result, context, ledger, started, source)


def _finish(spec: CapabilitySpec, request: BaseModel | None, child: ChildRef | None,
            error: ErrorCode | None, result: BaseModel | None, context: TurnContext,
            ledger: TurnLedger, started: float, source: str) -> CapabilityOutcome:
    duration_ms = int((time.monotonic() - started) * 1000)
    handle = child.handle if child is not None else None
    facts: tuple[Fact, ...] = ()
    labels: tuple[str, ...] = ()
    deliverable_ids: tuple[str, ...] = ()
    card_ref: str | None = None
    if error is None and isinstance(result, CapabilityResult):
        facts, labels = ledger.add_facts(result.facts(context.locale), handle, spec.name)
        text = result.card(context.locale)
        if text and result.card_kind:
            card_ref = f"{result.card_kind}:{handle}" if handle else result.card_kind
            ledger.cards[card_ref] = text
            ledger.card_children[card_ref] = handle
        if spec.kind is CapabilityKind.DELIVERABLE:
            deliverable_ids = tuple(ledger.add_deliverable(d, handle)
                                    for d in result.deliverables())
        draft = getattr(result, "draft_reply", None)
        if spec.kind is CapabilityKind.DRAFT and draft is not None:
            ledger.drafts[:] = [draft]  # a later draft this turn replaces the earlier one
    outcome = CapabilityOutcome(
        capability=spec.name, child=handle, result=result, error=error, facts=facts,
        labels=labels, deliverable_ids=deliverable_ids, card_ref=card_ref,
        duration_ms=duration_ms, source=source,
    )
    ledger.outcomes.append(outcome)
    ledger.capabilities_ms += duration_ms
    if spec.audit == "hash":
        record_audit(ledger, context, spec.name,
                     args_hash(spec.name, request, child),
                     outcome="ok" if error is None else error.value.lower(),
                     error_class=None if error is None else error.value,
                     duration_ms=duration_ms, source=source)
    return outcome


def record_audit(ledger: TurnLedger, context: TurnContext, tool_name: str, digest: str, *,
                 outcome: str, error_class: str | None, duration_ms: int | None,
                 source: str, model: str | None = None) -> None:
    ledger.audit_rows.append({
        "id": uuid.uuid4(),
        "tenant_id": context.tenant_id,
        "user_id": context.user_id,
        "whatsapp_message_id": str(context.inbound_id),
        "tool_name": tool_name[:64],
        "args_hash": digest[:64],
        "outcome": outcome[:32],
        "model": model[:64] if model else None,
        "claim_id": context.claim_id,
        "duration_ms": duration_ms,
        "source": source,
        "error_class": error_class,
        "created_at": datetime.now(UTC),
    })


async def flush_audit(ledger: TurnLedger, tenant_id: uuid.UUID) -> int:
    """Write the turn's audit rows in their own transaction (scoped to the
    parent's school). Returns how many were written."""
    if not ledger.audit_rows:
        return 0
    from app.database import get_db_context
    from app.models import AIToolCall
    from app.utils.rls import tenant_scope, without_bypass

    rows, ledger.audit_rows = ledger.audit_rows, []
    with without_bypass(), tenant_scope(tenant_id):
        async with get_db_context() as db:
            db.add_all(AIToolCall(**r) for r in rows)
            await db.commit()
    return len(rows)
