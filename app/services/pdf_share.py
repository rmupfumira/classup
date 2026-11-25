"""Shared plumbing for the authorised PDF routes (download + share).

Every PDF route (invoice, report card, statement, payment receipt,
attendance summary) uses the same three pieces:

* ``safe_pdf_filename`` — one sanitiser so a filename can never carry a
  path character, a quote or a non-ASCII byte into Content-Disposition
  (and from there into the File a parent shares to WhatsApp).
* ``pdf_intent`` — the ``?intent=download|share`` flag the front-end
  helpers (``ClassUp.downloadPdf`` / ``ClassUp.sharePdf``) send.
* ``audit_pdf`` — one audit row per generated PDF (actor, document type
  and id, tenant, intent). Non-blocking: it runs in a SAVEPOINT and any
  failure is logged and swallowed, so a logging problem can never break
  the download itself.

There are no public or tokenised links here: the PDF bytes only ever go
to the signed-in, authorised viewer, who then shares the *file*.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from typing import Any

from fastapi import Request
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.utils.tenant_context import (
    get_current_user_id_or_none,
    get_current_user_role,
    get_tenant_id_or_none,
)

logger = logging.getLogger(__name__)

PDF_INTENTS = ("download", "share")
_MAX_STEM = 120


def safe_pdf_filename(*parts: Any, default: str = "document") -> str:
    """``Rudo-Masuku-Report-Card-Term-2-2026.pdf`` from loose parts.

    Each part is folded to ASCII, every run of anything that is not a
    letter or digit becomes a single hyphen, and empty parts are
    dropped. The result therefore has no ``/``, ``\\``, ``..``, quotes,
    spaces or control characters.
    """
    words: list[str] = []
    for part in parts:
        if part is None:
            continue
        text = unicodedata.normalize("NFKD", str(part)).encode("ascii", "ignore").decode("ascii")
        text = re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-")
        if text:
            words.append(text)
    stem = "-".join(words)[:_MAX_STEM].strip("-") or default
    return f"{stem}.pdf"


def pdf_intent(request: Request) -> str:
    """``share`` or ``download`` (anything else / missing → download,
    since the route always answers with an attachment)."""
    raw = (request.query_params.get("intent") or "").strip().lower()
    return raw if raw in PDF_INTENTS else "download"


def pdf_response(pdf_bytes: bytes | bytearray, filename: str) -> Response:
    """The one response shape every PDF route returns."""
    body = bytes(pdf_bytes)
    return Response(
        content=body,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Length": str(len(body)),
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


def _client_ip(request: Request) -> str | None:
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()[:45]
    if request.client:
        return request.client.host[:45]
    return None


async def audit_pdf(
    db: AsyncSession,
    request: Request,
    *,
    document_type: str,
    document_id: Any,
    filename: str,
    student_id: Any = None,
    extra: dict | None = None,
) -> None:
    """Write ``pdf.download`` / ``pdf.share`` to the audit log. Never raises."""
    intent = pdf_intent(request)
    await _write(
        db, f"pdf.{intent}", document_type, document_id,
        {"intent": intent, "filename": filename, **_student(student_id), **(extra or {})},
        method=request.method,
        path=request.url.path,
        status_code=200,
        ip_address=_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )


async def audit_emailed_pdf(
    db: AsyncSession,
    *,
    document_type: str,
    document_id: Any,
    student_id: Any,
    recipient_ids: list,
    filename: str,
) -> None:
    """Write ``pdf.email`` for the people a PDF really went to. Never raises."""
    if recipient_ids:
        await _write(db, "pdf.email", document_type, document_id, {
            "filename": filename, **_student(student_id),
            "recipient_user_ids": [str(r) for r in recipient_ids],
        })


def _student(student_id: Any) -> dict:
    return {} if student_id is None else {"student_id": str(student_id)}


async def _write(
    db: AsyncSession, action: str, document_type: str, document_id: Any,
    details: dict, **request_info: Any,
) -> None:
    """One audit row, through the existing ``audit_service.log_event``
    (same mechanism as ``files.delete_others``) inside a SAVEPOINT: it
    commits with the request, and a failure undoes only itself."""
    try:
        from app.models import Tenant, User
        from app.services.audit_service import get_audit_service

        user_id = get_current_user_id_or_none()
        tenant_id = get_tenant_id_or_none()
        async with db.begin_nested():
            actor = await db.get(User, user_id) if user_id else None
            tenant = await db.get(Tenant, tenant_id) if tenant_id else None
            await get_audit_service().log_event(
                db,
                action=action,
                user_id=user_id,
                user_email=actor.email if actor else None,
                user_name=f"{actor.first_name} {actor.last_name}".strip() if actor else None,
                user_role=get_current_user_role(),
                tenant_id=tenant_id,
                tenant_name=tenant.name if tenant else None,
                resource_type=document_type,
                resource_id=str(document_id),
                details={
                    "document_type": document_type,
                    "document_id": str(document_id),
                    "tenant_id": str(tenant_id) if tenant_id else None,
                    **details,
                },
                **request_info,
            )
    except Exception:  # never let an audit failure break the PDF
        logger.warning(
            "PDF audit write failed (action=%s document_type=%s id=%s)",
            action, document_type, document_id, exc_info=True,
        )
