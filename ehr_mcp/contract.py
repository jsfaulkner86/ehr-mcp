"""
EHR-MCP data contract: no silent missing values.

Like a FHIR profile's cardinality (1..1 vs 0..1), but enforced on what agents
actually receive:

1. Section status. Every resource type in a bundle carries a status
   (schemas.SectionStatus), so an empty list always says why it is empty.
2. Required fields per record. Each typed record lists the required fields it
   lacks in `missing_required`. Nothing is ever filled with a default.
3. Required inputs per agent. An agent declares the data it must have before it
   acts (AKSP registry, required_inputs). assess_completeness() checks them and
   names each missing one; if any is missing the agent must abstain.

REQUIRED_FIELDS follows US Core R4 mandatory and Must Support elements, plus
what a clinical agent needs to use a record safely (for example a unit on every
measured value). It is the same for every vendor: vendor differences show up
as flagged records, never as different rules.

PHI: nothing here logs. MissingInput carries input IDs and LOINC codes only.
"""

from __future__ import annotations

from datetime import datetime, UTC
from typing import Any
from collections.abc import Callable, Iterable

from pydantic import BaseModel, Field, model_validator

from ehr_mcp.schemas import (
    AllergyResource,
    ClinicalContextBundle,
    Completeness,
    ConditionResource,
    DiagnosticReportResource,
    EncounterResource,
    MedicationResource,
    MissingInput,
    ObservationResource,
    PatientResource,
    SectionStatus,
)

# Observation statuses whose value may be used. preliminary, registered,
# cancelled, entered-in-error and unknown are not.
USABLE_OBSERVATION_STATUSES = frozenset({"final", "amended", "corrected"})

# Why a required input counts as missing.
MISSING_REASONS = (
    "not_requested",  # the section was not part of the request
    "withheld_by_scope",  # AKSP: the agent may not read this resource type
    "retrieval_failed",  # the EHR call failed
    "truncated",  # the EHR had more records than were fetched
    "not_found",  # no record with that code was returned
    "no_value",  # the newest record has no value (e.g. dataAbsentReason)
    "not_final",  # status is not final, amended or corrected
    "no_effective_time",  # the record has no clinically relevant time
    "stale",  # older than max_age_hours
)

_INPUT_ID_RE = r"^[a-z][a-z0-9_]{0,63}$"
_LOINC_RE = r"^[0-9]{1,7}-[0-9]$"


class RequiredInput(BaseModel):
    """
    One input an agent must have. Same format as the AKSP registry's
    registered_agents[].required_inputs (integrations/scope_guard.RequiredInput).
    """

    model_config = {"extra": "forbid"}

    id: str = Field(pattern=_INPUT_ID_RE)
    resource: str = Field(pattern=r"^[A-Z][A-Za-z]{1,63}$")
    loinc: str | None = Field(default=None, pattern=_LOINC_RE)
    max_age_hours: float | None = Field(default=None, gt=0)
    description: str | None = None

    @model_validator(mode="after")
    def _observation_needs_code(self) -> RequiredInput:
        if self.resource == "Observation" and self.loinc is None:
            raise ValueError(f"required input {self.id}: Observation inputs need a loinc code")
        if self.resource != "Observation" and (self.loinc or self.max_age_hours):
            raise ValueError(
                f"required input {self.id}: loinc and max_age_hours are Observation-only"
            )
        return self


def parse_required_inputs(values: Iterable[Any]) -> list[RequiredInput]:
    """Validate required inputs; duplicate IDs keep the first. Raises ValueError."""
    inputs: dict[str, RequiredInput] = {}
    for v in values or []:
        item = v if isinstance(v, RequiredInput) else RequiredInput.model_validate(v)
        inputs.setdefault(item.id, item)
    return list(inputs.values())


# ---------------------------------------------------------------------------
# Required fields per record
# ---------------------------------------------------------------------------
def _raw(record: Any) -> dict[str, Any]:
    return getattr(record, "raw_fhir", None) or {}


def _has_code(concept: Any) -> bool:
    return bool(concept is not None and (concept.coding or concept.text))


def _loinc_codes(concept: Any) -> set[str]:
    if concept is None:
        return set()
    return {c.code for c in concept.coding if c.code and c.system and "loinc" in c.system.lower()}


def observation_time(obs: ObservationResource) -> str | None:
    """The clinically relevant time: effectiveDateTime, effectiveInstant or effectivePeriod."""
    if obs.effective_date_time:
        return obs.effective_date_time
    raw = _raw(obs)
    period = raw.get("effectivePeriod") or {}
    return raw.get("effectiveInstant") or period.get("end") or period.get("start")


def _observation_has_value(obs: ObservationResource) -> bool:
    q = obs.value_quantity
    raw = _raw(obs)
    return bool(
        (q is not None and q.value is not None)
        or obs.value_string
        or obs.value_codeable_concept
        or any(k.startswith("value") for k in raw)  # valueBoolean, valueInteger, ...
    )


def _observation_value_ok(obs: ObservationResource) -> bool:
    """US Core: a value, a dataAbsentReason, components, or members (a panel)."""
    return bool(
        _observation_has_value(obs)
        or obs.data_absent_reason
        or obs.component
        or _raw(obs).get("hasMember")
    )


def _quantity_units_ok(obs: ObservationResource) -> bool:
    quantities = [obs.value_quantity] + [c.value_quantity for c in obs.component]
    return all(q.unit or q.code for q in quantities if q is not None and q.value is not None)


Rule = tuple[str, Callable[[Any], bool]]

REQUIRED_FIELDS: dict[type, list[Rule]] = {
    PatientResource: [
        ("id", lambda r: bool(r.id)),
        ("gender", lambda r: bool(r.gender)),
        ("birth_date", lambda r: bool(r.birth_date)),
    ],
    ConditionResource: [
        ("code", lambda r: _has_code(r.code)),
        ("clinical_status", lambda r: _has_code(r.clinical_status)),
    ],
    MedicationResource: [
        # medicationCodeableConcept or a medicationReference (common in Epic and Oracle Health)
        (
            "medication",
            lambda r: _has_code(r.medication_code) or bool(_raw(r).get("medicationReference")),
        ),
        ("status", lambda r: bool(r.status)),
        ("intent", lambda r: bool(r.intent)),
    ],
    AllergyResource: [
        ("code", lambda r: _has_code(r.code)),
    ],
    ObservationResource: [
        ("code", lambda r: _has_code(r.code)),
        ("status", lambda r: bool(r.status)),
        ("effective_time", lambda r: bool(observation_time(r))),
        ("value_or_data_absent_reason", _observation_value_ok),
        ("value_unit", _quantity_units_ok),
    ],
    EncounterResource: [
        ("status", lambda r: bool(r.status)),
        ("class", lambda r: r.encounter_class is not None),
    ],
    DiagnosticReportResource: [
        ("code", lambda r: _has_code(r.code)),
        ("status", lambda r: bool(r.status)),
    ],
}


def check_record(record: Any) -> list[str]:
    """Names of the required fields this record lacks (empty: complete)."""
    return [name for name, ok in REQUIRED_FIELDS.get(type(record), []) if not ok(record)]


def annotate_record(record: Any) -> Any:
    """Set record.missing_required from the contract; returns the record."""
    record.missing_required = check_record(record)
    return record


# ---------------------------------------------------------------------------
# Required inputs per agent
# ---------------------------------------------------------------------------
# Section key in ClinicalContextBundle.sections for each input resource type.
_SECTION_OK = {SectionStatus.RETRIEVED, SectionStatus.NONE_RETURNED}


def _parse_time(value: str) -> datetime | None:
    """FHIR dateTime/instant to an aware datetime. A value without a zone is taken as UTC."""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _candidates(observations: list[ObservationResource], loinc: str):
    """(observation, value_present) for every record or panel component with this code."""
    for obs in observations:
        if loinc in _loinc_codes(obs.code) or obs.loinc_code == loinc:
            yield obs, _observation_has_value(obs) and obs.data_absent_reason is None
        for comp in obs.component:
            if comp.loinc_code == loinc or loinc in _loinc_codes(comp.code):
                yield obs, comp.has_value and comp.data_absent_reason is None


def _observation_gap(
    observations: list[ObservationResource], item: RequiredInput, now: datetime
) -> str | None:
    """None if the input is met; otherwise the reason of the newest matching record."""
    found = list(_candidates(observations, item.loinc or ""))
    if not found:
        return "not_found"

    def reason(obs: ObservationResource, has_value: bool) -> str | None:
        if not has_value:
            return "no_value"
        if (obs.status or "") not in USABLE_OBSERVATION_STATUSES:
            return "not_final"
        when = _parse_time(observation_time(obs) or "")
        if when is None:
            return "no_effective_time"
        if (
            item.max_age_hours is not None
            and (now - when).total_seconds() > item.max_age_hours * 3600
        ):
            return "stale"
        return None

    reasons = [reason(obs, has_value) for obs, has_value in found]
    if any(r is None for r in reasons):
        return None
    newest = max(
        range(len(found)),
        key=lambda i: _parse_time(observation_time(found[i][0]) or "")
        or datetime.min.replace(tzinfo=UTC),
    )
    return reasons[newest]


def assess_completeness(
    bundle: ClinicalContextBundle,
    required: list[RequiredInput],
    now: datetime | None = None,
) -> Completeness:
    """Check the agent's required inputs against a bundle. Never raises on bundle content."""
    now = now or datetime.now(UTC)
    missing: list[MissingInput] = []
    for item in required:
        section = bundle.sections.get(item.resource)
        status = section.status if section else SectionStatus.NOT_REQUESTED
        gap: str | None
        if item.resource == "Observation" and status in (
            SectionStatus.RETRIEVED,
            SectionStatus.NONE_RETURNED,
            SectionStatus.PARTIAL,
        ):
            # Targeted per-code searches back this up, so a failed category or a
            # truncated page does not hide a value that exists.
            gap = _observation_gap(bundle.observations, item, now)
            part = f"code:{item.loinc}"
            if gap is not None and section is not None:
                if part in section.failed_parts:
                    gap = "retrieval_failed"
                elif part in section.truncated_parts:
                    gap = "truncated"
        elif status in _SECTION_OK:
            gap = "truncated" if section and section.truncated else None
        elif status == SectionStatus.PARTIAL:
            gap = "retrieval_failed"
        else:
            gap = status.value
        if gap is not None:
            missing.append(
                MissingInput(id=item.id, resource=item.resource, loinc=item.loinc, reason=gap)
            )
    return Completeness(
        complete=not missing,
        required_inputs_checked=len(required),
        missing_inputs=missing,
        agent_must_abstain=bool(missing),
    )


def required_resource_types(required: list[RequiredInput]) -> list[str]:
    """Resource types a request must include to check these inputs."""
    return list(dict.fromkeys(item.resource for item in required))


def observation_codes(required: list[RequiredInput]) -> list[str]:
    return list(dict.fromkeys(i.loinc for i in required if i.resource == "Observation" and i.loinc))


__all__ = [
    "MISSING_REASONS",
    "REQUIRED_FIELDS",
    "RequiredInput",
    "USABLE_OBSERVATION_STATUSES",
    "annotate_record",
    "assess_completeness",
    "check_record",
    "observation_codes",
    "observation_time",
    "parse_required_inputs",
    "required_resource_types",
]
