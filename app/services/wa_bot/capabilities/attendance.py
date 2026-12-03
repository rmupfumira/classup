"""``attendance_history`` — ``attendance_service.get_student_attendance_history``
(the parent portal's attendance view), at most 30 days. Register notes are
staff-only (Q-N05) and never returned."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.services.wa_bot import cards
from app.services.wa_bot.capabilities import _common as c
from app.services.wa_bot.capabilities.registry import (
    CapabilityCall,
    CapabilityKind,
    CapabilitySpec,
    register,
)
from app.services.wa_bot.capabilities.runtime import CapabilityResult, FactSpec

FACT_DAYS = 7


class AttendanceRequest(BaseModel):
    model_config = c.STRICT

    days: int = Field(default=7, ge=1, le=30)


class AttendanceItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    date: date
    status: str
    check_in_time: datetime | None


class AttendanceResult(CapabilityResult):
    card_kind = "attendance"

    child_name: str
    days_shown: int
    records: tuple[AttendanceItem, ...]       # most recent first
    present: int
    absent: int
    late: int
    excused: int

    def facts(self, locale: str) -> tuple[FactSpec, ...]:
        out = [c.count_fact("days_recorded", len(self.records)),
               c.count_fact("present_days", self.present),
               c.count_fact("absent_days", self.absent),
               c.count_fact("late_days", self.late),
               c.count_fact("excused_days", self.excused)]
        for r in self.records[:FACT_DAYS]:
            out.append(c.date_fact("attendance_date", r.date, locale))
            out.append(c.status_fact(f"attendance_status_{r.date.isoformat()}", r.status, locale))
        if not self.records:
            out.append(c.no_data_fact("attendance"))
        return tuple(out)

    def card(self, locale: str) -> str:
        return cards.attendance_card(
            self.child_name, self.days_shown,
            [cards.AttendanceLine(r.date, r.status, r.check_in_time) for r in self.records],
            locale,
        )

    def model_summary(self) -> dict[str, Any]:
        return {"days_requested": self.days_shown}


async def _attendance(call: CapabilityCall) -> AttendanceResult:
    from app.services.attendance_service import get_attendance_service

    days = call.request.days
    date_to = date.today()
    date_from = date_to - timedelta(days=max(days, 1))
    records, _total, summary = await get_attendance_service().get_student_attendance_history(
        db=call.session, student_id=call.child.student_id,
        date_from=date_from, date_to=date_to, page=1, page_size=days + 1,
    )
    _first, full, _cls = await c.student_names(call.session, call.context.tenant_id,
                                              call.child.student_id)
    return AttendanceResult(
        child_name=full, days_shown=days,
        records=tuple(AttendanceItem(date=r.date, status=r.status, check_in_time=r.check_in_time)
                      for r in records),
        present=summary.present_days, absent=summary.absent_days,
        late=summary.late_days, excused=summary.excused_days,
    )


ATTENDANCE_HISTORY = register(CapabilitySpec(
    name="attendance_history", kind=CapabilityKind.READ, request_model=AttendanceRequest,
    result_model=AttendanceResult, handler=_attendance, child_scoped=True,
))
