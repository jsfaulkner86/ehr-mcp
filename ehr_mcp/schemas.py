"""
Pydantic v2 schemas for EHR-MCP typed data contracts.

Every FHIR R4 resource type returned by EHR-MCP has a typed model here.
The goal: agents receive structured, validated data — not raw FHIR JSON.

Design principles:
  - Include clinically and operationally relevant fields only.
    Not every FHIR field. The ones agents actually need.
  - Normalize the Epic/Cerner quirk of code.text vs code.coding[0].display
    using a consistent display_text resolution pattern.
  - All fields Optional with sensible defaults — FHIR resources are
    notoriously incomplete in the wild. Never raise on missing fields.
  - raw_fhir: dict passthrough on every model for advanced consumers
    who need the original FHIR resource alongside the typed interface.
"""

from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from ehr_mcp.search_policy import check_additional_params


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------

class FHIRResourceType(str, Enum):
    PATIENT = "Patient"
    OBSERVATION = "Observation"
    CONDITION = "Condition"
    MEDICATION_REQUEST = "MedicationRequest"
    ENCOUNTER = "Encounter"
    DIAGNOSTIC_REPORT = "DiagnosticReport"
    PROCEDURE = "Procedure"
    ALLERGY_INTOLERANCE = "AllergyIntolerance"
    COVERAGE = "Coverage"
    CLAIM = "Claim"


# ---------------------------------------------------------------------------
# Shared sub-models
# ---------------------------------------------------------------------------

class CodingEntry(BaseModel):
    """A single entry in a FHIR CodeableConcept.coding array."""
    system: str | None = None
    code: str | None = None
    display: str | None = None


class CodeableConcept(BaseModel):
    """FHIR CodeableConcept with resolved display_text."""
    text: str | None = None
    coding: list[CodingEntry] = Field(default_factory=list)
    display_text: str | None = Field(
        None,
        description="Resolved display: code.text → coding[0].display → coding[0].code",
    )

    @model_validator(mode="after")
    def resolve_display_text(self) -> CodeableConcept:
        if self.display_text:
            return self
        if self.text:
            self.display_text = self.text
        elif self.coding:
            self.display_text = (
                self.coding[0].display
                or self.coding[0].code
            )
        return self


class Quantity(BaseModel):
    """FHIR Quantity — numeric value with unit."""
    value: float | None = None
    unit: str | None = None
    system: str | None = None
    code: str | None = None


class ReferenceRange(BaseModel):
    """FHIR Observation.referenceRange entry."""
    low: Quantity | None = None
    high: Quantity | None = None
    text: str | None = None


class HumanName(BaseModel):
    """FHIR HumanName — patient or practitioner name."""
    use: str | None = None
    text: str | None = None
    family: str | None = None
    given: list[str] = Field(default_factory=list)
    prefix: list[str] = Field(default_factory=list)
    suffix: list[str] = Field(default_factory=list)
    display_name: str | None = None

    @model_validator(mode="after")
    def resolve_display_name(self) -> HumanName:
        if self.display_name:
            return self
        if self.text:
            self.display_name = self.text
        else:
            parts = self.prefix + self.given + ([self.family] if self.family else []) + self.suffix
            self.display_name = " ".join(parts).strip() or None
        return self


class ContactPoint(BaseModel):
    """FHIR ContactPoint — phone, email, etc."""
    system: str | None = None   # phone | fax | email | url
    value: str | None = None
    use: str | None = None      # home | work | mobile


class Address(BaseModel):
    """FHIR Address."""
    use: str | None = None
    line: list[str] = Field(default_factory=list)
    city: str | None = None
    state: str | None = None
    postal_code: str | None = Field(None, alias="postalCode")
    country: str | None = None

    model_config = {"populate_by_name": True}


class DosageInstruction(BaseModel):
    """Simplified FHIR DosageInstruction."""
    text: str | None = None
    route: CodeableConcept | None = None
    dose_quantity: Quantity | None = None
    frequency_text: str | None = None


class ReactionEntry(BaseModel):
    """A single AllergyIntolerance reaction."""
    substance: CodeableConcept | None = None
    manifestations: list[CodeableConcept] = Field(default_factory=list)
    severity: str | None = None   # mild | moderate | severe
    description: str | None = None


# ---------------------------------------------------------------------------
# FHIR Resource Models
# ---------------------------------------------------------------------------

class PatientResource(BaseModel):
    """
    Typed representation of a FHIR R4 Patient resource.

    Covers the fields agents need for clinical context:
    identity, demographics, contact, and administrative.
    """
    resource_type: Literal["Patient"] = Field(default="Patient", alias="resourceType")
    id: str | None = None
    active: bool | None = None

    # Identity
    name: list[HumanName] = Field(default_factory=list)
    display_name: str | None = None   # resolved from name[0]
    birth_date: str | None = Field(None, alias="birthDate")   # FHIR date string: YYYY-MM-DD
    gender: str | None = None         # male | female | other | unknown
    deceased_boolean: bool | None = Field(None, alias="deceasedBoolean")
    deceased_date_time: str | None = Field(None, alias="deceasedDateTime")

    # Contact
    telecom: list[ContactPoint] = Field(default_factory=list)
    address: list[Address] = Field(default_factory=list)

    # Administrative
    marital_status: CodeableConcept | None = Field(None, alias="maritalStatus")
    language: str | None = None
    race: str | None = None           # resolved from US Core extension
    ethnicity: str | None = None      # resolved from US Core extension

    # Passthrough
    # Data contract (ehr_mcp/contract.py): required fields this record lacks.
    # Empty means complete. Never filled with defaults.
    missing_required: list[str] = Field(default_factory=list)
    raw_fhir: dict[str, Any] | None = Field(
        None,
        description="Original FHIR Patient resource for advanced consumers.",
        exclude=True,   # excluded from .model_dump() by default
    )

    model_config = {"populate_by_name": True}

    @model_validator(mode="after")
    def resolve_display_name(self) -> PatientResource:
        if not self.display_name and self.name:
            self.display_name = self.name[0].display_name
        return self

    @classmethod
    def from_fhir(cls, raw: dict[str, Any]) -> PatientResource:
        """Construct from a raw FHIR Patient resource dict."""
        instance = cls.model_validate(raw)
        object.__setattr__(instance, "raw_fhir", raw)
        # Resolve US Core race/ethnicity extensions
        for ext in raw.get("extension", []):
            url = ext.get("url", "")
            if "us-core-race" in url:
                for sub in ext.get("extension", []):
                    if sub.get("url") == "text":
                        object.__setattr__(instance, "race", sub.get("valueString"))
            elif "us-core-ethnicity" in url:
                for sub in ext.get("extension", []):
                    if sub.get("url") == "text":
                        object.__setattr__(instance, "ethnicity", sub.get("valueString"))
        return instance


class ConditionResource(BaseModel):
    """
    Typed representation of a FHIR R4 Condition resource.

    Focuses on active diagnoses with ICD-10 codes.
    Used by triage agents, risk scoring agents, prior auth agents.
    """
    resource_type: Literal["Condition"] = Field(default="Condition", alias="resourceType")
    id: str | None = None

    # Core clinical fields
    code: CodeableConcept | None = None
    display_text: str | None = None   # resolved shortcut: condition name for agents
    icd10_code: str | None = None     # resolved from code.coding where system = ICD-10
    snomed_code: str | None = None    # resolved from code.coding where system = SNOMED

    # Status
    clinical_status: CodeableConcept | None = Field(None, alias="clinicalStatus")
    verification_status: CodeableConcept | None = Field(None, alias="verificationStatus")
    is_active: bool | None = None     # resolved: clinicalStatus.code == "active"

    # Categorization
    category: list[CodeableConcept] = Field(default_factory=list)
    severity: CodeableConcept | None = None

    # Timing
    onset_date_time: str | None = Field(None, alias="onsetDateTime")
    onset_period_start: str | None = None
    abatement_date_time: str | None = Field(None, alias="abatementDateTime")
    recorded_date: str | None = Field(None, alias="recordedDate")

    # Context
    encounter_id: str | None = None   # resolved from encounter.reference
    subject_id: str | None = None     # resolved from subject.reference

    # Data contract (ehr_mcp/contract.py): required fields this record lacks.
    # Empty means complete. Never filled with defaults.
    missing_required: list[str] = Field(default_factory=list)
    raw_fhir: dict[str, Any] | None = Field(None, exclude=True)

    model_config = {"populate_by_name": True}

    @model_validator(mode="after")
    def resolve_derived_fields(self) -> ConditionResource:
        if self.code and not self.display_text:
            self.display_text = self.code.display_text
        if self.clinical_status and not self.is_active:
            status_text = (
                self.clinical_status.text
                or (self.clinical_status.coding[0].code if self.clinical_status.coding else None)
            )
            self.is_active = status_text == "active" if status_text else None
        return self

    @classmethod
    def from_fhir(cls, raw: dict[str, Any]) -> ConditionResource:
        instance = cls.model_validate(raw)
        object.__setattr__(instance, "raw_fhir", raw)
        # Resolve ICD-10 and SNOMED codes from coding array
        for coding in raw.get("code", {}).get("coding", []):
            system = coding.get("system", "").lower()
            if "icd-10" in system or "icd10" in system:
                object.__setattr__(instance, "icd10_code", coding.get("code"))
            elif "snomed" in system:
                object.__setattr__(instance, "snomed_code", coding.get("code"))
        # Resolve encounter and subject references
        enc_ref = raw.get("encounter", {}).get("reference", "")
        if enc_ref:
            object.__setattr__(instance, "encounter_id", enc_ref.split("/")[-1])
        subj_ref = raw.get("subject", {}).get("reference", "")
        if subj_ref:
            object.__setattr__(instance, "subject_id", subj_ref.split("/")[-1])
        return instance


class MedicationResource(BaseModel):
    """
    Typed representation of a FHIR R4 MedicationRequest resource.

    Covers active prescriptions with dosage and prescriber context.
    Used by prior auth agents, clinical triage agents.
    """
    resource_type: Literal["MedicationRequest"] = Field(
        default="MedicationRequest", alias="resourceType"
    )
    id: str | None = None

    # Medication identity
    medication_code: CodeableConcept | None = Field(
        None, alias="medicationCodeableConcept"
    )
    display_text: str | None = None   # resolved shortcut: drug name for agents
    rxnorm_code: str | None = None    # resolved from coding where system = RxNorm

    # Status
    status: str | None = None   # active | on-hold | cancelled | completed | stopped
    intent: str | None = None   # proposal | plan | order | original-order

    # Dosage
    dosage_instruction: list[DosageInstruction] = Field(
        default_factory=list, alias="dosageInstruction"
    )
    dosage_text: str | None = None   # resolved from dosageInstruction[0].text

    # Prescriber
    requester_id: str | None = None   # resolved from requester.reference
    requester_display: str | None = None

    # Context
    authored_on: str | None = Field(None, alias="authoredOn")
    subject_id: str | None = None
    encounter_id: str | None = None

    # Supply
    days_supply: int | None = None
    quantity: Quantity | None = None

    # Data contract (ehr_mcp/contract.py): required fields this record lacks.
    # Empty means complete. Never filled with defaults.
    missing_required: list[str] = Field(default_factory=list)
    raw_fhir: dict[str, Any] | None = Field(None, exclude=True)

    model_config = {"populate_by_name": True}

    @model_validator(mode="after")
    def resolve_derived_fields(self) -> MedicationResource:
        if self.medication_code and not self.display_text:
            self.display_text = self.medication_code.display_text
        if self.dosage_instruction and not self.dosage_text:
            self.dosage_text = self.dosage_instruction[0].text
        return self

    @classmethod
    def from_fhir(cls, raw: dict[str, Any]) -> MedicationResource:
        instance = cls.model_validate(raw)
        object.__setattr__(instance, "raw_fhir", raw)
        # RxNorm code
        for coding in raw.get("medicationCodeableConcept", {}).get("coding", []):
            if "rxnorm" in coding.get("system", "").lower():
                object.__setattr__(instance, "rxnorm_code", coding.get("code"))
        # Requester
        requester = raw.get("requester", {})
        if requester.get("reference"):
            object.__setattr__(instance, "requester_id", requester["reference"].split("/")[-1])
        if requester.get("display"):
            object.__setattr__(instance, "requester_display", requester["display"])
        # Subject / encounter refs
        subj = raw.get("subject", {}).get("reference", "")
        if subj:
            object.__setattr__(instance, "subject_id", subj.split("/")[-1])
        enc = raw.get("encounter", {}).get("reference", "")
        if enc:
            object.__setattr__(instance, "encounter_id", enc.split("/")[-1])
        return instance


class AllergyResource(BaseModel):
    """
    Typed representation of a FHIR R4 AllergyIntolerance resource.

    Covers substance, reaction severity, and category.
    Critical for prior auth and medication safety agents.
    """
    resource_type: Literal["AllergyIntolerance"] = Field(
        default="AllergyIntolerance", alias="resourceType"
    )
    id: str | None = None

    # Substance
    code: CodeableConcept | None = None
    display_text: str | None = None   # resolved shortcut: allergen name

    # Classification
    clinical_status: CodeableConcept | None = Field(None, alias="clinicalStatus")
    verification_status: CodeableConcept | None = Field(None, alias="verificationStatus")
    allergy_type: str | None = Field(
        None, alias="type"
    )   # allergy | intolerance
    category: list[str] = Field(
        default_factory=list
    )   # food | medication | environment | biologic
    criticality: str | None = None   # low | high | unable-to-assess

    # Reactions
    reaction: list[ReactionEntry] = Field(default_factory=list)
    highest_severity: str | None = None   # resolved from reactions

    # Timing
    onset_date_time: str | None = Field(None, alias="onsetDateTime")
    recorded_date: str | None = Field(None, alias="recordedDate")

    subject_id: str | None = None
    # Data contract (ehr_mcp/contract.py): required fields this record lacks.
    # Empty means complete. Never filled with defaults.
    missing_required: list[str] = Field(default_factory=list)
    raw_fhir: dict[str, Any] | None = Field(None, exclude=True)

    model_config = {"populate_by_name": True}

    @model_validator(mode="after")
    def resolve_derived_fields(self) -> AllergyResource:
        if self.code and not self.display_text:
            self.display_text = self.code.display_text
        if self.reaction and not self.highest_severity:
            severity_rank = {"severe": 3, "moderate": 2, "mild": 1}
            best = max(
                (r.severity for r in self.reaction if r.severity),
                key=lambda s: severity_rank.get(s, 0),
                default=None,
            )
            self.highest_severity = best
        return self

    @classmethod
    def from_fhir(cls, raw: dict[str, Any]) -> AllergyResource:
        instance = cls.model_validate(raw)
        object.__setattr__(instance, "raw_fhir", raw)
        subj = raw.get("patient", {}).get("reference", "")
        if subj:
            object.__setattr__(instance, "subject_id", subj.split("/")[-1])
        return instance


class ObservationComponent(BaseModel):
    """One component of a panel Observation (e.g. systolic BP within a BP panel)."""

    code: CodeableConcept | None = None
    loinc_code: str | None = None   # resolved from code.coding where system = LOINC
    value_quantity: Quantity | None = Field(None, alias="valueQuantity")
    value_string: str | None = Field(None, alias="valueString")
    value_codeable_concept: CodeableConcept | None = Field(
        None, alias="valueCodeableConcept"
    )
    data_absent_reason: CodeableConcept | None = Field(None, alias="dataAbsentReason")

    model_config = {"populate_by_name": True}

    @model_validator(mode="after")
    def resolve_loinc(self) -> ObservationComponent:
        if self.code and not self.loinc_code:
            for coding in self.code.coding:
                if coding.system and "loinc" in coding.system.lower():
                    self.loinc_code = coding.code
                    break
        return self

    @property
    def has_value(self) -> bool:
        q = self.value_quantity
        return bool(
            (q is not None and q.value is not None)
            or self.value_string
            or self.value_codeable_concept
        )


class ObservationResource(BaseModel):
    """
    Typed representation of a FHIR R4 Observation resource.

    Covers labs and vitals with LOINC codes, values, units,
    and reference ranges. Used by risk scoring and triage agents.
    """
    resource_type: Literal["Observation"] = Field(default="Observation", alias="resourceType")
    id: str | None = None

    # Identity
    code: CodeableConcept | None = None
    display_text: str | None = None   # resolved shortcut: test/vital name
    loinc_code: str | None = None     # resolved from code.coding where system = LOINC

    # Status
    status: str | None = None   # final | preliminary | amended | corrected | cancelled

    # Category
    category: list[CodeableConcept] = Field(default_factory=list)
    observation_category: str | None = None   # laboratory | vital-signs | social-history

    # Value
    value_quantity: Quantity | None = Field(None, alias="valueQuantity")
    value_string: str | None = Field(None, alias="valueString")
    value_codeable_concept: CodeableConcept | None = Field(
        None, alias="valueCodeableConcept"
    )
    value_display: str | None = None   # resolved: human-readable value + unit
    data_absent_reason: CodeableConcept | None = Field(
        None, alias="dataAbsentReason"
    )   # why there is no value (US Core: value or dataAbsentReason)
    component: list[ObservationComponent] = Field(
        default_factory=list
    )   # panels, e.g. blood pressure 85354-9 carries systolic 8480-6 and diastolic 8462-4

    # Reference range
    reference_range: list[ReferenceRange] = Field(
        default_factory=list, alias="referenceRange"
    )
    interpretation: CodeableConcept | None = None   # N | H | L | A etc.

    # Timing
    effective_date_time: str | None = Field(None, alias="effectiveDateTime")
    issued: str | None = None

    # Context
    subject_id: str | None = None
    encounter_id: str | None = None
    performer_display: str | None = None

    # Data contract (ehr_mcp/contract.py): required fields this record lacks.
    # Empty means complete. Never filled with defaults.
    missing_required: list[str] = Field(default_factory=list)
    raw_fhir: dict[str, Any] | None = Field(None, exclude=True)

    model_config = {"populate_by_name": True}

    @model_validator(mode="after")
    def resolve_derived_fields(self) -> ObservationResource:
        if self.code and not self.display_text:
            self.display_text = self.code.display_text
        if self.value_quantity and not self.value_display:
            val = self.value_quantity.value
            unit = self.value_quantity.unit or ""
            self.value_display = f"{val} {unit}".strip() if val is not None else None
        elif self.value_string and not self.value_display:
            self.value_display = self.value_string
        elif self.value_codeable_concept and not self.value_display:
            self.value_display = self.value_codeable_concept.display_text
        if self.category and not self.observation_category:
            self.observation_category = (
                self.category[0].coding[0].code
                if self.category[0].coding
                else self.category[0].text
            )
        return self

    @classmethod
    def from_fhir(cls, raw: dict[str, Any]) -> ObservationResource:
        instance = cls.model_validate(raw)
        object.__setattr__(instance, "raw_fhir", raw)
        for coding in raw.get("code", {}).get("coding", []):
            if "loinc" in coding.get("system", "").lower():
                object.__setattr__(instance, "loinc_code", coding.get("code"))
        subj = raw.get("subject", {}).get("reference", "")
        if subj:
            object.__setattr__(instance, "subject_id", subj.split("/")[-1])
        enc = raw.get("encounter", {}).get("reference", "")
        if enc:
            object.__setattr__(instance, "encounter_id", enc.split("/")[-1])
        performers = raw.get("performer", [])
        if performers:
            object.__setattr__(instance, "performer_display", performers[0].get("display"))
        return instance


class EncounterResource(BaseModel):
    """
    Typed representation of a FHIR R4 Encounter resource.

    Covers visit type, class, status, dates, and location.
    Used by triage agents and context-building workflows.
    """
    resource_type: Literal["Encounter"] = Field(default="Encounter", alias="resourceType")
    id: str | None = None

    # Status
    status: str | None = None   # planned | in-progress | finished | cancelled

    # Classification
    encounter_class: CodingEntry | None = Field(
        None, alias="class"
    )   # AMB | IMP | EMER | HH etc.
    encounter_class_display: str | None = None
    encounter_type: list[CodeableConcept] = Field(default_factory=list, alias="type")
    display_text: str | None = None   # resolved: encounter type name

    # Service
    service_type: CodeableConcept | None = Field(None, alias="serviceType")
    priority: CodeableConcept | None = None
    reason_code: list[CodeableConcept] = Field(default_factory=list, alias="reasonCode")

    # Timing
    period_start: str | None = None   # resolved from period.start
    period_end: str | None = None     # resolved from period.end
    length_minutes: int | None = None

    # Location
    location_display: str | None = None   # resolved from location[0].location.display
    service_provider_display: str | None = None

    # Participants
    practitioner_display: str | None = None   # resolved from participant[0]

    subject_id: str | None = None
    # Data contract (ehr_mcp/contract.py): required fields this record lacks.
    # Empty means complete. Never filled with defaults.
    missing_required: list[str] = Field(default_factory=list)
    raw_fhir: dict[str, Any] | None = Field(None, exclude=True)

    model_config = {"populate_by_name": True}

    @model_validator(mode="after")
    def resolve_derived_fields(self) -> EncounterResource:
        if self.encounter_class and not self.encounter_class_display:
            self.encounter_class_display = (
                self.encounter_class.display or self.encounter_class.code
            )
        if self.encounter_type and not self.display_text:
            self.display_text = self.encounter_type[0].display_text
        return self

    @classmethod
    def from_fhir(cls, raw: dict[str, Any]) -> EncounterResource:
        instance = cls.model_validate(raw)
        object.__setattr__(instance, "raw_fhir", raw)
        # Period
        period = raw.get("period", {})
        if period.get("start"):
            object.__setattr__(instance, "period_start", period["start"])
        if period.get("end"):
            object.__setattr__(instance, "period_end", period["end"])
        # Location
        locations = raw.get("location", [])
        if locations:
            object.__setattr__(
                instance, "location_display",
                locations[0].get("location", {}).get("display")
            )
        # Participants
        participants = raw.get("participant", [])
        if participants:
            object.__setattr__(
                instance, "practitioner_display",
                participants[0].get("individual", {}).get("display")
            )
        # Service provider
        sp = raw.get("serviceProvider", {}).get("display")
        if sp:
            object.__setattr__(instance, "service_provider_display", sp)
        # Subject
        subj = raw.get("subject", {}).get("reference", "")
        if subj:
            object.__setattr__(instance, "subject_id", subj.split("/")[-1])
        return instance


class DiagnosticReportResource(BaseModel):
    """
    Typed representation of a FHIR R4 DiagnosticReport resource.

    Covers imaging, pathology, and procedure reports.
    Used by clinical context assembly and documentation agents.
    """
    resource_type: Literal["DiagnosticReport"] = Field(
        default="DiagnosticReport", alias="resourceType"
    )
    id: str | None = None

    # Identity
    code: CodeableConcept | None = None
    display_text: str | None = None

    # Status
    status: str | None = None   # registered | partial | final | amended | corrected

    # Category
    category: list[CodeableConcept] = Field(default_factory=list)
    report_category: str | None = None   # resolved: LAB | RAD | PATH

    # Timing
    effective_date_time: str | None = Field(None, alias="effectiveDateTime")
    issued: str | None = None

    # Content
    conclusion: str | None = None
    conclusion_code: list[CodeableConcept] = Field(
        default_factory=list, alias="conclusionCode"
    )
    presented_form_titles: list[str] = Field(
        default_factory=list
    )   # resolved from presentedForm[].title

    # Performers
    performer_display: str | None = None
    results_interpreter_display: str | None = None

    # Linked observations
    result_ids: list[str] = Field(
        default_factory=list
    )   # resolved from result[].reference

    subject_id: str | None = None
    encounter_id: str | None = None
    # Data contract (ehr_mcp/contract.py): required fields this record lacks.
    # Empty means complete. Never filled with defaults.
    missing_required: list[str] = Field(default_factory=list)
    raw_fhir: dict[str, Any] | None = Field(None, exclude=True)

    model_config = {"populate_by_name": True}

    @model_validator(mode="after")
    def resolve_derived_fields(self) -> DiagnosticReportResource:
        if self.code and not self.display_text:
            self.display_text = self.code.display_text
        if self.category and not self.report_category:
            self.report_category = (
                self.category[0].coding[0].code
                if self.category[0].coding
                else self.category[0].text
            )
        return self

    @classmethod
    def from_fhir(cls, raw: dict[str, Any]) -> DiagnosticReportResource:
        instance = cls.model_validate(raw)
        object.__setattr__(instance, "raw_fhir", raw)
        # Performers
        performers = raw.get("performer", [])
        if performers:
            object.__setattr__(instance, "performer_display", performers[0].get("display"))
        interpreters = raw.get("resultsInterpreter", [])
        if interpreters:
            object.__setattr__(
                instance, "results_interpreter_display", interpreters[0].get("display")
            )
        # Presented form titles
        titles = [pf.get("title") for pf in raw.get("presentedForm", []) if pf.get("title")]
        if titles:
            object.__setattr__(instance, "presented_form_titles", titles)
        # Result references
        result_ids = [r.get("reference", "").split("/")[-1] for r in raw.get("result", [])]
        if result_ids:
            object.__setattr__(instance, "result_ids", [r for r in result_ids if r])
        # Subject / encounter
        subj = raw.get("subject", {}).get("reference", "")
        if subj:
            object.__setattr__(instance, "subject_id", subj.split("/")[-1])
        enc = raw.get("encounter", {}).get("reference", "")
        if enc:
            object.__setattr__(instance, "encounter_id", enc.split("/")[-1])
        return instance


# ---------------------------------------------------------------------------
# Data contract: section status and completeness
# ---------------------------------------------------------------------------

BUNDLE_SCHEMA_VERSION = "2.0"


class SectionStatus(str, Enum):
    """Why a bundle section holds what it holds. An empty list always has one."""

    RETRIEVED = "retrieved"                  # the EHR returned records
    NONE_RETURNED = "none_returned"          # the search succeeded and returned no records
    PARTIAL = "partial"                      # some searches for the section failed
    RETRIEVAL_FAILED = "retrieval_failed"    # the EHR call failed; the section is unknown
    WITHHELD_BY_SCOPE = "withheld_by_scope"  # the agent is not permitted to read it (AKSP)
    NOT_REQUESTED = "not_requested"


class SectionInfo(BaseModel):
    status: SectionStatus
    count: int = 0
    incomplete_records: int = 0       # records with missing_required fields
    truncated: bool = False           # the EHR had more records than were fetched
    # Searches within the section that failed or were cut short, e.g. "vital-signs"
    # or "code:8480-6" (a targeted search for a required input).
    failed_parts: list[str] = Field(default_factory=list)
    truncated_parts: list[str] = Field(default_factory=list)
    error_type: str | None = None  # exception class only; never message text


class MissingInput(BaseModel):
    id: str            # the input ID declared for the agent, e.g. "systolic_bp"
    resource: str
    loinc: str | None = None
    reason: str        # see contract.MISSING_REASONS


class Completeness(BaseModel):
    """Whether the calling agent's required inputs are all present."""

    complete: bool = True
    required_inputs_checked: int = 0
    missing_inputs: list[MissingInput] = Field(default_factory=list)
    agent_must_abstain: bool = False
    audit_event_id: str | None = None   # AKSP INPUT_INCOMPLETE record, when enforced


# ---------------------------------------------------------------------------
# ClinicalContextBundle — the primary agent-facing data contract
# ---------------------------------------------------------------------------

class ClinicalContextBundle(BaseModel):
    """
    The core output of EHR-MCP.

    A fully typed, vendor-normalized clinical context bundle.
    Every agent in the portfolio receives this — not raw FHIR JSON.

    Schema 2.0: no silent missing values. An empty list or a None never stands
    alone: `sections` says, for every resource type, whether it was retrieved,
    returned nothing, failed, was withheld by scope or was not requested; each
    record names the required fields it lacks (`missing_required`); and
    `completeness` says whether the calling agent's required inputs are all
    present. If `completeness.complete` is false the agent must not score.
    """
    schema_version: str = Field(default=BUNDLE_SCHEMA_VERSION)
    patient_id: str
    patient: PatientResource | None = None
    conditions: list[ConditionResource] = Field(default_factory=list)
    medications: list[MedicationResource] = Field(default_factory=list)
    allergies: list[AllergyResource] = Field(default_factory=list)
    observations: list[ObservationResource] = Field(default_factory=list)
    encounters: list[EncounterResource] = Field(default_factory=list)
    diagnostic_reports: list[DiagnosticReportResource] = Field(default_factory=list)

    # Metadata
    vendor: str | None = Field(None, description="EHR vendor detected from FHIR /metadata")
    fhir_version: str = Field(default="R4")
    bundle_generated_at: str | None = Field(
        None,
        description="ISO 8601 timestamp of when this bundle was assembled",
    )

    # Active issue counts — convenience for agent prompts
    active_condition_count: int = Field(default=0)
    active_medication_count: int = Field(default=0)

    # Data contract: one entry per context resource type, always all of them.
    sections: dict[str, SectionInfo] = Field(default_factory=dict)
    completeness: Completeness = Field(default_factory=lambda: Completeness())

    @model_validator(mode="after")
    def compute_counts(self) -> ClinicalContextBundle:
        self.active_condition_count = sum(
            1 for c in self.conditions if c.is_active
        )
        self.active_medication_count = sum(
            1 for m in self.medications if m.status == "active"
        )
        return self


# ---------------------------------------------------------------------------
# Request / utility schemas (unchanged from v0.1.0)
# ---------------------------------------------------------------------------

class PatientContextRequest(BaseModel):
    patient_id: str = Field(..., description="FHIR Patient resource ID")
    include_resources: list[FHIRResourceType] = Field(
        default=[
            FHIRResourceType.PATIENT,
            FHIRResourceType.CONDITION,
            FHIRResourceType.MEDICATION_REQUEST,
            FHIRResourceType.ALLERGY_INTOLERANCE,
        ],
        description="Which FHIR resources to bundle into context",
    )
    encounter_id: str | None = Field(
        None, description="Scope context to a specific encounter"
    )


class ResourceSearchParams(BaseModel):
    """
    One FHIR search: one resource type for one patient. additional_params must
    pass the search policy (ehr_mcp/search_policy.py): no _include/_revinclude,
    no chaining, and no override of patient, encounter or _count.
    """

    resource_type: FHIRResourceType
    patient_id: str = Field(min_length=1, max_length=64)
    encounter_id: str | None = Field(None, min_length=1, max_length=64)
    count: int = Field(default=10, ge=1, le=100)
    additional_params: dict[str, Any] | None = None

    @field_validator("additional_params", mode="before")
    @classmethod
    def _apply_search_policy(cls, value: Any) -> dict[str, Any] | None:
        return check_additional_params(value) or None

    @model_validator(mode="after")
    def _patient_id_is_fixed(self) -> ResourceSearchParams:
        if (
            self.resource_type == FHIRResourceType.PATIENT
            and self.additional_params
            and any(k.split(":", 1)[0] == "_id" for k in self.additional_params)
        ):
            raise ValueError(
                "Search parameter '_id' is set from patient_id on Patient searches"
            )
        return self


class MCPToolResult(BaseModel):
    success: bool
    data: dict | list | None = None
    error: str | None = None
    vendor: str | None = None
    fhir_base_url: str | None = None
