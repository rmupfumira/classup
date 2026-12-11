"""Student service for CRUD operations."""

import uuid
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import lazyload, selectinload

import logging

from app.exceptions import ConflictException, ForbiddenException, NotFoundException
from app.models import (
    InvitationStatus, ParentInvitation, ParentStudent, SchoolClass,
    Student, TeacherClass, User,
)
from app.models.user import Role
from app.schemas.student import (
    LinkParentRequest,
    ParentEnrollmentInfo,
    StudentCreate,
    StudentUpdate,
)
from app.utils.access_scope import scope_to_viewer, teacher_class_ids
from app.utils.tenant_context import get_current_user_id, get_current_user_role, get_tenant_id

logger = logging.getLogger(__name__)


class StudentService:
    """Service for managing students."""

    async def get_students(
        self,
        db: AsyncSession,
        class_id: uuid.UUID | None = None,
        grade_level_id: uuid.UUID | None = None,
        age_group: str | None = None,  # DEPRECATED: Use grade_level_id
        is_active: bool | None = True,
        search: str | None = None,
        page: int = 1,
        page_size: int = 20,
        light: bool = False,
    ) -> tuple[list[Student], int]:
        """Get list of students with optional filters.

        ``light=True`` (the list page) loads only each student's class and
        the class's grade level — not parents, teachers, etc.
        """
        tenant_id = get_tenant_id()

        query = (
            select(Student)
            .where(Student.tenant_id == tenant_id, Student.deleted_at.is_(None))
        )
        if light:
            query = query.options(
                lazyload("*"),
                selectinload(Student.school_class).options(
                    lazyload("*"),
                    selectinload(SchoolClass.grade_level_rel).lazyload("*"),
                ),
            )
        else:
            query = query.options(
                selectinload(Student.school_class).selectinload(SchoolClass.grade_level_rel)
            )

        # Teachers only see students from their assigned classes
        role = get_current_user_role()
        if role == Role.TEACHER.value:
            user_id = get_current_user_id()
            subquery = select(TeacherClass.class_id).where(TeacherClass.teacher_id == user_id)
            query = query.where(Student.class_id.in_(subquery))

        # Apply filters
        if class_id:
            query = query.where(Student.class_id == class_id)

        # Filter by grade_level_id (via class relationship)
        if grade_level_id:
            query = query.join(SchoolClass, Student.class_id == SchoolClass.id).where(
                SchoolClass.grade_level_id == grade_level_id
            )

        # DEPRECATED: Keep for backward compatibility
        if age_group:
            query = query.where(Student.age_group == age_group)

        if is_active is not None:
            query = query.where(Student.is_active == is_active)
        # Postgres text can't hold NUL; strip it rather than fail the query.
        search = search.replace("\x00", "") if search else search
        if search:
            search_term = f"%{search}%"
            query = query.where(
                (Student.first_name.ilike(search_term))
                | (Student.last_name.ilike(search_term))
            )

        # Get total count
        count_query = select(func.count()).select_from(query.subquery())
        total = (await db.execute(count_query)).scalar() or 0

        # Apply pagination
        query = query.order_by(Student.first_name, Student.last_name)
        query = query.offset((page - 1) * page_size).limit(page_size)

        result = await db.execute(query)
        students = list(result.scalars().unique().all())

        return students, total

    async def get_student(
        self,
        db: AsyncSession,
        student_id: uuid.UUID,
        light: bool = False,
        with_class: bool = True,
        with_parents: bool = True,
    ) -> Student:
        """Get a single student by ID.

        ``light=True`` (detail / edit pages) loads only the student's
        columns plus, when asked, ``school_class`` -> ``grade_level_rel``
        and ``parent_students`` -> ``parent`` — none of their own
        relationships. Callers must not touch anything else.
        """
        tenant_id = get_tenant_id()

        if light:
            opts = [lazyload("*")]
            if with_class:
                opts.append(selectinload(Student.school_class).options(
                    lazyload("*"),
                    selectinload(SchoolClass.grade_level_rel).lazyload("*"),
                ))
            if with_parents:
                opts.append(selectinload(Student.parent_students).options(
                    lazyload("*"),
                    selectinload(ParentStudent.parent).lazyload("*"),
                ))
        else:
            opts = [
                selectinload(Student.school_class).selectinload(SchoolClass.grade_level_rel),
                selectinload(Student.parent_students).selectinload(ParentStudent.parent),
            ]
        query = (
            select(Student)
            .where(
                Student.id == student_id,
                Student.tenant_id == tenant_id,
                Student.deleted_at.is_(None),
            )
            .options(*opts)
        )
        query = scope_to_viewer(query, student_col=Student.id, class_col=Student.class_id)

        result = await db.execute(query)
        student = result.scalar_one_or_none()

        if not student:
            raise NotFoundException("Student")

        return student

    async def _free_admission_number(
        self, db: AsyncSession, value: str | None, *, exclude_id: uuid.UUID | None = None,
    ) -> str | None:
        """Normalise an admission number and refuse one another live learner
        of this school already has (409)."""
        value = (value or "").strip() or None
        if value is None:
            return None
        stmt = select(Student.id).where(
            Student.tenant_id == get_tenant_id(),
            Student.deleted_at.is_(None),
            func.lower(Student.admission_number) == value.lower(),
        )
        if exclude_id is not None:
            stmt = stmt.where(Student.id != exclude_id)
        if (await db.execute(stmt)).first() is not None:
            raise ConflictException(f"Another learner already has admission number {value}.")
        return value

    async def create_student(
        self,
        db: AsyncSession,
        data: StudentCreate,
    ) -> tuple[Student, list[dict]]:
        """Create a new student and enroll any parents supplied.

        Returns a tuple of (student, parent_results). ``parent_results``
        is a list of ``{email, status, message}`` — the UI uses it to
        surface per-parent outcomes (linked to existing account,
        invitation sent, or per-parent failure). A parent failure never
        rolls back the student — the student is already saved and the
        admin can retry from the detail page.
        """
        tenant_id = get_tenant_id()

        # Validate class belongs to tenant if provided
        if data.class_id:
            await self._validate_class(db, data.class_id)
        await self._ensure_teacher_may_place(db, data.class_id)

        student = Student(
            tenant_id=tenant_id,
            first_name=data.first_name,
            last_name=data.last_name,
            date_of_birth=data.date_of_birth,
            gender=data.gender,
            age_group=data.age_group,
            grade_level=data.grade_level,
            class_id=data.class_id,
            medical_info=data.medical_info,
            allergies=data.allergies,
            emergency_contacts=[c.model_dump() for c in data.emergency_contacts],
            notes=data.notes,
            national_id=(data.national_id or "").strip() or None,
            admission_number=await self._free_admission_number(db, data.admission_number),
            medical_aid=(data.medical_aid.model_dump() if data.medical_aid else None),
            # Residence is nullable in the schema + DB. For a MIXED
            # tenant the UI should enforce this; for a pure
            # DAY/BOARDING tenant it's fine to leave NULL (the
            # effective residence comes from tenant.school_type).
            residence=(data.residence or None),
            enrollment_date=date.today(),
            is_active=True,
        )

        db.add(student)
        await db.flush()
        await db.refresh(student)

        parent_results: list[dict] = []
        for parent_info in data.parents:
            result = await self._enroll_parent_at_create(db, student, parent_info)
            parent_results.append(result)

        # Notify school admins of the new enrolment — best-effort,
        # swallowed so a down email provider never blocks the student
        # save. Toggle via tenant.settings.notify_admins_on_enrolment
        # (default on).
        await self._notify_admins_student_enrolled(db, student)

        return student, parent_results

    async def _notify_admins_student_enrolled(
        self, db: AsyncSession, student: Student,
    ) -> None:
        """Email all SCHOOL_ADMINs that a new student has been enrolled.

        One of the "key events" admins want to know about. Silent-fail
        — the student is already saved; a failed email is a log line,
        not a user-facing error. Respects a per-tenant toggle so demo
        tenants can mute these.
        """
        try:
            from app.config import get_settings
            from app.models import Tenant
            from app.services.email_service import get_email_service

            tenant = await db.get(Tenant, student.tenant_id)
            if tenant is None:
                return
            if (tenant.settings or {}).get("notify_admins_on_enrolment") is False:
                return  # Admin asked to mute

            settings = get_settings()
            email_service = get_email_service()
            student_name = f"{student.first_name} {student.last_name}".strip()
            await email_service.notify_admins(
                db=db,
                tenant_id=student.tenant_id,
                notification_type="STUDENT_ENROLLED",
                title=f"New student enrolled: {student_name}",
                body=(
                    f"{student_name} has just been added to the student "
                    f"roster. Open the student page to add parents, "
                    f"a class, or medical info."
                ),
                action_url=f"{settings.app_base_url}/students/{student.id}",
            )
        except Exception:
            logger.exception(
                "Admin notification failed for student_enrolled student=%s",
                student.id,
            )

    async def enroll_parent_at_create(
        self,
        db: AsyncSession,
        student: Student,
        info: ParentEnrollmentInfo,
    ) -> dict:
        """Public entry point for the parent-enrollment flow.

        The bulk CSV/XLSX importer uses this to mirror the "Add Student"
        form's inline parent-invite behaviour so bulk uploads link
        existing parents / send invitations exactly like the single-add
        form does. Implementation is the private helper below — kept
        private historically for the `create_student` caller inside this
        service; exposing it as a public alias so a second caller can
        use it without reaching through a leading underscore.
        """
        return await self._enroll_parent_at_create(db, student, info)

    async def _enroll_parent_at_create(
        self,
        db: AsyncSession,
        student: Student,
        info: ParentEnrollmentInfo,
    ) -> dict:
        """Attach one parent to a freshly-created student.

        Two branches:
          * ``linked`` — a PARENT user with that email already exists on
            this tenant. Create the parent_students row, flip
            ``whatsapp_opted_in`` on if the admin gave a phone + ticked
            the box, and fire the "new child added" email + WhatsApp
            mirror. Idempotent — a duplicate link is reported as
            ``already_linked`` rather than raising.
          * ``invited`` — no existing user. Create a ParentInvitation and
            send the invite email; if a phone was captured and the admin
            wants WhatsApp, the parent_signup template goes out too.
            The captured phone is stashed on the invitation row's
            first/last name context only — the actual User row gets
            populated at registration time.

        Errors are swallowed and returned as ``status: "error"`` — the
        student stays saved, the admin can retry the individual parent
        from the detail page.
        """
        from app.config import get_settings
        from app.models import Tenant
        from app.services import parent_notifier
        from app.services.email_service import get_email_service
        from app.services.invitation_service import get_invitation_service

        settings = get_settings()
        tenant_id = student.tenant_id
        email = info.email.lower()

        try:
            existing_parent_stmt = select(User).where(
                User.email == email,
                User.tenant_id == tenant_id,
                User.role == Role.PARENT.value,
                User.deleted_at.is_(None),
            )
            existing_parent = (await db.execute(existing_parent_stmt)).scalar_one_or_none()

            tenant = await db.get(Tenant, tenant_id)
            tenant_name = tenant.name if tenant else "your school"
            email_service = get_email_service()

            if existing_parent:
                dup_stmt = select(ParentStudent).where(
                    ParentStudent.parent_id == existing_parent.id,
                    ParentStudent.student_id == student.id,
                )
                if (await db.execute(dup_stmt)).scalar_one_or_none():
                    return {
                        "email": email,
                        "status": "already_linked",
                        "message": (
                            f"{existing_parent.first_name} {existing_parent.last_name} "
                            f"is already linked to this student."
                        ),
                    }

                if info.is_primary:
                    await self._unset_primary_parent(db, student.id)

                db.add(ParentStudent(
                    parent_id=existing_parent.id,
                    student_id=student.id,
                    relationship_type=info.relationship_type,
                    is_primary=info.is_primary,
                ))
                await db.flush()

                # Sibling case: the parent already has an account —
                # tell them a new child has been added.
                if info.phone and info.send_whatsapp_invite and not existing_parent.whatsapp_phone:
                    # Admin-entered: unverified until the parent connects it.
                    from app.services.whatsapp_verification import admin_set_whatsapp_phone
                    admin_set_whatsapp_phone(existing_parent, info.phone)
                if info.send_whatsapp_invite and not existing_parent.whatsapp_opted_in:
                    existing_parent.whatsapp_opted_in = True

                await self._notify_parent_new_child(
                    db, existing_parent, tenant_name,
                    f"{student.first_name} {student.last_name}",
                    email_service, settings,
                    student_id=student.id,
                )
                return {
                    "email": email,
                    "status": "linked",
                    "message": (
                        f"Linked to existing parent account "
                        f"{existing_parent.first_name} {existing_parent.last_name}. "
                        "They have been notified by email"
                        + (" + WhatsApp" if info.send_whatsapp_invite else "")
                        + "."
                    ),
                }

            # No account yet — create + send invitation. Pass the
            # admin's phone + "suggest WhatsApp" tick through to the
            # invitation row; the registration page uses them to pre-
            # fill the mobile field and pre-tick the WhatsApp opt-in
            # (2026-10-09 onboarding redesign).
            invitation_service = get_invitation_service()
            invitation = await invitation_service.create_invitation(
                db,
                student_id=student.id,
                email=email,
                first_name=info.first_name,
                last_name=info.last_name,
                parent_phone=info.phone,
                suggest_whatsapp_opt_in=bool(info.send_whatsapp_invite),
            )

            from urllib.parse import urlencode
            register_url = (
                f"{settings.app_base_url}/register?"
                + urlencode({"code": invitation.invitation_code, "email": invitation.email})
            )
            email_sent = False
            try:
                send_result = await email_service.send_parent_invitation(
                    to=invitation.email,
                    tenant_name=tenant_name,
                    student_name=f"{student.first_name} {student.last_name}",
                    invitation_code=invitation.invitation_code,
                    register_url=register_url,
                )
                email_sent = bool(send_result)
                if not email_sent:
                    logger.warning(
                        "Parent invitation email returned no id for %s (student %s)",
                        email, student.id,
                    )
            except Exception:
                logger.exception(
                    "Invitation email failed for %s (student %s)", email, student.id,
                )

            # WhatsApp signup nudge if we have a phone and the admin ticked
            # the box. Best-effort — email is still the authoritative channel.
            # Pass tenant_id so the notifier can gate on the plan's
            # whatsapp_enabled feature (2026-11-18 audit — previously
            # fired even on plans without WhatsApp, confusing the parent
            # when the inbound bot never responded).
            whatsapp_sent = False
            if info.phone and info.send_whatsapp_invite:
                try:
                    whatsapp_sent = await parent_notifier.notify_parent_invite(
                        db, None,
                        to_phone=info.phone,
                        tenant_name=tenant_name,
                        code=invitation.invitation_code,
                        tenant_id=tenant_id,
                    )
                except Exception:
                    from app.services.whatsapp_service import mask_phone
                    logger.exception(
                        "WhatsApp signup nudge failed for %s (student %s)",
                        mask_phone(info.phone), student.id,
                    )

            channels = []
            if email_sent:
                channels.append("email")
            if whatsapp_sent:
                channels.append("WhatsApp")
            if channels:
                return {
                    "email": email,
                    "status": "invited",
                    "message": f"Invitation sent by {' + '.join(channels)}.",
                }
            # Neither channel delivered — invitation row still exists so
            # the admin can resend it or share the code manually.
            return {
                "email": email,
                "status": "warning",
                "message": (
                    f"Invitation created but neither email nor WhatsApp "
                    f"delivered. Share code {invitation.invitation_code} "
                    "manually or resend from the student page."
                ),
            }
        except ValueError as e:
            # invitation service raises ValueError for duplicates etc.
            return {"email": email, "status": "error", "message": str(e)}
        except Exception:
            logger.exception(
                "Failed to enroll parent %s for student %s", email, student.id,
            )
            return {
                "email": email,
                "status": "error",
                "message": "Something went wrong — retry from the student page.",
            }

    async def _notify_parent_new_child(
        self,
        db: AsyncSession,
        parent: User,
        tenant_name: str,
        student_name: str,
        email_service,
        settings,
        student_id: uuid.UUID | None = None,
    ) -> None:
        """In-app + email + WhatsApp: 'a new child has been linked to your account'.

        Used both when a sibling is picked at create time and when the
        admin manually links a parent from the student detail page.
        Never raises — every failure is logged and swallowed so the
        parent link still lands.
        """
        from app.services import parent_notifier
        from app.services.notification_service import get_notification_service

        # In-app row (quiet: it doesn't raise the badge). Flush only —
        # the caller's transaction commits the link and the row together.
        try:
            async with db.begin_nested():
                await get_notification_service().create_notification(
                    db=db,
                    user_id=parent.id,
                    title=f"{student_name} added to your account",
                    body=f"{tenant_name} linked {student_name} to your account.",
                    notification_type="CHILD_LINKED",
                    reference_type="student" if student_id else None,
                    reference_id=student_id,
                    tenant_id=parent.tenant_id,
                    student_id=student_id,
                    commit=False,
                )
        except Exception:
            logger.exception("child-linked in-app row failed for parent %s", parent.id)

        try:
            await email_service.send(
                to=parent.email,
                subject=f"A new child has been linked to your {tenant_name} account",
                template_name="parent_link_child.html",
                context={
                    "parent_name": parent.first_name,
                    "student_name": student_name,
                    "tenant_name": tenant_name,
                    "login_url": f"{settings.app_base_url}/login",
                    "app_name": settings.app_name,
                },
            )
        except Exception:
            logger.exception(
                "child-linked email failed for parent %s", parent.id,
            )
        try:
            await parent_notifier.notify_parent_link_child(
                db, parent,
                tenant_name=tenant_name,
                student_name=student_name,
            )
        except Exception:
            logger.exception(
                "child-linked WhatsApp failed for parent %s", parent.id,
            )

    async def update_student_parent_editable(
        self,
        db: AsyncSession,
        student_id: uuid.UUID,
        parent_user_id: uuid.UUID,
        data: "StudentParentEditable",
    ) -> Student:
        """Narrow update path for PARENT users on their own child.

        Only medical_info, allergies and emergency_contacts are
        writable. The acting user MUST be linked to this student via a
        live ParentStudent row on the same tenant — otherwise it's a
        403, not a 404 (leaking "this student exists elsewhere" would
        be worse).
        """
        # Verify the parent has permission to touch this child.
        link_stmt = select(ParentStudent).where(
            ParentStudent.parent_id == parent_user_id,
            ParentStudent.student_id == student_id,
        )
        link = (await db.execute(link_stmt)).scalar_one_or_none()
        if link is None:
            raise ForbiddenException(
                "You can only update medical info for children linked to your account."
            )

        student = await self.get_student(db, student_id)
        if not student.is_active:
            raise ForbiddenException("This child has left the school.")

        update_data = data.model_dump(exclude_unset=True)
        if "emergency_contacts" in update_data and update_data["emergency_contacts"]:
            update_data["emergency_contacts"] = [
                c.model_dump() if hasattr(c, "model_dump") else c
                for c in update_data["emergency_contacts"]
            ]

        for field, value in update_data.items():
            setattr(student, field, value)

        await db.flush()
        await db.refresh(student)
        return student

    async def update_student(
        self,
        db: AsyncSession,
        student_id: uuid.UUID,
        data: StudentUpdate,
    ) -> Student:
        """Update a student."""
        student = await self.get_student(db, student_id)

        # Validate class belongs to tenant if provided
        if data.class_id:
            await self._validate_class(db, data.class_id)
        if "class_id" in data.model_fields_set:
            await self._ensure_teacher_may_place(db, data.class_id)

        # Update fields
        update_data = data.model_dump(exclude_unset=True)
        reason = update_data.pop("class_change_reason", None)
        if reason:
            # Read by the enrolment-history listener when class_id changes.
            student._class_change_reason = reason
        if "emergency_contacts" in update_data and update_data["emergency_contacts"]:
            update_data["emergency_contacts"] = [
                c.model_dump() if hasattr(c, "model_dump") else c
                for c in update_data["emergency_contacts"]
            ]
        # Normalise optional strings — turn a blank national_id into
        # None so DB stays clean.
        if "national_id" in update_data:
            v = update_data["national_id"]
            update_data["national_id"] = (v or "").strip() or None if isinstance(v, str) else v
        if "admission_number" in update_data:
            update_data["admission_number"] = await self._free_admission_number(
                db, update_data["admission_number"], exclude_id=student.id,
            )

        for field, value in update_data.items():
            setattr(student, field, value)

        await db.flush()
        await db.refresh(student)

        return student

    async def delete_student(
        self,
        db: AsyncSession,
        student_id: uuid.UUID,
    ) -> None:
        """Soft delete a student, plus soft-delete any parents whose ONLY
        child at this tenant was this student.

        Compliance nudge: when a student leaves, POPIA / GDPR expects
        us to stop processing that family's data unless there's another
        legitimate reason to keep it. A parent linked to a sibling who
        still attends the school keeps their account; a parent whose
        only child just left loses tenant access. Historical joins
        (ParentStudent rows) are preserved so old messages / attendance
        records still show the correct parent name — the User row is
        soft-deleted so login is blocked and notifications stop firing.
        """
        from datetime import datetime, timezone

        student = await self.get_student(db, student_id)
        tenant_id = student.tenant_id

        # Snapshot the parent IDs BEFORE the student is soft-deleted —
        # the cleanup query filters by "students still active", so we
        # need the join lookup done first while the row is queryable.
        parent_ids_stmt = select(ParentStudent.parent_id).where(
            ParentStudent.student_id == student_id,
        )
        parent_ids: list[uuid.UUID] = list(
            (await db.execute(parent_ids_stmt)).scalars().all()
        )

        student.deleted_at = datetime.now(timezone.utc)
        student.is_active = False
        await db.flush()

        # Kill any pending parent-invitations for this student. Without
        # this, a link a parent hasn't clicked yet would still work,
        # then land them on a soft-deleted student.
        await self._expire_pending_invites_for_student(db, student_id)

        if parent_ids:
            await self._cleanup_orphaned_parents(db, tenant_id, parent_ids)

    async def _expire_pending_invites_for_student(
        self,
        db: AsyncSession,
        student_id: uuid.UUID,
    ) -> int:
        """Mark all PENDING parent-invitations for a student as EXPIRED.

        Called from delete_student — if we leave PENDING invites in
        place, a parent could accept one after the student's gone and
        end up linked to a soft-deleted student. Marking (rather than
        deleting) preserves the audit trail of who was invited when.
        Returns the count for logging."""
        import logging

        logger = logging.getLogger(__name__)
        stmt = select(ParentInvitation).where(
            ParentInvitation.student_id == student_id,
            ParentInvitation.status == InvitationStatus.PENDING.value,
        )
        rows = list((await db.execute(stmt)).scalars().all())
        for inv in rows:
            inv.status = InvitationStatus.EXPIRED.value
        if rows:
            await db.flush()
            logger.info(
                "Expired %d pending parent-invitation(s) for deleted student %s",
                len(rows), student_id,
            )
        return len(rows)

    async def _cleanup_orphaned_parents(
        self,
        db: AsyncSession,
        tenant_id: uuid.UUID,
        parent_ids: list[uuid.UUID],
    ) -> list[uuid.UUID]:
        """Soft-delete any parent in ``parent_ids`` who no longer has
        an active student at ``tenant_id``.

        Returns the list of user IDs that were actually deleted (for
        callers that want to log / audit / notify — currently just for
        tests). Never raises on individual failures — one bad parent
        row shouldn't stop the others from being cleaned up.
        """
        import logging
        from datetime import datetime, timezone

        logger = logging.getLogger(__name__)
        now = datetime.now(timezone.utc)
        deleted_ids: list[uuid.UUID] = []
        if not parent_ids:
            return deleted_ids

        # For each candidate parent, count how many ACTIVE students they
        # still have at this tenant. If zero, they're orphaned.
        # One query per parent is fine — this fires at most a handful of
        # times per student delete (usually 1-2 parents).
        for parent_id in parent_ids:
            try:
                still_linked_stmt = (
                    select(func.count(Student.id))
                    .join(ParentStudent, ParentStudent.student_id == Student.id)
                    .where(
                        ParentStudent.parent_id == parent_id,
                        Student.tenant_id == tenant_id,
                        Student.deleted_at.is_(None),
                    )
                )
                remaining = (await db.execute(still_linked_stmt)).scalar() or 0
                if remaining > 0:
                    continue  # sibling still enrolled — keep the parent

                parent = await db.get(User, parent_id)
                if parent is None or parent.deleted_at is not None:
                    continue  # already gone
                if parent.role != Role.PARENT.value:
                    # Defensive: never touch staff. A parent_students
                    # row for a non-parent user would be a data bug.
                    logger.warning(
                        "Refusing to orphan-clean non-parent user %s (role=%s)",
                        parent_id, parent.role,
                    )
                    continue

                parent.deleted_at = now
                parent.is_active = False
                # POPIA: their WhatsApp conversation state goes too.
                from app.services.wa_bot.conversation import delete_for_user

                await delete_for_user(db, tenant_id, parent_id)
                deleted_ids.append(parent_id)
                logger.info(
                    "Soft-deleted orphaned parent %s (%s) — no active students remain on tenant %s",
                    parent_id, parent.email, tenant_id,
                )
            except Exception:
                logger.exception(
                    "orphan-parent cleanup failed for parent %s on tenant %s",
                    parent_id, tenant_id,
                )
        if deleted_ids:
            await db.flush()
        return deleted_ids

    # ------------------------------------------------------------------
    # Permanent (hard) delete + preview
    # ------------------------------------------------------------------
    # A soft delete hides the student but every related row stays in
    # the DB — attendance, reports, invoices, R2 files, parent accounts.
    # Admins need a way to actually PURGE a student so the email and
    # phone number tied to that family become freely reusable (e.g.
    # when the family moves away and sends a sibling to a different
    # school on the same ClassUp instance). The two methods below
    # implement that: a preview that counts what would be purged, and
    # the irreversible hard delete that physically removes everything.
    #
    # DB-level ON DELETE CASCADE handles the bulk of the children
    # (attendance / reports / billing / invitations / photo+doc shares
    # / parent_students). A few FKs use SET NULL on purpose (messages,
    # accounting transactions, school_events) so the aggregate data
    # survives — those rows become anonymous after the delete.
    #
    # Orphan parents (parents whose only child at this tenant was this
    # one) are HARD-deleted here too, so their email + phone drop out
    # of the UNIQUE index and can be reused immediately.

    async def preview_student_deletion(
        self, db: AsyncSession, student_id: uuid.UUID,
    ) -> dict:
        """Return counts of every row that will be destroyed, SET NULL'd,
        or detached when ``hard_delete_student`` runs on ``student_id``.

        Powers the admin confirmation dialog so they know exactly what
        they're about to purge. Read-only — nothing changes.
        """
        from app.models import (
            AttendanceRecord, BillingInvoice, BillingPayment,
            DailyReport, Message, ParentInvitation, SchoolEvent,
        )
        from app.models.accounting import AccountingTransaction
        from app.models.photo_share import PhotoShareTag
        from app.models.document_share import DocumentShareTag

        student = await self.get_student(db, student_id)
        if not student:
            return {}

        tenant_id = student.tenant_id

        async def _count(stmt) -> int:
            return int((await db.execute(stmt)).scalar() or 0)

        counts: dict[str, int] = {}

        counts["attendance_records"] = await _count(
            select(func.count(AttendanceRecord.id)).where(
                AttendanceRecord.student_id == student_id,
            )
        )
        counts["reports"] = await _count(
            select(func.count(DailyReport.id)).where(
                DailyReport.student_id == student_id,
            )
        )
        counts["invoices"] = await _count(
            select(func.count(BillingInvoice.id)).where(
                BillingInvoice.student_id == student_id,
            )
        )
        counts["payments"] = await _count(
            select(func.count(BillingPayment.id)).where(
                BillingPayment.student_id == student_id,
            )
        )
        counts["pending_invitations"] = await _count(
            select(func.count(ParentInvitation.id)).where(
                ParentInvitation.student_id == student_id,
            )
        )
        counts["photos_shared"] = await _count(
            select(func.count(PhotoShareTag.id)).where(
                PhotoShareTag.student_id == student_id,
            )
        )
        counts["documents_shared"] = await _count(
            select(func.count(DocumentShareTag.id)).where(
                DocumentShareTag.student_id == student_id,
            )
        )
        # SET NULL — these rows aren't deleted, their student_id just
        # goes to NULL. We report them so the admin isn't surprised.
        counts["messages_mentioning"] = await _count(
            select(func.count(Message.id)).where(
                Message.student_id == student_id,
            )
        )
        counts["accounting_entries_anonymised"] = await _count(
            select(func.count(AccountingTransaction.id)).where(
                AccountingTransaction.student_id == student_id,
            )
        )
        counts["student_events_detached"] = await _count(
            select(func.count(SchoolEvent.id)).where(
                SchoolEvent.student_id == student_id,
            )
        )

        # Parents + which will be fully removed vs kept
        parent_ids_stmt = select(ParentStudent.parent_id).where(
            ParentStudent.student_id == student_id,
        )
        parent_ids = list((await db.execute(parent_ids_stmt)).scalars().all())

        parents_to_remove: list[dict] = []
        parents_kept: list[dict] = []
        for pid in parent_ids:
            parent = await db.get(User, pid)
            if parent is None or parent.deleted_at is not None:
                continue
            # Count OTHER active children of this parent on this tenant
            other = (await db.execute(
                select(func.count(Student.id))
                .join(ParentStudent, ParentStudent.student_id == Student.id)
                .where(
                    ParentStudent.parent_id == pid,
                    ParentStudent.student_id != student_id,
                    Student.tenant_id == tenant_id,
                    Student.deleted_at.is_(None),
                )
            )).scalar() or 0
            info = {
                "id": str(parent.id),
                "name": f"{parent.first_name} {parent.last_name}".strip(),
                "email": parent.email,
                "phone": parent.phone,
                "other_children": int(other),
            }
            if other == 0:
                parents_to_remove.append(info)
            else:
                parents_kept.append(info)

        counts["parents_removed"] = len(parents_to_remove)
        counts["parents_kept"] = len(parents_kept)

        return {
            # F-20: invoices and payments are never purged with a student.
            "blocked_reason": self._financial_block_reason(
                counts["invoices"], counts["payments"]
            ),
            "student": {
                "id": str(student.id),
                "name": f"{student.first_name} {student.last_name}".strip(),
                "class_name": (
                    student.school_class.name if student.school_class else None
                ),
            },
            "counts": counts,
            "parents_to_remove": parents_to_remove,
            "parents_kept": parents_kept,
        }

    @staticmethod
    def _financial_block_reason(invoices: int, payments: int) -> str | None:
        """Why a student can't be purged, or None (F-20).

        Invoices and payments are financial records with their own
        retention rules, so they never vanish with the student (the FKs
        refuse it too). Such a student is set to Inactive instead.
        """
        if not invoices and not payments:
            return None
        parts = []
        if invoices:
            parts.append(f"{invoices} invoice{'s' if invoices != 1 else ''}")
        if payments:
            parts.append(f"{payments} payment{'s' if payments != 1 else ''}")
        return (
            f"This student has {' and '.join(parts)} on record. Financial "
            "records are kept, so the student can't be permanently deleted. "
            "Set the student to Inactive instead."
        )

    async def _financial_record_counts(
        self, db: AsyncSession, student_id: uuid.UUID,
    ) -> tuple[int, int]:
        """Invoices and payments for the student, soft-deleted ones included
        (the foreign keys still point at the student)."""
        from app.models import BillingInvoice, BillingPayment

        invoices = (await db.execute(
            select(func.count(BillingInvoice.id)).where(
                BillingInvoice.student_id == student_id,
            )
        )).scalar() or 0
        payments = (await db.execute(
            select(func.count(BillingPayment.id)).where(
                BillingPayment.student_id == student_id,
            )
        )).scalar() or 0
        return int(invoices), int(payments)

    async def hard_delete_student(
        self, db: AsyncSession, student_id: uuid.UUID,
    ) -> dict:
        """Permanently remove a student and every child row that doesn't
        belong anywhere else, plus any orphaned parent accounts.

        Returns a summary of what was deleted, suitable for the audit
        log + the toast the admin sees. The DB does most of the work
        via ON DELETE CASCADE; this method just orchestrates and
        handles the pieces the DB can't infer (orphan parents, files).

        Refused (ConflictException, 409) when the student has any invoice
        or payment: financial records are never purged (F-20).

        **Irreversible** — the row and every ``ondelete='CASCADE'``
        descendant are gone. Rows with ``ondelete='SET NULL'`` on their
        ``student_id`` FK (messages, accounting_transactions,
        school_events) survive with the FK nulled, so aggregate numbers
        and audit trails stay intact.
        """
        import logging
        from sqlalchemy import delete
        from app.models import (
            FileEntity, ParentInvitation,
        )

        logger = logging.getLogger(__name__)

        student = await self.get_student(db, student_id)
        if student is None:
            raise ValueError(f"Student {student_id} not found")
        tenant_id = student.tenant_id
        student_name = f"{student.first_name} {student.last_name}".strip()

        reason = self._financial_block_reason(
            *(await self._financial_record_counts(db, student_id))
        )
        if reason:
            raise ConflictException(reason)

        # Snapshot parent IDs BEFORE delete — the parent_students rows
        # vanish with the student (CASCADE) so we can't query them after.
        parent_ids = list((await db.execute(
            select(ParentStudent.parent_id).where(
                ParentStudent.student_id == student_id,
            )
        )).scalars().all())

        # Best-effort R2 cleanup for files uploaded for this student
        # (e.g. report photos). The FileEntity rows will CASCADE on
        # anything that still references them, but the physical bytes
        # in R2 only get removed if we ask explicitly.
        # NOTE: We don't fail the delete if R2 is unreachable — the DB
        # purge still happens and the orphan R2 objects can be
        # garbage-collected later.
        try:
            file_rows = (await db.execute(
                select(FileEntity).where(
                    FileEntity.tenant_id == tenant_id,
                )
            )).scalars().all()
            # TODO: filter by student_id once FileEntity gets a student_id FK.
            # For now this is best-effort — we leave R2 bytes for the
            # periodic reaper. Logged so operators can tell.
            logger.info(
                "hard_delete_student: skipped R2 cleanup for %d files on tenant %s "
                "(FileEntity has no student_id FK — periodic reaper will handle)",
                len(file_rows), tenant_id,
            )
        except Exception:
            logger.exception("hard_delete_student: R2 cleanup scan failed")

        # Explicitly delete pending invitations first. They have CASCADE
        # on student_id so the FK handles it, but being explicit here
        # keeps the orphan-parent code path clean (nothing left to
        # resurrect).
        await db.execute(
            delete(ParentInvitation).where(
                ParentInvitation.student_id == student_id,
            )
        )

        # The main event — physical DELETE of the student. DB cascades
        # take care of attendance_records, daily_reports, parent_students,
        # photo_share_recipients, document_share_recipients. Billing rows
        # never cascade (F-20); checked above.
        await db.delete(student)
        await db.flush()

        # Now hard-delete orphan parents. Their parent_students rows
        # are already gone (CASCADE from the student delete), so the
        # "no active children on this tenant" check will correctly
        # find zero.
        parents_removed = await self._hard_delete_orphaned_parents(
            db, tenant_id, parent_ids,
        )

        return {
            "student_name": student_name,
            "parents_removed": len(parents_removed),
        }

    async def _hard_delete_orphaned_parents(
        self,
        db: AsyncSession,
        tenant_id: uuid.UUID,
        parent_ids: list[uuid.UUID],
    ) -> list[uuid.UUID]:
        """Physically delete parent users with no remaining active
        children at ``tenant_id``. Their email + phone become reusable
        the moment this returns.

        Only deletes USERs with role=PARENT (defensive — a staff user
        hiding in parent_ids by mistake would never get purged). Logs
        + continues on individual failures.
        """
        import logging
        logger = logging.getLogger(__name__)
        deleted: list[uuid.UUID] = []

        for pid in parent_ids:
            try:
                still_linked = (await db.execute(
                    select(func.count(Student.id))
                    .join(ParentStudent, ParentStudent.student_id == Student.id)
                    .where(
                        ParentStudent.parent_id == pid,
                        Student.tenant_id == tenant_id,
                        Student.deleted_at.is_(None),
                    )
                )).scalar() or 0
                if still_linked > 0:
                    continue

                parent = await db.get(User, pid)
                if parent is None:
                    continue
                if parent.role != Role.PARENT.value:
                    logger.warning(
                        "Refusing to hard-delete non-parent user %s (role=%s)",
                        pid, parent.role,
                    )
                    continue

                parent_email = parent.email
                await db.delete(parent)
                deleted.append(pid)
                logger.info(
                    "Hard-deleted orphan parent %s (%s) on tenant %s — "
                    "email + phone are now reusable",
                    pid, parent_email, tenant_id,
                )
            except Exception:
                logger.exception(
                    "Hard-delete of orphan parent %s on tenant %s failed",
                    pid, tenant_id,
                )

        if deleted:
            await db.flush()
        return deleted

    async def get_student_parents(
        self,
        db: AsyncSession,
        student_id: uuid.UUID,
    ) -> list[tuple[User, ParentStudent]]:
        """Get parents linked to a student."""
        student = await self.get_student(db, student_id)

        query = (
            select(User, ParentStudent)
            .join(ParentStudent, ParentStudent.parent_id == User.id)
            .where(
                ParentStudent.student_id == student_id,
                User.deleted_at.is_(None),
            )
        )

        result = await db.execute(query)
        return list(result.all())

    async def link_parent(
        self,
        db: AsyncSession,
        student_id: uuid.UUID,
        data: LinkParentRequest,
    ) -> ParentStudent:
        """Link a parent to a student.

        Fires the "new child added to your profile" notification (email
        + WhatsApp mirror) after linking — the sibling flow at student-
        create time and manual admin linking both go through here.
        """
        from app.config import get_settings
        from app.models import Tenant
        from app.services.email_service import get_email_service

        tenant_id = get_tenant_id()
        student = await self.get_student(db, student_id)

        # Validate parent exists and belongs to tenant
        parent_query = select(User).where(
            User.id == data.parent_id,
            User.tenant_id == tenant_id,
            User.role == Role.PARENT,
            User.deleted_at.is_(None),
        )
        result = await db.execute(parent_query)
        parent = result.scalar_one_or_none()

        if not parent:
            raise NotFoundException("Parent")

        # Check if already linked
        existing_query = select(ParentStudent).where(
            ParentStudent.parent_id == data.parent_id,
            ParentStudent.student_id == student_id,
        )
        result = await db.execute(existing_query)
        if result.scalar_one_or_none():
            raise ConflictException("Parent is already linked to this student")

        # If setting as primary, unset other primaries
        if data.is_primary:
            await self._unset_primary_parent(db, student_id)

        link = ParentStudent(
            parent_id=data.parent_id,
            student_id=student_id,
            relationship_type=data.relationship_type,
            is_primary=data.is_primary,
        )

        db.add(link)
        await db.flush()
        await db.refresh(link)

        tenant = await db.get(Tenant, tenant_id)
        await self._notify_parent_new_child(
            db, parent,
            tenant.name if tenant else "your school",
            f"{student.first_name} {student.last_name}",
            get_email_service(),
            get_settings(),
            student_id=student.id,
        )

        return link

    async def unlink_parent(
        self,
        db: AsyncSession,
        student_id: uuid.UUID,
        parent_id: uuid.UUID,
    ) -> None:
        """Unlink a parent from a student.

        Runs the same orphan-cleanup as delete_student: if unlinking
        this parent leaves them with no active students on this tenant,
        their account is soft-deleted (POPIA-friendly: we stop
        processing their data once the reason we had it is gone).
        Historical ParentStudent rows for OTHER students are untouched.
        """
        student = await self.get_student(db, student_id)
        tenant_id = student.tenant_id

        query = select(ParentStudent).where(
            ParentStudent.parent_id == parent_id,
            ParentStudent.student_id == student_id,
        )
        result = await db.execute(query)
        link = result.scalar_one_or_none()

        if not link:
            raise NotFoundException("Parent-student link")

        await db.delete(link)
        await db.flush()

        # After the link is gone, check if the parent has any other
        # active students. If not, their account has no reason to exist.
        await self._cleanup_orphaned_parents(db, tenant_id, [parent_id])

    async def get_my_children(
        self,
        db: AsyncSession,
        parent_id: uuid.UUID,
        light: bool = False,
    ) -> list[Student]:
        """Get students linked to a parent (for parent users).

        ``light=True`` (the list page) loads only the class and its grade
        level, not the rest of each student's eager graph.
        """
        tenant_id = get_tenant_id()
        query = (
            select(Student)
            .join(ParentStudent, ParentStudent.student_id == Student.id)
            .where(
                ParentStudent.parent_id == parent_id,
                Student.tenant_id == tenant_id,
                Student.deleted_at.is_(None),
            )
        )
        if light:
            query = query.options(
                lazyload("*"),
                selectinload(Student.school_class).options(
                    lazyload("*"),
                    selectinload(SchoolClass.grade_level_rel).lazyload("*"),
                ),
            )
        else:
            query = query.options(
                selectinload(Student.school_class).selectinload(SchoolClass.grade_level_rel)
            )

        result = await db.execute(query)
        return list(result.scalars().all())

    async def _ensure_teacher_may_place(
        self, db: AsyncSession, class_id: uuid.UUID | None,
    ) -> None:
        """Teachers may only place students in (or move them between)
        classes they teach; admins are unrestricted."""
        if get_current_user_role() != Role.TEACHER.value:
            return
        if class_id is not None:
            owned = (await db.execute(
                teacher_class_ids(get_current_user_id()).where(TeacherClass.class_id == class_id)
            )).first()
            if owned is not None:
                return
        raise ForbiddenException("Teachers can only place students in their own classes")

    async def _validate_class(
        self,
        db: AsyncSession,
        class_id: uuid.UUID,
    ) -> SchoolClass:
        """Validate that a class exists and belongs to the tenant."""
        tenant_id = get_tenant_id()

        query = select(SchoolClass).where(
            SchoolClass.id == class_id,
            SchoolClass.tenant_id == tenant_id,
            SchoolClass.deleted_at.is_(None),
        )
        result = await db.execute(query)
        school_class = result.scalar_one_or_none()

        if not school_class:
            raise NotFoundException("Class")

        return school_class

    async def _unset_primary_parent(
        self,
        db: AsyncSession,
        student_id: uuid.UUID,
    ) -> None:
        """Unset primary flag on all parent links for a student."""
        query = select(ParentStudent).where(
            ParentStudent.student_id == student_id,
            ParentStudent.is_primary == True,
        )
        result = await db.execute(query)
        for link in result.scalars():
            link.is_primary = False


def get_student_service() -> StudentService:
    """Get student service instance."""
    return StudentService()
