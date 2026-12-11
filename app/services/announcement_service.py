"""Announcement service for managing school/class announcements."""

import logging
import uuid
from datetime import datetime, timezone

from sqlalchemy import and_, false, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.announcement import Announcement, AnnouncementDismissal, AnnouncementSeverity
from app.models.school_class import TeacherClass
from app.models.student import ParentStudent, Student
from app.models.user import User
from app.utils.access_scope import child_was_in_class, parent_still_has_child
from app.utils.tenant_context import get_current_user_id, get_current_user_role, get_tenant_id

logger = logging.getLogger(__name__)


class AnnouncementService:
    """Service for managing announcements."""

    async def create_announcement(
        self,
        db: AsyncSession,
        data: dict,
    ) -> Announcement:
        """Create a new announcement."""
        user_id = get_current_user_id()
        role = get_current_user_role()

        # Permission checks
        if data["level"] == "SCHOOL" and role not in ("SUPER_ADMIN", "SCHOOL_ADMIN"):
            from app.exceptions import ForbiddenException
            raise ForbiddenException("Only school admins can create school-wide announcements")

        if data["level"] == "CLASS" and role == "TEACHER":
            # Verify teacher is assigned to the class
            result = await db.execute(
                select(TeacherClass).where(
                    TeacherClass.teacher_id == user_id,
                    TeacherClass.class_id == data["class_id"],
                )
            )
            if not result.scalar_one_or_none():
                from app.exceptions import ForbiddenException
                raise ForbiddenException("You are not assigned to this class")

        announcement = await self.insert_announcement(db, data, created_by=user_id)

        from app.services import notification_outbox_service as outbox

        await db.commit()
        await outbox.kick_pending(db)
        return announcement

    async def insert_announcement(
        self,
        db: AsyncSession,
        data: dict,
        *,
        created_by: uuid.UUID,
        automation_run_id: uuid.UUID | None = None,
    ) -> Announcement:
        """Write the announcement and queue its notifications in the
        caller's transaction (no permission check, no commit). Used by
        ``create_announcement`` and by calendar automations."""
        from app.services import notification_outbox_service as outbox

        announcement = Announcement(
            tenant_id=get_tenant_id(),
            title=data["title"],
            body=data["body"],
            level=data["level"],
            severity=data.get("severity", "INFO"),
            class_id=data.get("class_id"),
            expires_at=data.get("expires_at"),
            is_pinned=data.get("is_pinned", False),
            created_by=created_by,
            automation_run_id=automation_run_id,
        )
        db.add(announcement)
        await db.flush()
        await db.refresh(announcement)

        # In-app rows and the email / WhatsApp outbox rows are written in
        # the same transaction as the announcement (sent after commit by the
        # outbox job). A failure here never fails the create: the savepoint
        # undoes only the notifications.
        try:
            async with db.begin_nested():
                await self._send_notifications(db, announcement)
        except Exception as e:
            outbox.forget_pending(db)
            logger.error(f"Failed to queue announcement notifications: {e}")
        return announcement

    async def get_announcement(
        self,
        db: AsyncSession,
        announcement_id: uuid.UUID,
    ) -> Announcement:
        """Get a single announcement by ID."""
        tenant_id = get_tenant_id()

        query = select(Announcement).where(
            Announcement.id == announcement_id,
            Announcement.tenant_id == tenant_id,
            Announcement.deleted_at.is_(None),
        )
        query = await self._scope_to_viewer(db, query)
        result = await db.execute(query)
        announcement = result.scalar_one_or_none()

        if not announcement:
            from app.exceptions import NotFoundException
            raise NotFoundException("Announcement not found")

        return announcement

    async def get_announcements(
        self,
        db: AsyncSession,
        level: str | None = None,
        severity: str | None = None,
        class_id: uuid.UUID | None = None,
        active_only: bool = False,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[Announcement], int]:
        """Get paginated announcements with optional filters, scoped by role."""
        tenant_id = get_tenant_id()

        query = select(Announcement).where(
            Announcement.tenant_id == tenant_id,
            Announcement.deleted_at.is_(None),
        )
        query = await self._scope_to_viewer(db, query)

        # Apply filters
        if level:
            query = query.where(Announcement.level == level)
        if severity:
            query = query.where(Announcement.severity == severity)
        if class_id:
            query = query.where(Announcement.class_id == class_id)
        if active_only:
            query = query.where(
                or_(
                    Announcement.expires_at.is_(None),
                    Announcement.expires_at > datetime.now(timezone.utc),
                )
            )

        # Count
        count_query = select(func.count()).select_from(query.subquery())
        total = (await db.execute(count_query)).scalar() or 0

        # Order and paginate
        query = query.order_by(
            Announcement.is_pinned.desc(),
            Announcement.created_at.desc(),
        )
        query = query.offset((page - 1) * page_size).limit(page_size)

        result = await db.execute(query)
        announcements = list(result.scalars().all())

        return announcements, total

    async def _scope_to_viewer(self, db: AsyncSession, query):
        """Teachers: SCHOOL-level + their classes. Parents: SCHOOL-level +
        their children's classes. Admins: unrestricted."""
        role = get_current_user_role()
        if role == "TEACHER":
            class_ids = await self._get_teacher_class_ids(db, get_current_user_id())
        elif role == "PARENT":
            return query.where(or_(
                Announcement.level == "SCHOOL",
                child_was_in_class(
                    get_current_user_id(), Announcement.class_id, Announcement.created_at),
            ))
        else:
            return query
        return query.where(
            or_(
                Announcement.level == "SCHOOL",
                Announcement.class_id.in_(class_ids) if class_ids else false(),
            )
        )

    async def get_active_announcements(
        self,
        db: AsyncSession,
        user_id: uuid.UUID,
        class_ids: list[uuid.UUID],
    ) -> list[Announcement]:
        """Get active, non-dismissed announcements for dashboard banners."""
        tenant_id = get_tenant_id()

        # Subquery for dismissed announcement IDs
        dismissed_subq = (
            select(AnnouncementDismissal.announcement_id)
            .where(AnnouncementDismissal.user_id == user_id)
            .subquery()
        )

        query = select(Announcement).where(
            Announcement.tenant_id == tenant_id,
            Announcement.deleted_at.is_(None),
            or_(
                Announcement.expires_at.is_(None),
                Announcement.expires_at > datetime.now(timezone.utc),
            ),
            Announcement.id.notin_(select(dismissed_subq)),
        )

        # Filter by scope: SCHOOL-level OR CLASS-level for user's classes
        if class_ids:
            query = query.where(
                or_(
                    Announcement.level == "SCHOOL",
                    Announcement.class_id.in_(class_ids),
                )
            )
        else:
            query = query.where(Announcement.level == "SCHOOL")

        # Order by severity (EMERGENCY first), then pinned, then date
        # Use CASE for severity ordering
        from sqlalchemy import case
        severity_order = case(
            (Announcement.severity == "EMERGENCY", 0),
            (Announcement.severity == "URGENT", 1),
            (Announcement.severity == "WARNING", 2),
            else_=3,
        )
        query = query.order_by(
            severity_order,
            Announcement.is_pinned.desc(),
            Announcement.created_at.desc(),
        )

        result = await db.execute(query)
        return list(result.scalars().all())

    async def update_announcement(
        self,
        db: AsyncSession,
        announcement_id: uuid.UUID,
        data: dict,
    ) -> Announcement:
        """Update an announcement."""
        announcement = await self.get_announcement(db, announcement_id)

        user_id = get_current_user_id()
        role = get_current_user_role()

        # Only creator or SCHOOL_ADMIN can update
        if announcement.created_by != user_id and role not in ("SUPER_ADMIN", "SCHOOL_ADMIN"):
            from app.exceptions import ForbiddenException
            raise ForbiddenException("You don't have permission to update this announcement")

        for key, value in data.items():
            if value is not None and hasattr(announcement, key):
                setattr(announcement, key, value)

        await db.commit()
        await db.refresh(announcement)
        return announcement

    async def delete_announcement(
        self,
        db: AsyncSession,
        announcement_id: uuid.UUID,
    ) -> bool:
        """Soft-delete an announcement."""
        announcement = await self.get_announcement(db, announcement_id)

        user_id = get_current_user_id()
        role = get_current_user_role()

        if announcement.created_by != user_id and role not in ("SUPER_ADMIN", "SCHOOL_ADMIN"):
            from app.exceptions import ForbiddenException
            raise ForbiddenException("You don't have permission to delete this announcement")

        announcement.deleted_at = datetime.now(timezone.utc)
        await db.commit()
        return True

    async def dismiss_announcement(
        self,
        db: AsyncSession,
        announcement_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> bool:
        """Dismiss an announcement for a user."""
        # Verify announcement exists
        await self.get_announcement(db, announcement_id)

        dismissal = AnnouncementDismissal(
            announcement_id=announcement_id,
            user_id=user_id,
        )

        try:
            db.add(dismissal)
            await db.commit()
        except IntegrityError:
            # Already dismissed — no-op
            await db.rollback()

        return True

    # ============== Private Helpers ==============

    async def _get_teacher_class_ids(
        self,
        db: AsyncSession,
        user_id: uuid.UUID,
    ) -> list[uuid.UUID]:
        """Get class IDs assigned to a teacher."""
        result = await db.execute(
            select(TeacherClass.class_id).where(TeacherClass.teacher_id == user_id)
        )
        return [row[0] for row in result.all()]

    async def _get_parent_class_ids(
        self,
        db: AsyncSession,
        user_id: uuid.UUID,
    ) -> list[uuid.UUID]:
        """Get class IDs of a parent's children."""
        result = await db.execute(
            select(Student.class_id)
            .join(ParentStudent, ParentStudent.student_id == Student.id)
            .where(
                ParentStudent.parent_id == user_id,
                Student.class_id.isnot(None),
                Student.deleted_at.is_(None),
                Student.is_active == True,
            )
            .distinct()
        )
        return [row[0] for row in result.all()]

    async def _get_recipient_user_ids(
        self,
        db: AsyncSession,
        announcement: Announcement,
    ) -> list[uuid.UUID]:
        """Determine notification recipients based on announcement level."""
        tenant_id = get_tenant_id()

        if announcement.level == "SCHOOL":
            # All active tenant users
            result = await db.execute(
                select(User.id).where(
                    User.tenant_id == tenant_id,
                    User.is_active == True,
                    User.deleted_at.is_(None),
                    User.id != announcement.created_by,  # Don't notify creator
                    or_(User.role != "PARENT", parent_still_has_child(User.id)),
                )
            )
        else:
            # CLASS level: teachers of class + parents of students in class
            teacher_ids_q = select(TeacherClass.teacher_id).where(
                TeacherClass.class_id == announcement.class_id,
            )

            parent_ids_q = (
                select(ParentStudent.parent_id)
                .join(Student, Student.id == ParentStudent.student_id)
                .where(
                    Student.class_id == announcement.class_id,
                    Student.deleted_at.is_(None),
                    Student.is_active == True,
                )
            )

            result = await db.execute(
                select(User.id).where(
                    User.tenant_id == tenant_id,
                    User.is_active == True,
                    User.deleted_at.is_(None),
                    User.id != announcement.created_by,
                    or_(
                        User.id.in_(teacher_ids_q),
                        User.id.in_(parent_ids_q),
                    ),
                )
            )

        return [row[0] for row in result.all()]

    # Severities that trigger external channels (email + WhatsApp).
    # CLAUDE.md announcements spec: URGENT/EMERGENCY always external,
    # INFO/IMPORTANT stay in-app unless the tenant opts in. Previously
    # every severity fired external — a routine "picture day" INFO was
    # arriving in parents' inboxes as "[INFO] Picture day" which read
    # like spam. 2026-11-18 audit fix.
    EXTERNAL_SEVERITIES = {"URGENT", "EMERGENCY"}

    async def _send_notifications(
        self,
        db: AsyncSession,
        announcement: Announcement,
    ) -> None:
        """Write in-app notifications in one batch (and queue emails +
        WhatsApp in the notification outbox for URGENT / EMERGENCY, or
        whenever the tenant opts in to external channels for lower
        severities). Writes only; the caller commits."""
        from app.services.notification_service import get_notification_service

        recipient_ids = await self._get_recipient_user_ids(db, announcement)
        if not recipient_ids:
            return

        notification_service = get_notification_service()

        # In-app notifications — fire for every severity and regardless
        # of the recipient's email / WhatsApp preferences (owner ruling
        # Q-C4: preferences govern external channels only). URGENT /
        # EMERGENCY rows count toward the unread badge; INFO / IMPORTANT
        # rows are quiet (Q-C2).
        severity_label = announcement.severity
        title = f"[{severity_label}] {announcement.title}"
        body = announcement.body[:200] + ("..." if len(announcement.body) > 200 else "")
        notification_type = (
            "ANNOUNCEMENT_URGENT"
            if str(severity_label).upper() in self.EXTERNAL_SEVERITIES
            else "ANNOUNCEMENT"
        )

        await notification_service.create_bulk_notifications(
            db=db,
            user_ids=recipient_ids,
            title=title,
            body=body,
            notification_type=notification_type,
            reference_type="announcement",
            reference_id=announcement.id,
            commit=False,
        )

        # Decide external-channel dispatch: URGENT/EMERGENCY always on,
        # INFO/IMPORTANT only if the tenant explicitly opts in via
        # settings.announcements.send_external_on_low_severity (future
        # knob; defaults False so routine announcements stay in-app).
        severity_upper = str(severity_label).upper()
        from app.models.tenant import Tenant
        tenant = await db.get(Tenant, announcement.tenant_id)
        tenant_name = tenant.name if tenant else "ClassUp"
        opt_in_low = bool(
            (tenant.settings or {}).get("announcements", {}).get(
                "send_external_on_low_severity", False
            )
        ) if tenant else False
        send_external = (
            severity_upper in self.EXTERNAL_SEVERITIES or opt_in_low
        )

        if not send_external:
            logger.info(
                "announcement %s severity=%s — skipping email + WhatsApp (spec)",
                announcement.id, severity_label,
            )
            return

        await self._queue_external(db, announcement, recipient_ids, tenant_name)

    async def _queue_external(
        self,
        db: AsyncSession,
        announcement: Announcement,
        recipient_ids: list[uuid.UUID],
        tenant_name: str,
    ) -> int:
        """Email + WhatsApp rows in the notification outbox, one per parent
        and channel; the outbox job sends them after commit (gates are
        checked again at send time). Returns the number of rows queued."""
        from app.services import notification_outbox_service as outbox
        from app.services import parent_notifier

        result = await db.execute(
            select(User).where(
                User.id.in_(recipient_ids),
                User.role == "PARENT",
            )
        )
        parents = list(result.scalars().all())

        class_name = announcement.school_class.name if announcement.school_class else None
        creator_name = None
        if announcement.creator:
            creator_name = f"{announcement.creator.first_name} {announcement.creator.last_name}"

        subject_text = f"[{announcement.severity}] {announcement.title}"
        email_payload = {
            "subject": subject_text,
            "tenant_name": tenant_name,
            "context": {
                "severity": announcement.severity,
                "title": announcement.title,
                "body": announcement.body,
                "creator_name": creator_name,
                "class_name": class_name,
                "tenant_name": tenant_name,
            },
        }
        # The WhatsApp mirror uses the announcement title as its subject.
        wa_payload = {"tenant_name": tenant_name, "subject": announcement.title}

        rows = []
        for parent in parents:
            common = dict(
                tenant_id=announcement.tenant_id, kind="announcement",
                recipient_user_id=parent.id, source_type="announcement",
                source_id=announcement.id,
            )
            if parent_notifier.can_notify_email(parent, event="announcements"):
                rows.append(outbox.outbox_row(channel="EMAIL", payload=email_payload, **common))
            if parent.whatsapp_phone and parent.whatsapp_opted_in:
                rows.append(outbox.outbox_row(channel="WHATSAPP", payload=wa_payload, **common))
        return await outbox.queue(db, rows)


# Singleton instance
_announcement_service: AnnouncementService | None = None


def get_announcement_service() -> AnnouncementService:
    """Get the announcement service singleton."""
    global _announcement_service
    if _announcement_service is None:
        _announcement_service = AnnouncementService()
    return _announcement_service
