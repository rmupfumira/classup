"""Push for every in-app notification (owner rule 2026-12-10: whatever goes
by WhatsApp or email also goes as a push).

Hooked on the ORM: new ``Notification`` rows are remembered at flush and,
once their transaction **commits**, queued as one ``push_notifications``
job (rolled-back work never pushes). The job sends each row to the
recipient's

* phones with the app (``app_push_tokens``: Android via Firebase, iPhone
  via Apple's APNs), and
* browsers that enabled notifications (Web Push, ``push_subscriptions``).

Tapping opens ``/notifications/{id}/open``, which marks the row read and
goes to the right page (computed on the server). Every send is best
effort; dead tokens / subscriptions are removed.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timezone

from sqlalchemy import event, select
from sqlalchemy.orm import Session

from app.models.notification import Notification, NotificationType

logger = logging.getLogger(__name__)

JOB = "push_notifications"

# Never sent by WhatsApp or email, so no push either: "arrived at school"
# for every child every morning would bury the pushes that matter.
NO_PUSH_TYPES: frozenset[str] = frozenset({
    NotificationType.ATTENDANCE_MARKED.value,
})

_KEY = "_push_notification_ids"


@event.listens_for(Session, "after_flush")
def _remember_new_notifications(session: Session, flush_context) -> None:
    for obj in session.new:
        if isinstance(obj, Notification) and obj.notification_type not in NO_PUSH_TYPES:
            session.info.setdefault(_KEY, []).append(str(obj.id))


@event.listens_for(Session, "after_commit")
def _queue_after_commit(session: Session) -> None:
    ids = session.info.pop(_KEY, None)
    if not ids:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    loop.create_task(_enqueue(ids))


@event.listens_for(Session, "after_rollback")
def _forget_on_rollback(session: Session) -> None:
    session.info.pop(_KEY, None)


async def _enqueue(ids: list[str]) -> None:
    from app.jobs import enqueue

    try:
        await enqueue(JOB, notification_ids=ids)
    except Exception:  # noqa: BLE001 - pushing must never break the request
        logger.exception("Could not queue push for %d notification(s)", len(ids))


def _open_url(n: Notification) -> str:
    return f"/notifications/{n.id}/open"


async def deliver(notification_ids: list[str]) -> dict[str, int]:
    """Send the pushes for these notification rows. Idempotent enough for a
    retry: a row is only ever pushed by this job, and the job is queued
    once per commit."""
    from app import database
    from app.models.mobile_app import AppPushToken
    from app.services import apns_service, fcm_service, push_service
    from app.utils.rls import rls_bypass

    counts = {"notifications": 0, "app_sent": 0, "app_dead": 0, "web_sent": 0}
    ids = []
    for raw in notification_ids:
        try:
            ids.append(uuid.UUID(str(raw)))
        except ValueError:
            continue
    if not ids:
        return counts

    # The worker has no tenant context; these are rows by id that this
    # job's own commit hook queued.
    with rls_bypass("push: deliver notifications by id"):
        async with database.get_db_context() as db:
            rows = (await db.execute(
                select(Notification).where(Notification.id.in_(ids))
            )).scalars().all()
            user_ids = {n.user_id for n in rows}
            tokens = (await db.execute(
                select(AppPushToken).where(
                    AppPushToken.user_id.in_(user_ids), AppPushToken.deleted_at.is_(None),
                )
            )).scalars().all() if user_ids and (
                fcm_service.is_configured() or apns_service.is_configured()) else []
            by_user: dict[uuid.UUID, list[AppPushToken]] = {}
            for t in tokens:
                by_user.setdefault(t.user_id, []).append(t)

            web_ready = (await push_service.get_vapid_config(db)).configured
            for n in rows:
                counts["notifications"] += 1
                url = _open_url(n)
                tag = f"{n.reference_type or n.notification_type}:{n.reference_id or n.id}"
                for t in list(by_user.get(n.user_id, [])):
                    sender = apns_service if t.provider == "APNS" else fcm_service
                    if not sender.is_configured():
                        continue
                    outcome, err = await sender.send(
                        t.token, n.title, n.body or "",
                        {"url": url, "notification_id": str(n.id), "tag": tag[:64]},
                    )
                    if outcome == sender.OK:
                        counts["app_sent"] += 1
                    elif outcome == sender.DEAD:
                        counts["app_dead"] += 1
                        by_user[n.user_id].remove(t)
                        await db.delete(t)
                    else:
                        t.last_failed_at = datetime.now(timezone.utc)
                        t.last_error = err
                if web_ready:
                    try:
                        res = await push_service.send_to_user(db, n.user_id, {
                            "title": n.title, "body": n.body or "", "url": url, "tag": tag[:64],
                        })
                        counts["web_sent"] += res.sent
                    except Exception:  # noqa: BLE001
                        logger.exception("Web push failed for notification %s", n.id)
            await db.commit()
    return counts
