"""Report capabilities: ``latest_report`` (READ) and ``report_pdf``
(DELIVERABLE). Both use ``report_service.get_reports`` under the parent's
viewer context, which only ever returns FINALIZED reports for the
parent's own children."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from typing import Any

from pydantic import BaseModel

from app.services.wa_bot import cards
from app.services.wa_bot.capabilities import _common as c
from app.services.wa_bot.capabilities.registry import (
    CapabilityCall,
    CapabilityKind,
    CapabilitySpec,
    register,
)
from app.services.wa_bot.capabilities.runtime import CapabilityResult, Deliverable, FactSpec
from app.services.wa_bot.errors import CapabilityError, ErrorCode
from app.services.wa_bot.facts import FactKind
from app.services.wa_bot.plan import report_pdf_recipe

_EPOCH = datetime.min.replace(tzinfo=UTC)


async def latest_finalised(call: CapabilityCall) -> dict | None:
    """The child's most recent finalised report (by finalisation time,
    then report date — the order the bot has always used)."""
    from app.services.report_service import get_report_service

    rows, _total = await get_report_service().get_reports(
        call.session, student_id=call.child.student_id, status="FINALIZED",
        page=1, page_size=20,
    )
    if not rows:
        return None

    def key(r):
        fin = r.get("finalized_at")
        if fin is not None and fin.tzinfo is None:
            fin = fin.replace(tzinfo=UTC)
        return (fin is not None, fin or _EPOCH, r["report_date"])

    return max(rows, key=key)


class ReportRequest(BaseModel):
    model_config = c.STRICT


class LatestReportResult(CapabilityResult):
    card_kind = "report"

    child_first_name: str
    child_name: str
    report_id: uuid.UUID | None
    report_date: date | None
    template_name: str | None
    url: str | None

    def facts(self, locale: str) -> tuple[FactSpec, ...]:
        if self.report_id is None:
            return (c.no_data_fact("finalised_report"),)
        out = [c.date_fact("report_date", self.report_date, locale)]
        if self.template_name:
            out.append(FactSpec(FactKind.NAME, self.template_name, self.template_name,
                                "report_name"))
        return tuple(out)

    def card(self, locale: str) -> str:
        if self.report_id is None:
            return cards.no_report_card(self.child_first_name, locale)
        return cards.report_card(self.child_name, self.report_date, self.url, locale)

    def model_summary(self) -> dict[str, Any]:
        return {"has_report": self.report_id is not None}


async def _latest_report(call: CapabilityCall) -> LatestReportResult:
    first, full, _cls = await c.student_names(call.session, call.context.tenant_id,
                                             call.child.student_id)
    report = await latest_finalised(call)
    if report is None:
        return LatestReportResult(child_first_name=first, child_name=full, report_id=None,
                                  report_date=None, template_name=None, url=None)
    return LatestReportResult(
        child_first_name=first, child_name=full, report_id=report["id"],
        report_date=report["report_date"], template_name=report.get("template_name"),
        url=f"{c.base_url()}/reports/{report['id']}",
    )


class ReportPdfResult(CapabilityResult):
    report_id: uuid.UUID
    report_date: date
    child_name: str
    recipe: Any

    def facts(self, locale: str) -> tuple[FactSpec, ...]:
        return (c.date_fact("report_date", self.report_date, locale),)

    def deliverables(self) -> tuple[Deliverable, ...]:
        return (Deliverable(
            part_kind="document", recipe=self.recipe,
            caption=f"{self.child_name}'s report — {self.report_date.strftime('%d %b %Y')}",
        ),)


async def _report_pdf(call: CapabilityCall) -> ReportPdfResult:
    report = await latest_finalised(call)
    if report is None:
        raise CapabilityError(ErrorCode.NO_DATA, "no finalised report")
    _first, full, _cls = await c.student_names(call.session, call.context.tenant_id,
                                              call.child.student_id)
    return ReportPdfResult(
        report_id=report["id"], report_date=report["report_date"], child_name=full,
        recipe=report_pdf_recipe(student_id=call.child.student_id, report_id=report["id"],
                                 parent_id=call.context.user_id,
                                 tenant_id=call.context.tenant_id),
    )


LATEST_REPORT = register(CapabilitySpec(
    name="latest_report", kind=CapabilityKind.READ, request_model=ReportRequest,
    result_model=LatestReportResult, handler=_latest_report, child_scoped=True,
))
REPORT_PDF = register(CapabilitySpec(
    name="report_pdf", kind=CapabilityKind.DELIVERABLE, request_model=ReportRequest,
    result_model=ReportPdfResult, handler=_report_pdf, child_scoped=True,
))
