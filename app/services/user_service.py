"""User service for CRUD operations."""

import secrets
import uuid

from passlib.context import CryptContext
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.exceptions import ConflictException, NotFoundException
from app.models import User
from app.models.school_class import TeacherClass
from app.models.user import Role
from app.utils.security import hash_password
from app.utils.tenant_context import get_tenant_id

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


class UserService:
    """Service for managing users."""

    async def get_users_by_role(
        self,
        db: AsyncSession,
        role: Role | str,
    ) -> list[User]:
        """Get all users with a specific role in the current tenant."""
        tenant_id = get_tenant_id()

        role_value = role.value if isinstance(role, Role) else role

        query = select(User).where(
            User.tenant_id == tenant_id,
            User.role == role_value,
            User.deleted_at.is_(None),
            User.is_active == True,
        ).order_by(User.first_name, User.last_name)

        result = await db.execute(query)
        return list(result.scalars().all())

    async def get_user(
        self,
        db: AsyncSession,
        user_id: uuid.UUID,
    ) -> User:
        """Get a single user by ID."""
        tenant_id = get_tenant_id()

        query = (
            select(User)
            .where(
                User.id == user_id,
                User.tenant_id == tenant_id,
                User.deleted_at.is_(None),
            )
            .options(
                selectinload(User.teacher_classes).selectinload(TeacherClass.school_class),
            )
        )

        result = await db.execute(query)
        user = result.scalar_one_or_none()

        if not user:
            raise NotFoundException("User")

        return user

    async def get_teachers(
        self,
        db: AsyncSession,
    ) -> list[User]:
        """Get all teachers in the current tenant."""
        return await self.get_users_by_role(db, Role.TEACHER)

    async def get_parents(
        self,
        db: AsyncSession,
    ) -> list[User]:
        """Get all parents in the current tenant."""
        return await self.get_users_by_role(db, Role.PARENT)

    async def get_teachers_paginated(
        self,
        db: AsyncSession,
        search: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[User], int]:
        """Get teachers with pagination and optional search."""
        tenant_id = get_tenant_id()

        base_filter = [
            User.tenant_id == tenant_id,
            User.role == Role.TEACHER.value,
            User.deleted_at.is_(None),
        ]

        if search:
            search_term = f"%{search}%"
            base_filter.append(
                (User.first_name.ilike(search_term))
                | (User.last_name.ilike(search_term))
                | (User.email.ilike(search_term))
            )

        # Count
        count_query = select(func.count(User.id)).where(*base_filter)
        total = (await db.execute(count_query)).scalar() or 0

        # Fetch
        query = (
            select(User)
            .where(*base_filter)
            .options(
                selectinload(User.teacher_classes).selectinload(TeacherClass.school_class),
            )
            .order_by(User.first_name, User.last_name)
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        result = await db.execute(query)

        return list(result.scalars().all()), total

    async def get_parents_paginated(
        self,
        db: AsyncSession,
        search: str | None = None,
        limit: int = 20,
    ) -> list[User]:
        """Search parents in the current tenant by name or email.

        Used by the admin's "invite parent" typeahead — as the admin
        types, we surface matching existing parents so they can be
        linked to a new student with a single click instead of going
        through the full invitation flow. Eager-loads parent_students
        + student so the UI can show which children each parent is
        already linked to (that's the context that makes the match
        confirmable — "yes, that's the same Jane Doe, parent of
        Sarah Moyo in Grade 3B").

        Returns UP TO ``limit`` matches. Not paginated with
        offset/count — a typeahead only ever needs the top 10.
        """
        from app.models.student import ParentStudent, Student

        tenant_id = get_tenant_id()

        base_filter = [
            User.tenant_id == tenant_id,
            User.role == Role.PARENT.value,
            User.deleted_at.is_(None),
            User.is_active.is_(True),
        ]

        if search:
            term = f"%{search.strip()}%"
            base_filter.append(
                (User.first_name.ilike(term))
                | (User.last_name.ilike(term))
                | (User.email.ilike(term))
                | (User.phone.ilike(term))
            )

        query = (
            select(User)
            .where(*base_filter)
            .options(
                selectinload(User.parent_students).selectinload(
                    ParentStudent.student
                ),
            )
            .order_by(User.first_name, User.last_name)
            .limit(limit)
        )
        result = await db.execute(query)
        return list(result.scalars().all())

    async def create_teacher(
        self,
        db: AsyncSession,
        first_name: str,
        last_name: str,
        email: str,
        phone: str | None = None,
    ) -> User:
        """Create a new teacher account with a temporary password."""
        tenant_id = get_tenant_id()
        email = email.lower().strip()

        # Check if email already exists in this tenant
        existing = await db.execute(
            select(User).where(
                User.tenant_id == tenant_id,
                User.email == email,
                User.deleted_at.is_(None),
            )
        )
        if existing.scalar_one_or_none():
            raise ConflictException("A user with this email already exists")

        temp_password = secrets.token_urlsafe(12)

        user = User(
            tenant_id=tenant_id,
            email=email,
            password_hash=pwd_context.hash(temp_password),
            first_name=first_name.strip(),
            last_name=last_name.strip(),
            phone=phone.strip() if phone else None,
            role=Role.TEACHER.value,
        )
        db.add(user)
        await db.commit()
        await db.refresh(user)

        # TODO: Send welcome email with password reset link

        return user

    async def update_teacher(
        self,
        db: AsyncSession,
        teacher_id: uuid.UUID,
        first_name: str | None = None,
        last_name: str | None = None,
        email: str | None = None,
        phone: str | None = ...,
    ) -> User:
        """Update a teacher's details."""
        teacher = await self.get_user(db, teacher_id)
        if teacher.role != Role.TEACHER.value:
            raise NotFoundException("Teacher")

        if first_name is not None:
            teacher.first_name = first_name.strip()
        if last_name is not None:
            teacher.last_name = last_name.strip()
        if email is not None:
            email = email.lower().strip()
            if email != teacher.email:
                tenant_id = get_tenant_id()
                existing = await db.execute(
                    select(User).where(
                        User.tenant_id == tenant_id,
                        User.email == email,
                        User.deleted_at.is_(None),
                        User.id != teacher_id,
                    )
                )
                if existing.scalar_one_or_none():
                    raise ConflictException("A user with this email already exists")
                teacher.email = email
        if phone is not ...:
            teacher.phone = phone.strip() if phone else None

        await db.commit()
        await db.refresh(teacher)
        return teacher

    async def deactivate_teacher(
        self,
        db: AsyncSession,
        teacher_id: uuid.UUID,
    ) -> User:
        """Deactivate a teacher account.

        Also strips the teacher's active assignments so they stop
        showing up as the class teacher / subject specialist on live
        class detail pages. Historical records (attendance rows,
        finalized reports, messages they sent) stay intact because
        those tables reference teacher_id directly, not through
        teacher_classes / class_subject_teachers.

        Re-activating is a plain is_active flip — the admin re-assigns
        them to their classes afresh (safer than magically restoring
        the pre-deactivation state when roster has moved on).
        """
        from sqlalchemy import delete as _delete
        from app.models.school_class import TeacherClass
        from app.models.academic import ClassSubjectTeacher

        teacher = await self.get_user(db, teacher_id)
        if teacher.role != Role.TEACHER.value:
            raise NotFoundException("Teacher")
        teacher.is_active = False

        # Drop live assignments — pickers already filter is_active,
        # but the rows themselves also need to go so class detail,
        # dashboards, and auto-notifications stop treating them as
        # the current owner.
        await db.execute(_delete(TeacherClass).where(
            TeacherClass.teacher_id == teacher_id,
        ))
        await db.execute(_delete(ClassSubjectTeacher).where(
            ClassSubjectTeacher.teacher_id == teacher_id,
        ))

        await db.commit()
        await db.refresh(teacher)
        return teacher

    async def activate_teacher(
        self,
        db: AsyncSession,
        teacher_id: uuid.UUID,
    ) -> User:
        """Activate a teacher account."""
        teacher = await self.get_user(db, teacher_id)
        if teacher.role != Role.TEACHER.value:
            raise NotFoundException("Teacher")
        teacher.is_active = True
        await db.commit()
        await db.refresh(teacher)
        return teacher

    async def delete_teacher(
        self,
        db: AsyncSession,
        teacher_id: uuid.UUID,
    ) -> User:
        """Hard-delete a teacher.

        Soft-delete via ``deleted_at`` so historical records that
        reference ``teacher_id`` (attendance.recorded_by, reports.created_by,
        messages.sender_id, etc.) keep their foreign keys valid — the
        admin just stops seeing the teacher anywhere in the UI.

        Also strips every TeacherClass + ClassSubjectTeacher row (the
        deactivate path already does this; we duplicate because an
        admin may delete without first deactivating), the teacher's
        pending invitation if any, and clears their session.
        """
        from datetime import datetime
        from sqlalchemy import delete as _delete
        from app.models.school_class import TeacherClass
        from app.models.academic import ClassSubjectTeacher
        from app.models.teacher_invitation import TeacherInvitation

        teacher = await self.get_user(db, teacher_id)
        if teacher.role != Role.TEACHER.value:
            raise NotFoundException("Teacher")

        await db.execute(_delete(TeacherClass).where(
            TeacherClass.teacher_id == teacher_id,
        ))
        await db.execute(_delete(ClassSubjectTeacher).where(
            ClassSubjectTeacher.teacher_id == teacher_id,
        ))
        # Any pending invitation using the same email becomes orphaned —
        # cancel it so the admin can re-invite with a clean slate.
        await db.execute(_delete(TeacherInvitation).where(
            TeacherInvitation.email == teacher.email,
            TeacherInvitation.status == "PENDING",
        ))

        teacher.is_active = False
        teacher.deleted_at = datetime.utcnow()
        await db.commit()
        await db.refresh(teacher)
        return teacher

    async def admin_set_password(
        self,
        db: AsyncSession,
        teacher_id: uuid.UUID,
        new_password: str,
    ) -> User:
        """Admin sets a new password for a teacher."""
        teacher = await self.get_user(db, teacher_id)
        if teacher.role != Role.TEACHER.value:
            raise NotFoundException("Teacher")
        teacher.password_hash = hash_password(new_password)
        await db.commit()
        await db.refresh(teacher)
        return teacher

    # =========================================================================
    # Parent management (admin-side)
    #
    # Symmetric with the teacher block above — every mutation guards on
    # role == PARENT so a stray call can't corrupt a teacher or staff
    # user through this surface. Kept separate rather than role-generic
    # because parent flows have subtly different rules (WhatsApp opt-in,
    # child linkage, invitation lifecycle) that a generic update would
    # blur.
    # =========================================================================

    async def list_parents(
        self,
        db: AsyncSession,
        search: str | None = None,
        include_inactive: bool = False,
        opted_in_only: bool = False,
        page: int = 1,
        page_size: int = 25,
    ) -> tuple[list[User], int]:
        """List parents on the current tenant with pagination + total count.

        Distinct from ``get_parents_paginated`` (the typeahead) — this
        one is the admin's full management list: pagination, filters,
        the full User row plus eager-loaded children.
        """
        from app.models.student import ParentStudent

        tenant_id = get_tenant_id()

        filters = [
            User.tenant_id == tenant_id,
            User.role == Role.PARENT.value,
            User.deleted_at.is_(None),
        ]
        if not include_inactive:
            filters.append(User.is_active.is_(True))
        if opted_in_only:
            filters.append(User.whatsapp_opted_in.is_(True))
        if search:
            term = f"%{search.strip()}%"
            filters.append(
                (User.first_name.ilike(term))
                | (User.last_name.ilike(term))
                | (User.email.ilike(term))
                | (User.phone.ilike(term))
                | (User.whatsapp_phone.ilike(term))
            )

        count_q = select(func.count(User.id)).where(*filters)
        total = (await db.execute(count_q)).scalar() or 0

        query = (
            select(User)
            .where(*filters)
            .options(
                selectinload(User.parent_students).selectinload(
                    ParentStudent.student
                ),
            )
            .order_by(User.first_name, User.last_name)
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        result = await db.execute(query)
        return list(result.scalars().all()), total

    async def get_parent(self, db: AsyncSession, parent_id: uuid.UUID) -> User:
        """Return one parent (with children eager-loaded). 404 if the
        target isn't a PARENT on this tenant — guards against a caller
        passing a teacher/admin id and mutating the wrong row through
        the parent endpoints."""
        from app.models.student import ParentStudent

        tenant_id = get_tenant_id()
        stmt = (
            select(User)
            .where(
                User.id == parent_id,
                User.tenant_id == tenant_id,
                User.role == Role.PARENT.value,
                User.deleted_at.is_(None),
            )
            .options(
                selectinload(User.parent_students).selectinload(
                    ParentStudent.student
                ),
            )
        )
        parent = (await db.execute(stmt)).scalar_one_or_none()
        if parent is None:
            raise NotFoundException("Parent")
        return parent

    async def update_parent(
        self,
        db: AsyncSession,
        parent_id: uuid.UUID,
        first_name: str | None = None,
        last_name: str | None = None,
        email: str | None = None,
        phone: str | None = ...,
        whatsapp_phone: str | None = ...,
        whatsapp_opted_in: bool | None = None,
        language: str | None = None,
    ) -> User:
        """Admin edits a parent's profile on their behalf. Same email-
        uniqueness rule as the teacher path. ``phone`` and
        ``whatsapp_phone`` use the sentinel `...` to distinguish
        "clear to NULL" from "leave alone" — a plain ``None`` clears
        the field."""
        parent = await self.get_parent(db, parent_id)

        if first_name is not None:
            parent.first_name = first_name.strip()
        if last_name is not None:
            parent.last_name = last_name.strip()
        if email is not None:
            email = email.lower().strip()
            if email != parent.email:
                tenant_id = get_tenant_id()
                existing = await db.execute(
                    select(User).where(
                        User.tenant_id == tenant_id,
                        User.email == email,
                        User.deleted_at.is_(None),
                        User.id != parent_id,
                    )
                )
                if existing.scalar_one_or_none():
                    raise ConflictException("A user with this email already exists")
                parent.email = email
        if phone is not ...:
            parent.phone = phone.strip() if phone else None
        # An admin-entered number is never "verified": a change clears the
        # parent's proof of possession until they connect it themselves
        # (Profile → WhatsApp, F-02). Notification templates still go to it.
        from app.services.whatsapp_verification import admin_set_whatsapp_phone
        if whatsapp_phone is not ...:
            admin_set_whatsapp_phone(parent, whatsapp_phone)
        if whatsapp_opted_in is not None:
            # If the admin flips opt-in ON but there's no whatsapp_phone,
            # fall back to the regular phone so the flag actually means
            # something. Silent on the outbound gate side.
            if whatsapp_opted_in and not parent.whatsapp_phone and parent.phone:
                admin_set_whatsapp_phone(parent, parent.phone)
            parent.whatsapp_opted_in = whatsapp_opted_in
        if language is not None:
            # Afrikaans only for South African schools; others get English.
            from app.models.tenant import Tenant
            from app.services.jurisdiction_service import restrict_language, tenant_languages
            tenant = await db.get(Tenant, parent.tenant_id)
            parent.language = restrict_language(language, await tenant_languages(db, tenant))

        await db.commit()
        await db.refresh(parent)
        return parent

    async def deactivate_parent(
        self, db: AsyncSession, parent_id: uuid.UUID
    ) -> User:
        parent = await self.get_parent(db, parent_id)
        parent.is_active = False
        await db.commit()
        await db.refresh(parent)
        return parent

    async def activate_parent(
        self, db: AsyncSession, parent_id: uuid.UUID
    ) -> User:
        parent = await self.get_parent(db, parent_id)
        parent.is_active = True
        await db.commit()
        await db.refresh(parent)
        return parent

    async def admin_set_parent_password(
        self, db: AsyncSession, parent_id: uuid.UUID, new_password: str
    ) -> User:
        parent = await self.get_parent(db, parent_id)
        parent.password_hash = hash_password(new_password)
        await db.commit()
        await db.refresh(parent)
        return parent

    async def count_users_by_role(
        self,
        db: AsyncSession,
        role: Role | str,
    ) -> int:
        """Count users with a specific role in the current tenant."""
        tenant_id = get_tenant_id()
        role_value = role.value if isinstance(role, Role) else role

        query = select(func.count(User.id)).where(
            User.tenant_id == tenant_id,
            User.role == role_value,
            User.deleted_at.is_(None),
            User.is_active == True,
        )
        result = await db.execute(query)
        return result.scalar() or 0


def get_user_service() -> UserService:
    """Get user service instance."""
    return UserService()
