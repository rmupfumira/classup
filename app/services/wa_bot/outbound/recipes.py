"""Render media parts from their recipes at send time (design §15.3).

A document/image part carries a **recipe** (internal ids, never
LLM-supplied), not bytes: PDFs are not stored in Postgres, and a retry
re-renders current data. Rendering reuses the bot tools
(``whatsapp_bot_tools``), so the parent gets the same PDF as the menu or AI
bot would send, and **re-authorises** the parent → child link at send time:
a child unlinked after planning means the part is cancelled, not sent.

Everything here runs as the recipe's school (``without_bypass`` +
``tenant_scope``), so row-level security applies even though the
dispatcher itself works platform-wide.

Errors are ``CapabilityError``:

- ``NOT_ALLOWED``  the parent may not see this child or record → part CANCELLED;
- ``NOT_FOUND``    the record no longer exists for the parent → part FAILED;
- ``INTERNAL``     rendering failed → retried once, then FAILED.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import ForbiddenException, TenantContextError
from app.models import BillingInvoice, DailyReport, FileEntity, Student, User
from app.models.photo_share import PhotoShare, PhotoShareFile
from app.services.wa_bot.errors import CapabilityError, ErrorCode
from app.services.wa_bot.plan import PartKind, validate_recipe
from app.utils.rls import tenant_scope, without_bypass

logger = logging.getLogger(__name__)

PHOTO_MIMES = frozenset({"image/jpeg", "image/png"})


@dataclass(frozen=True)
class RenderedMedia:
    kind: str            # PartKind.DOCUMENT / PartKind.IMAGE value
    file_bytes: bytes
    mime_type: str
    filename: str
    caption: str | None


@dataclass(frozen=True)
class RecipeRef:
    """A validated recipe's ids."""

    name: str
    student_id: uuid.UUID
    parent_id: uuid.UUID
    tenant_id: uuid.UUID
    record_id: uuid.UUID          # invoice / report / file entity
    caption: str | None = None

    @property
    def part_kind(self) -> str:
        return PartKind.IMAGE.value if self.name == "photo" else PartKind.DOCUMENT.value


_RECORD_KEY = {"invoice_pdf": "invoice_id", "report_pdf": "report_id", "photo": "file_entity_id",
               "receipt_pdf": "payment_id"}


def strip_private(payload: Mapping[str, Any]) -> dict[str, Any]:
    """The recipe without the dispatcher's own keys (``_gate``, ``_rendered``)."""
    return {k: v for k, v in payload.items() if not str(k).startswith("_")}


def parse(recipe: Mapping[str, Any]) -> RecipeRef:
    """Validate the shape and parse the ids. Raises ``CapabilityError``
    (``INVALID_INPUT``) for a malformed recipe."""
    clean = strip_private(recipe)
    try:
        name = validate_recipe(clean)
    except ValueError as exc:
        raise CapabilityError(ErrorCode.INVALID_INPUT, "malformed recipe") from exc
    return RecipeRef(
        name=name,
        student_id=uuid.UUID(str(clean["student_id"])),
        parent_id=uuid.UUID(str(clean["parent_id"])),
        tenant_id=uuid.UUID(str(clean["tenant_id"])),
        record_id=uuid.UUID(str(clean[_RECORD_KEY[name]])),
        caption=clean.get("caption"),
    )


def check_recipient(
    ref: RecipeRef, *, user_id: uuid.UUID | None, tenant_id: uuid.UUID | None,
) -> None:
    """The recipe's parent and school must be the part's recipient and
    school. Raises ``CapabilityError`` (``NOT_ALLOWED``) otherwise, so a
    recipe for one family can never be sent to another family's number."""
    if user_id is None or ref.parent_id != user_id:
        raise CapabilityError(ErrorCode.NOT_ALLOWED, "recipe parent is not the recipient")
    if tenant_id is None or ref.tenant_id != tenant_id:
        raise CapabilityError(ErrorCode.NOT_ALLOWED, "recipe school is not the part's school")


async def _check_parent(session: AsyncSession, ref: RecipeRef) -> None:
    from app.services.whatsapp_bot_tools import _verify_parent_owns_child

    parent = await session.get(User, ref.parent_id, populate_existing=True)
    if (
        parent is None
        or parent.tenant_id != ref.tenant_id
        or not parent.is_active
        or parent.deleted_at is not None
        or str(parent.role or "").upper() != "PARENT"
    ):
        raise CapabilityError(ErrorCode.NOT_ALLOWED, "recipient is not an active parent here")
    try:
        await _verify_parent_owns_child(session, ref.parent_id, ref.student_id, ref.tenant_id)
    except ForbiddenException as exc:
        raise CapabilityError(ErrorCode.NOT_ALLOWED, "child not linked to parent") from exc


async def authorize(recipe: Mapping[str, Any], session: AsyncSession) -> RecipeRef:
    """Re-authorise the recipe for its parent, as its school (also used
    when a previously uploaded media id is reused, so a reused upload is
    never sent to a parent who lost access)."""
    ref = parse(recipe)
    with without_bypass(), tenant_scope(ref.tenant_id):
        await _check_parent(session, ref)
        await _load_record(session, ref)
    return ref


async def render(recipe: Mapping[str, Any], session: AsyncSession) -> RenderedMedia:
    """Authorise and render the recipe to bytes."""
    ref = parse(recipe)
    with without_bypass(), tenant_scope(ref.tenant_id):
        await _check_parent(session, ref)
        record = await _load_record(session, ref)
        try:
            if ref.name == "invoice_pdf":
                return await _render_invoice(session, ref, record)
            if ref.name == "report_pdf":
                return await _render_report(session, ref, record)
            if ref.name == "receipt_pdf":
                return await _render_receipt(session, ref, record)
            return await _render_photo(ref, record)
        except CapabilityError:
            raise
        except (ForbiddenException, TenantContextError) as exc:
            raise CapabilityError(ErrorCode.NOT_ALLOWED, type(exc).__name__) from exc
        except Exception as exc:
            logger.exception("wa-out: rendering a %s recipe failed", ref.name)
            raise CapabilityError(ErrorCode.INTERNAL, f"render {ref.name}") from exc


async def _load_record(session: AsyncSession, ref: RecipeRef) -> Any:
    if ref.name == "invoice_pdf":
        record = (await session.execute(
            select(BillingInvoice).where(
                BillingInvoice.id == ref.record_id,
                BillingInvoice.tenant_id == ref.tenant_id,
                BillingInvoice.student_id == ref.student_id,
                BillingInvoice.deleted_at.is_(None),
                # Same rule as the bot tools: a parent never sees a draft.
                BillingInvoice.status.not_in(("DRAFT", "CANCELLED")),
            )
        )).scalar_one_or_none()
    elif ref.name == "receipt_pdf":
        record = await _load_receipt(session, ref)
    elif ref.name == "report_pdf":
        record = (await session.execute(
            select(DailyReport).where(
                DailyReport.id == ref.record_id,
                DailyReport.tenant_id == ref.tenant_id,
                DailyReport.student_id == ref.student_id,
                DailyReport.deleted_at.is_(None),
                DailyReport.status == "FINALIZED",
            )
        )).scalar_one_or_none()
    else:
        from app.utils.access_scope import child_was_in_class

        record = (await session.execute(
            select(FileEntity)
            .join(PhotoShareFile, PhotoShareFile.file_entity_id == FileEntity.id)
            .join(PhotoShare, PhotoShare.id == PhotoShareFile.photo_share_id)
            .where(
                FileEntity.id == ref.record_id,
                FileEntity.tenant_id == ref.tenant_id,
                FileEntity.deleted_at.is_(None),
                FileEntity.content_type.in_(PHOTO_MIMES),
                PhotoShare.tenant_id == ref.tenant_id,
                PhotoShare.deleted_at.is_(None),
                # Shared with a class while one of the parent's children
                # was in it (the bot tools' and web gallery's rule).
                child_was_in_class(ref.parent_id, PhotoShare.class_id, PhotoShare.created_at),
            )
            .limit(1)
        )).scalar_one_or_none()
    if record is None:
        raise CapabilityError(ErrorCode.NOT_FOUND, f"{ref.name} record")
    return record


async def _render_invoice(session: AsyncSession, ref: RecipeRef, invoice: BillingInvoice) -> RenderedMedia:
    from app.services.whatsapp_bot_tools import get_child_invoice_pdf

    doc = await get_child_invoice_pdf(
        session, ref.parent_id, ref.student_id, invoice_number=invoice.invoice_number,
    )
    if doc is None:
        # The invoice exists (checked above), so the tool's renderer failed.
        raise CapabilityError(ErrorCode.INTERNAL, "invoice PDF render")
    return RenderedMedia(PartKind.DOCUMENT.value, doc.file_bytes, doc.mime_type,
                         doc.filename, doc.caption)


async def _load_receipt(session: AsyncSession, ref: RecipeRef) -> Any:
    """The payment, re-checked at send time with the parent's viewer
    rules (``parent_fee_answers.load_receipt_payment``): a payment reversed
    or removed since planning is never sent (NOT_FOUND → part FAILED)."""
    from app.services import parent_fee_answers as answers
    from app.services.wa_bot.capabilities.runtime import parent_context
    from types import SimpleNamespace

    ctx = SimpleNamespace(tenant_id=ref.tenant_id, user_id=ref.parent_id, role="PARENT")
    try:
        with parent_context(ctx):
            return await answers.load_receipt_payment(session, ref.student_id, ref.record_id)
    except answers.ReceiptUnavailable:
        return None


async def _render_receipt(session: AsyncSession, ref: RecipeRef, record: Any) -> RenderedMedia:
    from app.services import parent_fee_answers as answers
    from app.services.wa_bot.capabilities.runtime import parent_context
    from types import SimpleNamespace

    ctx = SimpleNamespace(tenant_id=ref.tenant_id, user_id=ref.parent_id, role="PARENT")
    try:
        with parent_context(ctx):
            doc = await answers.receipt_pdf(session, ref.student_id, ref.record_id)
    except answers.ReceiptUnavailable as exc:
        raise CapabilityError(ErrorCode.NOT_FOUND, "receipt payment") from exc
    return RenderedMedia(PartKind.DOCUMENT.value, doc.file_bytes, "application/pdf",
                         doc.filename, doc.caption)


async def _render_report(session: AsyncSession, ref: RecipeRef, report: DailyReport) -> RenderedMedia:
    """The planned report (not "the latest", which may have changed since
    planning), with the bot tool's filename and caption format."""
    from app.services.report_pdf import render_report_pdf

    pdf_bytes = await render_report_pdf(session, report)
    child = await session.get(Student, ref.student_id)
    child_name = f"{child.first_name} {child.last_name}".strip() if child else "your child"
    date_str = report.report_date.strftime("%d %b %Y")
    return RenderedMedia(
        PartKind.DOCUMENT.value,
        pdf_bytes,
        "application/pdf",
        f"Report_{child_name.replace(' ', '_')}_{report.report_date.isoformat()}.pdf",
        f"{child_name}'s report — {date_str}",
    )


async def _render_photo(ref: RecipeRef, fe: FileEntity) -> RenderedMedia:
    from app.services.file_service import get_file_service

    data = await get_file_service().read_bytes(fe)
    return RenderedMedia(PartKind.IMAGE.value, data, fe.content_type, "image",
                         (ref.caption or "")[:200] or None)
