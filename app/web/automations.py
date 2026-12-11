"""Settings → Automations (school admins): the school's calendar
automations, the editor with a live preview, and the activity log.

Thin pages over ``/api/v1/automations`` and ``/api/v1/automation-runs``
(``app/static/js/automations.js``). Design:
docs/school-calendar-automation-design.md §6.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.exceptions import NotFoundException
from app.models.user import Role
from app.services import automation_actions as actions_mod
from app.services import automation_service as svc
from app.services import calendar_events
from app.services.auth_service import get_auth_service
from app.templates_config import templates
from app.utils.current_tenant import current_tenant
from app.utils.tenant_context import get_current_user_id_or_none, get_current_user_role

router = APIRouter(prefix="/settings/automations", tags=["settings"])

STATUS_WORDS = {
    "DRAFT": "Draft", "ACTIVE": "On", "PAUSED": "Paused", "ARCHIVED": "Archived",
}
RUN_WORDS = {
    "PLANNED": "Planned", "RUNNING": "Running", "RETRY_WAIT": "Will retry",
    "SUCCEEDED": "Done", "PARTIAL": "Partly done", "SKIPPED": "Skipped",
    "FAILED": "Failed", "CANCELLED": "Cancelled", "MISSED": "Missed",
}
RUN_TONES = {
    "SUCCEEDED": "bg-emerald-50 text-emerald-800", "PARTIAL": "bg-amber-100 text-amber-800",
    "FAILED": "bg-red-50 text-red-700", "MISSED": "bg-red-50 text-red-700",
    "RETRY_WAIT": "bg-amber-100 text-amber-800", "RUNNING": "bg-sky-50 text-sky-700",
    "PLANNED": "bg-navy-50 text-navy-700", "SKIPPED": "bg-neutral-100 text-neutral-600",
    "CANCELLED": "bg-neutral-100 text-neutral-600",
}


def when_words(offset: int, event_key: str, run_at: str) -> str:
    """"14 days before a term ends, at 06:00"."""
    ev = calendar_events.EVENTS.get(event_key)
    label = (ev.label if ev else event_key)
    label = label[0].lower() + label[1:]
    if offset == 0:
        return f"On the day {label}, at {run_at}"
    n = abs(offset)
    days = "1 day" if n == 1 else f"{n} days"
    return f"{days} {'before' if offset < 0 else 'after'} {label}, at {run_at}"


async def _guard(request: Request, db: AsyncSession, path: str):
    user_id = get_current_user_id_or_none()
    if not user_id:
        return None, RedirectResponse(url=f"/login?next={path}", status_code=302)
    if get_current_user_role() != Role.SCHOOL_ADMIN.value:
        return None, RedirectResponse(url="/dashboard", status_code=302)
    return await get_auth_service().get_current_user(db, user_id), None


def _local_time(tenant):
    from app.utils.tenant_dates import tenant_tz

    tz = tenant_tz(tenant)

    def fmt(dt) -> str:
        if dt is None:
            return ""
        d = dt.astimezone(tz)
        return f"{d:%a} {d.day} {d:%b %Y, %H:%M}"
    return fmt


def _ctx(request, user, tenant, **extra) -> dict:
    return {"request": request, "user": user, "tenant": tenant, "active_tab": "automations",
            "local_time": _local_time(tenant), "when_words": when_words, "status_words": STATUS_WORDS, "run_words": RUN_WORDS,
            "run_tones": RUN_TONES, **extra}


@router.get("", response_class=HTMLResponse)
async def automations_page(request: Request, db: AsyncSession = Depends(get_db)):
    user, redirect = await _guard(request, db, "/settings/automations")
    if redirect:
        return redirect
    tenant = await current_tenant(request, db)
    autos = await svc.list_all(db)
    runs = await svc.next_and_last(db, [a.id for a in autos])
    templates_list = [t for t in svc.template_list()
                      if actions_mod.feature_on(tenant, t["feature"])]
    return templates.TemplateResponse("settings/automations/index.html", _ctx(
        request, user, tenant, automations=autos, runs=runs, template_cards=templates_list,
        actions=actions_mod.ACTIONS, upcoming=await _upcoming(db, tenant),
    ))


async def _upcoming(db: AsyncSession, tenant, days: int = 90, limit: int = 12) -> list[dict]:
    """The calendar dates automations can run around, next ``days`` days."""
    from datetime import timedelta

    from app.services import automation_engine as engine
    from app.utils.tenant_dates import tenant_today

    today = tenant_today(tenant)
    out = []
    for m in sorted(await engine.school_milestones(db, tenant, today), key=lambda m: (m.on, m.event)):
        if today <= m.on <= today + timedelta(days=days):
            ev = calendar_events.EVENTS.get(m.event)
            out.append({"on": m.on, "when": f"{m.on:%a} {m.on.day} {m.on:%b %Y}",
                        "event": ev.label if ev else m.event, "title": m.title})
    return out[:limit]


def _editor(request, user, tenant, auto, values: dict):
    return templates.TemplateResponse("settings/automations/edit.html", _ctx(
        request, user, tenant, automation=auto, values=values,
        events=list(calendar_events.EVENTS.values()),
        actions=[a for a in actions_mod.ACTIONS.values() if actions_mod.feature_on(tenant, a.feature)],
        all_actions=actions_mod.ACTIONS, conditions=svc.CONDITION_TYPES,
    ))


@router.get("/new", response_class=HTMLResponse)
async def new_automation(request: Request, template: str | None = Query(None),
                         db: AsyncSession = Depends(get_db)):
    user, redirect = await _guard(request, db, "/settings/automations/new")
    if redirect:
        return redirect
    tenant = await current_tenant(request, db)
    values = dict(svc.TEMPLATES.get(template or "", {})) or {
        "name": "", "trigger_event": "term.started", "offset_days": -7, "run_at_local": "07:00",
        "action": "comms.announce", "params": {}, "milestone_filter": {}, "conditions": [],
    }
    values["template_key"] = template if template in svc.TEMPLATES else None
    return _editor(request, user, tenant, None, values)


@router.get("/activity", response_class=HTMLResponse)
async def activity_page(request: Request, status: str | None = Query(None),
                        automation_id: uuid.UUID | None = Query(None), page: int = Query(1, ge=1),
                        db: AsyncSession = Depends(get_db)):
    user, redirect = await _guard(request, db, "/settings/automations/activity")
    if redirect:
        return redirect
    tenant = await current_tenant(request, db)
    status = status if status in RUN_WORDS else None
    rows, total = await svc.list_runs(db, automation_id=automation_id, status=status, page=page, page_size=50)
    names = {a.id: a for a in await svc.list_all(db, include_archived=True)}
    return templates.TemplateResponse("settings/automations/activity.html", _ctx(
        request, user, tenant, runs=rows, total=total, page=page, pages=max(1, (total + 49) // 50),
        status=status, automation_id=automation_id, names=names,
    ))


@router.get("/{automation_id}", response_class=HTMLResponse)
async def edit_automation(request: Request, automation_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    user, redirect = await _guard(request, db, f"/settings/automations/{automation_id}")
    if redirect:
        return redirect
    tenant = await current_tenant(request, db)
    try:
        auto = await svc.get(db, automation_id)
    except NotFoundException:
        return RedirectResponse(url="/settings/automations", status_code=302)
    values = {k: getattr(auto, k) for k in ("name", "trigger_event", "offset_days", "run_at_local",
                                            "action", "params", "milestone_filter", "conditions",
                                            "template_key")}
    return _editor(request, user, tenant, auto, values)
