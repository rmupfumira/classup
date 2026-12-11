"""Calendar automations API (school admins only).

docs/school-calendar-automation-design.md §4. ``/automations`` = the
school's rules; ``/automation-runs`` = what happened / will happen, with
run-now, retry and skip.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.exceptions import ConflictException
from app.models import User
from app.models.user import Role
from app.schemas.common import APIResponse, PaginationMeta
from app.services import automation_actions as actions_mod
from app.services import automation_engine as engine
from app.services import automation_service as svc
from app.services import calendar_events
from app.utils.pagination import MAX_PAGE_SIZE
from app.utils.permissions import require_role
from app.utils.tenant_context import get_current_user_id

router = APIRouter(tags=["Automations"])


class AutomationIn(BaseModel):
    name: str | None = None
    trigger_event: str | None = None
    offset_days: int | None = None
    run_at_local: str | None = None
    action: str | None = None
    params: dict | None = None
    milestone_filter: dict | None = None
    conditions: list | None = None
    template_key: str | None = None


class RunOut(BaseModel):
    id: uuid.UUID
    automation_id: uuid.UUID
    occurrence_key: str
    milestone: dict
    due_at: datetime
    status: str
    attempts: int
    started_at: datetime | None = None
    finished_at: datetime | None = None
    result: dict = {}
    error: str | None = None
    note: str | None = None
    triggered_by: uuid.UUID | None = None


class AutomationOut(BaseModel):
    id: uuid.UUID
    name: str
    status: str
    trigger_event: str
    trigger_label: str
    offset_days: int
    run_at_local: str
    action: str
    action_label: str
    financial: bool
    params: dict
    milestone_filter: dict
    conditions: list
    template_key: str | None = None
    activated_at: datetime | None = None
    next_run: RunOut | None = None
    last_run: RunOut | None = None


def run_out(r) -> RunOut | None:
    if r is None:
        return None
    return RunOut(id=r.id, automation_id=r.automation_id, occurrence_key=r.occurrence_key,
                  milestone=r.milestone_snapshot or {}, due_at=r.due_at, status=r.status,
                  attempts=r.attempts, started_at=r.started_at, finished_at=r.finished_at,
                  result=r.result or {}, error=r.error, note=r.note, triggered_by=r.triggered_by)


def auto_out(a, runs: dict | None = None) -> AutomationOut:
    spec = actions_mod.get(a.action)
    ev = calendar_events.EVENTS.get(a.trigger_event)
    nl = (runs or {}).get(a.id, {})
    return AutomationOut(
        id=a.id, name=a.name, status=a.status, trigger_event=a.trigger_event,
        trigger_label=ev.label if ev else a.trigger_event, offset_days=a.offset_days,
        run_at_local=a.run_at_local, action=a.action, action_label=spec.label if spec else a.action,
        financial=bool(spec and spec.financial), params=a.params or {},
        milestone_filter=a.milestone_filter or {}, conditions=a.conditions or [],
        template_key=a.template_key, activated_at=a.activated_at,
        next_run=run_out(nl.get("next")), last_run=run_out(nl.get("last")),
    )


async def _one(db, auto) -> AutomationOut:
    return auto_out(auto, await svc.next_and_last(db, [auto.id]))


@router.get("/automations/catalogue", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN)
async def catalogue(request: Request):
    return APIResponse(data={
        "events": [{"key": e.key, "label": e.label, "noun": e.noun, "group": e.group}
                   for e in calendar_events.EVENTS.values()],
        "actions": actions_mod.catalogue(),
        "templates": svc.template_list(),
        "conditions": [{"type": k, "label": v} for k, v in svc.CONDITION_TYPES.items()],
    })


@router.get("/automations", response_model=APIResponse[list[AutomationOut]])
@require_role(Role.SCHOOL_ADMIN)
async def list_automations(request: Request, include_archived: bool = False,
                           db: AsyncSession = Depends(get_db)):
    autos = await svc.list_all(db, include_archived=include_archived)
    runs = await svc.next_and_last(db, [a.id for a in autos])
    return APIResponse(data=[auto_out(a, runs) for a in autos])


@router.post("/automations", response_model=APIResponse[AutomationOut], status_code=201)
@require_role(Role.SCHOOL_ADMIN)
async def create_automation(request: Request, body: AutomationIn, db: AsyncSession = Depends(get_db)):
    auto = await svc.create(db, body.model_dump(exclude_none=True), user_id=get_current_user_id())
    await db.commit()
    return APIResponse(data=await _one(db, auto), message="Automation saved as a draft.")


@router.post("/automations/preview", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN)
async def preview_unsaved(request: Request, body: AutomationIn, db: AsyncSession = Depends(get_db)):
    values = body.model_dump(exclude_none=True)
    if values.get("template_key") in svc.TEMPLATES:
        values = {**svc.TEMPLATES[values["template_key"]], **values}
    return APIResponse(data=await svc.preview(db, values))


@router.get("/automations/{automation_id}", response_model=APIResponse[AutomationOut])
@require_role(Role.SCHOOL_ADMIN)
async def get_automation(request: Request, automation_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    return APIResponse(data=await _one(db, await svc.get(db, automation_id)))


@router.get("/automations/{automation_id}/preview", response_model=APIResponse[dict])
@require_role(Role.SCHOOL_ADMIN)
async def preview_saved(request: Request, automation_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    a = await svc.get(db, automation_id)
    return APIResponse(data=await svc.preview(db, {
        "name": a.name, "trigger_event": a.trigger_event, "offset_days": a.offset_days,
        "run_at_local": a.run_at_local, "action": a.action, "params": a.params,
        "milestone_filter": a.milestone_filter, "conditions": a.conditions}))


@router.put("/automations/{automation_id}", response_model=APIResponse[AutomationOut])
@require_role(Role.SCHOOL_ADMIN)
async def update_automation(request: Request, automation_id: uuid.UUID, body: AutomationIn,
                            db: AsyncSession = Depends(get_db)):
    values = body.model_dump(exclude_none=True)
    values.pop("template_key", None)
    auto = await svc.update(db, automation_id, values, user_id=get_current_user_id())
    await db.commit()
    return APIResponse(data=await _one(db, auto), message="Automation saved.")


async def _lifecycle(db, fn, automation_id, message):
    auto = await fn(db, automation_id, user_id=get_current_user_id())
    await db.commit()
    return APIResponse(data=await _one(db, auto), message=message)


@router.post("/automations/{automation_id}/activate", response_model=APIResponse[AutomationOut])
@require_role(Role.SCHOOL_ADMIN)
async def activate_automation(request: Request, automation_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    return await _lifecycle(db, svc.activate, automation_id, "Automation switched on.")


@router.post("/automations/{automation_id}/pause", response_model=APIResponse[AutomationOut])
@require_role(Role.SCHOOL_ADMIN)
async def pause_automation(request: Request, automation_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    return await _lifecycle(db, svc.pause, automation_id, "Automation paused.")


@router.post("/automations/{automation_id}/archive", response_model=APIResponse[AutomationOut])
@require_role(Role.SCHOOL_ADMIN)
async def archive_automation(request: Request, automation_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    return await _lifecycle(db, svc.archive, automation_id, "Automation archived.")


class RunNowIn(BaseModel):
    occurrence_key: str


@router.post("/automations/{automation_id}/run-now", response_model=APIResponse[RunOut])
@require_role(Role.SCHOOL_ADMIN)
async def run_occurrence_now(request: Request, automation_id: uuid.UUID, body: RunNowIn,
                             db: AsyncSession = Depends(get_db)):
    """Run one date's occurrence now (e.g. a date beyond the planning window)."""
    auto = await svc.get(db, automation_id)
    if auto.status != "ACTIVE":
        raise ConflictException("Switch the automation on first.")
    run = await engine.ensure_run(db, auto, body.occurrence_key)
    await engine.run_by_hand(db, run, get_current_user_id())
    return APIResponse(data=run_out(await svc.get_run(db, run.id)))


@router.get("/automation-runs", response_model=APIResponse[list[RunOut]])
@require_role(Role.SCHOOL_ADMIN)
async def list_runs(request: Request, automation_id: uuid.UUID | None = None,
                    status: str | None = None, page: int = Query(1, ge=1),
                    page_size: int = Query(20, ge=1, le=MAX_PAGE_SIZE), db: AsyncSession = Depends(get_db)):
    rows, total = await svc.list_runs(db, automation_id=automation_id, status=status,
                                      page=page, page_size=page_size)
    pages = (total + page_size - 1) // page_size
    return APIResponse(data=[run_out(r) for r in rows], pagination=PaginationMeta(
        page=page, page_size=page_size, total_items=total, total_pages=pages,
        has_next=page < pages, has_prev=page > 1))


@router.post("/automation-runs/{run_id}/run-now", response_model=APIResponse[RunOut])
@require_role(Role.SCHOOL_ADMIN)
async def run_now(request: Request, run_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """Run a planned run now, or retry a failed / missed / skipped one."""
    run = await svc.get_run(db, run_id)
    auto = await svc.get(db, run.automation_id)
    if auto.status != "ACTIVE":
        raise ConflictException("Switch the automation on first.")
    await engine.run_by_hand(db, run, get_current_user_id())
    return APIResponse(data=run_out(await svc.get_run(db, run_id)))


@router.post("/automation-runs/{run_id}/skip", response_model=APIResponse[RunOut])
@require_role(Role.SCHOOL_ADMIN)
async def skip_run(request: Request, run_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    run = await svc.get_run(db, run_id)
    await engine.skip(db, run, await db.get(User, get_current_user_id()))
    await db.commit()
    return APIResponse(data=run_out(await svc.get_run(db, run_id)), message="Skipped.")
