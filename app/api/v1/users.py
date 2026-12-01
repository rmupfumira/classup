"""User API endpoints."""

import logging
import uuid

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.exceptions import NotFoundException
from app.models import Tenant
from app.schemas.common import APIResponse
from app.services.class_service import get_class_service
from app.services.email_service import get_email_service
from app.services.teacher_invitation_service import get_teacher_invitation_service
from app.services import whatsapp_verification as wa_verify
from app.services.user_service import get_user_service
from app.utils.permissions import require_role
from app.utils.security import create_password_reset_token
from app.utils.tenant_context import get_tenant_id

logger = logging.getLogger(__name__)


def _error_response(e: Exception):
    """Error JSON with a real HTTP status (F-24).

    Keeps the ``{"status": "error", "message": ...}`` body the teacher /
    parent pages read, but no longer answers 200, and never echoes an
    unexpected exception's text to the client.
    """
    from fastapi.responses import JSONResponse

    from app.exceptions import ClassUpException

    if isinstance(e, ClassUpException):
        status_code, message = e.status_code, e.message
    elif isinstance(e, ValueError):
        # Services raise ValueError with a user-facing sentence.
        status_code, message = 400, str(e)
    else:
        logger.exception("Unexpected error in users API")
        status_code, message = 500, "Something went wrong. Please try again."
    return JSONResponse(status_code=status_code, content={"status": "error", "message": message})
settings = get_settings()

router = APIRouter()


class IntendedAssignment(BaseModel):
    """One class the teacher will be assigned to on acceptance.

    - ``subject_ids=[]`` → general class-teacher row (TeacherClass).
    - ``subject_ids=[...]`` → subject-specialist rows (one
      ClassSubjectTeacher per subject). Requires the tenant to have
      ``subject_teacher_enabled=True``.
    - Both ``is_primary=True`` and ``subject_ids`` set is allowed
      (primary class teacher who's also a subject specialist on their
      own class — rare but legal).
    """
    class_id: uuid.UUID
    is_primary: bool = False
    subject_ids: list[uuid.UUID] = Field(default_factory=list)


class InviteTeacherRequest(BaseModel):
    first_name: str
    last_name: str = ""
    email: EmailStr
    # Optional pre-plan: admins can pick classes + subjects at invite
    # time so the moment the teacher accepts, their TeacherClass /
    # ClassSubjectTeacher rows are wired up.
    intended_assignments: list[IntendedAssignment] = Field(default_factory=list)


class UpdateInvitationAssignmentsRequest(BaseModel):
    """Admins edit the stored plan on a pending invitation."""
    intended_assignments: list[IntendedAssignment] = Field(default_factory=list)


class AddAssignmentRequest(BaseModel):
    """Add one assignment (general or subject-specialist) to an
    existing teacher.

    Same semantics as :class:`IntendedAssignment` on the invite flow:
    no subject_ids → TeacherClass, subject_ids → one
    ClassSubjectTeacher per subject.
    """
    class_id: uuid.UUID
    is_primary: bool = False
    subject_ids: list[uuid.UUID] = Field(default_factory=list)


class UpdateTeacherRequest(BaseModel):
    first_name: str | None = None
    last_name: str | None = None
    email: EmailStr | None = None
    phone: str | None = None


class SetPasswordRequest(BaseModel):
    password: str = Field(..., min_length=8)


class UpdateParentRequest(BaseModel):
    """Admin edits a parent's profile on their behalf.

    Every field is optional — the endpoint applies only the ones that
    are present. ``phone`` and ``whatsapp_phone`` accept explicit ``""``
    to clear the field (mapped to NULL by the service).
    """
    first_name: str | None = None
    last_name: str | None = None
    email: EmailStr | None = None
    phone: str | None = None
    whatsapp_phone: str | None = None
    whatsapp_opted_in: bool | None = None
    language: str | None = None

    # E.164 only (F-03): a local "0712345678" is ambiguous between ZA and
    # ZW. "" still clears the field (normalised to None).
    @field_validator("phone", "whatsapp_phone")
    @classmethod
    def _phones_e164(cls, v: str | None) -> str | None:
        from app.schemas.auth import _phone_e164_optional
        return _phone_e164_optional(v)


@router.get("/parents/search")
@require_role("SCHOOL_ADMIN")
async def search_parents(
    q: str | None = Query(
        None, min_length=1, max_length=100,
        description="Search term — matches name, email, or phone (case-insensitive)",
    ),
    limit: int = Query(10, ge=1, le=50),
    db: AsyncSession = Depends(get_db),
) -> APIResponse:
    """Search existing parents in this tenant.

    Powers the "invite parent" typeahead: as the admin types an email
    or name, we return up to ``limit`` matching parents WITH their
    linked children — so the admin can confirm the identity (*"yes,
    Jane Doe, parent of Sarah Moyo in Grade 3B — that's her"*) and
    link the new student with one click instead of running the full
    invite flow again. Also powers the "sibling of" picker on the
    student-create form.
    """
    from app.models.student import ParentStudent  # noqa: F401  (relationship load)

    service = get_user_service()
    parents = await service.get_parents_paginated(db, search=q, limit=limit)

    def _summary(p) -> dict:
        # Compact shape — the typeahead only needs enough to render
        # a "Jane Doe · jane@example.com · parent of Sarah, Peter" row.
        children = [
            {
                "id": str(ps.student.id),
                "first_name": ps.student.first_name,
                "last_name": ps.student.last_name,
                "is_primary": ps.is_primary,
            }
            for ps in (p.parent_students or [])
            if ps.student is not None and ps.student.deleted_at is None
        ]
        return {
            "id": str(p.id),
            "first_name": p.first_name,
            "last_name": p.last_name,
            "email": p.email,
            "phone": p.phone,
            "children": children,
        }

    return APIResponse(
        status="success",
        data={"parents": [_summary(p) for p in parents]},
    )


@router.post("/teachers/invite")
@require_role("SCHOOL_ADMIN")
async def invite_teacher(
    data: InviteTeacherRequest,
    db: AsyncSession = Depends(get_db),
):
    """Invite a teacher by email. Sends an invitation email with a registration code.

    Admins can optionally pre-plan the teacher's class + subject
    assignments via ``intended_assignments`` — the moment the teacher
    accepts the invite, those TeacherClass / ClassSubjectTeacher rows
    are created for them. Subject assignments require the tenant to
    have ``subject_teacher_enabled=True``.
    """
    invitation_service = get_teacher_invitation_service()

    try:
        invitation = await invitation_service.create_invitation(
            db,
            email=data.email,
            first_name=data.first_name,
            last_name=data.last_name,
            intended_assignments=[a.model_dump() for a in data.intended_assignments],
        )
    except ValueError as e:
        return _error_response(e)

    # Send invitation email
    tenant = await db.get(Tenant, get_tenant_id())
    tenant_name = tenant.name if tenant else "Your School"
    register_url = (
        f"{settings.app_base_url}/register/teacher?code={invitation.invitation_code}"
    )

    # Track delivery outcome — ``send_teacher_invitation`` returns the
    # message-id on success and ``None`` on any failure. Previously
    # this always surfaced "Invitation sent" even if the email never
    # went out (tester bug #6, 2026-10-06).
    email_sent = False
    email_service = get_email_service()
    try:
        send_result = await email_service.send_teacher_invitation(
            to=invitation.email,
            tenant_name=tenant_name,
            teacher_name=data.first_name,
            invitation_code=invitation.invitation_code,
            register_url=register_url,
            expires_in_days=settings.invitation_code_expiry_days,
        )
        email_sent = bool(send_result)
        if not email_sent:
            logger.warning(
                "Teacher invitation email returned no id (not sent) for %s",
                invitation.email,
            )
    except Exception:
        logger.exception("Failed to send teacher invitation email")

    return APIResponse(
        status="success",
        message=(
            f"Invitation sent to {invitation.email}"
            if email_sent
            else f"Invitation created but email delivery FAILED — share the "
                 f"code ({invitation.invitation_code}) with {invitation.email} "
                 "directly or check /admin/email-settings."
        ),
        data={
            "id": str(invitation.id),
            "email": invitation.email,
            "invitation_code": invitation.invitation_code,
            "status": invitation.status,
        },
    )


@router.delete("/teachers/invitations/{invitation_id}")
@require_role("SCHOOL_ADMIN")
async def cancel_teacher_invitation(
    invitation_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Cancel a pending teacher invitation."""
    invitation_service = get_teacher_invitation_service()
    success = await invitation_service.cancel_invitation(db, invitation_id)
    if not success:
        return APIResponse(status="error", message="Invitation not found")

    return APIResponse(status="success", message="Invitation cancelled")


@router.post("/teachers/invitations/{invitation_id}/resend")
@require_role("SCHOOL_ADMIN")
async def resend_teacher_invitation(
    invitation_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Resend a teacher invitation with a new code."""
    invitation_service = get_teacher_invitation_service()

    try:
        invitation = await invitation_service.resend_invitation(db, invitation_id)
    except ValueError as e:
        return _error_response(e)

    if not invitation:
        return APIResponse(status="error", message="Invitation not found")

    # Send email again
    tenant = await db.get(Tenant, get_tenant_id())
    tenant_name = tenant.name if tenant else "Your School"
    register_url = (
        f"{settings.app_base_url}/register/teacher?code={invitation.invitation_code}"
    )

    email_sent = False
    email_service = get_email_service()
    try:
        send_result = await email_service.send_teacher_invitation(
            to=invitation.email,
            tenant_name=tenant_name,
            teacher_name=invitation.first_name,
            invitation_code=invitation.invitation_code,
            register_url=register_url,
            expires_in_days=settings.invitation_code_expiry_days,
        )
        email_sent = bool(send_result)
        if not email_sent:
            logger.warning(
                "Teacher invitation resend returned no id (not sent) for %s",
                invitation.email,
            )
    except Exception:
        logger.exception("Failed to resend teacher invitation email")

    return APIResponse(
        status="success",
        message=(
            f"Invitation resent to {invitation.email}"
            if email_sent
            else f"New code generated, but email delivery FAILED — share the "
                 f"code ({invitation.invitation_code}) directly or check "
                 "/admin/email-settings."
        ),
    )


@router.put("/teachers/invitations/{invitation_id}/assignments")
@require_role("SCHOOL_ADMIN")
async def update_invitation_assignments(
    invitation_id: uuid.UUID,
    data: UpdateInvitationAssignmentsRequest,
    db: AsyncSession = Depends(get_db),
):
    """Replace the intended_assignments on a pending teacher invitation.

    Admins use this to adjust the pre-planned class/subject map before
    the teacher accepts. Rejects if the invitation isn't pending or if
    any validation fails (class on another tenant, subject not on the
    class, subject assignment without subject-teacher mode enabled).
    """
    service = get_teacher_invitation_service()
    try:
        invitation = await service.update_intended_assignments(
            db, invitation_id,
            [a.model_dump() for a in data.intended_assignments],
        )
    except ValueError as e:
        return _error_response(e)

    return APIResponse(
        status="success",
        message="Intended assignments updated",
        data={
            "id": str(invitation.id),
            "intended_assignments": invitation.intended_assignments,
        },
    )


# =========================================================================
# Teacher assignment management
#
# Edit a teacher's class + subject assignments from the Teachers list
# page. Mirrors the shape of IntendedAssignment but writes directly to
# TeacherClass / ClassSubjectTeacher instead of pre-planning them.
# =========================================================================


def _format_assignments(
    general_rows: list,
    subject_rows: list,
) -> dict:
    """Serialise a get_teacher_assignments result for JSON.

    Groups subject rows by class so the UI can render:
      "Form 4A (primary)"  — purple pill
      "Form 4A - Maths"    — subject pill
    without a second lookup. Classes with ONLY subject rows (no
    general row) are still represented in ``general`` as ``null``
    so the client knows the teacher isn't the general class teacher.
    """
    general = [
        {
            "class_id": str(tc.class_id),
            "class_name": tc.school_class.name if tc.school_class else "Unknown",
            "is_primary": bool(tc.is_primary),
        }
        for tc in general_rows
    ]
    subject = [
        {
            "class_id": str(cst.class_id),
            "class_name": cst.school_class.name if cst.school_class else "Unknown",
            "subject_id": str(cst.subject_id),
            "subject_name": cst.subject.name if cst.subject else "Unknown",
            "subject_code": cst.subject.code if cst.subject else None,
        }
        for cst in subject_rows
    ]
    return {"general": general, "subject": subject}


@router.get("/teachers/{teacher_id}/assignments")
@require_role("SCHOOL_ADMIN")
async def get_teacher_assignments(
    teacher_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Return the teacher's current general + subject assignments."""
    service = get_class_service()
    try:
        payload = await service.get_teacher_assignments(db, teacher_id)
    except NotFoundException as e:
        return _error_response(e)

    return APIResponse(
        status="success",
        data=_format_assignments(payload["general"], payload["subject"]),
    )


@router.post("/teachers/{teacher_id}/assignments")
@require_role("SCHOOL_ADMIN")
async def add_teacher_assignment(
    teacher_id: uuid.UUID,
    data: AddAssignmentRequest,
    db: AsyncSession = Depends(get_db),
):
    """Add one assignment to a teacher.

    - ``subject_ids=[]`` → TeacherClass (general class teacher).
    - ``subject_ids=[...]`` → one ClassSubjectTeacher per subject.
    - ``is_primary=True`` + no subject_ids → TeacherClass with primary
      flag; any existing primary on the class is bumped off.
    - Idempotent: existing rows are left alone (primary flag flips if
      changed). Returns the fresh snapshot so the UI can re-render.
    """
    service = get_class_service()

    try:
        if not data.subject_ids:
            await service.add_general_assignment(
                db, teacher_id=teacher_id,
                class_id=data.class_id,
                is_primary=data.is_primary,
            )
        else:
            # When both general + subject rows are requested at once
            # (hybrid: primary teacher who also owns specific subjects),
            # add the general row first so the subject rows don't look
            # like a dangling specialist.
            if data.is_primary:
                await service.add_general_assignment(
                    db, teacher_id=teacher_id,
                    class_id=data.class_id,
                    is_primary=True,
                )
            for sid in data.subject_ids:
                await service.add_subject_assignment(
                    db, teacher_id=teacher_id,
                    class_id=data.class_id,
                    subject_id=sid,
                )
        await db.commit()
    except NotFoundException as e:
        await db.rollback()
        return _error_response(e)
    except ValueError as e:
        await db.rollback()
        return _error_response(e)

    payload = await service.get_teacher_assignments(db, teacher_id)
    return APIResponse(
        status="success",
        message="Assignment added",
        data=_format_assignments(payload["general"], payload["subject"]),
    )


@router.delete(
    "/teachers/{teacher_id}/assignments/general/{class_id}"
)
@require_role("SCHOOL_ADMIN")
async def remove_general_assignment(
    teacher_id: uuid.UUID,
    class_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Remove a teacher's general class assignment (TeacherClass)."""
    service = get_class_service()
    try:
        removed = await service.remove_general_assignment(
            db, teacher_id=teacher_id, class_id=class_id,
        )
        await db.commit()
    except NotFoundException as e:
        await db.rollback()
        return _error_response(e)

    if not removed:
        return APIResponse(
            status="error",
            message="Assignment not found",
        )
    return APIResponse(status="success", message="Assignment removed")


@router.delete(
    "/teachers/{teacher_id}/assignments/subject/{class_id}/{subject_id}"
)
@require_role("SCHOOL_ADMIN")
async def remove_subject_assignment(
    teacher_id: uuid.UUID,
    class_id: uuid.UUID,
    subject_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Remove a teacher's subject-specialist assignment
    (ClassSubjectTeacher)."""
    service = get_class_service()
    try:
        removed = await service.remove_subject_assignment(
            db,
            teacher_id=teacher_id,
            class_id=class_id,
            subject_id=subject_id,
        )
        await db.commit()
    except NotFoundException as e:
        await db.rollback()
        return _error_response(e)

    if not removed:
        return APIResponse(
            status="error",
            message="Subject assignment not found",
        )
    return APIResponse(status="success", message="Subject assignment removed")


@router.put("/teachers/{teacher_id}")
@require_role("SCHOOL_ADMIN")
async def update_teacher(
    teacher_id: uuid.UUID,
    data: UpdateTeacherRequest,
    db: AsyncSession = Depends(get_db),
):
    """Update a teacher's details."""
    user_service = get_user_service()
    try:
        teacher = await user_service.update_teacher(
            db,
            teacher_id,
            first_name=data.first_name,
            last_name=data.last_name,
            email=data.email,
            phone=data.phone if data.phone is not None else ...,
        )
    except Exception as e:
        return _error_response(e)

    return APIResponse(
        status="success",
        message=f"Teacher {teacher.first_name} {teacher.last_name} updated",
        data={
            "id": str(teacher.id),
            "first_name": teacher.first_name,
            "last_name": teacher.last_name,
            "email": teacher.email,
            "phone": teacher.phone,
        },
    )


@router.post("/teachers/{teacher_id}/deactivate")
@require_role("SCHOOL_ADMIN")
async def deactivate_teacher(
    teacher_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Deactivate a teacher account."""
    user_service = get_user_service()
    try:
        teacher = await user_service.deactivate_teacher(db, teacher_id)
    except Exception as e:
        return _error_response(e)

    return APIResponse(
        status="success",
        message=f"{teacher.first_name} {teacher.last_name} has been deactivated",
    )


@router.post("/teachers/{teacher_id}/activate")
@require_role("SCHOOL_ADMIN")
async def activate_teacher(
    teacher_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Activate a teacher account."""
    user_service = get_user_service()
    try:
        teacher = await user_service.activate_teacher(db, teacher_id)
    except Exception as e:
        return _error_response(e)

    return APIResponse(
        status="success",
        message=f"{teacher.first_name} {teacher.last_name} has been activated",
    )


@router.delete("/teachers/{teacher_id}")
@require_role("SCHOOL_ADMIN")
async def delete_teacher(
    teacher_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Hard-delete a teacher (soft-delete via deleted_at)."""
    user_service = get_user_service()
    try:
        teacher = await user_service.delete_teacher(db, teacher_id)
    except Exception as e:
        return _error_response(e)
    return APIResponse(
        status="success",
        message=f"{teacher.first_name} {teacher.last_name} has been deleted",
    )


@router.post("/teachers/{teacher_id}/set-password")
@require_role("SCHOOL_ADMIN")
async def admin_set_teacher_password(
    teacher_id: str,
    data: SetPasswordRequest,
    db: AsyncSession = Depends(get_db),
):
    """Admin directly sets a new password for a teacher."""
    user_service = get_user_service()
    try:
        teacher = await user_service.admin_set_password(
            db, uuid.UUID(teacher_id), data.password
        )
    except Exception as e:
        return APIResponse(
            status="error",
            message=str(e.message) if hasattr(e, "message") else "Failed to set password",
        )

    return APIResponse(
        status="success",
        message=f"Password updated for {teacher.first_name} {teacher.last_name}",
    )


@router.post("/teachers/{teacher_id}/reset-password")
@require_role("SCHOOL_ADMIN")
async def admin_send_reset_email(
    teacher_id: str,
    db: AsyncSession = Depends(get_db),
):
    """Admin sends a password reset email to a teacher."""
    user_service = get_user_service()
    try:
        teacher = await user_service.get_user(db, uuid.UUID(teacher_id))
    except Exception as e:
        return APIResponse(
            status="error",
            message=str(e.message) if hasattr(e, "message") else "Teacher not found",
        )

    # Generate reset token and URL
    reset_token = create_password_reset_token(teacher.id, password_hash=teacher.password_hash)
    reset_url = f"{settings.app_base_url}/reset-password?token={reset_token}"

    email_service = get_email_service()
    try:
        await email_service.send_password_reset(
            to=teacher.email,
            user_name=teacher.first_name,
            reset_url=reset_url,
            expires_in_hours=24,
        )
    except Exception:
        logger.exception("Failed to send password reset email")
        return APIResponse(
            status="error",
            message="Failed to send reset email. Please try again.",
        )

    return APIResponse(
        status="success",
        message=f"Password reset email sent to {teacher.email}",
    )


# =========================================================================
# Parent management (school admin managing parent accounts on their behalf)
#
# Mirrors the teacher endpoints above. Kept parallel rather than
# role-generic because the two flows have different concerns:
# parents have WhatsApp opt-in state and multi-child linkage that
# teachers don't. All endpoints below require SCHOOL_ADMIN.
# =========================================================================


def _parent_summary(parent, include_children: bool = True) -> dict:
    """Shape a parent User row for API responses (list + detail)."""
    data = {
        "id": str(parent.id),
        "first_name": parent.first_name,
        "last_name": parent.last_name,
        "email": parent.email,
        "phone": parent.phone,
        "whatsapp_phone": parent.whatsapp_phone,
        "whatsapp_opted_in": bool(parent.whatsapp_opted_in),
        # Read-only: only the parent can verify (Profile → WhatsApp).
        "whatsapp_verified": wa_verify.is_verified_for(parent),
        "whatsapp_status": wa_verify.verification_status(parent).value,
        "language": parent.language,
        "is_active": parent.is_active,
        "last_login_at": parent.last_login_at.isoformat() if parent.last_login_at else None,
        "created_at": parent.created_at.isoformat() if parent.created_at else None,
    }
    if include_children:
        data["children"] = [
            {
                "id": str(ps.student.id),
                "first_name": ps.student.first_name,
                "last_name": ps.student.last_name,
                "is_primary": ps.is_primary,
                "relationship_type": ps.relationship_type,
            }
            for ps in (parent.parent_students or [])
            if ps.student is not None and ps.student.deleted_at is None
        ]
    return data


@router.get("/parents")
@require_role("SCHOOL_ADMIN")
async def list_parents(
    q: str | None = Query(None, max_length=200),
    include_inactive: bool = Query(False),
    opted_in_only: bool = Query(False),
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
):
    """Paginated list of parents on the current tenant.

    Powers the Manage Parents admin page. Distinct from
    ``/parents/search`` (typeahead) — this one returns richer rows
    (WhatsApp opt-in state, active status, last login) and supports
    filter + pagination.
    """
    service = get_user_service()
    parents, total = await service.list_parents(
        db, search=q, include_inactive=include_inactive,
        opted_in_only=opted_in_only, page=page, page_size=page_size,
    )
    return APIResponse(
        status="success",
        data={
            "parents": [_parent_summary(p) for p in parents],
            "page": page,
            "page_size": page_size,
            "total": total,
        },
    )


@router.get("/parents/{parent_id}")
@require_role("SCHOOL_ADMIN")
async def get_parent(parent_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """Return one parent with their linked children."""
    service = get_user_service()
    parent = await service.get_parent(db, parent_id)
    return APIResponse(status="success", data=_parent_summary(parent))


@router.patch("/parents/{parent_id}")
@require_role("SCHOOL_ADMIN")
async def update_parent(
    parent_id: uuid.UUID,
    data: UpdateParentRequest,
    db: AsyncSession = Depends(get_db),
):
    """Admin edits a parent's profile on their behalf.

    Empty-string values for ``phone`` / ``whatsapp_phone`` clear the
    field; omitted fields are left untouched. Toggling
    ``whatsapp_opted_in`` to True with no ``whatsapp_phone`` set
    copies the regular ``phone`` into ``whatsapp_phone`` so the
    opt-in flag actually enables sends.
    """
    service = get_user_service()
    try:
        # Sentinel `...` distinguishes "not sent by client" from
        # "sent as empty" — pydantic gives us None for both by default.
        payload = data.model_dump(exclude_unset=True)
        parent = await service.update_parent(
            db, parent_id,
            first_name=payload.get("first_name"),
            last_name=payload.get("last_name"),
            email=payload.get("email"),
            phone=payload["phone"] if "phone" in payload else ...,
            whatsapp_phone=payload["whatsapp_phone"] if "whatsapp_phone" in payload else ...,
            whatsapp_opted_in=payload.get("whatsapp_opted_in"),
            language=payload.get("language"),
        )
    except Exception as e:
        return _error_response(e)
    return APIResponse(
        status="success",
        message=f"{parent.first_name} {parent.last_name} updated",
        data=_parent_summary(parent),
    )


@router.post("/parents/{parent_id}/deactivate")
@require_role("SCHOOL_ADMIN")
async def deactivate_parent(
    parent_id: uuid.UUID, db: AsyncSession = Depends(get_db),
):
    service = get_user_service()
    try:
        parent = await service.deactivate_parent(db, parent_id)
    except Exception as e:
        return _error_response(e)
    return APIResponse(
        status="success",
        message=f"{parent.first_name} {parent.last_name} has been deactivated",
    )


@router.post("/parents/{parent_id}/activate")
@require_role("SCHOOL_ADMIN")
async def activate_parent(
    parent_id: uuid.UUID, db: AsyncSession = Depends(get_db),
):
    service = get_user_service()
    try:
        parent = await service.activate_parent(db, parent_id)
    except Exception as e:
        return _error_response(e)
    return APIResponse(
        status="success",
        message=f"{parent.first_name} {parent.last_name} has been reactivated",
    )


@router.post("/parents/{parent_id}/set-password")
@require_role("SCHOOL_ADMIN")
async def admin_set_parent_password(
    parent_id: uuid.UUID,
    data: SetPasswordRequest,
    db: AsyncSession = Depends(get_db),
):
    """Admin directly sets a new password for a parent (last-resort
    unlock — the reset-email flow is preferred and leaves no
    admin-known credential on the account)."""
    service = get_user_service()
    try:
        parent = await service.admin_set_parent_password(
            db, parent_id, data.password,
        )
    except Exception as e:
        return APIResponse(
            status="error",
            message=getattr(e, "message", None) or "Failed to set password",
        )
    return APIResponse(
        status="success",
        message=f"Password updated for {parent.first_name} {parent.last_name}",
    )


@router.post("/parents/{parent_id}/reset-password")
@require_role("SCHOOL_ADMIN")
async def admin_send_parent_reset_email(
    parent_id: uuid.UUID, db: AsyncSession = Depends(get_db),
):
    """Fire a standard password-reset email to the parent so they can
    pick a new password themselves. Preferred over ``/set-password``
    because the admin never learns the new credential."""
    service = get_user_service()
    try:
        parent = await service.get_parent(db, parent_id)
    except Exception as e:
        return APIResponse(
            status="error",
            message=getattr(e, "message", None) or "Parent not found",
        )

    reset_token = create_password_reset_token(parent.id, password_hash=parent.password_hash)
    reset_url = f"{settings.app_base_url}/reset-password?token={reset_token}"

    email_service = get_email_service()
    try:
        await email_service.send_password_reset(
            to=parent.email,
            user_name=parent.first_name,
            reset_url=reset_url,
            expires_in_hours=24,
        )
    except Exception:
        logger.exception("Failed to send parent password reset email")
        return APIResponse(
            status="error",
            message="Failed to send reset email. Please try again.",
        )

    return APIResponse(
        status="success",
        message=f"Password reset email sent to {parent.email}",
    )
