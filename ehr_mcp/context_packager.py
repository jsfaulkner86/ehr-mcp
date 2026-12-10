"""
Clinical Context Packager

Bundles FHIR R4 resources into typed ClinicalContextBundle instances
that agent frameworks can consume directly.

The context bundle is the core output of EHR-MCP:
any agent (LangChain, CrewAI, LangGraph, AutoGen) receives a
clean, typed, pre-packaged view of a patient's clinical state
without needing to understand FHIR internals or vendor quirks.
"""

import asyncio
import logging
import os
from datetime import datetime, UTC
from typing import Any
from collections.abc import Iterable

from ehr_mcp.contract import (
    RequiredInput,
    annotate_record,
    assess_completeness,
    observation_codes,
    observation_time,
)
from ehr_mcp.fhir_client import FHIRClient
from ehr_mcp.schemas import (
    AllergyResource,
    ClinicalContextBundle,
    ConditionResource,
    DiagnosticReportResource,
    EncounterResource,
    FHIRResourceType,
    MedicationResource,
    ObservationResource,
    PatientContextRequest,
    PatientResource,
    SectionInfo,
    SectionStatus,
)

logger = logging.getLogger(__name__)

# Resource types build_context can assemble, and the helper that validates a request for them.
CONTEXT_RESOURCE_TYPES = [
    "Patient",
    "Condition",
    "MedicationRequest",
    "AllergyIntolerance",
    "Observation",
    "Encounter",
    "DiagnosticReport",
]


def parse_context_resources(values: list) -> list[FHIRResourceType]:
    """
    Validate an include_resources request. Patient is always included: the
    bundle is about one patient. Raises ValueError on unsupported types.
    """
    unsupported = [v for v in values if v not in CONTEXT_RESOURCE_TYPES]
    if unsupported:
        raise ValueError(f"Unsupported include_resources: {unsupported}")
    resources = [FHIRResourceType(v) for v in dict.fromkeys(values)]
    if FHIRResourceType.PATIENT not in resources:
        resources.insert(0, FHIRResourceType.PATIENT)
    return resources


# Observation categories fetched for the context bundle (US Core category codes).
OBSERVATION_CATEGORIES = ("vital-signs", "laboratory")

# Page size for the per-code search behind each required Observation input.
REQUIRED_INPUT_SEARCH_COUNT = 50

# Pages followed per search when assembling a context bundle. A section still
# marked truncated after this many pages says so; raise the limit per deployment.
CONTEXT_MAX_PAGES = int(os.getenv("EHR_MCP_CONTEXT_MAX_PAGES", "10"))


def _section_info(records: list, truncated: bool) -> SectionInfo:
    return SectionInfo(
        status=SectionStatus.RETRIEVED if records else SectionStatus.NONE_RETURNED,
        count=len(records),
        incomplete_records=sum(1 for r in records if r.missing_required),
        truncated=truncated,
    )


class ClinicalContextPackager:
    """
    Orchestrates FHIR resource retrieval and packages everything
    into a typed ClinicalContextBundle for agent consumption.
    """

    def __init__(self, fhir_client: FHIRClient | None = None):
        self.client = fhir_client or FHIRClient()

    async def build_context(
        self,
        request: PatientContextRequest,
        withheld_by_scope: Iterable[str] = (),
        required_inputs: list[RequiredInput] | None = None,
    ) -> ClinicalContextBundle:
        """
        Build a typed clinical context bundle that follows the data contract
        (ehr_mcp/contract.py): every section has a status, every record names
        the required fields it lacks, and with required_inputs the bundle says
        whether the agent has everything it needs.

        withheld_by_scope: resource types AKSP did not permit (reported, not fetched).
        """
        # No patient_id in logs (CLAUDE.md PHI rules).
        logger.info(
            "Building clinical context: %s", ",".join(r.value for r in request.include_resources)
        )
        required = list(required_inputs or [])
        withheld = set(withheld_by_scope)

        vendor = await self.client.detect_vendor()
        bundle = ClinicalContextBundle(
            patient_id=request.patient_id,
            vendor=vendor,
            bundle_generated_at=datetime.now(UTC).isoformat(),
        )
        sections: dict[str, SectionInfo] = {
            rt: SectionInfo(
                status=(
                    SectionStatus.WITHHELD_BY_SCOPE if rt in withheld else SectionStatus.NOT_REQUESTED
                )
            )
            for rt in CONTEXT_RESOURCE_TYPES
        }

        # Sections are fetched in parallel; the FHIR client caps requests in flight.
        wanted = [r for r in request.include_resources if r.value not in withheld]
        results = await asyncio.gather(
            *(
                self._fetch_section(resource_type, request.patient_id, bundle, required)
                for resource_type in wanted
            )
        )
        for resource_type, info in zip(wanted, results, strict=True):
            sections[resource_type.value] = info

        bundle.sections = sections
        # Re-validate so the active counts reflect the lists assigned above.
        bundle.active_condition_count = sum(1 for c in bundle.conditions if c.is_active)
        bundle.active_medication_count = sum(1 for m in bundle.medications if m.status == "active")
        if required:
            bundle.completeness = assess_completeness(bundle, required)

        logger.info(
            "Context bundle built: %s; complete=%s",
            ",".join(f"{k}={v.status.value}" for k, v in sections.items()),
            bundle.completeness.complete,
        )
        return bundle

    async def _fetch_section(
        self,
        resource_type: FHIRResourceType,
        patient_id: str,
        bundle: ClinicalContextBundle,
        required: list[RequiredInput],
    ) -> SectionInfo:
        """Fetch one section into the bundle; a failure becomes its status, never an exception."""
        key = resource_type.value
        try:
            if resource_type == FHIRResourceType.OBSERVATION:
                return await self._fetch_observations(
                    patient_id, bundle, observation_codes(required)
                )
            if resource_type == FHIRResourceType.PATIENT:
                raw = await self.client.get_patient(patient_id)
                bundle.patient = annotate_record(PatientResource.from_fhir(raw))
                return SectionInfo(
                    status=SectionStatus.RETRIEVED,
                    count=1,
                    incomplete_records=int(bool(bundle.patient.missing_required)),
                )
            attr, model, fetch = self._sections()[resource_type]
            raws = await fetch(patient_id, max_pages=CONTEXT_MAX_PAGES)
            records = [annotate_record(model.from_fhir(r)) for r in raws]
            setattr(bundle, attr, records)
            return _section_info(records, getattr(raws, "truncated", False))
        except Exception as e:
            logger.warning("Failed to fetch %s for context bundle: %s", key, type(e).__name__)
            return SectionInfo(status=SectionStatus.RETRIEVAL_FAILED, error_type=type(e).__name__)

    def _sections(self) -> dict[FHIRResourceType, tuple[str, Any, Any]]:
        """List sections: bundle attribute, typed model, client fetch."""
        c = self.client
        return {
            FHIRResourceType.CONDITION: ("conditions", ConditionResource, c.get_conditions),
            FHIRResourceType.MEDICATION_REQUEST: (
                "medications",
                MedicationResource,
                c.get_medications,
            ),
            FHIRResourceType.ALLERGY_INTOLERANCE: ("allergies", AllergyResource, c.get_allergies),
            FHIRResourceType.ENCOUNTER: ("encounters", EncounterResource, c.get_encounters),
            FHIRResourceType.DIAGNOSTIC_REPORT: (
                "diagnostic_reports",
                DiagnosticReportResource,
                c.get_diagnostic_reports,
            ),
        }

    async def _fetch_observations(
        self, patient_id: str, bundle: ClinicalContextBundle, loinc_codes: list[str]
    ) -> SectionInfo:
        """
        Vital signs and laboratory results, newest first. One patient+category
        search per category (the search US Core requires servers to support), so
        it works on servers that reject an Observation search without a category.
        Then one patient+code search per required LOINC code, so a required value
        is found even when it is beyond the first page of its category or that
        category's search failed. A failed search is recorded, never hidden.
        """
        observations: dict[str, ObservationResource] = {}
        anonymous: list[ObservationResource] = []
        failed: list[str] = []
        truncated: list[str] = []
        succeeded = 0

        searches: list[tuple[str, dict[str, Any]]] = [
            (cat, {"category": cat}) for cat in OBSERVATION_CATEGORIES
        ] + [
            (f"code:{code}", {"loinc_code": code, "count": REQUIRED_INPUT_SEARCH_COUNT})
            for code in loinc_codes
        ]
        outcomes = await asyncio.gather(
            *(
                self.client.get_observations(patient_id, max_pages=CONTEXT_MAX_PAGES, **kwargs)
                for _, kwargs in searches
            ),
            return_exceptions=True,
        )
        # Processed in search order, so the result does not depend on which finished first.
        for (part, _), raws in zip(searches, outcomes, strict=True):
            if isinstance(raws, BaseException):
                if not isinstance(raws, Exception):
                    raise raws  # cancellation and the like are not a failed search
                failed.append(part)
                logger.warning(
                    "Failed Observation search %s for context bundle: %s",
                    part,
                    type(raws).__name__,
                )
                continue
            succeeded += 1
            if getattr(raws, "truncated", False):
                truncated.append(part)
            for raw in raws:
                obs = annotate_record(ObservationResource.from_fhir(raw))
                if obs.id:
                    observations.setdefault(obs.id, obs)
                else:
                    anonymous.append(obs)

        records = list(observations.values()) + anonymous
        records.sort(key=lambda o: observation_time(o) or o.issued or "", reverse=True)
        bundle.observations = records

        info = _section_info(records, bool(truncated))
        info.failed_parts = failed
        info.truncated_parts = truncated
        if failed:
            info.status = SectionStatus.PARTIAL if succeeded else SectionStatus.RETRIEVAL_FAILED
        return info

    def summarize(self, bundle: ClinicalContextBundle) -> str:
        """
        Produce a plain-language clinical summary string for direct
        injection into an agent's prompt or system message.

        Uses typed model attributes — no raw dict .get() chains.
        """
        lines = []

        completeness = bundle.completeness
        if not completeness.complete:
            missing = ", ".join(f"{m.id} ({m.reason})" for m in completeness.missing_inputs)
            lines.append(f"INCOMPLETE DATA: required inputs missing: {missing}.")
            lines.append("Do not score or recommend from this bundle; report what is missing.\n")
        unavailable = [
            f"{name} ({info.status.value})"
            for name, info in bundle.sections.items()
            if info.status
            in (
                SectionStatus.RETRIEVAL_FAILED,
                SectionStatus.PARTIAL,
                SectionStatus.WITHHELD_BY_SCOPE,
            )
        ]
        if unavailable:
            lines.append(f"Data not available: {', '.join(unavailable)}")

        if bundle.patient:
            p = bundle.patient
            lines.append(f"Patient: {p.display_name or 'Unknown'} (ID: {bundle.patient_id})")
            lines.append(f"DOB: {p.birth_date or 'Unknown'}")
            lines.append(f"Gender: {p.gender or 'Unknown'}")
            if p.race:
                lines.append(f"Race: {p.race}")
            if p.ethnicity:
                lines.append(f"Ethnicity: {p.ethnicity}")

        if bundle.conditions:
            active = [c for c in bundle.conditions if c.is_active]
            label = (
                f"Active Conditions ({len(active)})"
                if active
                else f"Conditions ({len(bundle.conditions)})"
            )
            lines.append(f"\n{label}:")
            condition_list = active[:10] if active else bundle.conditions[:10]
            for c in condition_list:
                icd = f" [{c.icd10_code}]" if c.icd10_code else ""
                lines.append(f"  - {c.display_text or 'Unknown condition'}{icd}")

        if bundle.medications:
            active_meds = [m for m in bundle.medications if m.status == "active"]
            label = (
                f"Active Medications ({len(active_meds)})"
                if active_meds
                else f"Medications ({len(bundle.medications)})"
            )
            lines.append(f"\n{label}:")
            medication_list = active_meds[:10] if active_meds else bundle.medications[:10]
            for m in medication_list:
                dosage = f" — {m.dosage_text}" if m.dosage_text else ""
                lines.append(f"  - {m.display_text or 'Unknown medication'}{dosage}")

        if bundle.allergies:
            lines.append(f"\nAllergies ({len(bundle.allergies)}):")
            for a in bundle.allergies[:10]:
                severity = f" [{a.highest_severity}]" if a.highest_severity else ""
                lines.append(f"  - {a.display_text or 'Unknown allergen'}{severity}")

        if bundle.observations:
            lines.append(f"\nRecent Observations ({len(bundle.observations)}):")
            for o in bundle.observations[:10]:
                value = f": {o.value_display}" if o.value_display else ""
                loinc = f" [LOINC {o.loinc_code}]" if o.loinc_code else ""
                lines.append(f"  - {o.display_text or 'Unknown'}{value}{loinc}")

        if bundle.encounters:
            lines.append(f"\nRecent Encounters ({len(bundle.encounters)}):")
            for e in bundle.encounters[:5]:
                date = f" on {e.period_start[:10]}" if e.period_start else ""
                enc_class = f" [{e.encounter_class_display}]" if e.encounter_class_display else ""
                lines.append(f"  - {e.display_text or 'Visit'}{enc_class}{date}")

        lines.append(f"\nEHR Vendor: {bundle.vendor or 'Unknown'}")
        lines.append(f"FHIR Version: {bundle.fhir_version}")
        if bundle.bundle_generated_at:
            lines.append(f"Bundle Generated: {bundle.bundle_generated_at}")

        return "\n".join(lines)
