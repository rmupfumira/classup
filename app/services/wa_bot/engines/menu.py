"""MENU engine (v2): the deterministic menu, answering through the shared
capabilities and rendering the shared cards.

Same vocabulary and wording as ``whatsapp_menu_bot`` (it reuses that
module's menu / picker / help builders): ``menu:main``, ``menu:help``,
``menu:announcements``, ``menu:<flow>`` and ``pick:<flow>:<child_id>``
with flow ∈ {balance, attendance, reports, teacher}. Anything else goes
home to the main menu.

The picker still carries the child's id in the button (as before); it is
resolved against this turn's ``TurnContext.children`` (live links), never
trusted on its own.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.wa_bot import cards
from app.services.wa_bot.capabilities import catalogue
from app.services.wa_bot.capabilities.runtime import CapabilityOutcome, TurnLedger, execute
from app.services.wa_bot.context import ChildRef, TurnContext
from app.services.wa_bot.errors import ErrorCode
from app.services.whatsapp_menu_bot import (
    NO_CHILDREN_TEXT,
    MenuResponse,
    TextReply,
    child_picker_reply,
    help_reply,
    main_menu_reply,
)

logger = logging.getLogger(__name__)

CHILD_FLOWS: Final = {
    "balance": ("fee_balance", {}),
    "attendance": ("attendance_history", {"days": 7}),
    "reports": ("latest_report", {}),
    "teacher": ("class_teacher", {}),
}

_ERRORS: Final[dict[str, dict[str, str]]] = {
    "feature": {
        "en": "Your school doesn't offer this on WhatsApp. Reply *menu* to go back.",
        "af": "Jou skool bied dit nie op WhatsApp aan nie. Antwoord *menu* om terug te gaan.",
    },
    "temporary": {
        "en": ("Sorry, I couldn't fetch that right now. Please try again in a few minutes. "
               "Reply *menu* to go back."),
        "af": ("Jammer, ek kon dit nie nou kry nie. Probeer asseblief oor 'n paar minute weer. "
               "Antwoord *menu* om terug te gaan."),
    },
}


@dataclass(frozen=True, slots=True)
class MenuSender:
    """What the menu needs about the parent (raw names, as the legacy menu)."""

    first_name: str
    contact_available: bool


def error_reply(code: ErrorCode, locale: str) -> MenuResponse:
    key = "feature" if code is ErrorCode.FEATURE_DISABLED else "temporary"
    return TextReply(body=_ERRORS[key][cards.norm_locale(locale)])


class MenuEngine:
    def __init__(self, ctx: TurnContext, sender: MenuSender, session: AsyncSession,
                 ledger: TurnLedger, *, deadline: float | None = None) -> None:
        catalogue.load()
        self.ctx = ctx
        self.sender = sender
        self.session = session
        self.ledger = ledger
        self.deadline = deadline

    async def _run(self, name: str, request: dict, child: ChildRef | None) -> CapabilityOutcome:
        return await execute(name, request, context=self.ctx, child=child, session=self.session,
                             source="MENU", ledger=self.ledger, deadline=self.deadline)

    def main_menu(self) -> MenuResponse:
        return main_menu_reply(self.sender.first_name, self.sender.contact_available)

    async def handle(self, interactive_id: str | None) -> MenuResponse:
        key = (interactive_id or "").strip()
        if not key or key == "menu:main":
            return self.main_menu()
        if key == "menu:help":
            return help_reply()
        if key == "menu:announcements":
            out = await self._run("announcements", {"limit": 5}, None)
            return self._render(out)
        if key.startswith("menu:"):
            flow = key[len("menu:"):]
            if flow in CHILD_FLOWS:
                return await self.choose_child(flow)
        if key.startswith("pick:"):
            parts = key.split(":", 2)
            if len(parts) == 3:
                _, flow, raw = parts
                try:
                    student_id = uuid.UUID(raw)
                except ValueError:
                    return self.main_menu()
                child = self.ctx.child_by_student(student_id)
                if child is None:
                    # A stale button after being unlinked, or another
                    # family's id: home, without saying why.
                    logger.warning("MENU pick for a child not on this account (user %s)",
                                   self.ctx.user_id)
                    return self.main_menu()
                return await self.answer(flow, child)
        return self.main_menu()

    async def choose_child(self, flow: str) -> MenuResponse:
        if not self.ctx.children:
            return TextReply(body=NO_CHILDREN_TEXT)
        if len(self.ctx.children) == 1:
            return await self.answer(flow, self.ctx.children[0])
        out = await self._run("children", {}, None)
        if not out.ok:
            return error_reply(out.error, self.ctx.locale)
        return child_picker_reply(flow, [
            (f"pick:{flow}:{c.student_id}", c.first_name, c.class_name, c.teacher_name)
            for c in out.result.children
        ])

    async def answer(self, flow: str, child: ChildRef) -> MenuResponse:
        if flow not in CHILD_FLOWS:
            return self.main_menu()
        name, request = CHILD_FLOWS[flow]
        return self._render(await self._run(name, dict(request), child))

    def _render(self, out: CapabilityOutcome) -> MenuResponse:
        if out.ok and out.card_ref:
            return TextReply(body=self.ledger.cards[out.card_ref])
        if out.error is ErrorCode.NOT_ALLOWED:
            return self.main_menu()
        return error_reply(out.error or ErrorCode.INTERNAL, self.ctx.locale)
