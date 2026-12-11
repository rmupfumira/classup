"""Pydantic schemas for Student entities."""

import uuid
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

from app.models.student import AgeGroup, Gender


class EmergencyContact(BaseModel):
    """Emergency contact information."""

    name: str
    phone: str
    relationship: str = "Parent"

    @field_validator("phone")
    @classmethod
    def _phone_e164(cls, v: str) -> str:
        from app.utils.phone import PhoneValidationError, normalise_phone
        v = (v or "").strip()
        if not v:
            # Emergency contacts without a phone are useless — but we
            # let the required-field check elsewhere drive this, we
            # just refuse to let an invalid value through.
            raise ValueError("Emergency contact phone is required")
        try:
            n = normalise_phone(v)
            if n is None:
                raise ValueError("Phone is required")
            return n
        except PhoneValidationError as e:
            raise ValueError(str(e))


class MedicalAidInfo(BaseModel):
    """Medical aid / health insurance for a student.

    All fields optional except ``has_medical_aid``. When
    ``has_medical_aid`` is False, the rest should be empty — the UI
    treats the whole block as a tick-to-expand.
    """

    has_medical_aid: bool = False
    name: str | None = Field(None, max_length=100)
    number: str | None = Field(None, max_length=50)
    currency: str | None = Field(None, min_length=3, max_length=3)
    package: str | None = Field(None, max_length=100)


class StudentBase(BaseModel):
    """Base schema for student data."""

    first_name: str = Field(..., min_length=1, max_length=100)
    last_name: str = Field(..., min_length=1, max_length=100)
    date_of_birth: date | None = None
    gender: str | None = None
    age_group: str | None = None  # DEPRECATED: Grade level is inherited from class
    grade_level: str | None = None  # DEPRECATED: Grade level is inherited from class
    class_id: uuid.UUID | None = None
    medical_info: str | None = None
    allergies: str | None = None
    emergency_contacts: list[EmergencyContact] = Field(default_factory=list)
    notes: str | None = None
    # Optional government / national identifier — captured but not
    # validated or required (owner directive 2026-10-06).
    national_id: str | None = Field(None, max_length=50)
    # The school's admission / learner number (unique per school).
    admission_number: str | None = Field(None, max_length=50)
    # Medical aid blob; see MedicalAidInfo above.
    medical_aid: MedicalAidInfo | None = None
    # Residence (DAY / FULL_BOARDER / WEEKLY_BOARDER). Only required
    # for MIXED tenants — pure DAY / BOARDING / WEEKLY_BOARDING
    # tenants leave this NULL and the effective value comes from
    # tenant.school_type. Added 2026-10-12.
    residence: str | None = Field(None, max_length=20)


class ParentEnrollmentInfo(BaseModel):
    """One parent's details captured at student-enrollment time.

    The admin fills this in the "Add student" form. Downstream the
    service either links an existing PARENT user (same tenant + email)
    or creates a ParentInvitation that emails the parent a signup
    link. ``send_whatsapp_invite`` piggybacks on the invite send —
    when true (and ``phone`` given), the parent_signup WhatsApp
    template goes out alongside the email and the user's
    ``whatsapp_opted_in`` is set on registration.
    """

    first_name: str = Field(..., min_length=1, max_length=100)
    last_name: str = Field(..., min_length=1, max_length=100)
    email: EmailStr
    phone: str | None = Field(None, max_length=32)
    relationship_type: str = Field("PARENT", max_length=32)
    is_primary: bool = True
    send_whatsapp_invite: bool = True

    @field_validator("phone")
    @classmethod
    def _phone_e164(cls, v: str | None) -> str | None:
        from app.utils.phone import PhoneValidationError, normalise_phone
        if v is None or not str(v).strip():
            return None
        try:
            return normalise_phone(v)
        except PhoneValidationError as e:
            raise ValueError(str(e))

    @model_validator(mode="after")
    def _phone_required_when_whatsapp_invited(self) -> "ParentEnrollmentInfo":
        """You can't send a WhatsApp signup link to no one.

        If the admin ticked "Suggest WhatsApp opt-in" (``send_whatsapp_invite``)
        then phone becomes required. Added 2026-10-09 as part of the
        onboarding redesign — the UI mirrors this with a required
        marker + hint when the box is ticked.
        """
        if self.send_whatsapp_invite and not self.phone:
            raise ValueError(
                "Mobile number is required when suggesting WhatsApp "
                "opt-in to this parent."
            )
        return self


class StudentCreate(StudentBase):
    """Schema for creating a student.

    ``parents`` — new parent/guardian contacts to invite as part of
    enrollment. Optional (empty list allowed, e.g. when the sibling
    section already covers it, or for a walk-in registration that
    still needs parent details attached). Each entry either links to
    an existing PARENT user for this tenant (matched by email) or
    creates a ParentInvitation. Failures per-parent do not roll back
    the student — the student saves, the failing parent shows up in
    the response payload for the UI to surface.
    """

    parents: list[ParentEnrollmentInfo] = Field(default_factory=list)


class StudentUpdate(BaseModel):
    """Schema for updating a student."""

    first_name: str | None = Field(None, min_length=1, max_length=100)
    last_name: str | None = Field(None, min_length=1, max_length=100)
    date_of_birth: date | None = None
    gender: str | None = None
    age_group: str | None = None
    grade_level: str | None = None
    class_id: uuid.UUID | None = None
    medical_info: str | None = None
    allergies: str | None = None
    emergency_contacts: list[EmergencyContact] | None = None
    notes: str | None = None
    is_active: bool | None = None
    national_id: str | None = Field(None, max_length=50)
    admission_number: str | None = Field(None, max_length=50)
    medical_aid: MedicalAidInfo | None = None
    residence: str | None = Field(None, max_length=20)
    # Why the class changed, for the class history (ClassChangeReason).
    class_change_reason: Literal[
        "MOVED", "PROMOTED", "REPEATED", "TRANSFERRED_IN", "CORRECTION"] | None = None


class StudentBulkMove(BaseModel):
    """Move several students into one class at once (class page)."""

    student_ids: list[uuid.UUID] = Field(..., min_length=1, max_length=500)
    class_id: uuid.UUID
    reason: Literal[
        "MOVED", "PROMOTED", "REPEATED", "TRANSFERRED_IN", "CORRECTION"] = "MOVED"


class StudentParentEditable(BaseModel):
    """Fields a PARENT can update on their own child.

    Narrower than StudentUpdate on purpose — the admin can rename the
    student or move classes, parents cannot. The update path through
    `StudentService.update_student_parent_editable` verifies the
    acting user is actually linked to this student before applying
    changes.
    """

    medical_info: str | None = None
    allergies: str | None = None
    emergency_contacts: list[EmergencyContact] | None = None


class StudentResponse(StudentBase):
    """Schema for student response."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    tenant_id: uuid.UUID
    is_active: bool
    enrollment_date: date
    created_at: datetime
    updated_at: datetime

    # Computed fields
    full_name: str | None = None
    age: int | None = None
    class_name: str | None = None
    # Grade level inherited from class
    effective_grade_level_id: uuid.UUID | None = None
    effective_grade_level_name: str | None = None


class StudentListResponse(BaseModel):
    """Schema for student list item."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    first_name: str
    last_name: str
    age_group: str | None  # DEPRECATED
    grade_level: str | None  # DEPRECATED
    class_id: uuid.UUID | None
    is_active: bool
    photo_path: str | None

    # Computed/joined fields
    full_name: str | None = None
    class_name: str | None = None
    # Grade level inherited from class
    effective_grade_level_id: uuid.UUID | None = None
    effective_grade_level_name: str | None = None


class StudentDetailResponse(StudentResponse):
    """Detailed student response with relationships."""

    parents: list["ParentInfo"] = Field(default_factory=list)
    attendance_summary: dict | None = None


class ParentInfo(BaseModel):
    """Basic parent information."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    first_name: str
    last_name: str
    email: str
    phone: str | None
    relationship_type: str
    is_primary: bool


class LinkParentRequest(BaseModel):
    """Request to link a parent to a student."""

    parent_id: uuid.UUID
    relationship_type: str = "PARENT"
    is_primary: bool = False


# Update forward refs
StudentDetailResponse.model_rebuild()
