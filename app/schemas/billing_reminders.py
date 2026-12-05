"""Payment reminders: policy, holds and the per-invoice message timeline."""

import uuid
from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, Field


class ReminderStep(BaseModel):
    offset_days: int = Field(..., description="Days relative to the due date: -3 before, 0 on, 7 after")
    channels: list[str] = Field(default_factory=list, description="IN_APP, EMAIL, WHATSAPP")


class ReminderPolicy(BaseModel):
    enabled: bool = False
    send_hour: int = Field(8, description="School-local hour reminders go out (6-18)")
    steps: list[ReminderStep] = Field(default_factory=list)


class ReminderHoldCreate(BaseModel):
    until_date: date
    reason: str = Field(..., min_length=1, max_length=500)
    include_siblings: bool = False


class ReminderHoldResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    student_id: uuid.UUID
    until_date: date
    reason: str
    created_at: datetime
    deleted_at: datetime | None = None


class InvoiceMessage(BaseModel):
    when: datetime
    what: str
    channel: str
    recipient: str
    status: str
    tone: str
    detail: str = ""
