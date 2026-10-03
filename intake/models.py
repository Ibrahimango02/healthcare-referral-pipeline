"""Data models passed between workflow steps.

Everything that crosses a Temporal boundary (workflow <-> activity) is a Pydantic
model, serialized with Temporal's Pydantic data converter.
"""
from __future__ import annotations

from datetime import date
from enum import Enum
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field


class Priority(str, Enum):
    ROUTINE = "routine"
    URGENT = "urgent"
    ASAP = "asap"
    STAT = "stat"


class Patient(BaseModel):
    mrn: str
    assigning_authority: Optional[str] = None
    family_name: str
    given_name: str
    birth_date: Optional[date] = None
    sex: Optional[str] = None
    phone: Optional[str] = None


class Provider(BaseModel):
    npi: Optional[str] = None
    family_name: str
    given_name: str


class Diagnosis(BaseModel):
    code: str
    display: Optional[str] = None
    system: str = "http://hl7.org/fhir/sid/icd-10"


class ParsedReferral(BaseModel):
    """What we could read deterministically from the HL7 v2 message."""

    message_control_id: str
    sending_application: Optional[str] = None  # MSH-3
    sending_facility: Optional[str] = None  # MSH-4
    receiving_application: Optional[str] = None  # MSH-5
    receiving_facility: Optional[str] = None  # MSH-6
    patient: Patient
    referring_provider: Optional[Provider] = None
    referred_to_provider: Optional[Provider] = None
    hl7_priority: Optional[Priority] = None  # from RF1-2, may be missing
    specialty: Optional[str] = None  # from RF1-3
    diagnoses: list[Diagnosis] = Field(default_factory=list)
    clinical_notes: str = ""  # free text from NTE segments


class ExtractedFields(BaseModel):
    """What the LLM pulled out of the free-text clinical notes.

    Field descriptions live here, not in extraction.py, because the Anthropic
    tool schema is generated from this model's own JSON schema - this is the
    single source of truth for both what fields exist and how they're
    described to the LLM, so the two can't drift apart the way they did when
    `urgency` was renamed to `priority` without updating the hand-written
    schema in extraction.py.
    """

    # Reject unknown keys instead of the Pydantic v2 default (silently
    # dropping them) - without this, a typo in `cli review --set foo=bar`
    # (see workflows.py's correction merge) would silently do nothing rather
    # than erroring, and the same applied to a stray key coming back from
    # the LLM's tool-use response.
    model_config = ConfigDict(extra="forbid")

    requested_procedure: Optional[str] = Field(
        default=None,
        description="The exam or procedure being requested, e.g. 'abdominal ultrasound'. Null if not stated.",
    )
    body_site: Optional[str] = None
    clinical_indication: Optional[str] = Field(
        default=None, description="One-sentence reason for referral in clinical language."
    )
    priority: Optional[Priority] = Field(
        default=None,
        description="Clinical priority implied by the notes, independent of any coded priority.",
    )
    suspected_conditions: list[str] = Field(default_factory=list)
    missing_information: list[str] = Field(
        default_factory=list,
        description="Information a scheduler would need that the referral does not contain.",
    )
    confidence: float = Field(
        ge=0.0, le=1.0, description="Your confidence that the extracted fields are complete and correct."
    )
    extractor: str = "unknown"  # "anthropic:<model>" or "heuristic" - set by our own code, never asked of the LLM


class ValidationResult(BaseModel):
    errors: list[str] = Field(default_factory=list)  # hard failures -> reject
    review_reasons: list[str] = Field(default_factory=list)  # soft -> human review

    @property
    def is_rejected(self) -> bool:
        return bool(self.errors)

    @property
    def needs_review(self) -> bool:
        return not self.errors and bool(self.review_reasons)


class ReviewDecision(BaseModel):
    approved: bool
    reviewer: str
    notes: Optional[str] = None
    # Reviewer corrections; any field set here overrides the LLM output.
    corrections: Optional[dict] = None


class IntakeStatus(str, Enum):
    PARSING = "parsing"
    EXTRACTING = "extracting"
    VALIDATING = "validating"
    AWAITING_REVIEW = "awaiting_review"
    WRITING_FHIR = "writing_fhir"
    COMPLETED = "completed"
    REJECTED = "rejected"


class FhirWriteResult(BaseModel):
    patient_ref: str
    referring_prac_ref: Optional[str] = None  # None when there's no referring provider with a valid NPI
    referred_to_prac_ref: Optional[str] = None  # None when there's no referred-to provider with a valid NPI
    service_request_ref: str
    mode: str  # "server" or "file"


class IntakeResult(BaseModel):
    message_control_id: str
    status: IntakeStatus
    fhir: Optional[FhirWriteResult] = None
    validation: Optional[ValidationResult] = None
    review: Optional[ReviewDecision] = None
    detail: Optional[str] = None


class ValidateInput(BaseModel):
    referral: ParsedReferral
    extracted: ExtractedFields


class WriteInput(BaseModel):
    referral: ParsedReferral
    extracted: ExtractedFields
    review: Optional[ReviewDecision] = None
