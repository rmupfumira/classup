"""Message service for teacher-parent conversations scoped to students."""

import logging
import uuid
from datetime import datetime, timezone

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import lazyload, selectinload

from app.models.message import Message, MessageRecipient, MessageType
from app.models.school_class import SchoolClass, TeacherClass
from app.models.parent_access import link_is_live
from app.models.student import ParentStudent, Student
from app.models.user import User
from app.utils.tenant_context import get_current_user_id, get_current_user_role, get_tenant_id

logger = logging.getLogger(__name__)


class MessageService:
    """Service for student-scoped teacher-parent messaging."""

    async def send_message(
        self,
        db: AsyncSession,
        data: dict,
    ) -> Message:
        """Send a new message (always starts a new thread)."""
        tenant_id = get_tenant_id()
        sender_id = get_current_user_id()
        role = get_current_user_role()

        student_id = data["student_id"]
        recipient_id = data.get("recipient_id")
        body = data["body"]
        subject = data.get("subject")
        if not student_id or not recipient_id or not (subject or "").strip():
            from app.exceptions import ValidationException
            raise ValidationException("Choose a child, a recipient and a subject.")

        await self._validate_can_message(db, sender_id, role, student_id, recipient_id)

        # Get student's class_id
        student = await self._get_student(db, student_id)
        class_id = student.class_id

        # Each new message starts a fresh thread (parent_message_id=None)
        message = Message(
            tenant_id=tenant_id,
            sender_id=sender_id,
            message_type=MessageType.STUDENT_MESSAGE.value,
            subject=subject,
            body=body,
            student_id=student_id,
            class_id=class_id,
            parent_message_id=None,
            status="SENT",
        )
        db.add(message)
        await db.flush()

        recipient = MessageRecipient(
            message_id=message.id,
            user_id=recipient_id,
        )
        db.add(recipient)
        await db.commit()
        await db.refresh(message)

        # Notifications (don't fail the send)
        try:
            await self._send_message_notifications(db, message, recipient_id)
        except Exception as e:
            logger.error(f"Failed to send message notifications: {e}")

        return message

    async def send_school_contact(self, db: AsyncSession, data: dict):
        """Parent -> school office (+ class teacher by topic). Recipients are
        resolved on the server; any client ``recipient_id`` is ignored."""
        from app.exceptions import ForbiddenException
        from app.services import contact_service

        if get_current_user_role() != "PARENT":
            raise ForbiddenException("Only parents can message the school office this way.")
        parent = await db.get(User, get_current_user_id())
        if parent is None or parent.tenant_id != get_tenant_id():
            raise ForbiddenException()
        return await contact_service.start_thread(
            db,
            parent=parent,
            student_id=data.get("student_id"),
            topic=data.get("topic") or "",
            body=data.get("body") or "",
            subject=data.get("subject"),
            family=bool(data.get("family")),
            file_entity_ids=data.get("attachment_file_ids") or [],
        )

    async def reply_to_thread(
        self,
        db: AsyncSession,
        thread_id: uuid.UUID,
        body: str,
        attachment_file_ids: list[uuid.UUID] | None = None,
    ) -> Message:
        """Reply to an existing thread (identified by root message ID)."""
        tenant_id = get_tenant_id()
        sender_id = get_current_user_id()
        role = get_current_user_role()

        # Load the root message to get student_id and determine the other user
        root_msg = await db.execute(
            select(Message)
            .options(selectinload(Message.recipients))
            .where(
                Message.id == thread_id,
                Message.tenant_id == tenant_id,
                Message.deleted_at.is_(None),
                Message.parent_message_id.is_(None),
            )
        )
        root = root_msg.scalar_one_or_none()
        if not root:
            raise ValueError("Thread not found")
        if root.message_type == MessageType.SCHOOL_CONTACT.value:
            from app.services import contact_service

            me = await db.get(User, sender_id)
            if me is None or me.tenant_id != tenant_id:
                from app.exceptions import NotFoundException
                raise NotFoundException("Thread")
            if role == "PARENT":
                return await contact_service.parent_follow_up(
                    db, parent=me, root=root, body=body,
                    file_entity_ids=attachment_file_ids or [],
                )
            return await contact_service.staff_reply(
                db, staff=me, root=root, body=body,
                file_entity_ids=attachment_file_ids or [],
            )
        if attachment_file_ids:
            from app.exceptions import ValidationException
            raise ValidationException("Attachments can only be added to school conversations.")
        if role not in ("SUPER_ADMIN", "SCHOOL_ADMIN") and not await self._is_thread_participant(
            db, thread_id, sender_id,
        ):
            raise ValueError("Thread not found")

        # Determine the other user (whoever isn't the current sender)
        if root.sender_id == sender_id:
            other_user_id = root.recipients[0].user_id if root.recipients else None
        else:
            other_user_id = root.sender_id

        if not other_user_id:
            raise ValueError("Cannot determine recipient")

        await self._validate_can_message(db, sender_id, role, root.student_id, other_user_id)

        student = await self._get_student(db, root.student_id)

        message = Message(
            tenant_id=tenant_id,
            sender_id=sender_id,
            message_type=MessageType.REPLY.value,
            body=body,
            student_id=root.student_id,
            class_id=student.class_id,
            parent_message_id=thread_id,
            status="SENT",
        )
        db.add(message)
        await db.flush()

        recipient = MessageRecipient(
            message_id=message.id,
            user_id=other_user_id,
        )
        db.add(recipient)
        await db.commit()
        await db.refresh(message)

        try:
            await self._send_message_notifications(db, message, other_user_id)
        except Exception as e:
            logger.error(f"Failed to send reply notifications: {e}")

        return message

    async def get_conversations(
        self,
        db: AsyncSession,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[dict], int]:
        """Get inbox conversations for the current user, grouped by thread."""
        tenant_id = get_tenant_id()
        user_id = get_current_user_id()

        # thread_id = root message id. For root messages it's their own id,
        # for replies it's parent_message_id.
        thread_id_expr = func.coalesce(Message.parent_message_id, Message.id)

        # Messages where user is sender or recipient
        my_message_ids = select(MessageRecipient.message_id).where(
            MessageRecipient.user_id == user_id,
        )
        base_filter = and_(
            Message.tenant_id == tenant_id,
            Message.deleted_at.is_(None),
            Message.student_id.isnot(None),
            or_(
                Message.sender_id == user_id,
                Message.id.in_(my_message_ids),
            ),
        )

        # One statement: this page of threads (latest activity first), the
        # total number of threads and my unread count in each thread.
        unread_for_me = (
            select(MessageRecipient.id)
            .where(
                MessageRecipient.message_id == Message.id,
                MessageRecipient.user_id == user_id,
                MessageRecipient.is_read.is_(False),
            )
            .exists()
        )
        threads_q = (
            select(
                thread_id_expr.label("thread_id"),
                func.max(Message.created_at).label("last_message_at"),
                func.count().filter(unread_for_me).label("unread"),
                func.count().over().label("total"),
            )
            .where(base_filter)
            .group_by(thread_id_expr)
            .order_by(func.max(Message.created_at).desc(), thread_id_expr)
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        thread_rows = (await db.execute(threads_q)).all()

        if not thread_rows:
            total = 0
            if page > 1:  # past the last page: still report the real total
                total = (await db.execute(
                    select(func.count()).select_from(
                        select(thread_id_expr).where(base_filter)
                        .group_by(thread_id_expr).subquery()
                    )
                )).scalar() or 0
            return [], total

        total = thread_rows[0].total
        thread_ids = [row.thread_id for row in thread_rows]
        unread_map = {row.thread_id: row.unread for row in thread_rows}

        # Root messages (student, subject, sender, first recipient). Only the
        # message's own columns: no sender / student / class graph.
        first_recipient = (
            select(MessageRecipient.user_id)
            .where(MessageRecipient.message_id == Message.id)
            .order_by(MessageRecipient.id)
            .limit(1)
            .scalar_subquery()
        )
        root_rows = (await db.execute(
            select(Message, first_recipient.label("first_recipient_id"))
            .options(lazyload("*"))
            .where(Message.id.in_(thread_ids), Message.tenant_id == tenant_id)
        )).all()
        root_msgs = {m.id: m for m, _ in root_rows}
        first_recipient_map = {m.id: r for m, r in root_rows}

        # Determine other_user per thread
        other_user_map: dict[uuid.UUID, uuid.UUID | None] = {}
        student_ids_set: set[uuid.UUID] = set()
        for tid in thread_ids:
            root = root_msgs.get(tid)
            if not root:
                continue
            if root.student_id:
                student_ids_set.add(root.student_id)
            if root.message_type == MessageType.SCHOOL_CONTACT.value and root.sender_id == user_id:
                # The parent's own school thread: the other side is "the
                # school", never one named staff member.
                other_user_map[tid] = None
            elif root.sender_id == user_id:
                other_user_map[tid] = first_recipient_map.get(tid)
            else:
                other_user_map[tid] = root.sender_id

        other_user_ids = list({uid for uid in other_user_map.values() if uid})

        # Students (with their class name) and the other side, as plain rows.
        students_map = {r.id: r for r in (await db.execute(
            select(
                Student.id, Student.first_name, Student.last_name, Student.photo_path,
                SchoolClass.name.label("class_name"),
            )
            .outerjoin(SchoolClass, SchoolClass.id == Student.class_id)
            .where(Student.id.in_(list(student_ids_set)), Student.tenant_id == tenant_id)
        )).all()} if student_ids_set else {}

        users_map = {r.id: r for r in (await db.execute(
            select(User.id, User.first_name, User.last_name, User.role)
            .where(
                User.id.in_(other_user_ids),
                or_(User.tenant_id == tenant_id, User.tenant_id.is_(None)),
            )
        )).all()} if other_user_ids else {}

        # Latest message per thread in one statement (DISTINCT ON), with the
        # sender's name. Reads one row per thread, however long it is.
        last_rows = (await db.execute(
            select(
                thread_id_expr.label("thread_id"),
                func.substr(Message.body, 1, 100).label("body"),
                Message.sender_id,
                User.first_name.label("sender_first_name"),
                User.last_name.label("sender_last_name"),
            )
            .outerjoin(User, User.id == Message.sender_id)
            .where(
                Message.tenant_id == tenant_id,
                Message.deleted_at.is_(None),
                or_(
                    Message.id.in_(thread_ids),
                    Message.parent_message_id.in_(thread_ids),
                ),
            )
            .order_by(thread_id_expr, Message.created_at.desc(), Message.id.desc())
            .distinct(thread_id_expr)
        )).all()
        last_msg_map = {r.thread_id: r for r in last_rows}

        # Build response
        conversations = []
        for row in thread_rows:
            tid = row.thread_id
            root = root_msgs.get(tid)
            if not root:
                continue

            s_id = root.student_id
            o_id = other_user_map.get(tid)

            student = students_map.get(s_id)
            other_user = users_map.get(o_id) if o_id else None
            is_contact = root.message_type == MessageType.SCHOOL_CONTACT.value
            if not student or (not other_user and not (is_contact and root.sender_id == user_id)):
                continue

            last_msg = last_msg_map.get(tid)
            contact = None
            if is_contact:
                from app.services import contact_service as _cs
                last_name = ""
                if last_msg is not None and last_msg.sender_first_name is not None:
                    last_name = f"{last_msg.sender_first_name} {last_msg.sender_last_name}"
                contact = {
                    "reference": root.reference,
                    "topic_label": _cs.topic_label(root.topic),
                    "is_urgent": root.is_urgent,
                    "is_family": _cs.is_family_thread(root),
                    "source": root.source,
                    "status": _cs.thread_status(
                        root.sender_id, last_msg.sender_id if last_msg else None,
                        last_name, row.last_message_at,
                    ),
                }

            conversations.append({
                "thread_id": tid,
                "student_id": s_id,
                "student_name": f"{student.first_name} {student.last_name}",
                "student_photo_path": student.photo_path,
                "class_name": student.class_name,
                "other_user_id": o_id,
                "other_user_name": (
                    f"{other_user.first_name} {other_user.last_name}" if other_user
                    else "School office"
                ),
                "other_user_role": other_user.role if other_user else None,
                "is_contact": is_contact,
                "contact": contact,
                "subject": root.subject,
                "last_message_body": last_msg.body if last_msg else "",
                "last_message_at": row.last_message_at,
                "last_message_sender_id": last_msg.sender_id if last_msg else None,
                "unread_count": unread_map.get(tid, 0),
            })

        return conversations, total

    async def get_conversation_messages(
        self,
        db: AsyncSession,
        thread_id: uuid.UUID,
        page: int = 1,
        page_size: int = 50,
    ) -> tuple[list[Message], int]:
        """Get all messages in a thread, ordered ASC (chat-style).

        Also marks unread messages as read for the current user. Each
        message carries its sender, student, class and recipients (the API
        response reads them).
        """
        _, messages, total = await self.load_thread(
            db, thread_id, page=page, page_size=page_size, with_context=True,
        )
        return messages, total

    async def load_thread(
        self,
        db: AsyncSession,
        thread_id: uuid.UUID,
        page: int = 1,
        page_size: int = 50,
        *,
        with_context: bool = False,
    ) -> tuple[Message, list[Message], int]:
        """Load a visible thread: ``(root, messages, total)``.

        ``root`` carries its recipients. Every message carries its sender;
        ``with_context`` also loads each message's student, class and
        recipients. Nothing else is loaded (touching another relationship
        raises), so the statement count stays flat as the thread grows.
        Unread messages are marked read; a thread with nothing unread for
        the viewer is not written to.
        """
        tenant_id = get_tenant_id()
        user_id = get_current_user_id()
        root = await self._get_visible_thread_root(db, thread_id)

        in_thread = and_(
            Message.tenant_id == tenant_id,
            Message.deleted_at.is_(None),
            or_(
                Message.id == thread_id,
                Message.parent_message_id == thread_id,
            ),
        )

        # Count, and "anything unread for me?", in one statement.
        unread_for_me = (
            select(MessageRecipient.id)
            .where(
                MessageRecipient.message_id == Message.id,
                MessageRecipient.user_id == user_id,
                MessageRecipient.is_read.is_(False),
            )
            .exists()
        )
        total, unread = (await db.execute(
            select(
                func.count(),
                func.count().filter(and_(Message.sender_id != user_id, unread_for_me)),
            ).where(in_thread)
        )).one()

        # Paginate (most recent messages last). For chat, page 1 is the
        # latest page.
        if page == 1 and total > page_size:
            offset = total - page_size
        else:
            offset = (page - 1) * page_size

        opts = [lazyload("*"), selectinload(Message.sender).lazyload("*")]
        if with_context:
            opts += [
                selectinload(Message.student).lazyload("*"),
                selectinload(Message.school_class).lazyload("*"),
                selectinload(Message.recipients).lazyload("*"),
            ]
        result = await db.execute(
            select(Message)
            .where(in_thread)
            .options(*opts)
            .order_by(Message.created_at.asc(), Message.id.asc())
            .offset(offset)
            .limit(page_size)
        )
        messages = list(result.scalars().unique().all())

        if unread:
            await self.mark_conversation_read(db, thread_id)

        return root, messages, total

    async def mark_conversation_read(
        self,
        db: AsyncSession,
        thread_id: uuid.UUID,
    ) -> int:
        """Mark all unread messages in a thread as read for current user."""
        tenant_id = get_tenant_id()
        user_id = get_current_user_id()

        # Get message IDs in this thread sent by others
        msg_ids_subq = (
            select(Message.id)
            .where(
                Message.tenant_id == tenant_id,
                Message.deleted_at.is_(None),
                or_(
                    Message.id == thread_id,
                    Message.parent_message_id == thread_id,
                ),
                Message.sender_id != user_id,
            )
            .subquery()
        )

        stmt = (
            update(MessageRecipient)
            .where(
                MessageRecipient.user_id == user_id,
                MessageRecipient.is_read == False,
                MessageRecipient.message_id.in_(select(msg_ids_subq.c.id)),
            )
            .values(is_read=True, read_at=datetime.now(timezone.utc))
        )
        result = await db.execute(stmt)
        await db.commit()
        return result.rowcount

    async def get_unread_count(
        self,
        db: AsyncSession,
        user_id: uuid.UUID | None = None,
    ) -> int:
        """Unread message count for ``user_id`` (default: the current user)."""
        tenant_id = get_tenant_id()
        if user_id is None:
            user_id = get_current_user_id()

        query = (
            select(func.count(MessageRecipient.id))
            .join(Message, Message.id == MessageRecipient.message_id)
            .where(
                MessageRecipient.user_id == user_id,
                MessageRecipient.is_read == False,
                Message.tenant_id == tenant_id,
                Message.deleted_at.is_(None),
            )
        )
        result = await db.execute(query)
        return result.scalar() or 0

    async def get_compose_context(
        self,
        db: AsyncSession,
    ) -> list[dict]:
        """Get available students and their contactable users for compose form.

        TEACHER: students in their classes with parents.
        PARENT: their children with class teachers.
        ADMIN: all students with parents and teachers.
        """
        tenant_id = get_tenant_id()
        user_id = get_current_user_id()
        role = get_current_user_role()

        result = []

        if role == "PARENT":
            # Get parent's children
            children_q = (
                select(Student)
                .join(ParentStudent, ParentStudent.student_id == Student.id)
                .where(
                    ParentStudent.parent_id == user_id,
                    Student.tenant_id == tenant_id,
                    Student.deleted_at.is_(None),
                    Student.is_active == True,
                )
            )
            children = (await db.execute(children_q)).scalars().all()

            for child in children:
                recipients = []
                class_name = child.school_class.name if child.school_class else None
                if child.class_id:
                    # Get teachers of the child's class (class teacher first)
                    teachers_q = (
                        select(User, TeacherClass.is_primary)
                        .join(TeacherClass, TeacherClass.teacher_id == User.id)
                        .where(
                            TeacherClass.class_id == child.class_id,
                            User.is_active == True,
                            User.deleted_at.is_(None),
                        )
                        .order_by(TeacherClass.is_primary.desc(), User.first_name, User.last_name)
                    )
                    for t, is_primary in (await db.execute(teachers_q)).all():
                        name = f"{t.first_name} {t.last_name}"
                        # "Patience Chimanimani · Form 3B class teacher"
                        role_label = (
                            f"{class_name} class teacher" if is_primary else f"{class_name} teacher"
                        ) if class_name else ("Class teacher" if is_primary else "Teacher")
                        recipients.append({
                            "id": str(t.id),
                            "name": name,
                            "role": t.role,
                            "role_label": role_label,
                            "label": f"{name} · {role_label}",
                        })

                result.append({
                    "student_id": str(child.id),
                    "student_name": f"{child.first_name} {child.last_name}",
                    "class_name": class_name,
                    "recipients": recipients,
                })

        elif role == "TEACHER":
            # Get students in teacher's classes (limited)
            teacher_class_ids_q = select(TeacherClass.class_id).where(
                TeacherClass.teacher_id == user_id,
            )
            teacher_class_ids = [
                row[0] for row in (await db.execute(teacher_class_ids_q)).all()
            ]

            if teacher_class_ids:
                students_q = (
                    select(Student)
                    .where(
                        Student.tenant_id == tenant_id,
                        Student.deleted_at.is_(None),
                        Student.is_active == True,
                        Student.class_id.in_(teacher_class_ids),
                    )
                    .order_by(Student.first_name)
                    .limit(100)
                )
                students = list((await db.execute(students_q)).scalars().all())
                student_ids = [s.id for s in students]

                # Batch-fetch all parents for these students
                parents_map: dict[uuid.UUID, list[dict]] = {sid: [] for sid in student_ids}
                if student_ids:
                    ps_q = (
                        select(ParentStudent.student_id, User)
                        .join(User, ParentStudent.parent_id == User.id)
                        .where(
                            ParentStudent.student_id.in_(student_ids),
                            User.is_active == True,
                            User.deleted_at.is_(None),
                        )
                    )
                    for row in (await db.execute(ps_q)).all():
                        parents_map[row[0]].append({
                            "id": str(row[1].id),
                            "name": f"{row[1].first_name} {row[1].last_name}",
                            "role": row[1].role,
                        })

                # Build class name map
                class_ids = list({s.class_id for s in students if s.class_id})
                class_name_map: dict[uuid.UUID, str] = {}
                if class_ids:
                    cls_q = select(SchoolClass.id, SchoolClass.name).where(
                        SchoolClass.id.in_(class_ids),
                    )
                    for row in (await db.execute(cls_q)).all():
                        class_name_map[row[0]] = row[1]

                for s in students:
                    result.append({
                        "student_id": str(s.id),
                        "student_name": f"{s.first_name} {s.last_name}",
                        "class_name": class_name_map.get(s.class_id),
                        "recipients": parents_map.get(s.id, []),
                    })

        else:
            # SCHOOL_ADMIN / SUPER_ADMIN: students with parents + teachers (limited)
            students_q = (
                select(Student)
                .where(
                    Student.tenant_id == tenant_id,
                    Student.deleted_at.is_(None),
                    Student.is_active == True,
                )
                .order_by(Student.first_name)
                .limit(100)
            )
            students = list((await db.execute(students_q)).scalars().all())
            student_ids = [s.id for s in students]

            # Batch-fetch all parents
            parents_map: dict[uuid.UUID, list[dict]] = {sid: [] for sid in student_ids}
            if student_ids:
                ps_q = (
                    select(ParentStudent.student_id, User)
                    .join(User, ParentStudent.parent_id == User.id)
                    .where(
                        ParentStudent.student_id.in_(student_ids),
                        User.is_active == True,
                        User.deleted_at.is_(None),
                    )
                )
                for row in (await db.execute(ps_q)).all():
                    parents_map[row[0]].append({
                        "id": str(row[1].id),
                        "name": f"{row[1].first_name} {row[1].last_name}",
                        "role": row[1].role,
                    })

            # Batch-fetch all teachers by class
            class_ids = list({s.class_id for s in students if s.class_id})
            teachers_map: dict[uuid.UUID, list[dict]] = {}
            class_name_map: dict[uuid.UUID, str] = {}
            if class_ids:
                tc_q = (
                    select(TeacherClass.class_id, User)
                    .join(User, TeacherClass.teacher_id == User.id)
                    .where(
                        TeacherClass.class_id.in_(class_ids),
                        User.is_active == True,
                        User.deleted_at.is_(None),
                    )
                )
                for row in (await db.execute(tc_q)).all():
                    teachers_map.setdefault(row[0], []).append({
                        "id": str(row[1].id),
                        "name": f"{row[1].first_name} {row[1].last_name}",
                        "role": row[1].role,
                    })
                cls_q = select(SchoolClass.id, SchoolClass.name).where(
                    SchoolClass.id.in_(class_ids),
                )
                for row in (await db.execute(cls_q)).all():
                    class_name_map[row[0]] = row[1]

            for s in students:
                all_recipients = [
                    *parents_map.get(s.id, []),
                    *teachers_map.get(s.class_id, []),
                ]
                recipients = [r for r in all_recipients if r["id"] != str(user_id)]

                result.append({
                    "student_id": str(s.id),
                    "student_name": f"{s.first_name} {s.last_name}",
                    "class_name": class_name_map.get(s.class_id),
                    "recipients": recipients,
                })

        return result

    # ============== Private Helpers ==============

    async def _is_thread_participant(
        self,
        db: AsyncSession,
        thread_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> bool:
        """True if the user sent or received any message in the thread."""
        in_thread = or_(Message.id == thread_id, Message.parent_message_id == thread_id)
        hit = await db.execute(
            select(Message.id)
            .outerjoin(MessageRecipient, MessageRecipient.message_id == Message.id)
            .where(
                in_thread,
                or_(Message.sender_id == user_id, MessageRecipient.user_id == user_id),
            )
            .limit(1)
        )
        return hit.first() is not None

    async def _get_visible_thread_root(
        self,
        db: AsyncSession,
        thread_id: uuid.UUID,
    ) -> Message:
        """Load a thread's root message, 404ing unless it's on this
        tenant and (for non-admins) the current user is a participant."""
        from app.exceptions import NotFoundException

        root = (await db.execute(
            select(Message)
            .options(lazyload("*"), selectinload(Message.recipients).lazyload("*"))
            .where(
                Message.id == thread_id,
                Message.tenant_id == get_tenant_id(),
                Message.deleted_at.is_(None),
                Message.parent_message_id.is_(None),
            )
        )).scalar_one_or_none()
        if root is None:
            raise NotFoundException("Thread")
        if get_current_user_role() not in ("SUPER_ADMIN", "SCHOOL_ADMIN"):
            if not await self._is_thread_participant(db, thread_id, get_current_user_id()):
                allowed = False
                if (
                    root.message_type == MessageType.SCHOOL_CONTACT.value
                    and get_current_user_role() == "TEACHER"
                ):
                    from app.models.tenant import Tenant
                    from app.services import contact_service
                    tenant = await db.get(Tenant, root.tenant_id)
                    me = await db.get(User, get_current_user_id())
                    allowed = bool(tenant and me and await contact_service.staff_can_access(
                        db, tenant, me, root))
                if not allowed:
                    raise NotFoundException("Thread")
        return root

    async def _get_student(
        self,
        db: AsyncSession,
        student_id: uuid.UUID,
    ) -> Student:
        """Get a student by ID within the current tenant."""
        tenant_id = get_tenant_id()
        result = await db.execute(
            select(Student).where(
                Student.id == student_id,
                Student.tenant_id == tenant_id,
                Student.deleted_at.is_(None),
            )
        )
        student = result.scalar_one_or_none()
        if not student:
            from app.exceptions import NotFoundException
            raise NotFoundException("Student not found")
        return student

    async def _validate_can_message(
        self,
        db: AsyncSession,
        sender_id: uuid.UUID,
        sender_role: str,
        student_id: uuid.UUID,
        recipient_id: uuid.UUID,
    ) -> None:
        """Validate that sender can message recipient about this student."""
        from app.exceptions import ForbiddenException

        tenant_id = get_tenant_id()

        if sender_role in ("SUPER_ADMIN", "SCHOOL_ADMIN"):
            # Admins can message anyone in the tenant
            return

        if sender_role == "TEACHER":
            # Student must be in teacher's class — either as the
            # general class teacher (teacher_classes) OR, under
            # subject-specialist mode, as a subject teacher assigned
            # to one of this student's class subjects.
            student = await self._get_student(db, student_id)
            if not student.class_id:
                raise ForbiddenException("Student is not assigned to a class")

            tc_result = await db.execute(
                select(TeacherClass).where(
                    TeacherClass.teacher_id == sender_id,
                    TeacherClass.class_id == student.class_id,
                )
            )
            is_general_class_teacher = tc_result.scalar_one_or_none() is not None

            if not is_general_class_teacher:
                # Second chance: subject-specialist mode. If the
                # tenant has it on AND this teacher is assigned to
                # ANY subject in this student's class, they can
                # message the parent (the scope-to-subject rule is
                # applied at the UI / report-view level — a message
                # itself doesn't carry a subject tag).
                from app.models import Tenant
                from app.models.academic import ClassSubjectTeacher

                tenant = await db.get(Tenant, tenant_id)
                if tenant and tenant.subject_teacher_enabled:
                    subject_teacher = (await db.execute(
                        select(ClassSubjectTeacher).where(
                            ClassSubjectTeacher.teacher_id == sender_id,
                            ClassSubjectTeacher.class_id == student.class_id,
                        )
                    )).scalar_one_or_none()
                    if subject_teacher is None:
                        raise ForbiddenException(
                            "You can only message about students in classes "
                            "where you teach or own a subject.",
                        )
                else:
                    raise ForbiddenException(
                        "You can only message about students in your classes",
                    )

            # Recipient must be a parent of this student
            ps_result = await db.execute(
                select(ParentStudent).where(
                    ParentStudent.parent_id == recipient_id,
                    ParentStudent.student_id == student_id,
                    link_is_live(),
                )
            )
            if not ps_result.scalar_one_or_none():
                raise ForbiddenException("Recipient is not a parent of this student")

        elif sender_role == "PARENT":
            # Student must be parent's child
            ps_result = await db.execute(
                select(ParentStudent).where(
                    ParentStudent.parent_id == sender_id,
                    ParentStudent.student_id == student_id,
                )
            )
            if not ps_result.scalar_one_or_none():
                raise ForbiddenException("You can only message about your own children")

            # Recipient must be a staff member a parent is expected to
            # talk to about their child: a SCHOOL_ADMIN of the tenant,
            # or a teacher of the student's class. The earlier version
            # only allowed teachers-of-class — that blocked parents
            # from REPLYING to a thread an admin had started (common
            # pattern: admin DMs parent about an issue, parent gets
            # "You have no authority" when hitting Reply). Fix: also
            # permit any SCHOOL_ADMIN / SUPER_ADMIN of the same tenant.
            from app.models.user import User as _User, Role as _Role

            recipient = await db.get(_User, recipient_id)
            if (
                recipient is not None
                and recipient.tenant_id == tenant_id
                and recipient.role in (_Role.SCHOOL_ADMIN.value, _Role.SUPER_ADMIN.value)
                and recipient.is_active
                and recipient.deleted_at is None
            ):
                return

            student = await self._get_student(db, student_id)
            if not student.class_id:
                raise ForbiddenException("Student is not assigned to a class")

            tc_result = await db.execute(
                select(TeacherClass).where(
                    TeacherClass.teacher_id == recipient_id,
                    TeacherClass.class_id == student.class_id,
                )
            )
            if not tc_result.scalar_one_or_none():
                raise ForbiddenException(
                    "Recipient is not a teacher of this student's class "
                    "(and not an admin at this school)."
                )

        else:
            raise ForbiddenException("You do not have permission to send messages")

    async def _send_message_notifications(
        self,
        db: AsyncSession,
        message: Message,
        recipient_id: uuid.UUID,
    ) -> None:
        """Send in-app notification, email, and WebSocket event."""
        from app.services.notification_service import get_notification_service

        notification_service = get_notification_service()

        sender_name = "Unknown"
        if message.sender:
            sender_name = f"{message.sender.first_name} {message.sender.last_name}"

        student_name = ""
        if message.student:
            student_name = f"{message.student.first_name} {message.student.last_name}"

        # In-app notification
        await notification_service.create_notification(
            db=db,
            user_id=recipient_id,
            title=f"New message from {sender_name}",
            body=f"About {student_name}: {message.body[:100]}{'...' if len(message.body) > 100 else ''}",
            notification_type="MESSAGE_RECEIVED",
            # Thread id = the root message, so the row opens the conversation.
            reference_type="message_thread",
            reference_id=message.parent_message_id or message.id,
            student_id=message.student_id,
        )

        # Email notification
        try:
            from app.services.email_service import get_email_service

            email_service = get_email_service()

            # Get recipient email
            recipient_result = await db.execute(
                select(User).where(User.id == recipient_id)
            )
            recipient_user = recipient_result.scalar_one_or_none()
            if recipient_user and recipient_user.email:
                # Get tenant name
                from app.models.tenant import Tenant
                tenant = await db.get(Tenant, message.tenant_id)
                tenant_name = tenant.name if tenant else "ClassUp"

                from app.config import get_settings
                settings = get_settings()

                await email_service.send(
                    to=recipient_user.email,
                    subject=f"New message about {student_name}",
                    template_name="message_received.html",
                    context={
                        "sender_name": sender_name,
                        "student_name": student_name,
                        "message_body": message.body[:300],
                        "tenant_name": tenant_name,
                        "app_name": "ClassUp",
                        "base_url": settings.app_base_url,
                    },
                    from_name=tenant_name,
                )
                # WhatsApp mirror
                from app.services import parent_notifier
                await parent_notifier.notify_message_received(
                    db, recipient_user,
                    tenant_name=tenant_name, sender_name=sender_name,
                    student_name=student_name,
                )
        except Exception as e:
            logger.error(f"Failed to send message email: {e}")

        # WebSocket notification
        try:
            from app.services.realtime_service import get_connection_manager

            manager = get_connection_manager()
            tenant_id = str(message.tenant_id)

            await manager.send_message_received(
                user_id=str(recipient_id),
                tenant_id=tenant_id,
                message_data={
                    "message_id": str(message.id),
                    "sender_name": sender_name,
                    "student_name": student_name,
                    "body_preview": message.body[:100],
                },
            )

            # Update the RECIPIENT's unread counts (this used to count the
            # sender's messages and send 0 notifications).
            unread = await self.get_unread_count(db, user_id=recipient_id)
            unread_notifications = await notification_service.get_unread_count(
                db, recipient_id,
            )
            await manager.send_unread_count(
                user_id=str(recipient_id),
                tenant_id=tenant_id,
                messages=unread,
                notifications=unread_notifications,
            )
        except Exception as e:
            logger.error(f"Failed to send WebSocket notification: {e}")


# Singleton
_message_service: MessageService | None = None


def get_message_service() -> MessageService:
    """Get the message service singleton."""
    global _message_service
    if _message_service is None:
        _message_service = MessageService()
    return _message_service
