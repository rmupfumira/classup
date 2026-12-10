"""Presentation helpers for the parent messaging screens (inbox + thread).

Pure functions over data the message service already returned: no DB
access, no permission decisions. Times are shown in the school's
timezone.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any, Iterable
from zoneinfo import ZoneInfo


def _local(dt: datetime | None, tz: ZoneInfo) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(tz)


def when_label(dt: datetime | None, tz: ZoneInfo, today: date) -> str:
    """Short list time: "14:05" today, "Yesterday", weekday this week,
    else "28 Nov" (with the year when it isn't this year)."""
    local = _local(dt, tz)
    if local is None:
        return ""
    d = local.date()
    days = (today - d).days
    if days <= 0:
        return local.strftime("%H:%M")
    if days == 1:
        return "Yesterday"
    if days < 7:
        return local.strftime("%a")
    if d.year == today.year:
        return f"{d.day} {local.strftime('%b')}"
    return f"{d.day} {local.strftime('%b %Y')}"


def day_label(d: date, today: date) -> str:
    """Chat day separator: "Today", "Yesterday", "Fri 28 Nov"."""
    days = (today - d).days
    if days == 0:
        return "Today"
    if days == 1:
        return "Yesterday"
    if d.year == today.year:
        return f"{d.strftime('%a')} {d.day} {d.strftime('%b')}"
    return f"{d.strftime('%a')} {d.day} {d.strftime('%b %Y')}"


def initials(name: str | None) -> str:
    parts = [p for p in (name or "").split() if p]
    if not parts:
        return "?"
    if len(parts) == 1:
        return parts[0][0].upper()
    return (parts[0][0] + parts[-1][0]).upper()


def decorate_conversations(convs: Iterable[dict], tz: ZoneInfo, today: date) -> list[dict]:
    """Add ``when``, ``initials`` and ``is_office`` to each inbox row."""
    out = []
    for c in convs:
        row = dict(c)
        row["when"] = when_label(c.get("last_message_at"), tz, today)
        row["is_office"] = bool(c.get("is_contact")) and c.get("other_user_id") is None
        row["initials"] = initials(c.get("other_user_name"))
        out.append(row)
    return out


def thread_items(messages: Iterable[Any], user_id: Any, tz: ZoneInfo, today: date,
                 read_ids: set | None = None) -> list[dict]:
    """Chat items in order: ``{"kind": "day", "label"}`` separators and
    ``{"kind": "msg", "msg", "own", "time", "receipt"}`` rows.

    ``receipt`` is set on the parent's own LAST message only: "seen"
    when any recipient has read it, else "sent". ``read_ids``: ids of the
    messages someone has read, queried by the caller (the thread's message
    rows are loaded without their recipients, so reading
    ``message.recipients`` here would be a lazy load in sync code).
    """
    items: list[dict] = []
    last_day: date | None = None
    own_last_idx: int | None = None
    for m in messages:
        local = _local(m.created_at, tz)
        d = local.date() if local else today
        if d != last_day:
            items.append({"kind": "day", "label": day_label(d, today)})
            last_day = d
        own = str(m.sender_id) == str(user_id)
        items.append({
            "kind": "msg", "msg": m, "own": own,
            "time": local.strftime("%H:%M") if local else "",
            "receipt": None,
        })
        if own:
            own_last_idx = len(items) - 1
    # Only when the parent's message is the newest one in the thread.
    if own_last_idx is not None and own_last_idx == len(items) - 1:
        m = items[own_last_idx]["msg"]
        if read_ids is not None:
            seen = m.id in read_ids
        else:
            recipients = m.__dict__.get("recipients") or []  # only if already loaded
            seen = any(getattr(r, "is_read", False) for r in recipients)
        items[own_last_idx]["receipt"] = "seen" if seen else "sent"
    return items
