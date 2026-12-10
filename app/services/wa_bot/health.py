"""WhatsApp orchestrator health: one snapshot from SQL, and its alerts
(design §13.3).

``snapshot(db)`` reads the existing tables only (no metrics stack):

- the inbound queue by status with its oldest age, DEAD in the last
  15 minutes and open ``whatsapp_inbound_requeue`` dead letters;
- open outbound parts by state with their oldest age;
- delivery outcomes, ``UNKNOWN`` / ``UNCERTAIN`` and
  ``duplicate_confirmed`` in the last hour;
- turn outcomes with p95 queue lag and total time in the last hour, and
  the ``FALLBACK_MENU`` share against its 7-day baseline;
- unmatched delivery receipts in the last hour;
- failures per school in the last hour;
- knowledge versions stuck in ``UPLOADED`` / ``EXTRACTING`` for more than
  15 minutes, and versions that failed ingestion in the last hour.

``evaluate(snapshot)`` turns it into ``Alert``s with the thresholds of
§13.3. ``check_and_notify()`` (the ``wa_health_check`` job, every 5
minutes) evaluates them and emails the platform's super admins, at most
once per hour per alert while it persists; the last-sent times live in
``system_settings`` (key ``wa_health_alerts``) under a row lock, so two
overlapping runs never send twice.

Everything here is counts, ages and codes: no message text, amounts,
names of parents or children, or phone numbers. The page shows school
names (platform admins only); the email does not.

The page runs as the super admin (RLS lets a super admin see every
school). The job runs under the reviewed bypass reason
``jobs: WhatsApp health check (platform-wide)``.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# --- Thresholds (design §13.3) ---
OLDEST_RECEIVED_MAX_S: Final[int] = 120
DEAD_WINDOW_MIN: Final[int] = 15
PENDING_PART_MAX_S: Final[int] = 120
UNKNOWN_MAX_PER_HOUR: Final[int] = 5
DUPLICATES_MAX_PER_HOUR: Final[int] = 0
FAILED_SHARE_MAX: Final[float] = 0.10
# Below this many parts in the hour a failure share is noise.
FAILED_SHARE_MIN_PARTS: Final[int] = 10
# FALLBACK_MENU share alert: at least double the 7-day share, and at
# least this many fallbacks in the hour (a quiet hour is not a trend).
FALLBACK_MIN_COUNT: Final[int] = 5
FALLBACK_FACTOR: Final[float] = 2.0
# With no fallbacks in the baseline, this share in the hour alerts.
FALLBACK_SHARE_NO_BASELINE: Final[float] = 0.20
NO_CLAIMS_WINDOW_MIN: Final[int] = 5
# Knowledge ingestion: a version this long in UPLOADED / EXTRACTING is
# stuck (matches knowledge_ingest.STUCK_AFTER, which re-queues it).
KNOWLEDGE_STUCK_MIN: Final[int] = 15
# Reply speed as the parent feels it: our receipt of their message → Meta
# accepting the first reply part (design §12.5, decision D-2: watch real
# traffic before scaling). Alert when the hour's p95 is over target on at
# least REPLY_MIN_SAMPLE replies.
REPLY_TARGET_S: Final[int] = 30
REPLY_MIN_SAMPLE: Final[int] = 20
REPLY_TIMEZONE: Final[str] = "Africa/Johannesburg"

# Each alert fires at most once per this while it persists.
ALERT_REPEAT_S: Final[int] = 3600
STATE_KEY: Final[str] = "wa_health_alerts"
HEALTH_PATH: Final[str] = "/admin/whatsapp-health"
BYPASS_REASON: Final[str] = "jobs: WhatsApp health check (platform-wide)"


@dataclass
class Snapshot:
    taken_at: datetime
    inbound_queue: list[dict] = field(default_factory=list)
    oldest_received_s: float | None = None
    dead_15m: int = 0
    open_dead_letters: int = 0
    inbound_last_5m: int = 0
    last_claim_age_s: float | None = None
    parts_open: list[dict] = field(default_factory=list)
    oldest_pending_part_s: float | None = None
    delivery_1h: list[dict] = field(default_factory=list)
    parts_1h: int = 0
    parts_failed_1h: int = 0
    unknown_open: int = 0
    uncertain_1h: int = 0
    duplicates_1h: int = 0
    turns_1h: list[dict] = field(default_factory=list)
    turns_total_1h: int = 0
    p95_queue_lag_ms: float | None = None
    p95_total_ms: float | None = None
    fallback_1h: int = 0
    fallback_share_1h: float | None = None
    fallback_share_7d: float | None = None
    breaker_open_1h: int = 0
    unmatched_receipts_1h: int = 0
    schools: list[dict] = field(default_factory=list)
    knowledge_stuck: int = 0
    knowledge_oldest_stuck_s: float | None = None
    knowledge_failed_1h: int = 0
    # Reply speed (seconds): per window (1 h / 24 h / 7 d) and per day.
    reply_windows: list[dict] = field(default_factory=list)
    reply_days: list[dict] = field(default_factory=list)
    replies_1h: int = 0
    reply_p95_1h_s: float | None = None
    peak_per_minute_24h: int = 0
    peak_per_minute_7d: int = 0

    @property
    def failed_share_1h(self) -> float | None:
        return self.parts_failed_1h / self.parts_1h if self.parts_1h else None

    def as_dict(self) -> dict:
        d = asdict(self)
        d["failed_share_1h"] = self.failed_share_1h
        return d


@dataclass(frozen=True)
class Alert:
    key: str
    title: str
    detail: str


def _age(value) -> float | None:
    if value is None:
        return None
    return max(0.0, float(value.total_seconds()))


async def _rows(db: AsyncSession, sql: str, **params) -> list[dict]:
    return [dict(r) for r in (await db.execute(text(sql), params)).mappings().all()]


async def _scalar(db: AsyncSession, sql: str, **params) -> Any:
    return (await db.execute(text(sql), params)).scalar()


async def snapshot(db: AsyncSession) -> Snapshot:
    """One read of every §13.3 signal (a few cheap, indexed queries)."""
    snap = Snapshot(taken_at=datetime.now(UTC))

    # Inbound queue (partial index ix_wa_inbound_pending_age).
    for r in await _rows(db, """
        SELECT status, count(*) AS n, now() - min(created_at) AS oldest
          FROM whatsapp_inbound_messages
         WHERE status IN ('RECEIVED', 'PROCESSING', 'RETRY_WAIT')
         GROUP BY status ORDER BY status
    """):
        age = _age(r["oldest"])
        snap.inbound_queue.append({"status": r["status"], "count": r["n"], "oldest_s": age})
        if r["status"] == "RECEIVED":
            snap.oldest_received_s = age
    snap.dead_15m = int(await _scalar(db, """
        SELECT count(*) FROM whatsapp_inbound_messages
         WHERE status = 'DEAD' AND processed_at > now() - make_interval(mins => :m)
    """, m=DEAD_WINDOW_MIN) or 0)
    snap.open_dead_letters = int(await _scalar(db, """
        SELECT count(*) FROM job_dead_letters
         WHERE job_name = 'whatsapp_inbound_requeue' AND resolved_at IS NULL
    """) or 0)
    # Worker down: messages arrive but nothing was claimed for 5 minutes.
    snap.inbound_last_5m = int(await _scalar(db, """
        SELECT count(*) FROM whatsapp_inbound_messages
         WHERE created_at > now() - make_interval(mins => :m)
    """, m=NO_CLAIMS_WINDOW_MIN) or 0)
    snap.last_claim_age_s = _age(await _scalar(db, """
        SELECT now() - max(claimed_at) FROM whatsapp_inbound_messages
         WHERE created_at > now() - interval '1 day'
    """))

    # Open parts (partial index ix_wa_outbound_pending).
    for r in await _rows(db, """
        SELECT state, count(*) AS n, now() - min(created_at) AS oldest
          FROM whatsapp_outbound_messages
         WHERE state IN ('PENDING', 'SENDING', 'RETRY_WAIT', 'UNKNOWN')
         GROUP BY state ORDER BY state
    """):
        age = _age(r["oldest"])
        snap.parts_open.append({"state": r["state"], "count": r["n"], "oldest_s": age})
        if r["state"] == "PENDING":
            snap.oldest_pending_part_s = age
        if r["state"] == "UNKNOWN":
            snap.unknown_open = int(r["n"])

    # Delivery outcomes, last hour (v2 parts carry a kind).
    snap.delivery_1h = await _rows(db, """
        SELECT state, failure_reason, delivery_status, count(*) AS n
          FROM whatsapp_outbound_messages
         WHERE kind IS NOT NULL AND created_at > now() - interval '1 hour'
         GROUP BY 1, 2, 3 ORDER BY 4 DESC
    """)
    for r in snap.delivery_1h:
        snap.parts_1h += int(r["n"])
        if r["state"] in ("FAILED", "EXPIRED"):
            snap.parts_failed_1h += int(r["n"])
        if r["state"] == "FAILED" and r["failure_reason"] == "UNCERTAIN":
            snap.uncertain_1h += int(r["n"])
    snap.duplicates_1h = int(await _scalar(db, """
        SELECT count(*) FROM whatsapp_outbound_attempts
         WHERE duplicate_confirmed AND started_at > now() - interval '1 hour'
    """) or 0)

    # Turns, last hour.
    snap.turns_1h = await _rows(db, """
        SELECT outcome, reason, count(*) AS n,
               percentile_cont(0.95) WITHIN GROUP (ORDER BY queue_lag_ms) AS p95_queue_lag_ms,
               percentile_cont(0.95) WITHIN GROUP (ORDER BY total_ms) AS p95_total_ms
          FROM whatsapp_bot_turns WHERE created_at > now() - interval '1 hour'
         GROUP BY 1, 2 ORDER BY 3 DESC
    """)
    overall = (await db.execute(text("""
        SELECT count(*) AS n,
               count(*) FILTER (WHERE outcome = 'FALLBACK_MENU') AS fallback,
               count(*) FILTER (WHERE reason = 'BREAKER_OPEN') AS breaker,
               percentile_cont(0.95) WITHIN GROUP (ORDER BY queue_lag_ms) AS p95_lag,
               percentile_cont(0.95) WITHIN GROUP (ORDER BY total_ms) AS p95_total
          FROM whatsapp_bot_turns WHERE created_at > now() - interval '1 hour'
    """))).mappings().one()
    snap.turns_total_1h = int(overall["n"] or 0)
    snap.fallback_1h = int(overall["fallback"] or 0)
    snap.breaker_open_1h = int(overall["breaker"] or 0)
    snap.p95_queue_lag_ms = overall["p95_lag"]
    snap.p95_total_ms = overall["p95_total"]
    if snap.turns_total_1h:
        snap.fallback_share_1h = snap.fallback_1h / snap.turns_total_1h
    base = (await db.execute(text("""
        SELECT count(*) AS n, count(*) FILTER (WHERE outcome = 'FALLBACK_MENU') AS fallback
          FROM whatsapp_bot_turns
         WHERE created_at > now() - interval '7 days'
           AND created_at <= now() - interval '1 hour'
    """))).mappings().one()
    if base["n"]:
        snap.fallback_share_7d = int(base["fallback"] or 0) / int(base["n"])

    await _reply_speed(db, snap)

    snap.unmatched_receipts_1h = int(await _scalar(db, """
        SELECT count(*) FROM whatsapp_delivery_events
         WHERE part_id IS NULL AND received_at > now() - interval '1 hour'
    """) or 0)

    # Per school, last hour: failed turns and failed / expired parts.
    snap.schools = await _rows(db, """
        WITH t AS (
            SELECT tenant_id, count(*) AS turns,
                   count(*) FILTER (WHERE outcome = 'FAILED') AS failed_turns,
                   count(*) FILTER (WHERE outcome = 'FALLBACK_MENU') AS fallback_turns
              FROM whatsapp_bot_turns
             WHERE created_at > now() - interval '1 hour' AND tenant_id IS NOT NULL
             GROUP BY tenant_id
        ), p AS (
            SELECT tenant_id, count(*) AS parts,
                   count(*) FILTER (WHERE state IN ('FAILED', 'EXPIRED')) AS failed_parts
              FROM whatsapp_outbound_messages
             WHERE kind IS NOT NULL AND created_at > now() - interval '1 hour'
               AND tenant_id IS NOT NULL
             GROUP BY tenant_id
        )
        SELECT coalesce(t.tenant_id, p.tenant_id) AS tenant_id, tn.name AS school,
               coalesce(t.turns, 0) AS turns, coalesce(t.failed_turns, 0) AS failed_turns,
               coalesce(t.fallback_turns, 0) AS fallback_turns,
               coalesce(p.parts, 0) AS parts, coalesce(p.failed_parts, 0) AS failed_parts
          FROM t FULL OUTER JOIN p ON p.tenant_id = t.tenant_id
          LEFT JOIN tenants tn ON tn.id = coalesce(t.tenant_id, p.tenant_id)
         WHERE coalesce(t.failed_turns, 0) + coalesce(p.failed_parts, 0) > 0
         ORDER BY coalesce(t.failed_turns, 0) + coalesce(p.failed_parts, 0) DESC
         LIMIT 50
    """)

    # Knowledge ingestion (ix_kdv_tenant_status covers the status filter).
    row = (await db.execute(text("""
        SELECT count(*) FILTER (WHERE status IN ('UPLOADED', 'EXTRACTING')
                                  AND updated_at < now() - make_interval(mins => :m)) AS stuck,
               now() - min(updated_at) FILTER (WHERE status IN ('UPLOADED', 'EXTRACTING')
                                  AND updated_at < now() - make_interval(mins => :m)) AS oldest,
               count(*) FILTER (WHERE status = 'EXTRACTION_FAILED'
                                  AND updated_at > now() - interval '1 hour') AS failed
          FROM knowledge_document_versions
         WHERE deleted_at IS NULL
           AND status IN ('UPLOADED', 'EXTRACTING', 'EXTRACTION_FAILED')
    """), {"m": KNOWLEDGE_STUCK_MIN})).mappings().one()
    snap.knowledge_stuck = int(row["stuck"] or 0)
    snap.knowledge_oldest_stuck_s = _age(row["oldest"])
    snap.knowledge_failed_1h = int(row["failed"] or 0)
    return snap


def _fmt_s(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 120:
        return f"{seconds}s"
    if seconds < 7200:
        return f"{seconds // 60}m {seconds % 60}s"
    return f"{seconds // 3600}h {(seconds % 3600) // 60}m"


_REPLIES_CTE = """
    WITH replies AS (
        SELECT i.created_at AS received,
               extract(epoch FROM min(a.finished_at) - i.created_at)::float8 AS secs
          FROM whatsapp_inbound_messages i
          JOIN whatsapp_outbound_messages o ON o.inbound_message_id = i.id
          JOIN whatsapp_outbound_attempts a ON a.part_id = o.id AND a.outcome = 'ACCEPTED'
         WHERE i.created_at > now() - interval '7 days' AND a.finished_at IS NOT NULL
         GROUP BY i.id, i.created_at
    )
"""


async def _reply_speed(db: AsyncSession, snap: Snapshot) -> None:
    """How long parents wait for a reply, from our own tables."""
    windows = []
    for label, interval in (("Last hour", "1 hour"), ("Last 24 hours", "24 hours"),
                            ("Last 7 days", "7 days")):
        row = (await db.execute(text(_REPLIES_CTE + f"""
            SELECT count(*) AS n,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY secs) AS p50,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY secs) AS p95,
                   max(secs) AS max_s,
                   avg((secs <= :target)::int)::float8 AS within
              FROM replies WHERE received > now() - interval '{interval}'
        """), {"target": REPLY_TARGET_S})).mappings().one()
        windows.append({"label": label, "n": int(row["n"] or 0), "p50_s": row["p50"],
                        "p95_s": row["p95"], "max_s": row["max_s"],
                        "within_target": float(row["within"]) if row["within"] is not None
                        else None})
    snap.reply_windows = windows
    snap.replies_1h = windows[0]["n"]
    snap.reply_p95_1h_s = windows[0]["p95_s"]
    snap.reply_days = await _rows(db, _REPLIES_CTE + """
        SELECT (received AT TIME ZONE :tz)::date AS day, count(*) AS n,
               percentile_cont(0.95) WITHIN GROUP (ORDER BY secs) AS p95_s,
               avg((secs <= :target)::int)::float8 AS within_target
          FROM replies GROUP BY 1 ORDER BY 1 DESC
    """, tz=REPLY_TIMEZONE, target=REPLY_TARGET_S)
    peaks = (await db.execute(text("""
        SELECT coalesce(max(n) FILTER (WHERE minute > now() - interval '24 hours'), 0) AS d,
               coalesce(max(n), 0) AS w
          FROM (SELECT date_trunc('minute', created_at) AS minute, count(*) AS n
                  FROM whatsapp_inbound_messages
                 WHERE created_at > now() - interval '7 days' GROUP BY 1) m
    """))).mappings().one()
    snap.peak_per_minute_24h = int(peaks["d"])
    snap.peak_per_minute_7d = int(peaks["w"])
    peak_days = {r["day"]: r["n"] for r in await _rows(db, """
        SELECT day, max(n) AS n FROM (
            SELECT (created_at AT TIME ZONE :tz)::date AS day,
                   date_trunc('minute', created_at) AS minute, count(*) AS n
              FROM whatsapp_inbound_messages
             WHERE created_at > now() - interval '7 days' GROUP BY 1, 2) m
         GROUP BY 1
    """, tz=REPLY_TIMEZONE)}
    for d in snap.reply_days:
        d["peak_per_minute"] = peak_days.get(d["day"], 0)


def evaluate(snap: Snapshot) -> list[Alert]:
    """The §13.3 alerts that hold in ``snap`` (counts and ages only)."""
    alerts: list[Alert] = []
    if snap.oldest_received_s is not None and snap.oldest_received_s > OLDEST_RECEIVED_MAX_S:
        alerts.append(Alert(
            "oldest_received", "Inbound messages waiting",
            f"The oldest RECEIVED inbound message is {_fmt_s(snap.oldest_received_s)} old "
            f"(threshold {_fmt_s(OLDEST_RECEIVED_MAX_S)}).",
        ))
    if snap.dead_15m > 0:
        alerts.append(Alert(
            "dead_inbound", "Inbound messages DEAD",
            f"{snap.dead_15m} inbound message(s) went DEAD in the last {DEAD_WINDOW_MIN} "
            f"minutes; {snap.open_dead_letters} dead letter(s) open on /admin/jobs.",
        ))
    if (snap.oldest_pending_part_s is not None
            and snap.oldest_pending_part_s > PENDING_PART_MAX_S):
        alerts.append(Alert(
            "pending_part_age", "Outbound parts waiting",
            f"The oldest PENDING outbound part is {_fmt_s(snap.oldest_pending_part_s)} old "
            f"(threshold {_fmt_s(PENDING_PART_MAX_S)}).",
        ))
    unresolved = snap.unknown_open + snap.uncertain_1h
    if unresolved > UNKNOWN_MAX_PER_HOUR:
        alerts.append(Alert(
            "unknown_parts", "Ambiguous sends unresolved",
            f"{snap.unknown_open} part(s) UNKNOWN now and {snap.uncertain_1h} ended "
            f"FAILED/UNCERTAIN in the last hour (threshold {UNKNOWN_MAX_PER_HOUR}).",
        ))
    if snap.duplicates_1h > DUPLICATES_MAX_PER_HOUR:
        alerts.append(Alert(
            "duplicate_confirmed", "Duplicate sends confirmed",
            f"{snap.duplicates_1h} send attempt(s) confirmed as duplicates in the last hour "
            "(investigate).",
        ))
    share = snap.failed_share_1h
    if share is not None and snap.parts_1h >= FAILED_SHARE_MIN_PARTS and share > FAILED_SHARE_MAX:
        alerts.append(Alert(
            "failed_parts", "Outbound parts failing",
            f"{snap.parts_failed_1h} of {snap.parts_1h} parts ({share:.0%}) ended FAILED or "
            f"EXPIRED in the last hour (threshold {FAILED_SHARE_MAX:.0%}).",
        ))
    if snap.fallback_share_1h is not None and snap.fallback_1h >= FALLBACK_MIN_COUNT:
        base = snap.fallback_share_7d
        if base:
            rising = snap.fallback_share_1h >= FALLBACK_FACTOR * base
        else:
            rising = snap.fallback_share_1h >= FALLBACK_SHARE_NO_BASELINE
        if rising:
            base_txt = f"{base:.0%}" if base is not None else "none"
            alerts.append(Alert(
                "fallback_menu", "AI falling back to MENU",
                f"{snap.fallback_1h} of {snap.turns_total_1h} turns ({snap.fallback_share_1h:.0%}) "
                f"fell back to MENU in the last hour (7-day share {base_txt}); "
                f"{snap.breaker_open_1h} with the LLM breaker open.",
            ))
    if snap.inbound_last_5m > 0 and (
            snap.last_claim_age_s is None or snap.last_claim_age_s > NO_CLAIMS_WINDOW_MIN * 60):
        last = "never" if snap.last_claim_age_s is None else f"{_fmt_s(snap.last_claim_age_s)} ago"
        alerts.append(Alert(
            "no_claims", "No claims while messages arrive (worker down?)",
            f"{snap.inbound_last_5m} inbound message(s) arrived in the last "
            f"{NO_CLAIMS_WINDOW_MIN} minutes and the last claim was {last}.",
        ))
    if (snap.replies_1h >= REPLY_MIN_SAMPLE and snap.reply_p95_1h_s is not None
            and snap.reply_p95_1h_s > REPLY_TARGET_S):
        alerts.append(Alert(
            "reply_slow", "Parents are waiting too long for replies",
            f"95% of the {snap.replies_1h} replies in the last hour went out within "
            f"{_fmt_s(snap.reply_p95_1h_s)} (target {REPLY_TARGET_S} s). If this keeps "
            "happening at busy times, add a second worker process (design §12.5).",
        ))
    if snap.knowledge_stuck > 0:
        oldest = (f"; oldest {_fmt_s(snap.knowledge_oldest_stuck_s)}"
                  if snap.knowledge_oldest_stuck_s is not None else "")
        alerts.append(Alert(
            "knowledge_stuck", "Knowledge documents stuck in processing",
            f"{snap.knowledge_stuck} knowledge version(s) have been waiting to be read for more "
            f"than {KNOWLEDGE_STUCK_MIN} minutes{oldest}; {snap.knowledge_failed_1h} failed in the "
            "last hour. Check that the worker is running (knowledge_ingest / "
            "knowledge_ingest_sweep).",
        ))
    return alerts


# ---------------------------------------------------------------------------
# Alert de-duplication and delivery
# ---------------------------------------------------------------------------

def due_alerts(alerts: list[Alert], state: dict, now: datetime) -> tuple[list[Alert], dict]:
    """Which alerts to send now, and the new state. An alert is due when
    it was never sent or last sent ``ALERT_REPEAT_S`` ago; an alert that
    cleared is dropped from the state (so it fires again if it returns)."""
    new_state: dict = {}
    due: list[Alert] = []
    for alert in alerts:
        prev = state.get(alert.key) or {}
        last = prev.get("last_sent")
        try:
            last_dt = datetime.fromisoformat(last) if last else None
        except ValueError:
            last_dt = None
        if last_dt is None or (now - last_dt).total_seconds() >= ALERT_REPEAT_S:
            due.append(alert)
            new_state[alert.key] = {"last_sent": now.isoformat(),
                                    "first_seen": prev.get("first_seen") or now.isoformat()}
        else:
            new_state[alert.key] = prev
    return due, new_state


async def _lock_state(db: AsyncSession) -> dict:
    """The alert state row, locked for this transaction (created if missing)."""
    await db.execute(text("""
        INSERT INTO system_settings (id, key, value, created_at, updated_at)
        VALUES (gen_random_uuid(), :k, '{}'::jsonb, now(), now())
        ON CONFLICT (key) DO NOTHING
    """), {"k": STATE_KEY})
    value = (await db.execute(text(
        "SELECT value FROM system_settings WHERE key = :k FOR UPDATE"
    ), {"k": STATE_KEY})).scalar()
    return dict(value or {})


async def _save_state(db: AsyncSession, state: dict) -> None:
    import json

    await db.execute(text(
        "UPDATE system_settings SET value = CAST(:v AS jsonb), updated_at = now() WHERE key = :k"
    ), {"v": json.dumps(state), "k": STATE_KEY})


async def _super_admin_recipients(db: AsyncSession) -> list[tuple[str, str, str]]:
    rows = (await db.execute(text("""
        SELECT email, coalesce(nullif(first_name, ''), 'there') AS name, id FROM users
         WHERE role = 'SUPER_ADMIN' AND is_active AND deleted_at IS NULL
           AND tenant_id IS NULL AND email IS NOT NULL
    """))).all()
    return [(r[0], r[1], r[2]) for r in rows]


async def send_alert_email(db: AsyncSession, alerts: list[Alert]) -> int:
    """One email per platform super admin listing ``alerts``. Returns the
    number of emails the provider accepted."""
    from app.config import settings
    from app.services.email_service import get_email_service

    recipients = await _super_admin_recipients(db)
    if not recipients:
        logger.warning("WhatsApp health: %d alert(s) but no super admin to email", len(alerts))
        return 0
    title = (alerts[0].title if len(alerts) == 1
             else f"{len(alerts)} WhatsApp health alerts")
    body = " ".join(f"{a.title}: {a.detail}" for a in alerts)
    url = f"{settings.app_base_url.rstrip('/')}{HEALTH_PATH}"
    svc = get_email_service()
    sent = 0
    for email, name, _uid in recipients:
        if await svc.send_admin_notification(
            to=email, admin_name=name, notification_type="WHATSAPP_HEALTH",
            title=title, body=body, tenant_name=f"{settings.app_name} platform",
            action_url=url,
        ):
            sent += 1
    # In-app (and so push) for the same people.
    try:
        from app.services.notification_service import get_notification_service

        from app.utils.rls import rls_bypass

        with rls_bypass("whatsapp health: notify super admins in-app"):
            await get_notification_service().create_bulk_notifications(
                db, [uid for _, _, uid in recipients], title[:255], body[:4000],
                "WHATSAPP_HEALTH", tenant_id=None, commit=False,
            )
    except Exception:
        logger.exception("WhatsApp health: in-app notification failed")
    return sent


async def check_and_notify(db: AsyncSession, *, now: datetime | None = None,
                           sender=None) -> dict:
    """Evaluate the alerts and notify the super admins of those due. One
    transaction: the state row stays locked until the result is saved, so
    overlapping runs cannot send the same alert twice. Idempotent: a
    re-run within the hour sends nothing new.

    ``sender(db, alerts) -> int`` defaults to ``send_alert_email``."""
    now = now or datetime.now(UTC)
    snap = await snapshot(db)
    alerts = evaluate(snap)
    state = await _lock_state(db)
    due, new_state = due_alerts(alerts, state, now)
    sent = 0
    if due:
        for alert in due:
            # Counts and codes only: safe for logs and Sentry.
            logger.error("WhatsApp health alert %s: %s", alert.key, alert.detail)
        try:
            sent = await (sender or send_alert_email)(db, due)
        except Exception:
            # Keep the old state: the next run tries again.
            logger.exception("WhatsApp health: alert email failed; retrying next run")
            await db.rollback()
            return {"alerts": [a.key for a in alerts], "sent": [], "emails": 0, "error": True}
    await _save_state(db, new_state)
    await db.commit()
    return {"alerts": [a.key for a in alerts], "sent": [a.key for a in due], "emails": sent}


def fmt_age(seconds: float | None) -> str:
    """Template helper: a compact age, or a dash."""
    return "—" if seconds is None else _fmt_s(seconds)
