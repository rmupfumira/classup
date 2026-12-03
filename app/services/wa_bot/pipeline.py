"""The v2 turn pipeline (``WA_PIPELINE_V2``): one claimed inbound → ``Plan``.

``run_turn(claim)`` does what the legacy ``_process_one`` does, with the
same shared steps (``inbound_steps``, ``guards``), but never sends:

    load the inbound row (rls_bypass) → staleness → Meta system event →
    LINK code → sender matching (onboarding / picker / staff) → per-user
    rate limit → gate chain (tenant scope) → TurnContext → router →
    engine (flow / MENU / AI) → composer → Plan

External effects are model calls and reads, plus the effects the shared
flow steps have always had (STOP/START opt-in flags, LINK redemption,
number-change events, Contact-the-school sessions and sends — design
§12), ``ai_tool_calls`` audit rows (with ``claim_id``) and fenced
metadata updates on the claimed inbound row (matched user, school, the
LINK-code redaction). Parts, the turn row and the inbound ``DONE`` are
committed by ``claims.commit_plan`` under the claim's fence.

Fencing (design §14.2): every write to the claimed row, and every
domain effect, happens only while the claim still holds (``claim_id``,
``status = PROCESSING``, lease not expired). LINK redemption and
number-change events commit in the same transaction as a fenced update
of the row, so they roll back when the claim is lost. The gates re-check
the fence right before STOP / START and the Contact-the-school steps,
and the AI engine before it runs. A lost claim ends the turn at once
with ``NO_REPLY`` / ``NOT_CLAIMED`` (the plan commit would be fenced out
anyway). A re-run of a LINK turn (its code already redacted) never
redeems again and never reaches MENU / AI: it answers from the
verification the first run committed.

``reply_to_parts`` maps the existing reply types onto planned parts;
media replies must carry a recipe (never bytes).
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from sqlalchemy import and_, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Tenant, User, WhatsAppInboundMessage
from app.models.whatsapp_bot_turn import TurnOutcome
from app.models.whatsapp_inbound import INBOUND_PENDING_STATUSES, InboundStatus
from app.services.wa_bot import cards, guards, timing
from app.services.wa_bot import inbound_steps as steps
from app.services.wa_bot._frozen import freeze
from app.services.wa_bot.capabilities.runtime import TurnLedger, flush_audit
from app.services.wa_bot.context import ChildRef, TurnContext, WindowState, child_handle
from app.services.wa_bot.plan import PartKind, Plan, PlannedPart, TurnRecord
from app.services.whatsapp_menu_bot import (
    ButtonReply,
    DocumentReply,
    ImageReply,
    ListReply,
    MenuResponse,
    MultiReply,
    TextReply,
)
from app.services.whatsapp_service import mask_phone
from app.utils.rls import rls_bypass, tenant_scope, without_bypass

logger = logging.getLogger(__name__)

# A reply this much later than the parent's message opens with an apology
# (same rule and text as the legacy job).
SLOW_REPLY_AFTER = timedelta(minutes=2)
SLOW_REPLY_TEXT = "Sorry for the slow reply."
USER_RATE_PER_MINUTE = 30


class ClaimLike(Protocol):
    """``claims.Claim`` (WS-A): the fields a turn needs."""

    inbound_id: uuid.UUID
    claim_id: uuid.UUID
    claim_version: int
    from_phone: str
    attempt: int
    claimed_at: datetime


# ---------------------------------------------------------------------------
# Reply → parts
# ---------------------------------------------------------------------------

def _flatten(reply: MenuResponse) -> list[MenuResponse]:
    if isinstance(reply, MultiReply):
        out: list[MenuResponse] = []
        for part in reply.parts:
            out.extend(_flatten(part))
        return out
    return [reply]


def reply_to_parts(reply: MenuResponse | None, *, start: int = 0) -> tuple[PlannedPart, ...]:
    """Map the existing reply types onto planned parts, in order
    (``p<start>``, ``p<start+1>``…). Document / image replies must carry a
    ``recipe``: a plan never holds bytes. Raises ``ValueError`` otherwise."""
    if reply is None:
        return ()
    parts: list[PlannedPart] = []
    for i, r in enumerate(_flatten(reply), start=start):
        suffix = f"p{i}"
        if isinstance(r, TextReply):
            parts.append(PlannedPart(PartKind.TEXT.value, r.body, freeze({}), suffix))
        elif isinstance(r, ButtonReply):
            parts.append(PlannedPart(
                PartKind.INTERACTIVE_BUTTONS.value, r.body,
                freeze({"buttons": [dict(b) for b in r.buttons], "header": r.header,
                        "footer": r.footer}),
                suffix,
            ))
        elif isinstance(r, ListReply):
            parts.append(PlannedPart(
                PartKind.INTERACTIVE_LIST.value, r.body,
                freeze({"button_text": r.button_text, "sections": r.sections,
                        "header": r.header, "footer": r.footer}),
                suffix,
            ))
        elif isinstance(r, (DocumentReply, ImageReply)):
            if r.recipe is None:
                raise ValueError(f"a {type(r).__name__} in a plan needs a recipe, not bytes")
            kind = PartKind.DOCUMENT.value if isinstance(r, DocumentReply) else PartKind.IMAGE.value
            recipe = r.recipe if isinstance(r.recipe, Mapping) else dict(r.recipe)
            parts.append(PlannedPart(kind, r.caption, freeze(dict(recipe)), suffix))
        else:
            raise ValueError(f"unknown reply type {type(r).__name__}")
    return tuple(parts)


# ---------------------------------------------------------------------------
# Context
# ---------------------------------------------------------------------------

def _aware(ts: datetime | None) -> datetime | None:
    if ts is not None and ts.tzinfo is None:
        return ts.replace(tzinfo=UTC)
    return ts


def resolve_locale(user: User, tenant: Tenant | None) -> str:
    lang = getattr(user, "language", None) or ((tenant.settings or {}).get("language")
                                               if tenant else None)
    return cards.norm_locale(lang)


def resolve_features(tenant: Tenant | None, plan_features: Mapping[str, Any] | None) -> frozenset[str]:
    """Features on for this turn: tenant-enabled and not switched off by
    the plan (opt-in features need the plan to grant them too)."""
    from app.services.whatsapp_bot import OPTIN_FEATURES

    tf = ((tenant.settings or {}).get("features") or {}) if tenant else {}
    pf = plan_features or {}
    out = set()
    for key, value in tf.items():
        if not value:
            continue
        if key in OPTIN_FEATURES and not pf.get(key, False):
            continue
        if key in pf and not pf.get(key):
            continue
        out.add(str(key))
    return frozenset(out)


def _terminology(tenant: Tenant | None) -> tuple[tuple[str, str], ...]:
    raw = ((tenant.settings or {}).get("terminology") or {}) if tenant else {}
    return tuple(sorted((str(k), str(v)) for k, v in raw.items()
                        if isinstance(v, str) and v.strip()))


async def build_context(session: AsyncSession, *, claim: ClaimLike, user: User,
                        tenant: Tenant | None, mode, plan_features,
                        window: WindowState) -> TurnContext:
    """The frozen context. Children are rebuilt from live parent links
    (``parent_dashboard_service.load_children``), in portal order."""
    from app.services.parent_dashboard_service import load_children
    from app.services.whatsapp_ai_bot import _escape_name

    rows = await load_children(session, user.id, user.tenant_id, live_only=True)
    children = tuple(
        ChildRef(handle=child_handle(i), student_id=r.id, tenant_id=user.tenant_id,
                 first_name=_escape_name(r.first_name),
                 class_name=_escape_name(r.class_name, max_len=80) if r.class_name else None)
        for i, r in enumerate(rows)
    )
    return TurnContext(
        inbound_id=claim.inbound_id, claim_id=claim.claim_id,
        claim_version=claim.claim_version, tenant_id=user.tenant_id, user_id=user.id,
        role=str(user.role), locale=resolve_locale(user, tenant), mode=mode,
        features=resolve_features(tenant, plan_features), children=children,
        active_child=children[0].handle if len(children) == 1 else None,
        pending=None, window=window, terminology=_terminology(tenant),
    )


# ---------------------------------------------------------------------------
# Turn
# ---------------------------------------------------------------------------

@dataclass
class _Turn:
    """Mutable bookkeeping while one turn runs."""

    claim: ClaimLike
    started: float
    to_phone: str
    tenant_id: uuid.UUID | None = None
    user_id: uuid.UUID | None = None
    mode: str | None = None
    route: str | None = None
    late: bool = False
    queue_lag_ms: int | None = None

    def plan(self, outcome: TurnOutcome, reply: MenuResponse | None = None, *,
             reason: str | None = None, ledger: TurnLedger | None = None,
             ai=None) -> Plan:
        parts: tuple[PlannedPart, ...] = ()
        if outcome is not TurnOutcome.NO_REPLY:
            parts = reply_to_parts(reply)
            if not parts:
                outcome, reason = TurnOutcome.NO_REPLY, reason or "EMPTY_REPLY"
            elif self.late:
                parts = (PlannedPart(PartKind.TEXT.value, SLOW_REPLY_TEXT, freeze({}), "late"),
                         *parts)
        knowledge_hits, knowledge_no_answer = _knowledge_stats(ledger)
        record = TurnRecord(
            outcome=outcome, reason=reason, mode=self.mode, route=self.route,
            intents=ledger.intents() if ledger else (),
            model=getattr(ai, "model", None),
            iterations=getattr(ai, "iterations", 0),
            input_tokens=getattr(ai, "input_tokens", 0),
            output_tokens=getattr(ai, "output_tokens", 0),
            cache_read_tokens=getattr(ai, "cache_read_tokens", 0),
            capability_calls=len(ledger.outcomes) if ledger else 0,
            capability_errors=ledger.errors if ledger else 0,
            respond_rejections=getattr(ai, "respond_rejections", 0),
            prose_check_failed=bool(getattr(ai, "prose_check_failed", False)),
            knowledge_hits=knowledge_hits,
            knowledge_no_answer=knowledge_no_answer,
            queue_lag_ms=self.queue_lag_ms,
            llm_ms=getattr(ai, "llm_ms", None) if ai else None,
            capabilities_ms=ledger.capabilities_ms if ledger else None,
            total_ms=int((time.monotonic() - self.started) * 1000),
            prompt_version=_prompt_version() if ai else None,
        )
        return Plan(parts=parts, turn=record, conversation=None, tenant_id=self.tenant_id,
                    user_id=self.user_id, to_phone=self.to_phone)


def _knowledge_stats(ledger: TurnLedger | None) -> tuple[int, bool]:
    """(excerpts returned, any search found nothing) over this turn's
    ``knowledge_search`` calls, for ``whatsapp_bot_turns``."""
    if ledger is None:
        return 0, False
    from app.services.wa_bot.capabilities.knowledge import NAME, KnowledgeSearchOutput

    hits, no_answer = 0, False
    for outcome in ledger.outcomes:
        if outcome.capability == NAME and isinstance(outcome.result, KnowledgeSearchOutput):
            hits += outcome.result.hit_count
            no_answer = no_answer or outcome.result.no_answer is not None
    return hits, no_answer


def _prompt_version() -> str:
    from app.services.wa_bot.engines.ai import PROMPT_VERSION

    return PROMPT_VERSION


class ClaimLostError(Exception):
    """This worker no longer owns the claim: stop before any effect."""


def _fence(claim: ClaimLike):
    """Design §14.2: the claim is ours while ``claim_id`` matches, the row
    is ``PROCESSING`` and the lease has not expired. ``clock_timestamp()``
    (not ``now()``, the transaction start) so a long-open read
    transaction cannot see an expired lease as live."""
    inbound = WhatsAppInboundMessage
    return and_(inbound.id == claim.inbound_id,
                inbound.claim_id == claim.claim_id,
                inbound.status == InboundStatus.PROCESSING.value,
                inbound.lease_until > func.clock_timestamp())


async def _commit_fenced(session: AsyncSession, claim: ClaimLike, **values) -> bool:
    """Commit the session's pending changes together with ``values`` on the
    claimed row, only while this claim owns it. Fenced out: everything
    pending is rolled back and False is returned (the caller must stop)."""
    result = await session.execute(
        update(WhatsAppInboundMessage).where(_fence(claim))
        .values(**(values or {"claim_id": claim.claim_id}))
        .execution_options(synchronize_session=False)
    )
    if not result.rowcount:
        await session.rollback()
        logger.warning("v2 turn: claim %s on inbound %s lost — stopping",
                       claim.claim_id, claim.inbound_id)
        return False
    await session.commit()
    return True


async def holds_claim(claim: ClaimLike) -> bool:
    """True while ``claim`` still owns its row. Own short session: the
    turn's session may be tenant-scoped by then."""
    from app.database import get_db_context

    with rls_bypass("whatsapp: v2 turn (message log, sender matching)"):
        async with get_db_context() as session:
            return bool((await session.execute(select(exists().where(_fence(claim))))).scalar())


def _effect_guard(claim: ClaimLike):
    """``before_effect`` for the gates and engines: raise when lost."""
    async def check() -> None:
        if not await holds_claim(claim):
            logger.warning("v2 turn: claim %s on inbound %s lost before an effect",
                           claim.claim_id, claim.inbound_id)
            raise ClaimLostError()
    return check


async def _caught_up(session: AsyncSession, record: WhatsAppInboundMessage) -> bool:
    """Older messages from this sender were skipped as superseded since
    the last one answered (the reply then opens with an apology)."""
    since = record.created_at - timedelta(seconds=timing.CATCH_UP_WINDOW_S)
    inbound = WhatsAppInboundMessage
    last_done = (
        select(inbound.created_at).where(inbound.from_phone == record.from_phone,
                                   inbound.status == InboundStatus.DONE.value,
                                   inbound.created_at < record.created_at)
        .order_by(inbound.created_at.desc()).limit(1).scalar_subquery()
    )
    q = select(exists().where(
        inbound.from_phone == record.from_phone,
        inbound.status == InboundStatus.SKIPPED.value,
        inbound.created_at < record.created_at,
        inbound.created_at >= since,
        or_(last_done.is_(None), inbound.created_at > last_done),
    ))
    return bool((await session.execute(q)).scalar())


async def run_turn(claim: ClaimLike, *, llm=None, now: datetime | None = None) -> Plan:
    """Plan the reply to one claimed inbound message (module docstring).
    ``llm`` injects an ``LLMClient`` (tests); default: the Anthropic adapter."""
    from app.database import get_db_context

    turn = _Turn(claim=claim, started=time.monotonic(), to_phone=claim.from_phone)
    with rls_bypass("whatsapp: v2 turn (message log, sender matching)"):
        async with get_db_context() as session:
            try:
                return await _run(session, turn, llm=llm, now=now or datetime.now(UTC))
            except ClaimLostError:
                await session.rollback()
                return _lost(turn)


def _lost(turn: _Turn) -> Plan:
    return turn.plan(TurnOutcome.NO_REPLY, reason="NOT_CLAIMED")


async def _run(session: AsyncSession, turn: _Turn, *, llm, now: datetime) -> Plan:
    claim = turn.claim
    record = await session.get(WhatsAppInboundMessage, claim.inbound_id)
    if record is None or not (await session.execute(select(exists().where(_fence(claim))))).scalar():
        logger.warning("v2 turn: inbound %s missing or no longer claimed", claim.inbound_id)
        return _lost(turn)
    turn.to_phone = record.from_phone
    msg = steps.parsed_message(record)
    from_phone = record.from_phone
    text = msg.get("text") or ""
    message_type = msg.get("message_type") or record.message_type
    interactive_id = msg.get("interactive_id")
    sent_at = _aware(record.provider_ts) or _aware(record.created_at) or now
    created = _aware(record.created_at) or now
    turn.queue_lag_ms = max(0, int(((_aware(claim.claimed_at) or now) - created).total_seconds() * 1000))

    await steps.remember_business_number(session, msg.get("business_display_phone"))

    if message_type == "system":
        turn.route = "system"
        await steps.handle_system_event(session, from_phone, msg)
        if not await _commit_fenced(session, claim):
            return _lost(turn)
        return turn.plan(TurnOutcome.NO_REPLY, reason="SYSTEM_EVENT")

    window = WindowState(last_inbound_at=sent_at,
                         closes_at=sent_at + timedelta(seconds=timing.WINDOW_S))
    no_reply_reason = None
    if (now - sent_at).total_seconds() > timing.STALE_REPLY_S:
        no_reply_reason = "STALE"
    elif not window.is_open(now):
        no_reply_reason = "NO_PERMITTED_CHANNEL"

    # LINK CLASSUP <code>: proves possession of the number (F-02). Checked
    # before staleness so the code is always redacted.
    if steps.is_link_text(text):
        turn.route = "link"
        return await _link_turn(session, turn, record, from_phone, text, created,
                                no_reply_reason=no_reply_reason)

    if no_reply_reason is not None:
        if no_reply_reason == "STALE":
            turn.route = "stale"
        return turn.plan(TurnOutcome.NO_REPLY, reason=no_reply_reason)
    turn.late = (now - sent_at) > SLOW_REPLY_AFTER or await _caught_up(session, record)

    from app.services import whatsapp_identity as wa_identity

    users = await wa_identity.find_users_by_whatsapp_phone(session, from_phone)
    if not users:
        turn.route = steps.ONBOARDING_ROUTE
        onboarding_user = await steps.find_user_by_regular_phone(session, from_phone)
        if onboarding_user is None:
            steps.log_no_match()
            return turn.plan(TurnOutcome.NO_REPLY, reason="NO_MATCH")
        turn.tenant_id, turn.user_id = onboarding_user.tenant_id, onboarding_user.id
        if not await _commit_fenced(session, claim, matched_user_id=onboarding_user.id,
                                    tenant_id=onboarding_user.tenant_id):
            return _lost(turn)
        # Deduped on committed turn rows (a prompt counts as sent only once
        # its plan commits); the legacy path's Redis mark is honoured too.
        if (await steps.onboarding_planned_recently(session, from_phone, now)
                or await steps.onboarding_already_sent(from_phone)):
            return turn.plan(TurnOutcome.NO_REPLY, reason="ONBOARDING_RECENT")
        logger.info("Onboarding prompt planned for %s", mask_phone(from_phone))
        return turn.plan(TurnOutcome.REPLIED_FLOW, TextReply(body=steps.ONBOARDING_TEXT))

    match = await steps.match_sender(session, users, from_phone, text=text,
                                     interactive_id=interactive_id)
    user = match.user
    if not await _commit_fenced(session, claim, matched_user_id=match.matched.id,
                                tenant_id=match.matched.tenant_id):
        return _lost(turn)

    from app.services import ai_telemetry

    if not await ai_telemetry.check_user_rate_limit(match.matched.id,
                                                    max_per_minute=USER_RATE_PER_MINUTE):
        logger.warning("Dropping inbound for user %s — over %d/min rate limit",
                       match.matched.id, USER_RATE_PER_MINUTE)
        return turn.plan(TurnOutcome.NO_REPLY, reason="RATE_LIMITED")

    if user is None and match.kind == "picker":
        turn.route = "picker"
        return turn.plan(TurnOutcome.REPLIED_FLOW, match.reply)
    if user is None:
        turn.route = "staff"
        steps.log_staff_number(from_phone)
        from app.services.whatsapp_identity import STAFF_TEXT

        return turn.plan(TurnOutcome.REPLIED_FLOW, TextReply(body=STAFF_TEXT))

    turn.tenant_id, turn.user_id = user.tenant_id, user.id
    tenant = await session.get(Tenant, user.tenant_id) if user.tenant_id else None
    with without_bypass(), tenant_scope(user.tenant_id):
        return await _bot_turn(session, turn, user=user, tenant=tenant, match=match,
                               text=text, interactive_id=match.interactive_id or interactive_id,
                               media=msg.get("media"), window=window, llm=llm, now=now)


async def _link_turn(session: AsyncSession, turn: _Turn, record: WhatsAppInboundMessage,
                     from_phone: str, text: str, received_at: datetime, *,
                     no_reply_reason: str | None) -> Plan:
    """LINK CLASSUP: redact, redeem and record the match in ONE fenced
    transaction (as the legacy path does in one commit). A re-run finds
    the code already redacted: it answers from what the first run
    committed and never redeems again, nor routes to MENU / AI."""
    from app.services import whatsapp_verification as wa_verify

    claim = turn.claim
    code = wa_verify.parse_link_message(text)
    values: dict[str, Any] = {}
    if code is not None:
        values.update(text=steps.REDACTED_LINK_TEXT,
                      raw_payload=steps.redacted_link_payload(record.raw_payload))
    if no_reply_reason is not None:
        # Too old to answer, but the code never stays stored.
        if values and not await _commit_fenced(session, claim, **values):
            return _lost(turn)
        return turn.plan(TurnOutcome.NO_REPLY, reason=no_reply_reason)

    if code is not None:
        outcome = await steps.handle_link(session, from_phone, code)
        linked, reply_text = outcome.linked, outcome.reply_text
    else:
        linked = await steps.linked_by_message(session, from_phone, received_at)
        reply_text = wa_verify.LINK_OK_TEXT if linked else wa_verify.LINK_FAIL_TEXT
        logger.info("v2 turn: LINK re-run for %s answered from the stored outcome",
                    mask_phone(from_phone))
    if linked is not None:
        turn.tenant_id, turn.user_id = linked.tenant_id, linked.id
        values.update(matched_user_id=linked.id, tenant_id=linked.tenant_id)
    if not await _commit_fenced(session, claim, **values):
        turn.tenant_id = turn.user_id = None
        return _lost(turn)
    return turn.plan(TurnOutcome.REPLIED_FLOW, TextReply(body=reply_text))


async def _bot_turn(session: AsyncSession, turn: _Turn, *, user: User, tenant: Tenant | None,
                    match: steps.SenderMatch, text: str, interactive_id: str | None,
                    media: dict | None, window: WindowState, llm, now: datetime) -> Plan:
    from app.services.whatsapp_bot import BotMode

    gate = await guards.run_gates(session, tenant, user, turn.to_phone, text, interactive_id,
                                  media, match.users, before_effect=_effect_guard(turn.claim),
                                  idempotency_key=str(turn.claim.inbound_id))
    turn.mode = gate.mode.value
    if not gate.passed:
        turn.route = gate.gate[:16]
        reply = gate.reply
        if gate.mode is BotMode.OFF and not match.keyword:
            reply = None
        if reply is None:
            return turn.plan(TurnOutcome.NO_REPLY, reason=f"GATE_{gate.gate.upper()}"[:40])
        return turn.plan(TurnOutcome.REPLIED_FLOW, reply)

    # Snapshot what the engines need before any capability runs (a
    # capability failure rolls the read session back, expiring ORM rows).
    from app.services.wa_bot.composer import contact_available

    first_name, last_name = user.first_name, user.last_name
    tenant_name = tenant.name if tenant else "your school"
    contact = contact_available(tenant)
    claim = turn.claim
    ctx = await build_context(session, claim=claim, user=user, tenant=tenant, mode=gate.mode,
                              plan_features=gate.plan_features, window=window)
    ledger = TurnLedger()
    deadline = turn.started + timing.TURN_DEADLINE_S
    try:
        return await _engine_turn(session, turn, ctx, ledger, first_name=first_name,
                                  last_name=last_name, tenant_name=tenant_name, contact=contact,
                                  text=gate.text or "", interactive_id=interactive_id,
                                  media=media, llm=llm, deadline=deadline, now=now)
    finally:
        await flush_audit(ledger, ctx.tenant_id)


async def _engine_turn(session: AsyncSession, turn: _Turn, ctx: TurnContext, ledger: TurnLedger,
                       *, first_name: str, last_name: str, tenant_name: str, contact: bool,
                       text: str, interactive_id: str | None, media: dict | None, llm,
                       deadline: float, now: datetime) -> Plan:
    from app.services.ai_config import get_config as get_ai_config
    from app.services.wa_bot import router
    from app.services.wa_bot.engines.ai import AIEngine, AISender
    from app.services.wa_bot.engines.flows import retry_delivery
    from app.services.wa_bot.engines.menu import MenuEngine, MenuSender
    from app.services.whatsapp_bot import BotMode

    ai_cfg = await get_ai_config(session) if ctx.mode is BotMode.AI else None
    ai_ready = bool(ai_cfg and ai_cfg.configured)
    r = router.route(ctx, text=text, interactive_id=interactive_id, media=media,
                     ai_ready=ai_ready, now=now)
    turn.route = r.name
    if r.active_child:
        ctx = ctx.with_active_child(r.active_child)
    menu = MenuEngine(ctx, MenuSender(first_name=first_name, contact_available=contact),
                      session, ledger, deadline=deadline)

    if r.engine == "flow":
        reply = await retry_delivery(ctx, session, ledger, r.request_ref, deadline=deadline)
        if reply is None:
            return turn.plan(TurnOutcome.REPLIED_MENU, menu.main_menu(), ledger=ledger,
                             reason="RETRY_UNAVAILABLE")
        return turn.plan(TurnOutcome.REPLIED_FLOW, reply, ledger=ledger)

    if r.engine == "menu":
        return turn.plan(TurnOutcome.REPLIED_MENU, await menu.handle(r.interactive_id),
                         ledger=ledger)

    # The AI run spends quota and model budget: only while the claim holds.
    await _effect_guard(turn.claim)()
    engine = AIEngine(ctx, AISender(first_name=first_name, last_name=last_name,
                                    tenant_name=tenant_name, contact_available=contact),
                      session, ledger, cfg=ai_cfg, llm=llm, deadline=deadline)
    result = await engine.run(r.text)
    if result.replies is not None:
        reply = MultiReply(parts=list(result.replies))
        outcome = TurnOutcome.FALLBACK_MENU if result.kind == "fallback" else TurnOutcome.REPLIED_AI
        return turn.plan(outcome, reply, ledger=ledger, ai=result, reason=result.reason)
    if result.reason in ("AI_TIMEOUT",) or (result.reason or "").startswith("LLM_"):
        # A cancelled call may have left the read session mid-statement.
        await session.rollback()
    return turn.plan(TurnOutcome.FALLBACK_MENU, await menu.handle(None), ledger=ledger,
                     ai=result, reason=result.reason)


async def is_supersedable(inbound_id: uuid.UUID) -> bool:
    """Backlog collapse (design §14.3): True when this unfinished message
    may be SKIPPED because a newer message from the same number (within
    the catch-up window) is answered instead: one still unfinished, or —
    for a message Meta delivered late, behind a newer one — one already
    answered (``DONE``). Flow-critical messages (system events, LINK
    codes, STOP/START, media, Contact the school steps) are never
    superseded, nor is anything while the sender is part-way through
    Contact the school."""
    from app.database import get_db_context
    from app.services import whatsapp_contact_flow as contact

    inbound = WhatsAppInboundMessage
    with rls_bypass("whatsapp: v2 turn (message log, sender matching)"):
        async with get_db_context() as session:
            row = await session.get(inbound, inbound_id)
            if row is None or row.status not in INBOUND_PENDING_STATUSES:
                return False
            msg = steps.parsed_message(row)
            if contact.owns_interactive_id(msg.get("interactive_id")):
                return False
            if steps.is_flow_critical(msg, row.message_type):
                return False
            window = timedelta(seconds=timing.CATCH_UP_WINDOW_S)
            horizon = row.created_at + window
            row_ts = row.provider_ts or row.created_at
            other_ts = func.coalesce(inbound.provider_ts, inbound.created_at)
            newer = list((await session.execute(
                select(inbound).where(
                    inbound.from_phone == row.from_phone,
                    inbound.id != row.id,
                    or_(
                        # A newer unfinished message will be answered instead.
                        and_(
                            inbound.status.in_(INBOUND_PENDING_STATUSES),
                            inbound.created_at <= horizon,
                            or_(
                                inbound.provider_ts > row_ts,
                                and_(inbound.provider_ts == row_ts,
                                     inbound.created_at > row.created_at),
                                and_(inbound.provider_ts.is_(None),
                                     inbound.created_at > row.created_at),
                            ),
                        ),
                        # Delivered late: a message written after this one
                        # (within the window) was already answered.
                        and_(
                            inbound.status == InboundStatus.DONE.value,
                            other_ts > row_ts,
                            other_ts <= row_ts + window,
                        ),
                    ),
                )
            )).scalars())
            if not newer:
                return False
            for other in newer:
                if contact.owns_interactive_id(steps.parsed_message(other).get("interactive_id")):
                    return False
            return not await steps.sender_in_contact_flow(session, row.from_phone)
