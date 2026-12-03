"""Flow engine pieces that are not part of the shared gate chain.

LINK, STOP/START, the school picker and Contact the school already run
through the shared modules (``inbound_steps``, ``guards``,
``whatsapp_identity``, ``whatsapp_contact_flow``) for both pipelines.
What is new in v2 lives here:

- the failed-delivery retry shortcut (design §15.7): a correction says
  "Reply *invoice* to try again"; the pending state's ``request_ref`` is
  ``<deliverable capability>:<child handle or ->`` and the retry runs that
  capability again (re-authorised, fresh recipe).
"""

from __future__ import annotations

import logging
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.wa_bot import composer
from app.services.wa_bot.capabilities import catalogue, registry
from app.services.wa_bot.capabilities.registry import CapabilityKind
from app.services.wa_bot.capabilities.runtime import TurnLedger, execute
from app.services.wa_bot.context import TurnContext
from app.services.whatsapp_menu_bot import MenuResponse, MultiReply

logger = logging.getLogger(__name__)

NO_CHILD: Final = "-"


async def retry_delivery(ctx: TurnContext, session: AsyncSession, ledger: TurnLedger,
                         request_ref: str | None, *, deadline: float | None = None,
                         ) -> MenuResponse | None:
    """Re-run the DELIVERABLE named by ``request_ref``. None when the
    reference is unusable (unknown capability, child no longer linked) or
    the capability failed; the caller then shows the menu."""
    catalogue.load()
    name, _, handle = (request_ref or "").partition(":")
    try:
        spec = registry.get(name)
    except registry.UnknownCapabilityError:
        logger.warning("retry shortcut: unknown capability in pending state")
        return None
    if spec.kind is not CapabilityKind.DELIVERABLE:
        return None
    child = None
    if spec.child_scoped:
        child = ctx.child(handle) if handle and handle != NO_CHILD else None
        if child is None:
            return None
    out = await execute(name, {}, context=ctx, child=child, session=session, source="MENU",
                        ledger=ledger, deadline=deadline)
    if not out.ok or not out.deliverable_ids:
        return None
    comp = composer.compose({"deliverables": list(out.deliverable_ids)}, ctx, ledger,
                            contact=False)
    if not comp.ok:
        return None
    return MultiReply(parts=comp.replies)
