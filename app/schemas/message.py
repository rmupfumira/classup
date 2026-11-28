"""Pydantic schemas for messaging."""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class MessageCreate(BaseModel):
    """Schema for creating a new message.

    ``to="teacher"`` (default) is the classic 1:1 thread with a chosen
    recipient. ``to="school"`` is Contact the school (parents only): the
    server resolves the recipients from the topic and ignores any
    ``recipient_id`` the client sends.
    """

    student_id: uuid.UUID | None = None
    recipient_id: uuid.UUID | None = None
    body: str
    subject: str | None = None
    to: Literal["teacher", "school"] = "teacher"
    topic: str | None = None
    family: bool = False
    attachment_file_ids: list[uuid.UUID] = Field(default_factory=list, max_length=1)

    @field_validator("body")
    @classmethod
    def validate_body(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Message body cannot be empty")
        return v

    @field_validator("subject")
    @classmethod
    def validate_subject(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if len(v) > 255:
            raise ValueError("Subject must be 255 characters or less")
        return v

    @model_validator(mode="after")
    def check_target(self):
        if self.to == "teacher":
            if self.student_id is None or self.recipient_id is None:
                raise ValueError("Choose a child and a recipient")
            if not self.subject:
                raise ValueError("Subject cannot be empty")
        else:
            if not self.topic:
                raise ValueError("Pick a topic")
            if self.student_id is None and not self.family:
                raise ValueError("Choose a child")
        return self


class MessageReply(BaseModel):
    """Schema for replying to a conversation."""

    body: str
    attachment_file_ids: list[uuid.UUID] = Field(default_factory=list, max_length=1)

    @field_validator("body")
    @classmethod
    def validate_body(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Reply body cannot be empty")
        return v


class MessageAttachmentResponse(BaseModel):
    id: uuid.UUID
    name: str
    content_type: str
    size: int


class MessageResponse(BaseModel):
    """Schema for a single message in a conversation."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    sender_id: uuid.UUID
    sender_name: str | None = None
    sender_role: str | None = None
    message_type: str
    subject: str | None = None
    body: str
    student_id: uuid.UUID | None = None
    student_name: str | None = None
    class_name: str | None = None
    parent_message_id: uuid.UUID | None = None
    status: str
    is_read: bool = False
    source: str | None = None
    topic: str | None = None
    reference: str | None = None
    is_urgent: bool = False
    # Contact the school: the acknowledgement shown to the parent.
    ack: str | None = None
    created_at: datetime
    updated_at: datetime


class ConversationSummary(BaseModel):
    """Summary of a conversation for the inbox view."""

    model_config = ConfigDict(from_attributes=True)

    thread_id: uuid.UUID
    student_id: uuid.UUID
    student_name: str
    student_photo_path: str | None = None
    class_name: str | None = None
    # None on a parent's own school thread (the other side is "the school").
    other_user_id: uuid.UUID | None = None
    other_user_name: str
    other_user_role: str | None = None
    subject: str | None = None
    last_message_body: str
    last_message_at: datetime
    last_message_sender_id: uuid.UUID
    unread_count: int = 0
    is_contact: bool = False
    contact: dict | None = None


class ContactThreadSummary(BaseModel):
    """One row of the staff Contact inbox."""

    thread_id: uuid.UUID
    reference: str | None = None
    topic: str | None = None
    topic_label: str
    is_family: bool = False
    is_urgent: bool = False
    source: str
    student_name: str
    class_name: str | None = None
    parent_name: str
    subject: str | None = None
    last_message_body: str
    last_message_at: datetime
    last_sender_name: str = ""
    status: dict
    unread_count: int = 0


class ContactSettingsUpdate(BaseModel):
    """Settings → Messaging."""

    enabled: bool = True
    office_inbox_user_ids: list[uuid.UUID] = Field(default_factory=list, max_length=50)
    office_days: list[int] = Field(default_factory=lambda: [0, 1, 2, 3, 4], max_length=7)
    office_start: str = Field(default="07:30", pattern=r"^\d{2}:\d{2}$")
    office_end: str = Field(default="16:00", pattern=r"^\d{2}:\d{2}$")
    reply_expectation_text: str = Field(default="", max_length=200)
    emergency_phone: str = Field(default="", max_length=40)
    replies_as_link_only: bool = False
    whatsapp_enabled: bool = True

    @field_validator("office_days")
    @classmethod
    def validate_days(cls, v: list[int]) -> list[int]:
        if any(d < 0 or d > 6 for d in v):
            raise ValueError("Days are 0 (Monday) to 6 (Sunday)")
        return sorted(set(v))


class UnreadCountResponse(BaseModel):
    """Response for unread message count."""

    count: int
