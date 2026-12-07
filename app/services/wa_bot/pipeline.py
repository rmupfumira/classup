"""The v2 turn pipeline (``WA_PIPELINE_V2``): one claimed inbound → ``Plan``.

``run_turn(claim)`` does what the legacy ``_process_one`` does, with the
same shared steps (``inbound_steps``, ``guards``), but never sends:

    load the inbound row (rls_bypass) → staleness → Meta system event →
    LINK code → sender matching (onboarding / picker / staff) → per-user
    rate limit → gate chain (tenant scope) → TurnContext → router →
    engine (flow / MENU / AI) → composer → Plan

State: the parent's conversation (active child, pending clarification
or retry shortcut, Contact-the-school flow) is loaded from Postgres
(``conversation.load``) and the turn's changes travel in
``Plan.conversation`` (``ConversationDraft.to_update``); Redis holds only
caches.

External effects are model calls and reads, ``ai_tool_calls`` audit rows
(with ``claim_id``), fenced metadata updates on the claimed inbound row
(matched user, school), number-change events, and the Contact-the-school
steps (attachments, the thread itself — idempotent per inbound id). The
flow-step effects STOP / START and LINK redemption / redaction are not
applied here: they are ``Plan.effects`` and ``claims.commit_plan`` writes
them with the parts, the turn row, the conversation update and the
inbound ``DONE`` in one transaction under the claim's fence.

Fencing (design §14.2): every write to the claimed row, and every
domain effect, happens only while the claim still holds (``claim_id``,
``status = PROCESSING``, lease not expired). Number-change events commit
in the same transaction as a fenced update of the row. The gates
re-check the fence right before the Contact-the-school steps, and the AI
engine before it runs. A lost claim ends the turn at once with
``NO_REPLY`` / ``NOT_CLAIMED`` (the plan commit would be fenced out
anyway). A LINK message whose code is already redacted never redeems and
never reaches MENU / AI: it answers from the verification on record.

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
from app.services.wa_bot import conversation as conv_state
from app.services.wa_bot import inbound_steps as steps
from app.services.wa_bot._frozen import freeze
from app.services.wa_bot.capabilities.runtime import TurnLedger, flush_audit
from app.services.wa_bot.context import (
    ChildRef,
    TurnContext,
    WindowState,
    child_handle,
)
from app.services.wa_bot.conversation import ConversationDraft, ConversationState
from app.services.wa_bot.plan import (
    HISTORY_ROLES,
    ConversationUpdate,
    HistoryUpdate,
    LinkRedemption,
    PartKind,
    Plan,
    PlannedPart,
    TurnEffects,
    TurnRecord,
)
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
                        window: WindowState,
                        conversation: ConversationState | None = None,
                        child_rows: list | None = None, school=None) -> TurnContext:
    """The frozen context. Children are rebuilt from live parent links
    (``parent_dashboard_service.load_children``), in portal order, or
    taken from ``child_rows`` when the turn already loaded them. The
    conversation snapshot supplies the active child (else the only
    child), the pending state, the last intents and the locale."""
    from app.services.parent_dashboard_service import load_children
    from app.services.whatsapp_ai_bot import _escape_name

    rows = child_rows if child_rows is not None else await load_children(
        session, user.id, user.tenant_id, live_only=True)
    children = tuple(
        ChildRef(handle=child_handle(i), student_id=r.id, tenant_id=user.tenant_id,
                 first_name=_escape_name(r.first_name),
                 class_name=_escape_name(r.class_name, max_len=80) if r.class_name else None)
        for i, r in enumerate(rows)
    )
    active = children[0].handle if len(children) == 1 else None
    pending = None
    last_intents: tuple[str, ...] = ()
    locale = resolve_locale(user, tenant)
    if conversation is not None:
        active = conversation.active_handle(children) or active
        pending = conversation.pending_state(children)
        last_intents = conversation.last_intents
        locale = conversation.locale
    # Afrikaans only for South African schools; everyone else gets English.
    from app.services.jurisdiction_service import restrict_language
    from app.services.wa_bot import tenant_gate
    languages = await tenant_gate.languages(session, tenant)
    locale = restrict_language(locale, languages)
    return TurnContext(
        inbound_id=claim.inbound_id, claim_id=claim.claim_id,
        claim_version=claim.claim_version, tenant_id=user.tenant_id, user_id=user.id,
        role=str(user.role), locale=locale, mode=mode,
        features=resolve_features(tenant, plan_features), children=children,
        active_child=active, pending=pending, window=window,
        terminology=_terminology(tenant), last_intents=last_intents,
        languages=languages,
        schools=tuple(school.options) if school is not None and school.multi else (),
        school_switched=bool(school is not None and school.multi and school.switched),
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

    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, value)
        if name in ("route", "tenant_id"):
            # Every later log line of this turn (and its heartbeat and plan
            # commit) carries the school and route (design §13.1).
            from app.observability import set_log_fields

            set_log_fields(**{name: value})

    def plan(self, outcome: TurnOutcome, reply: MenuResponse | None = None, *,
             reason: str | None = None, ledger: TurnLedger | None = None,
             ai=None, conversation: ConversationUpdate | None = None,
             effects: TurnEffects | None = None) -> Plan:
        parts: tuple[PlannedPart, ...] = ()
        if outcome is not TurnOutcome.NO_REPLY:
            parts = reply_to_parts(reply)
            if not parts:
                outcome, reason = TurnOutcome.NO_REPLY, reason or "EMPTY_REPLY"
            elif self.late:
                parts = (PlannedPart(PartKind.TEXT.value, SLOW_REPLY_TEXT, freeze({}), "late"),
                         *parts)
        knowledge_hits, knowledge_no_answer = _knowledge_stats(ledger)
        answered = ai is not None and getattr(ai, "replies", None) is not None
        if _answer_modes():
            # Only the hits the reply showed (referenced, or appended by
            # the composer); a turn MENU answered showed none.
            citations = tuple(freeze(c) for c in getattr(ai, "citations", ())) \
                if answered else ()
        else:
            citations = _knowledge_citations(ledger)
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
            citations=citations,
            answer_mode=getattr(ai, "answer_mode", None) if answered else None,
        )
        return Plan(parts=parts, turn=record, conversation=conversation,
                    tenant_id=self.tenant_id, user_id=self.user_id, to_phone=self.to_phone,
                    effects=effects if effects is not None and not effects.empty else None,
                    history=self._history(ai, parts))

    def _history(self, ai, parts: tuple[PlannedPart, ...]) -> HistoryUpdate | None:
        """The AI text history to cache after the plan commits (never
        before: WA-QA-16). Only for a turn that replies, for its user."""
        messages = getattr(ai, "history", None)
        if not messages or not parts or self.user_id is None:
            return None
        # The cache is text-only; anything else read back from it (written
        # by an older version, or corrupt) is dropped rather than re-saved.
        clean = tuple(
            freeze({"role": m["role"], "content": m["content"]}) for m in messages
            if isinstance(m, Mapping) and m.get("role") in HISTORY_ROLES
            and isinstance(m.get("content"), str)
        )
        return HistoryUpdate(user_id=self.user_id, messages=clean) if clean else None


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


def _answer_modes() -> bool:
    from app.services.wa_bot.composer import answer_modes_enabled

    return answer_modes_enabled()


def _knowledge_citations(ledger: TurnLedger | None) -> tuple:
    """Every hit ``knowledge_search`` returned this turn, deduplicated:
    the turn's citations with ``WA_ANSWER_MODES`` off (with it on, the
    composer reports the hits the reply used)."""
    if ledger is None:
        return ()
    from app.services.wa_bot._frozen import freeze
    from app.services.wa_bot.capabilities.knowledge import NAME, KnowledgeSearchOutput

    seen: set[tuple[str, str]] = set()
    out = []
    for outcome in ledger.outcomes:
        if outcome.capability == NAME and isinstance(outcome.result, KnowledgeSearchOutput):
            for record in outcome.result.citations():
                key = (record["version_id"], record["section_id"])
                if key not in seen:
                    seen.add(key)
                    out.append(freeze(record))
    return tuple(out)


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
    # The row, read only while this claim holds it (one statement).
    record = (await session.execute(
        select(WhatsAppInboundMessage).where(_fence(claim))
        .execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if record is None:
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
        return await _link_turn(session, turn, from_phone, text, created,
                                no_reply_reason=no_reply_reason)

    if no_reply_reason is not None:
        if no_reply_reason == "STALE":
            turn.route = "stale"
        return turn.plan(TurnOutcome.NO_REPLY, reason=no_reply_reason,
                         effects=await _late_opt_in(session, from_phone, text))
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


async def _late_opt_in(session: AsyncSession, from_phone: str, text: str) -> TurnEffects | None:
    """STOP / START too old to answer still take effect (design §14.5):
    the change, for every account on the number, with no reply."""
    from app.services import whatsapp_identity as wa_identity
    from app.services.whatsapp_bot import _is_start, _is_stop

    body = (text or "").strip()
    if not body or not (_is_stop(body) or _is_start(body)):
        return None
    users = await wa_identity.find_users_by_whatsapp_phone(session, from_phone)
    if not users:
        return None
    change = guards.opt_in_change(users[0], users, opted_in=_is_start(body))
    logger.info("Late %s from %s: applied with the plan, no reply",
                "START" if change.opted_in else "STOP", mask_phone(from_phone))
    return TurnEffects(opt_in=change)


async def _link_turn(session: AsyncSession, turn: _Turn,
                     from_phone: str, text: str, received_at: datetime, *,
                     no_reply_reason: str | None) -> Plan:
    """LINK CLASSUP. The turn only reads: it checks what the code would
    link (``preview_redeem``) and plans that reply. Redaction, redemption
    and the match are plan effects, written by the fenced plan commit in
    one transaction with the reply (a lost claim changes nothing; an
    outcome that changed before the commit re-runs the turn). A message
    whose code is already redacted (a re-run after the stale-backlog
    redaction, or a re-queued DEAD message) never redeems: it answers from
    the verification already on record, and never reaches MENU / AI."""
    from app.services import whatsapp_verification as wa_verify

    code = wa_verify.parse_link_message(text)
    if no_reply_reason is not None:
        # Too old to answer, but the code never stays stored.
        return turn.plan(TurnOutcome.NO_REPLY, reason=no_reply_reason,
                         effects=TurnEffects(redact_link_code=code is not None))

    effects = None
    if code is not None:
        linked = await wa_verify.preview_redeem(session, from_phone, code)
        effects = TurnEffects(
            link=LinkRedemption(code=code, expected_user_id=linked.id if linked else None),
            redact_link_code=True,
        )
    else:
        linked = await steps.linked_by_message(session, from_phone, received_at)
        logger.info("v2 turn: LINK re-run for %s answered from the stored outcome",
                    mask_phone(from_phone))
    if linked is not None:
        reply_text = wa_verify.LINK_OK_TEXT
    elif code is not None:
        reply_text = await wa_verify.link_fail_text(session, from_phone)
    else:
        reply_text = wa_verify.LINK_FAIL_TEXT
    if linked is not None:
        turn.tenant_id, turn.user_id = linked.tenant_id, linked.id
    return turn.plan(TurnOutcome.REPLIED_FLOW, TextReply(body=reply_text), effects=effects)


async def _bot_turn(session: AsyncSession, turn: _Turn, *, user: User, tenant: Tenant | None,
                    match: steps.SenderMatch, text: str, interactive_id: str | None,
                    media: dict | None, window: WindowState, llm, now: datetime) -> Plan:
    from app.services import whatsapp_contact_flow as contact_flow
    from app.services.parent_dashboard_service import load_children
    from app.services.whatsapp_bot import BotMode

    # Live links, read once: the conversation's linked children and the
    # context's child handles come from the same rows.
    child_rows = await load_children(session, user.id, user.tenant_id, live_only=True)
    state = await conv_state.load(session, user.tenant_id, user.id, now=now,
                                  linked_student_ids=[r.id for r in child_rows],
                                  user=user, tenant=tenant)
    # Durable conversation state (design §11): Postgres, not Redis. The
    # contact flow reads and writes it through the draft for this turn.
    draft = ConversationDraft(state)
    with contact_flow.use_session_store(draft.flow_store()):
        gate = await guards.run_gates(session, tenant, user, turn.to_phone, text, interactive_id,
                                      media, match.users, before_effect=_effect_guard(turn.claim),
                                      idempotency_key=str(turn.claim.inbound_id),
                                      defer_effects=True)
        turn.mode = gate.mode.value
        if not gate.passed:
            turn.route = gate.gate[:16]
            effects = TurnEffects(opt_in=gate.opt_in) if gate.opt_in is not None else None
            reply = gate.reply
            if gate.mode is BotMode.OFF and not match.keyword:
                reply = None
            if reply is None:
                return turn.plan(TurnOutcome.NO_REPLY, reason=f"GATE_{gate.gate.upper()}"[:40],
                                 conversation=draft.to_update(), effects=effects)
            return turn.plan(TurnOutcome.REPLIED_FLOW, reply, conversation=draft.to_update(),
                             effects=effects)

        # Snapshot what the engines need before any capability runs (a
        # capability failure rolls the read session back, expiring ORM rows).
        from app.services.wa_bot.composer import contact_available

        first_name, last_name = user.first_name, user.last_name
        tenant_name = tenant.name if tenant else "your school"
        contact = contact_available(tenant)
        claim = turn.claim
        ctx = await build_context(session, claim=claim, user=user, tenant=tenant,
                                  mode=gate.mode, plan_features=gate.plan_features,
                                  window=window, conversation=state, child_rows=child_rows,
                                  school=match.school)
        ledger = TurnLedger()
        deadline = turn.started + timing.TURN_DEADLINE_S
        try:
            return await _engine_turn(session, turn, ctx, ledger, state=state, draft=draft,
                                      first_name=first_name, last_name=last_name,
                                      tenant_name=tenant_name, contact=contact,
                                      text=gate.text or "", interactive_id=interactive_id,
                                      media=media, llm=llm, deadline=deadline, now=now)
        finally:
            await flush_audit(ledger, ctx.tenant_id)


def _clarify_answer(state: ConversationState, ctx: TurnContext,
                    interactive_id: str | None) -> str | None:
    """A ``clarify:child:<handle>`` answer names the handle shown when the
    question was asked. Map it through the pending CHILD_CHOICE to this
    turn's handle for the same child (links may have changed since);
    a child no longer linked becomes an unknown handle (→ menu)."""
    from app.services.wa_bot.composer import CLARIFY_PREFIX

    key = (interactive_id or "").strip()
    prefix = f"{CLARIFY_PREFIX}child:"
    if not key.startswith(prefix):
        return interactive_id
    known, handle = state.resolve_clarify_child(key[len(prefix):], ctx.children)
    if not known:
        return interactive_id
    return f"{prefix}{handle or '-'}"


def _settle_conversation(draft: ConversationDraft, state: ConversationState, ctx: TurnContext,
                         route, ledger: TurnLedger, ai=None, *,
                         now: datetime) -> ConversationUpdate | None:
    """The conversation after a routed turn (design §11–12):

    - a clarification is answered (consumed) by the next routed turn, a
      retry shortcut by its use; a pending state whose child is no longer
      linked is dropped;
    - a clarification the AI asked becomes the new pending state;
    - the active child is the one the parent picked (clarification
      answer), else the only child this turn's capabilities were about,
      else unchanged."""
    from app.services.wa_bot import router

    if state.pending is not None and (
        state.pending_kind in conv_state.CLARIFY_KINDS
        or route.name == router.ROUTE_RETRY
        or ctx.pending is None
    ):
        draft.clear_pending()
    if ai is not None and ai.kind == "clarification" and ai.clarification_kind:
        pending, expires = conv_state.clarification_pending(
            ai.clarification_kind, options=ai.clarification_options, children=ctx.children,
            request_ref=ctx.inbound_id, now=now)
        draft.set_pending(pending, expires)
    picked = route.active_child
    if picked is None:
        touched = {o.child for o in ledger.outcomes if o.ok and o.child}
        if len(touched) == 1:
            picked = touched.pop()
    if picked is not None:
        child = ctx.child(picked)
        if child is not None:
            draft.set_active_child(child.student_id)
    return draft.to_update()


async def _engine_turn(session: AsyncSession, turn: _Turn, ctx: TurnContext, ledger: TurnLedger,
                       *, state: ConversationState, draft: ConversationDraft,
                       first_name: str, last_name: str, tenant_name: str, contact: bool,
                       text: str, interactive_id: str | None, media: dict | None, llm,
                       deadline: float, now: datetime) -> Plan:
    from app.services.ai_config import get_config as get_ai_config
    from app.services.wa_bot import router
    from app.services.wa_bot.engines.ai import AIEngine, AISender
    from app.services.wa_bot.engines.flows import retry_delivery
    from app.services.wa_bot.engines.menu import MenuEngine, MenuSender
    from app.services.whatsapp_bot import BotMode

    from app.services.wa_bot.llm import effective_config

    ai_cfg = effective_config(await get_ai_config(session)) if ctx.mode is BotMode.AI else None
    ai_ready = bool(ai_cfg and ai_cfg.configured)
    r = router.route(ctx, text=text, interactive_id=_clarify_answer(state, ctx, interactive_id),
                     media=media, ai_ready=ai_ready, now=now)
    turn.route = r.name
    # The child the conversation was about, from the durable state (not
    # this turn's pick, which the routed text already names).
    hint = None if r.active_child else state.active_handle(ctx.children)
    if r.active_child:
        ctx = ctx.with_active_child(r.active_child)
    menu = MenuEngine(ctx, MenuSender(first_name=first_name, contact_available=contact,
                                      school=ctx.school_session(), tenant_name=tenant_name),
                      session, ledger, deadline=deadline)

    def done(outcome: TurnOutcome, reply: MenuResponse | None, *, reason: str | None = None,
             ai=None) -> Plan:
        update_ = _settle_conversation(draft, state, ctx, r, ledger, ai, now=now)
        return turn.plan(outcome, reply, ledger=ledger, ai=ai, reason=reason,
                         conversation=update_)

    from app.services import whatsapp_school_switch as school_switch

    if (not ctx.multi_school and r.name in (router.ROUTE_AI, router.ROUTE_MENU)
            and not r.interactive_id and school_switch.is_explicit_request(r.text)):
        # One school on this number: say so instead of letting the AI
        # guess what "switch school" means.
        turn.route = "switch_school"
        return done(TurnOutcome.REPLIED_FLOW,
                    school_switch.single_school_reply(tenant_name, ctx.locale))

    if r.engine == "flow":
        reply = await retry_delivery(ctx, session, ledger, r.request_ref, deadline=deadline)
        if reply is None:
            return done(TurnOutcome.REPLIED_MENU, menu.main_menu(), reason="RETRY_UNAVAILABLE")
        return done(TurnOutcome.REPLIED_FLOW, reply)

    if r.engine == "menu":
        return done(TurnOutcome.REPLIED_MENU, await menu.handle(r.interactive_id))

    # The AI run spends quota and model budget: only while the claim holds.
    await _effect_guard(turn.claim)()
    engine = AIEngine(ctx, AISender(first_name=first_name, last_name=last_name,
                                    tenant_name=tenant_name, contact_available=contact),
                      session, ledger, cfg=ai_cfg, llm=llm, deadline=deadline,
                      active_child_hint=hint)
    result = await engine.run(r.text)
    if result.switch_to is not None:
        # switch_school: remember the school for this number (the same
        # store a picker tap writes); the next message is served by it.
        from app.services import whatsapp_identity as wa_identity

        await wa_identity.remember_choice(turn.to_phone, result.switch_to.user_id)
        logger.info("v2 turn: AI switched school for %s", mask_phone(turn.to_phone))
    if result.replies is not None:
        reply = MultiReply(parts=list(result.replies))
        outcome = TurnOutcome.FALLBACK_MENU if result.kind == "fallback" else TurnOutcome.REPLIED_AI
        return done(outcome, reply, ai=result, reason=result.reason)
    if result.reason in ("AI_TIMEOUT",) or (result.reason or "").startswith("LLM_"):
        # A cancelled call may have left the read session mid-statement.
        await session.rollback()
    return done(TurnOutcome.FALLBACK_MENU, await menu.handle(None), ai=result,
                reason=result.reason)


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
            if await steps.sender_in_contact_flow(session, row.from_phone):
                return False
            # The v2 flow state is durable (whatsapp_conversations.flow).
            from app.services import whatsapp_identity as wa_identity

            users = await wa_identity.find_users_by_whatsapp_phone(session, row.from_phone)
            return not await conv_state.any_active_flow(session, [u.id for u in users])
