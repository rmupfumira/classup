"""Notification service for managing in-app notifications.

Writers (attendance, reports, billing, messages, announcements, events,
documents, photos, child links) create one row per recipient, with the
child the row is about in ``student_id``. The inbox (bell sheet and
``/notifications``) reads them back here.

Inbox rules:

* Every read is scoped to the current tenant and the user's own rows.
* Parents only see rows about children they are still linked to (live
  ``parent_students`` link, child not deleted) plus school-wide rows
  (``student_id IS NULL``). Rows about a child who was unlinked stay in
  the table for audit but leave the list and the counts (owner ruling
  Q-C1).
* Quiet types (``QUIET_TYPES``: present, checked out, photos, documents,
  routine announcements, child linked) are listed but never counted
  toward the unread badge (Q-C2).
* Archived rows (``archived_at`` set by the 12-month archive job, Q-C3)
  are neither listed nor counted.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import lazyload

from app.exceptions import ForbiddenException
from app.models.notification import (
    ATTENDANCE_TYPE_BY_STATUS,
    CATEGORIES,
    QUIET_TYPES,
    Notification,
    NotificationType,
    types_for_category,
)
from app.utils.tenant_context import get_tenant_id, get_tenant_id_or_none
from app.services import push_dispatch  # noqa: F401,E402  (push-on-notification ORM hooks)

# Sentinel so callers can pass tenant_id=None explicitly to mean
# "this is a super-admin notification" (legitimate NULL in DB),
# versus omitting the argument altogether to mean "read the request
# context". Plain `None` as the default would conflate the two.
_UNSET: Any = object()

# Parent inbox retention (owner ruling Q-C3).
INBOX_RETENTION_DAYS = 365

# ``child`` filter value for school-wide rows (no child).
SCHOOL_FILTER = "school"


def _resolve_tenant_id(explicit) -> uuid.UUID | None:
    """Pick the tenant_id for a notification write.

    - ``explicit is _UNSET`` → fall back to the request contextvar.
    - ``explicit is None`` → caller is writing a super-admin
      notification (``Notification.tenant_id`` is nullable for
      exactly this case).
    - otherwise → use the given UUID.

    This matters for flows outside a request (parent registration,
    Paystack/PayNow webhooks, arq workers) where ``get_tenant_id()``
    would raise, AND for super-admin notifications that want NULL.
    """
    if explicit is _UNSET:
        return get_tenant_id()
    return explicit


def _tenant_clause():
    """Rows of the current tenant (NULL tenant for a super admin)."""
    tenant_id = get_tenant_id_or_none()
    if tenant_id is None:
        return Notification.tenant_id.is_(None)
    return Notification.tenant_id == tenant_id


def _not_quiet():
    return Notification.notification_type.notin_(sorted(QUIET_TYPES))


@dataclass(frozen=True)
class InboxChild:
    """A child a parent may filter their inbox by."""

    id: uuid.UUID
    first_name: str


class NotificationService:
    """Service for managing user notifications."""

    # ------------------------------------------------------------------
    # Inbox reads
    # ------------------------------------------------------------------

    async def inbox_children(
        self, db: AsyncSession, user_id: uuid.UUID, role: str | None,
    ) -> list[InboxChild] | None:
        """The parent's own live children, canonical order.

        ``None`` for staff: their rows are not child-scoped.
        """
        if role != "PARENT":
            return None
        from app.models.parent_access import link_is_live
        from app.models.student import ParentStudent, Student

        tenant_id = get_tenant_id()
        rows = (await db.execute(
            select(Student.id, Student.first_name, Student.last_name)
            .join(ParentStudent, ParentStudent.student_id == Student.id)
            .where(
                ParentStudent.parent_id == user_id,
                link_is_live(),
                Student.tenant_id == tenant_id,
                Student.deleted_at.is_(None),
            )
        )).all()
        unique = {r.id: r for r in rows}.values()
        ordered = sorted(
            unique,
            key=lambda r: ((r.first_name or "").lower(), (r.last_name or "").lower(), str(r.id)),
        )
        return [InboxChild(id=r.id, first_name=r.first_name or "") for r in ordered]

    @staticmethod
    def _visible(children: list[InboxChild] | None):
        """Rows a parent may see: school-wide or about an own child."""
        if children is None:
            return None
        ids = [c.id for c in children]
        if not ids:
            return Notification.student_id.is_(None)
        return or_(Notification.student_id.is_(None), Notification.student_id.in_(ids))

    @staticmethod
    def _child_filter(children: list[InboxChild] | None, child: Any):
        """Clause for the ``child`` filter (None = all).

        ``"school"`` → school-wide rows only. A UUID → that child's rows;
        for a parent it must be one of their own children, else 403.
        """
        if child is None or child == "":
            return None
        if str(child).lower() == SCHOOL_FILTER:
            return Notification.student_id.is_(None)
        try:
            child_id = child if isinstance(child, uuid.UUID) else uuid.UUID(str(child))
        except (ValueError, TypeError, AttributeError):
            raise ForbiddenException("Unknown child")
        if children is not None and child_id not in {c.id for c in children}:
            raise ForbiddenException("You can only view notifications about your own children")
        return Notification.student_id == child_id

    def _base_conditions(
        self, user_id: uuid.UUID, children: list[InboxChild] | None, child: Any = None,
    ) -> list:
        conditions = [
            Notification.user_id == user_id,
            _tenant_clause(),
            Notification.archived_at.is_(None),
        ]
        visible = self._visible(children)
        if visible is not None:
            conditions.append(visible)
        child_clause = self._child_filter(children, child)
        if child_clause is not None:
            conditions.append(child_clause)
        return conditions

    async def list_inbox(
        self,
        db: AsyncSession,
        user_id: uuid.UUID,
        role: str | None,
        *,
        child: Any = None,
        unread_only: bool = False,
        category: str | None = None,
        page: int = 1,
        page_size: int = 20,
        children: list[InboxChild] | None | object = _UNSET,
    ) -> tuple[list[Notification], int, list[InboxChild] | None]:
        """One page of the user's inbox, newest first.

        Returns ``(rows, total, children)``; ``children`` is the parent's
        own children (None for staff) so callers can label rows.
        """
        if children is _UNSET:
            children = await self.inbox_children(db, user_id, role)
        conditions = self._base_conditions(user_id, children, child)
        if unread_only:
            conditions.append(Notification.is_read.is_(False))
        if category:
            if category not in CATEGORIES:
                return [], 0, children
            conditions.append(Notification.notification_type.in_(types_for_category(category)))

        total = (await db.execute(
            select(func.count(Notification.id)).where(*conditions)
        )).scalar() or 0
        rows: list[Notification] = []
        if total:
            rows = list((await db.execute(
                select(Notification)
                .options(lazyload(Notification.user))
                .where(*conditions)
                .order_by(Notification.created_at.desc(), Notification.id.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )).scalars().all())
        return rows, total, children

    async def inbox_unread_counts(
        self,
        db: AsyncSession,
        user_id: uuid.UUID,
        role: str | None,
        *,
        children: list[InboxChild] | None | object = _UNSET,
    ) -> dict:
        """``{total, by_child: {id: n}, school: n}`` — badge-counting rows only."""
        if children is _UNSET:
            children = await self.inbox_children(db, user_id, role)
        conditions = self._base_conditions(user_id, children)
        conditions += [Notification.is_read.is_(False), _not_quiet()]
        rows = (await db.execute(
            select(Notification.student_id, func.count(Notification.id))
            .where(*conditions)
            .group_by(Notification.student_id)
        )).all()
        by_child: dict[str, int] = {str(c.id): 0 for c in (children or [])}
        school = 0
        for student_id, n in rows:
            if student_id is None:
                school += n
            else:
                by_child[str(student_id)] = by_child.get(str(student_id), 0) + n
        return {"total": school + sum(by_child.values()), "by_child": by_child, "school": school}

    async def get_inbox_row(
        self,
        db: AsyncSession,
        notification_id: uuid.UUID,
        user_id: uuid.UUID,
        role: str | None,
    ) -> Notification | None:
        """The caller's own visible row, or None."""
        children = await self.inbox_children(db, user_id, role)
        conditions = self._base_conditions(user_id, children)
        return (await db.execute(
            select(Notification)
            .options(lazyload(Notification.user))
            .where(Notification.id == notification_id, *conditions)
        )).scalar_one_or_none()

    async def mark_inbox_read_all(
        self,
        db: AsyncSession,
        user_id: uuid.UUID,
        role: str | None,
        *,
        child: Any = None,
    ) -> int:
        """Mark every unread row in the filter read (all, one child, school)."""
        children = await self.inbox_children(db, user_id, role)
        conditions = self._base_conditions(user_id, children, child)
        result = await db.execute(
            update(Notification)
            .where(*conditions, Notification.is_read.is_(False))
            .values(is_read=True, read_at=datetime.now(timezone.utc))
            .execution_options(synchronize_session=False)
        )
        await db.commit()
        return result.rowcount or 0

    async def archive_old(
        self,
        db: AsyncSession,
        tenant_id: uuid.UUID,
        *,
        older_than_days: int = INBOX_RETENTION_DAYS,
        now: datetime | None = None,
    ) -> int:
        """Archive this school's rows older than the retention window.

        Idempotent: already-archived rows are left alone. Never deletes.
        The caller commits.
        """
        now = now or datetime.now(timezone.utc)
        cutoff = now - timedelta(days=older_than_days)
        result = await db.execute(
            update(Notification)
            .where(
                Notification.tenant_id == tenant_id,
                Notification.archived_at.is_(None),
                Notification.created_at < cutoff,
            )
            .values(archived_at=now)
            .execution_options(synchronize_session=False)
        )
        return result.rowcount or 0

    # ------------------------------------------------------------------
    # Older helpers (kept for existing callers)
    # ------------------------------------------------------------------

    async def get_notifications(
        self,
        db: AsyncSession,
        user_id: uuid.UUID,
        unread_only: bool = False,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[Notification], int]:
        """Get notifications for a user (not child-scoped)."""
        tenant_id = get_tenant_id()

        query = select(Notification).where(
            Notification.user_id == user_id,
            Notification.tenant_id == tenant_id,
            Notification.archived_at.is_(None),
        )

        if unread_only:
            query = query.where(Notification.is_read == False)

        count_query = select(func.count()).select_from(query.subquery())
        total = (await db.execute(count_query)).scalar() or 0

        query = query.order_by(Notification.created_at.desc())
        query = query.offset((page - 1) * page_size).limit(page_size)

        result = await db.execute(query)
        notifications = list(result.scalars().all())

        return notifications, total

    async def get_unread_count(
        self,
        db: AsyncSession,
        user_id: uuid.UUID,
    ) -> int:
        """Unread, badge-counting notifications for a user (quiet types excluded)."""
        tenant_id = get_tenant_id()

        query = select(func.count(Notification.id)).where(
            Notification.user_id == user_id,
            Notification.tenant_id == tenant_id,
            Notification.is_read == False,
            Notification.archived_at.is_(None),
            _not_quiet(),
        )

        result = await db.execute(query)
        return result.scalar() or 0

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------

    async def create_notification(
        self,
        db: AsyncSession,
        user_id: uuid.UUID,
        title: str,
        body: str,
        notification_type: str,
        reference_type: str | None = None,
        reference_id: uuid.UUID | None = None,
        tenant_id: Any = _UNSET,
        student_id: uuid.UUID | None = None,
        commit: bool = True,
    ) -> Notification:
        """Create a new notification for a user.

        ``tenant_id`` may be:
        - omitted → falls back to the tenant contextvar (pre-existing
          behaviour; used by every in-request caller).
        - a UUID → use that tenant. Required for public flows that
          run without a tenant context (parent registration,
          Paystack/PayNow webhooks, arq workers).
        - explicitly ``None`` → write a super-admin notification
          (``Notification.tenant_id`` is nullable for exactly this).

        ``commit=False`` only flushes, for callers inside a larger
        transaction that commit themselves.
        """
        tenant_id = _resolve_tenant_id(tenant_id)

        notification = Notification(
            tenant_id=tenant_id,
            user_id=user_id,
            student_id=student_id,
            title=title,
            body=body,
            notification_type=notification_type,
            reference_type=reference_type,
            reference_id=reference_id,
        )

        db.add(notification)
        if commit:
            await db.commit()
            await db.refresh(notification)
        else:
            await db.flush()

        return notification

    async def create_bulk_notifications(
        self,
        db: AsyncSession,
        user_ids: list[uuid.UUID],
        title: str,
        body: str,
        notification_type: str,
        reference_type: str | None = None,
        reference_id: uuid.UUID | None = None,
        tenant_id: Any = _UNSET,
        student_id: uuid.UUID | None = None,
        student_ids: dict[uuid.UUID, uuid.UUID | None] | None = None,
        commit: bool = True,
    ) -> list[Notification]:
        """Create notifications for multiple users.

        ``tenant_id`` may be:
        - omitted → falls back to the tenant contextvar (pre-existing
          behaviour).
        - a UUID → use that tenant. Required for public flows that
          run without a tenant context (parent registration,
          Paystack/PayNow webhooks, arq workers).
        - explicitly ``None`` → write super-admin notifications
          (``Notification.tenant_id`` is nullable for this).

        ``student_id`` tags every row with the same child; ``student_ids``
        (user id → child id) tags rows per recipient and wins over it.
        ``commit=False`` only flushes (one round trip, no refreshes).
        """
        tenant_id = _resolve_tenant_id(tenant_id)

        notifications = []
        for user_id in user_ids:
            row_student = (
                student_ids.get(user_id, student_id) if student_ids is not None else student_id
            )
            notification = Notification(
                tenant_id=tenant_id,
                user_id=user_id,
                student_id=row_student,
                title=title,
                body=body,
                notification_type=notification_type,
                reference_type=reference_type,
                reference_id=reference_id,
            )
            db.add(notification)
            notifications.append(notification)

        if not commit:
            if notifications:
                await db.flush()
            return notifications

        await db.commit()

        # Load server defaults (created_at / updated_at) for all rows in one
        # read instead of one refresh per recipient.
        if notifications:
            await db.execute(
                select(Notification)
                .where(Notification.id.in_([n.id for n in notifications]))
                .execution_options(populate_existing=True)
            )

        return notifications

    async def mark_as_read(
        self,
        db: AsyncSession,
        notification_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> bool:
        """Mark one of the user's own notifications read (current tenant)."""
        stmt = (
            update(Notification)
            .where(
                Notification.id == notification_id,
                Notification.user_id == user_id,
                _tenant_clause(),
            )
            .values(is_read=True, read_at=datetime.now(timezone.utc))
            .execution_options(synchronize_session=False)
        )

        result = await db.execute(stmt)
        await db.commit()

        return result.rowcount > 0

    async def mark_all_as_read(
        self,
        db: AsyncSession,
        user_id: uuid.UUID,
    ) -> int:
        """Mark all notifications as read for a user."""
        tenant_id = get_tenant_id()

        stmt = (
            update(Notification)
            .where(
                Notification.user_id == user_id,
                Notification.tenant_id == tenant_id,
                Notification.is_read == False,
            )
            .values(is_read=True, read_at=datetime.now(timezone.utc))
        )

        result = await db.execute(stmt)
        await db.commit()

        return result.rowcount

    async def delete_notification(
        self,
        db: AsyncSession,
        notification_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> bool:
        """Delete a notification."""
        tenant_id = get_tenant_id()

        query = select(Notification).where(
            Notification.id == notification_id,
            Notification.user_id == user_id,
            Notification.tenant_id == tenant_id,
        )

        result = await db.execute(query)
        notification = result.scalar_one_or_none()

        if not notification:
            return False

        await db.delete(notification)
        await db.commit()

        return True

    # ============== Notification Type Helpers ==============

    async def notify_attendance_marked(
        self,
        db: AsyncSession,
        parent_ids: list[uuid.UUID],
        student_name: str,
        status: str,
        student_id: uuid.UUID | None = None,
    ) -> list[Notification]:
        """Attendance row for each parent, typed by status.

        PRESENT → ATTENDANCE_MARKED (quiet); LATE / ABSENT / EXCUSED get
        their own types, which count toward the badge. The row links to
        the child's attendance page.
        """
        status_upper = str(status).upper()
        ntype = ATTENDANCE_TYPE_BY_STATUS.get(
            status_upper, NotificationType.ATTENDANCE_MARKED.value,
        )
        return await self.create_bulk_notifications(
            db=db,
            user_ids=parent_ids,
            title=f"Attendance: {student_name}",
            body=f"{student_name} was marked {status_upper.lower()} today.",
            notification_type=ntype,
            reference_type="attendance" if student_id else None,
            reference_id=student_id,
            student_id=student_id,
        )

    async def notify_pickup(
        self,
        db: AsyncSession,
        parent_ids: list[uuid.UUID],
        student_name: str,
        checkout_time: str,
        student_id: uuid.UUID | None = None,
    ) -> list[Notification]:
        """Send pick-up notification to parents (quiet row)."""
        return await self.create_bulk_notifications(
            db=db,
            user_ids=parent_ids,
            title=f"Pick-up: {student_name}",
            body=f"{student_name} was checked out at {checkout_time}.",
            notification_type="ATTENDANCE_CHECKED_OUT",
            reference_type="attendance" if student_id else None,
            reference_id=student_id,
            student_id=student_id,
        )

    async def notify_invoice_sent(
        self,
        db: AsyncSession,
        parent_ids: list[uuid.UUID],
        student_name: str,
        invoice_number: str,
        total_amount: str,
        invoice_id: uuid.UUID,
        student_id: uuid.UUID | None = None,
    ) -> list[Notification]:
        """Send invoice notification to parents."""
        return await self.create_bulk_notifications(
            db=db,
            user_ids=parent_ids,
            title=f"Invoice: {invoice_number}",
            body=f"An invoice of {total_amount} for {student_name} has been issued.",
            notification_type="INVOICE_SENT",
            reference_type="invoice",
            reference_id=invoice_id,
            student_id=student_id,
        )

    async def notify_payment_received(
        self,
        db: AsyncSession,
        parent_ids: list[uuid.UUID],
        student_name: str,
        invoice_number: str,
        payment_amount: str,
        remaining_balance: str,
        invoice_id: uuid.UUID,
        student_id: uuid.UUID | None = None,
    ) -> list[Notification]:
        """Send payment received notification to parents."""
        return await self.create_bulk_notifications(
            db=db,
            user_ids=parent_ids,
            title=f"Payment Received: {invoice_number}",
            body=f"A payment of {payment_amount} for {student_name} has been recorded. Remaining balance: {remaining_balance}",
            notification_type="PAYMENT_RECEIVED",
            reference_type="invoice",
            reference_id=invoice_id,
            student_id=student_id,
        )

    async def notify_invoice_overdue(
        self,
        db: AsyncSession,
        parent_ids: list[uuid.UUID],
        student_name: str,
        invoice_number: str,
        outstanding_balance: str,
        invoice_id: uuid.UUID,
        student_id: uuid.UUID | None = None,
    ) -> list[Notification]:
        """Send overdue invoice notification to parents."""
        return await self.create_bulk_notifications(
            db=db,
            user_ids=parent_ids,
            title=f"Overdue: {invoice_number}",
            body=f"Invoice {invoice_number} for {student_name} is overdue. Outstanding: {outstanding_balance}",
            notification_type="INVOICE_OVERDUE",
            reference_type="invoice",
            reference_id=invoice_id,
            student_id=student_id,
        )

    async def notify_report_finalized(
        self,
        db: AsyncSession,
        parent_ids: list[uuid.UUID],
        student_name: str,
        report_type: str,
        report_id: uuid.UUID,
        student_id: uuid.UUID | None = None,
    ) -> list[Notification]:
        """Send report notification to parents."""
        return await self.create_bulk_notifications(
            db=db,
            user_ids=parent_ids,
            title=f"New Report: {student_name}",
            body=f"A new {report_type} is ready for {student_name}.",
            notification_type="REPORT_FINALIZED",
            reference_type="report",
            reference_id=report_id,
            student_id=student_id,
        )


# Singleton instance
_notification_service: NotificationService | None = None


def get_notification_service() -> NotificationService:
    """Get the notification service singleton."""
    global _notification_service
    if _notification_service is None:
        _notification_service = NotificationService()
    return _notification_service
