# FHIR Data Contract

Reference for the `ClinicalContextBundle` — the typed data contract every agent receives from EHR-MCP.

---

## ClinicalContextBundle

The primary output of `get_patient_context`. A Pydantic v2 model — fully typed, vendor-normalized.

```python
class ClinicalContextBundle(BaseModel):
    schema_version: str               # "2.0"
    patient_id: str
    patient: Optional[PatientResource]
    conditions: List[ConditionResource]
    medications: List[MedicationResource]
    allergies: List[AllergyResource]
    observations: List[ObservationResource]
    encounters: List[EncounterResource]
    diagnostic_reports: List[DiagnosticReportResource]

    # Metadata
    vendor: Optional[str]            # EHR vendor detected from /metadata
    fhir_version: str                # Always "R4"
    bundle_generated_at: Optional[str]

    # Convenience counts for agent prompts
    active_condition_count: int
    active_medication_count: int

    # Data contract (schema 2.0)
    sections: dict[str, SectionInfo]   # every context resource type, with its status
    completeness: Completeness         # the calling agent's required inputs
```

> FHIR data is incomplete in the wild. Schema 2.0 makes every gap explicit: an empty list is explained by `sections`, a missing field by the record's `missing_required`, and a missing agent input by `completeness`. Agents must read these before using the data.

---

## No silent missing values (schema 2.0)

A FHIR profile says which elements are 1..1 and which are 0..1. EHR-MCP enforces the same idea on what agents actually receive, in three layers. Code: `ehr_mcp/contract.py`.

### 1. Every section has a status

`sections` always holds all seven context resource types, so an empty list always says why it is empty.

| Status | Meaning | Can the agent treat the list as the patient's data? |
|---|---|---|
| `retrieved` | The EHR returned records | Yes. Check `truncated` too |
| `none_returned` | The search succeeded and returned nothing | Yes, as "the EHR returned none". Not proof the chart is empty: some EHRs filter searches |
| `partial` | Some searches for the section failed (`failed_parts`, e.g. `laboratory`) | Only for the parts that succeeded |
| `retrieval_failed` | The EHR call failed (`error_type` gives the exception class, never message text) | No. The section is unknown |
| `withheld_by_scope` | AKSP does not permit this agent to read it. Never fetched | No |
| `not_requested` | Not part of the request | No |

Context assembly follows the EHR's next-page links, up to `EHR_MCP_CONTEXT_MAX_PAGES` pages per search (default 10). `truncated: true` means the EHR still reported more records after that limit, or sent a next-page link to another host, which is never followed.

### 2. Every record names the required fields it lacks

Each typed record carries `missing_required`, empty when complete. Missing values are never filled with defaults. The rules follow US Core R4 mandatory and Must Support elements, plus what an agent needs to use a value safely:

| Resource | Required |
|---|---|
| Patient | `id`, `gender`, `birth_date` |
| Condition | `code`, `clinical_status` |
| MedicationRequest | `medication` (a code or a `medicationReference`), `status`, `intent` |
| AllergyIntolerance | `code` |
| Observation | `code`, `status`, `effective_time` (`effectiveDateTime`, `effectiveInstant` or `effectivePeriod`), `value_or_data_absent_reason` (a value, a `dataAbsentReason`, components or members), `value_unit` (every measured value has a unit) |
| Encounter | `status`, `class` |
| DiagnosticReport | `code`, `status` |

`sections[...].incomplete_records` counts the flagged records. The rules are the same for every vendor: vendor differences show up as flagged records, never as different rules.

### 3. Every agent's required inputs are checked

An agent declares the inputs it must have before it acts, in its AI Kill Switch Protocol registry entry (`required_inputs`), or per call with the `required_inputs` argument. A call can add inputs, never remove or relax the registry's.

```yaml
required_inputs:
  - id: systolic_bp        # lowercase slug; the only thing ever logged
    resource: Observation
    loinc: "8480-6"
    max_age_hours: 4       # a clinical decision: the clinical liaison signs it off
  - id: problem_list
    resource: Condition    # section input: the search must succeed
```

`completeness` reports the result:

```python
class Completeness(BaseModel):
    complete: bool
    required_inputs_checked: int
    missing_inputs: List[MissingInput]   # id, resource, loinc, reason
    agent_must_abstain: bool             # true whenever anything is missing
    audit_event_id: Optional[str]        # AKSP INPUT_INCOMPLETE record, under enforcement
```

An Observation input is met by a record, or a panel component (blood pressure is panel 85354-9 with systolic 8480-6 and diastolic 8462-4), that has the LOINC code, a value, status `final`, `amended` or `corrected`, an effective time and, with `max_age_hours`, is recent enough. If several records match, any usable one meets the input; otherwise the reason is taken from the newest.

| Reason | Meaning |
|---|---|
| `not_requested`, `withheld_by_scope`, `retrieval_failed` | The section's status |
| `truncated` | A section input whose search was cut short |
| `not_found` | No record with that code was returned |
| `no_value` | The record has no value (for example a `dataAbsentReason`) |
| `not_final` | Status is not final, amended or corrected (for example `preliminary`) |
| `no_effective_time` | The record has no usable time |
| `stale` | Older than `max_age_hours`. A time without a zone is read as UTC |

For each required Observation code EHR-MCP also runs a patient+code search (a search US Core requires), so a value beyond the first page of its category, or in a category whose search failed, is still found.

**If `agent_must_abstain` is true the agent must not score or recommend.** It should report which inputs are missing. Under AKSP enforcement the gap is recorded as an `INPUT_INCOMPLETE` audit event (input IDs only). Missing data does not halt the agent. The plain-language summary starts with `INCOMPLETE DATA` in this case.

---


## Resource Models

### PatientResource

| Field | Type | Source | Notes |
|---|---|---|---|
| `id` | `str` | `Patient.id` | FHIR resource ID |
| `display_name` | `str` | resolved | `name[0]` assembled |
| `birth_date` | `str` | `Patient.birthDate` | `YYYY-MM-DD` |
| `gender` | `str` | `Patient.gender` | `male\|female\|other\|unknown` |
| `telecom` | `List[ContactPoint]` | `Patient.telecom` | phone, email |
| `address` | `List[Address]` | `Patient.address` | |
| `race` | `str` | US Core extension | resolved from `us-core-race` |
| `ethnicity` | `str` | US Core extension | resolved from `us-core-ethnicity` |

### ConditionResource

| Field | Type | Source | Notes |
|---|---|---|---|
| `id` | `str` | `Condition.id` | |
| `display_text` | `str` | resolved | condition name for agents |
| `icd10_code` | `str` | resolved | from `code.coding` where system=ICD-10 |
| `snomed_code` | `str` | resolved | from `code.coding` where system=SNOMED |
| `is_active` | `bool` | resolved | `clinicalStatus.code == "active"` |
| `onset_date_time` | `str` | `Condition.onsetDateTime` | ISO 8601 |
| `subject_id` | `str` | resolved | from `subject.reference` |

### MedicationResource

| Field | Type | Source | Notes |
|---|---|---|---|
| `id` | `str` | `MedicationRequest.id` | |
| `display_text` | `str` | resolved | drug name for agents |
| `rxnorm_code` | `str` | resolved | from `medicationCodeableConcept.coding` |
| `status` | `str` | `MedicationRequest.status` | `active\|on-hold\|completed` |
| `dosage_text` | `str` | resolved | `dosageInstruction[0].text` |
| `authored_on` | `str` | `MedicationRequest.authoredOn` | |
| `requester_display` | `str` | resolved | prescriber name |

### ObservationResource

| Field | Type | Source | Notes |
|---|---|---|---|
| `id` | `str` | `Observation.id` | |
| `display_text` | `str` | resolved | test or vital name |
| `loinc_code` | `str` | resolved | from `code.coding` where system=LOINC |
| `status` | `str` | `Observation.status` | `final\|preliminary\|amended` |
| `value_display` | `str` | resolved | `"11.2 g/dL"` format |
| `observation_category` | `str` | resolved | `laboratory\|vital-signs` |
| `effective_date_time` | `str` | `Observation.effectiveDateTime` | |
| `reference_range` | `List[ReferenceRange]` | `Observation.referenceRange` | |

### AllergyResource

| Field | Type | Source | Notes |
|---|---|---|---|
| `id` | `str` | `AllergyIntolerance.id` | |
| `display_text` | `str` | resolved | allergen name |
| `criticality` | `str` | `AllergyIntolerance.criticality` | `low\|high\|unable-to-assess` |
| `highest_severity` | `str` | resolved | worst reaction severity |
| `category` | `List[str]` | `AllergyIntolerance.category` | `medication\|food\|environment` |

### EncounterResource

| Field | Type | Source | Notes |
|---|---|---|---|
| `id` | `str` | `Encounter.id` | |
| `display_text` | `str` | resolved | encounter type name |
| `encounter_class_display` | `str` | resolved | `AMB\|IMP\|EMER` |
| `status` | `str` | `Encounter.status` | `finished\|in-progress\|planned` |
| `period_start` | `str` | resolved | from `period.start` |
| `period_end` | `str` | resolved | from `period.end` |
| `service_provider_display` | `str` | resolved | facility name |

---

## display_text Resolution

Every resource model resolves a `display_text` field using this waterfall:

```
code.text  →  code.coding[0].display  →  code.coding[0].code  →  None
```

This handles Epic's inconsistent use of `code.text` vs `coding[0].display` without agent-side logic.

---

## Vendor Normalization

Vendor-specific FHIR quirks absorbed by `fhir_client.py`:

| Vendor | Known Quirk | Handling |
|---|---|---|
| Epic | `code.text` sometimes absent; uses `coding[0].display` | `display_text` waterfall resolver |
| Epic | US Core race/ethnicity in extensions | `PatientResource.from_fhir()` resolves extensions |
| General | `subject.reference` as `Patient/id` or just `id` | `.split("/")[-1]` normalization |
| General | Missing `clinicalStatus` on Condition | `is_active` defaults to `None`, not `False` |

---

## Schema Versioning

The bundle carries `schema_version` (currently `2.0`), separate from the package version (`0.3.0`). Schema 2.0 adds `sections`, `completeness`, `missing_required` on every record, and `data_absent_reason` and `component` on observations. Agents written for 1.x still parse it, but must now read `sections` and `completeness` before trusting an empty list.

**Breaking change rules:**
- Removing or renaming a field on `ClinicalContextBundle` or any resource model = breaking change → minor version bump
- Adding Optional fields = non-breaking → patch version bump
- Changing a field type = breaking change → minor version bump

Downstream agents should pin to a compatible version range in their dependency specs.
