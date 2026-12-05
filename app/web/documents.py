"""Documents web routes for HTML pages."""

import logging
import re
import uuid

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import lazyload

from app.database import get_db
from app.exceptions import ClassUpException, NotFoundException
from app.models.school_class import SchoolClass
from app.models.user import Role, User
from app.services.auth_service import get_auth_service
from app.services.class_service import get_class_service
from app.services.document_service import get_document_service
from app.services.file_service import get_file_service
from app.services.pdf_share import audit_pdf, pdf_response, safe_pdf_filename
from app.templates_config import templates
from app.utils.permissions import PermissionChecker
from app.web.helpers import get_teacher_class_context
from app.utils.tenant_context import (
    get_current_language,
    get_current_user_id_or_none,
    get_tenant_id,
)
from app.web._parent_context import login_redirect, require_login

# %PDF- first, after at most a byte-order mark and whitespace.
_PDF_START = re.compile(rb"(?:\xef\xbb\xbf)?[\x00\t\n\x0c\r ]*%PDF-")

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/documents")


async def _get_current_user(db: AsyncSession) -> User | None:
    """Get the current user from the database."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return None
    auth_service = get_auth_service()
    try:
        return await auth_service.get_current_user(db, user_id)
    except Exception:
        return None


def _require_auth(request: Request):
    """Check authentication; redirect to login keeping ``?next=``."""
    return require_login(request)


@router.get("", response_class=HTMLResponse)
async def documents_list(
    request: Request,
    class_id: uuid.UUID | None = None,
    scope: str | None = None,
    page: int = Query(1, ge=1),
    db: AsyncSession = Depends(get_db),
):
    """Render the documents list page."""
    redirect = _require_auth(request)
    if redirect:
        return redirect

    user = await _get_current_user(db)
    if not user:
        return login_redirect(request)

    permissions = PermissionChecker(user.role)
    document_service = get_document_service()
    file_service = get_file_service()
    class_service = get_class_service()

    # Get classes for filter dropdown
    if user.role == Role.TEACHER.value:
        classes = await class_service.get_my_classes(db, light=True)
    elif user.role in (Role.SUPER_ADMIN.value, Role.SCHOOL_ADMIN.value):
        classes, _ = await class_service.get_classes(db, is_active=True, page_size=100, light=True)
    elif user.role == Role.PARENT.value:
        parent_class_ids = await document_service._get_parent_class_ids(db, user.id)
        if parent_class_ids:
            result = await db.execute(
                select(SchoolClass).options(lazyload("*")).where(  # id / name only
                    SchoolClass.id.in_(parent_class_ids),
                    SchoolClass.tenant_id == get_tenant_id(),
                    SchoolClass.deleted_at.is_(None),
                )
            )
            classes = list(result.scalars().all())
        else:
            classes = []
    else:
        classes = []

    # Get document shares
    shares, total = await document_service.get_document_shares(
        db,
        class_id=class_id,
        scope=scope,
        page=page,
        page_size=20,
    )

    total_pages = (total + 19) // 20

    # Build document items with presigned URLs
    documents = []
    for share in shares:
        # Build file URLs
        share_files = []
        for dsf in (share.files or []):
            fe = dsf.file_entity
            if not fe:
                continue
            share_files.append({
                "file_entity_id": str(fe.id),
                "original_name": fe.original_name,
                "content_type": fe.content_type,
                "file_size": fe.file_size,
                "view_url": file_service.generate_presigned_url(fe, expires_in=3600, inline=True),
                "download_url": file_service.generate_presigned_url(fe, expires_in=3600),
                "is_pdf": fe.content_type == "application/pdf" if fe.content_type else False,
            })

        documents.append({
            "id": str(share.id),
            "scope": share.scope,
            "title": share.title,
            "description": share.description,
            "class_name": share.class_name,
            "sharer_name": share.sharer_name,
            "file_count": share.file_count,
            "files": share_files,
            "primary_file": share_files[0] if share_files else None,
            "tagged_student_names": share.tagged_student_names,
            "created_at": share.created_at,
            "shared_by": str(share.shared_by),
        })

    context = {
        "request": request,
        "user": user,
        "documents": documents,
        "classes": classes,
        "current_class_id": class_id,
        "current_scope": scope,
        "page": page,
        "total_pages": total_pages,
        "total": total,
        "current_language": get_current_language(),
        "permissions": permissions,
    }
    if user.role == Role.TEACHER.value:
        context.update(await get_teacher_class_context(request, db))
    if user.role == Role.PARENT.value:
        from app.web._parent_context import get_parent_child_context
        _pctx = await get_parent_child_context(request, db)
        _by_class: dict[str, list[str]] = {}
        for _c in _pctx.get("parent_children", []):
            if _c.class_id:
                _by_class.setdefault(str(_c.class_id), []).append(_c.first_name)
        context["class_child_names"] = _by_class
        # Canonical child order (D8): classes follow the children's order.
        _order = {cid: i for i, cid in enumerate(_by_class.keys())}
        context["classes"] = sorted(
            context.get("classes") or [],
            key=lambda c: (_order.get(str(c.id), len(_order)), c.name or ""),
        )
    return templates.TemplateResponse("documents/list.html", context)


@router.get("/files/{file_id}/pdf")
async def document_file_pdf(
    request: Request,
    file_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """An uploaded PDF, served from here so it can be shared as a file.

    Access is the existing ``file_service.get_file`` check. Same-origin on
    purpose: the storage link is neither shareable nor fetchable by a page.
    """
    redirect = _require_auth(request)
    if redirect:
        return redirect
    file_service = get_file_service()
    entity = await file_service.get_file(db, file_id)
    if not entity.is_pdf:
        raise NotFoundException("PDF")
    try:
        body = await file_service.read_bytes(entity)
    except Exception:  # unreachable, missing or not configured
        logger.exception("Could not read document %s from storage", file_id)
        raise ClassUpException("The document could not be loaded. Please try again.", 503)
    if not _PDF_START.match(body[:1024]):
        raise NotFoundException("PDF")
    filename = safe_pdf_filename(re.sub(r"\.pdf$", "", entity.original_name or "", flags=re.I))
    await audit_pdf(
        db, request, document_type="uploaded_document", document_id=entity.id, filename=filename,
    )
    return pdf_response(body, filename)


@router.get("/upload", response_class=HTMLResponse)
async def documents_upload(
    request: Request,
    class_id: uuid.UUID | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Render the document upload page."""
    redirect = _require_auth(request)
    if redirect:
        return redirect

    user = await _get_current_user(db)
    if not user:
        return login_redirect(request)

    permissions = PermissionChecker(user.role)

    # Only staff can upload documents
    if user.role not in (Role.SUPER_ADMIN.value, Role.SCHOOL_ADMIN.value, Role.TEACHER.value):
        return RedirectResponse(url="/documents", status_code=302)

    class_service = get_class_service()

    # Get classes for dropdown
    if user.role == Role.TEACHER.value:
        classes = await class_service.get_my_classes(db, light=True)
    else:
        classes, _ = await class_service.get_classes(db, is_active=True, page_size=100, light=True)

    context = {
        "request": request,
        "user": user,
        "classes": classes,
        "selected_class_id": class_id,
        "is_admin": user.role in (Role.SUPER_ADMIN.value, Role.SCHOOL_ADMIN.value),
        "current_language": get_current_language(),
        "permissions": permissions,
    }
    if user.role == Role.TEACHER.value:
        context.update(await get_teacher_class_context(request, db))
    return templates.TemplateResponse("documents/upload.html", context)
