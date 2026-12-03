"""Deterministic pre-router (design §7.1). No LLM call, no classifier.

The first match handles the message:

1. Meta system events           ┐
2. LINK code                    │ handled by the pipeline's inbound steps
3. STOP / START                 │ and the shared gate chain (wa_bot.guards)
4. School picker tap            │ before the router runs
5. ``cancel`` inside a flow     │
7. Contact-flow step            ┘
6. Answer to a pending clarification (``clarify:`` button) → ``clarify``
8. Failed-delivery retry shortcut (pending RETRY_DELIVERY) → ``retry``
9. Menu interactive id → MENU (even in AI mode, as today)  → ``menu``
10. Media outside a flow → the mode's engine with a placeholder → ``media``
11. Free text → AI (AI mode, configured) or MENU          → ``ai`` / ``menu``
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Final

from app.services.wa_bot.composer import CLARIFY_PREFIX
from app.services.wa_bot.context import PendingKind, TurnContext

ROUTE_CLARIFY: Final = "clarify"
ROUTE_RETRY: Final = "retry"
ROUTE_MENU: Final = "menu"
ROUTE_MEDIA: Final = "media"
ROUTE_AI: Final = "ai"


@dataclass(frozen=True, slots=True)
class Route:
    name: str
    engine: str                       # "ai" | "menu" | "flow"
    interactive_id: str | None
    text: str
    active_child: str | None = None   # a clarification answer picks a child
    request_ref: str | None = None    # retry: what to deliver again


def _normal(text: str) -> str:
    from app.services.whatsapp_bot import _normalise_keyword

    return _normalise_keyword(text)


def route(ctx: TurnContext, *, text: str | None, interactive_id: str | None,
          media: dict | None, ai_ready: bool, now: datetime) -> Route:
    """Decide which engine answers. ``ai_ready``: AI mode with the
    Anthropic key configured."""
    text = text or ""
    key = (interactive_id or "").strip()
    ai_engine = "ai" if ai_ready else "menu"

    if key.startswith(CLARIFY_PREFIX):
        rest = key[len(CLARIFY_PREFIX):]
        kind, _, value = rest.partition(":")
        if kind == "child":
            child = ctx.child(value)
            if child is None:
                return Route(ROUTE_MENU, "menu", None, text)
            return Route(ROUTE_CLARIFY, ai_engine,
                         None if ai_ready else "menu:main",
                         f"[I mean {child.first_name}.]", active_child=child.handle)
        if kind == "inv" and value:
            return Route(ROUTE_CLARIFY, ai_engine, None if ai_ready else "menu:main",
                         f"[I mean invoice {value[:50]}.]")
        return Route(ROUTE_MENU, "menu", None, text)

    pending = ctx.pending
    if (
        pending is not None
        and pending.kind is PendingKind.RETRY_DELIVERY
        and not pending.is_expired(now)
        and not key
        and _normal(text) in pending.options
        and pending.request_ref
    ):
        return Route(ROUTE_RETRY, "flow", None, text, request_ref=pending.request_ref)

    if key:
        return Route(ROUTE_MENU, "menu", key, text)
    if media and text.startswith("[") and text.endswith(" message]"):
        return Route(ROUTE_MEDIA, ai_engine, None, text)
    return Route(ROUTE_AI if ai_ready else ROUTE_MENU, ai_engine, None, text)
