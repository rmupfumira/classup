"""Tenant-local dates (N-12).

The server runs in UTC; schools don't. Around midnight ``date.today()``
on the server is the wrong school day, so anything that asks "is this
today / tomorrow / in the past" for a school uses ``tenant_today``.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_TZ = "Africa/Harare"  # same default as Tenant.timezone


def now_utc() -> datetime:
    """The current instant (a seam tests can monkeypatch)."""
    return datetime.now(timezone.utc)


def tenant_tz(tenant) -> ZoneInfo:
    """The tenant's IANA zone (``settings.timezone``), else Africa/Harare,
    else UTC for an unrecognised name."""
    name = DEFAULT_TZ
    if tenant is not None:
        name = ((getattr(tenant, "settings", None) or {}).get("timezone")) or name
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def tenant_today(tenant, now: datetime | None = None) -> date:
    """Today's date in the tenant's timezone."""
    return (now or now_utc()).astimezone(tenant_tz(tenant)).date()
