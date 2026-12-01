"""Public unsubscribe endpoint for the ``List-Unsubscribe`` header.

Gmail / Yahoo send a POST (``List-Unsubscribe-Post`` one-click) and
some clients open the URL in a browser (GET). Both need to work
without login, which is why this router sits above AuthMiddleware's
exempt list (see ``app/middleware/auth.py``).

Authorisation is the signed query string ``?u=<user_id>&sig=<hmac>``
built by ``app.utils.security.build_unsubscribe_url``. A link only ever
acts on the one user it was issued for, and the page never says
whether an email address is registered. Old unsigned
``?email=`` links (and any bad signature) get a neutral "link expired,
sign in to change your preferences" page and change nothing.
"""

from __future__ import annotations

import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.user import User
from app.templates_config import templates
from app.utils.security import verify_unsubscribe_token

logger = logging.getLogger(__name__)

router = APIRouter()


def _parse_signed_user(u: str | None, sig: str | None) -> uuid.UUID | None:
    """The user id from a correctly signed link, or None."""
    if not u or not sig:
        return None
    try:
        user_id = uuid.UUID(str(u))
    except (ValueError, TypeError):
        return None
    if not verify_unsubscribe_token(user_id, sig):
        return None
    return user_id


async def _opt_out_user(db: AsyncSession, user_id: uuid.UUID) -> None:
    """Turn off bulk email + WhatsApp for exactly this user."""
    from app.utils.rls import account_scope, rls_bypass

    with rls_bypass("unsubscribe: signed link (load user)"):
        user = await db.get(User, user_id)
    if user is None or user.deleted_at is not None:
        return
    user.email_opted_in = False
    # Flip WhatsApp off too — a parent clicking "unsubscribe" in an
    # email almost always means "stop all bulk nudges" rather than
    # "just stop email". They can re-opt-in from Profile.
    user.whatsapp_opted_in = False
    with account_scope(user.tenant_id, "unsubscribe: super admin account"):
        await db.commit()
    logger.info("Opt-out via List-Unsubscribe applied to user %s", user_id)


@router.get("/unsubscribe", response_class=HTMLResponse)
async def unsubscribe_get(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    u: Annotated[str | None, Query(description="user id")] = None,
    sig: Annotated[str | None, Query(description="HMAC signature")] = None,
) -> HTMLResponse:
    """Confirmation page for a human clicking the unsubscribe URL."""
    user_id = _parse_signed_user(u, sig)
    if user_id is not None:
        await _opt_out_user(db, user_id)
    return templates.TemplateResponse(
        "unsubscribe.html",
        {"request": request, "changed": user_id is not None},
    )


@router.post("/unsubscribe")
async def unsubscribe_post(
    db: Annotated[AsyncSession, Depends(get_db)],
    u: Annotated[str | None, Query(description="user id")] = None,
    sig: Annotated[str | None, Query(description="HMAC signature")] = None,
    list_unsubscribe: Annotated[str | None, Form(alias="List-Unsubscribe")] = None,
):
    """One-click POST handler for Gmail / Yahoo.

    Gmail sends ``List-Unsubscribe=One-Click`` as a form body; we
    ignore the value (its presence is what matters) and act on the
    signed query string. Must return 200 OK for Gmail to show the
    "you've been unsubscribed" banner; a bad or missing signature is
    a 403 and changes nothing.
    """
    user_id = _parse_signed_user(u, sig)
    if user_id is None:
        return JSONResponse(status_code=403, content={"status": "error"})
    await _opt_out_user(db, user_id)
    return {"status": "ok"}
