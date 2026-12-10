"""
Tests for the data contract (schema 2.0): no silent missing values.

Verifies:
- Every bundle section carries a status; an empty section always says why
- Records name the required fields they lack; nothing is defaulted
- Required inputs: met, stale, not final, no value, not found, withheld, failed
- Blood pressure as a US Core panel (components) satisfies systolic/diastolic inputs
- A per-code search finds a required value missing from the category page
- The server widens the request for required inputs, records gaps in AKSP, and
  never lets a call remove registry inputs
- Per-agent SMART scopes: derived from permissions, never wider
- The same rules for Epic, Oracle Health, eClinicalWorks and athenahealth
"""

import json
from datetime import datetime, timedelta, timezone, UTC
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from mcp import types

from ehr_mcp import killswitch as ks
from ehr_mcp import smart_scopes
from ehr_mcp.context_packager import ClinicalContextPackager, parse_context_resources
from ehr_mcp.contract import RequiredInput, assess_completeness, check_record
from ehr_mcp.fhir_client import SearchResults
from ehr_mcp.schemas import (
    ClinicalContextBundle,
    MedicationResource,
    ObservationResource,
    PatientContextRequest,
    PatientResource,
    SectionInfo,
    SectionStatus,
)
from ehr_mcp.server import create_server

NOW = datetime.now(UTC)


def ago(hours: float) -> str:
    return (NOW - timedelta(hours=hours)).isoformat()


def vital(oid, loinc, value, hours_ago=1.0, status="final", unit="/min", **extra):
    resource = {
        "resourceType": "Observation",
        "id": oid,
        "status": status,
        "code": {"coding": [{"system": "http://loinc.org", "code": loinc}]},
        "effectiveDateTime": ago(hours_ago),
    }
    if value is not None:
        resource["valueQuantity"] = {"value": value, "unit": unit}
    resource.update(extra)
    return resource


def bp_panel(oid, systolic, diastolic, hours_ago=1.0):
    def comp(code, value):
        return {
            "code": {"coding": [{"system": "http://loinc.org", "code": code}]},
            "valueQuantity": {"value": value, "unit": "mm[Hg]"},
        }

    return {
        "resourceType": "Observation",
        "id": oid,
        "status": "final",
        "code": {"coding": [{"system": "http://loinc.org", "code": "85354-9"}]},
        "effectiveDateTime": ago(hours_ago),
        "component": [comp("8480-6", systolic), comp("8462-4", diastolic)],
    }


PATIENT = {"resourceType": "Patient", "id": "pt-001", "gender": "female", "birthDate": "1990-01-01"}
SBP = RequiredInput(id="systolic_bp", resource="Observation", loinc="8480-6", max_age_hours=4)
HR = RequiredInput(id="heart_rate", resource="Observation", loinc="8867-4", max_age_hours=4)
HGB = RequiredInput(id="hemoglobin", resource="Observation", loinc="718-7", max_age_hours=24)
CONDITIONS = RequiredInput(id="problem_list", resource="Condition")


def fake_client(vitals=(), labs=(), by_code=None, fail=(), vendor="Epic", **lists):
    """by_code: extra results only the per-code search returns (beyond the category page)."""
    client = AsyncMock()
    client.detect_vendor = AsyncMock(return_value=vendor)
    client.get_patient = AsyncMock(return_value=PATIENT)

    async def get_observations(patient_id, count=20, category=None, loinc_code=None, **_):
        part = category or f"code:{loinc_code}"
        if part in fail:
            raise RuntimeError("HTTP 503 secret detail")
        if category:
            return list({"vital-signs": vitals, "laboratory": labs}[category])
        pool = [*vitals, *labs, *(by_code or [])]
        return [o for o in pool if loinc_code in str(o.get("code")) + str(o.get("component"))]

    client.get_observations = AsyncMock(side_effect=get_observations)
    for name in ("conditions", "medications", "allergies", "encounters", "diagnostic_reports"):
        if f"{name}_error" in lists:
            getattr(client, f"get_{name}").side_effect = lists[f"{name}_error"]
        else:
            getattr(client, f"get_{name}").return_value = lists.get(name, [])
    return client


async def build(client, resources, required=(), withheld=()):
    return await ClinicalContextPackager(client).build_context(
        PatientContextRequest(
            patient_id="pt-001", include_resources=parse_context_resources(resources)
        ),
        withheld_by_scope=withheld,
        required_inputs=list(required),
    )


# ---------------------------------------------------------------------------
# Section status
# ---------------------------------------------------------------------------
class TestSectionStatus:
    async def test_every_section_has_a_status(self):
        bundle = await build(fake_client(), ["Condition"], withheld=["MedicationRequest"])
        s = {k: v.status for k, v in bundle.sections.items()}
        assert s["Patient"] == SectionStatus.RETRIEVED
        assert s["Condition"] == SectionStatus.NONE_RETURNED
        assert s["MedicationRequest"] == SectionStatus.WITHHELD_BY_SCOPE
        assert s["Encounter"] == SectionStatus.NOT_REQUESTED
        assert len(s) == 7
        assert bundle.schema_version == "2.0"

    async def test_failure_is_reported_not_hidden(self, caplog):
        client = fake_client(conditions_error=RuntimeError("HTTP 500 Jane Doe"))
        bundle = await build(client, ["Condition"])
        info = bundle.sections["Condition"]
        assert info.status == SectionStatus.RETRIEVAL_FAILED
        assert info.error_type == "RuntimeError"
        assert "Jane Doe" not in str(bundle.model_dump()) and "Jane Doe" not in caplog.text

    async def test_withheld_section_is_never_fetched(self):
        client = fake_client()
        bundle = await build(client, ["Condition"], withheld=["Condition"])
        client.get_conditions.assert_not_called()
        assert bundle.sections["Condition"].status == SectionStatus.WITHHELD_BY_SCOPE

    async def test_truncated_page_is_flagged(self):
        page = SearchResults([{"resourceType": "Condition", "id": "c1"}])
        page.truncated = True
        bundle = await build(fake_client(conditions=page), ["Condition"])
        assert bundle.sections["Condition"].truncated is True

    async def test_both_observation_categories_failing(self):
        client = fake_client(fail=("vital-signs", "laboratory"))
        bundle = await build(client, ["Observation"])
        assert bundle.sections["Observation"].status == SectionStatus.RETRIEVAL_FAILED

    async def test_fhir_client_reports_next_link_as_truncated(self):
        from ehr_mcp.fhir_client import FHIRClient
        from ehr_mcp.schemas import FHIRResourceType, ResourceSearchParams

        client = FHIRClient.__new__(FHIRClient)
        client.fhir_base_url = "https://fhir.example.org"
        client._get_headers = AsyncMock(return_value={})
        response = MagicMock(
            json=lambda: {"entry": [{"resource": {"id": "a"}}], "link": [{"relation": "next"}]}
        )
        http = AsyncMock()
        http.__aenter__.return_value.get = AsyncMock(return_value=response)
        with patch("ehr_mcp.fhir_client.httpx.AsyncClient", return_value=http):
            result = await client.search_resources(
                ResourceSearchParams(resource_type=FHIRResourceType.CONDITION, patient_id="p")
            )
        assert result == [{"id": "a"}] and result.truncated is True


# ---------------------------------------------------------------------------
# Required fields per record
# ---------------------------------------------------------------------------
class TestRequiredFields:
    def test_complete_records_have_no_gaps(self):
        assert check_record(PatientResource.from_fhir(PATIENT)) == []
        assert check_record(ObservationResource.from_fhir(vital("o", "8867-4", 80))) == []
        assert check_record(ObservationResource.from_fhir(bp_panel("bp", 120, 80))) == []

    def test_missing_fields_named_never_defaulted(self):
        patient = PatientResource.from_fhir({"resourceType": "Patient", "id": "p"})
        assert check_record(patient) == ["gender", "birth_date"]
        assert patient.gender is None  # not filled with "unknown"

    def test_observation_value_rules(self):
        no_value = ObservationResource.from_fhir(vital("o", "8867-4", None))
        absent = ObservationResource.from_fhir(
            vital("o", "8867-4", None, dataAbsentReason={"coding": [{"code": "not-performed"}]})
        )
        no_unit = ObservationResource.from_fhir(vital("o", "8867-4", 80, unit=None))
        assert "value_or_data_absent_reason" in check_record(no_value)
        assert check_record(absent) == []  # US Core: value or dataAbsentReason
        assert check_record(no_unit) == ["value_unit"]

    def test_effective_period_counts_as_time(self):
        raw = vital("o", "718-7", 9.0, unit="g/dL")
        del raw["effectiveDateTime"]
        raw["effectivePeriod"] = {"start": ago(2)}
        assert check_record(ObservationResource.from_fhir(raw)) == []

    def test_medication_reference_is_accepted(self):
        med = MedicationResource.from_fhir(
            {
                "resourceType": "MedicationRequest",
                "status": "active",
                "intent": "order",
                "medicationReference": {"reference": "Medication/m1"},
            }
        )
        assert check_record(med) == []

    async def test_bundle_counts_incomplete_records(self):
        client = fake_client(conditions=[{"resourceType": "Condition", "id": "c1"}])
        bundle = await build(client, ["Condition"])
        assert bundle.conditions[0].missing_required == ["code", "clinical_status"]
        assert bundle.sections["Condition"].incomplete_records == 1


# ---------------------------------------------------------------------------
# Required inputs
# ---------------------------------------------------------------------------
def missing(bundle):
    return {m.id: m.reason for m in bundle.completeness.missing_inputs}


class TestRequiredInputs:
    async def test_all_present_is_complete(self):
        client = fake_client(vitals=[vital("hr", "8867-4", 110), bp_panel("bp", 88, 50)])
        bundle = await build(client, ["Observation"], [SBP, HR])
        assert bundle.completeness.complete and not bundle.completeness.agent_must_abstain
        assert bundle.completeness.required_inputs_checked == 2

    @pytest.mark.parametrize(
        "record,reason",
        [
            (vital("hr", "8867-4", 110, hours_ago=6), "stale"),
            (vital("hr", "8867-4", 110, status="preliminary"), "not_final"),
            (vital("hr", "8867-4", None), "no_value"),
            (
                vital("hr", "8867-4", None, dataAbsentReason={"coding": [{"code": "unknown"}]}),
                "no_value",
            ),
        ],
    )
    async def test_unusable_value_named_with_reason(self, record, reason):
        bundle = await build(fake_client(vitals=[record]), ["Observation"], [HR])
        assert missing(bundle) == {"heart_rate": reason}
        assert bundle.completeness.agent_must_abstain is True

    async def test_not_found(self):
        bundle = await build(fake_client(), ["Observation"], [HGB])
        assert missing(bundle) == {"hemoglobin": "not_found"}

    async def test_older_usable_value_within_window_counts(self):
        client = fake_client(
            vitals=[vital("new", "8867-4", None), vital("old", "8867-4", 100, hours_ago=2)]
        )
        bundle = await build(client, ["Observation"], [HR])
        assert bundle.completeness.complete

    async def test_per_code_search_finds_value_beyond_category_page(self):
        client = fake_client(by_code=[vital("hgb", "718-7", 7.9, unit="g/dL")])
        bundle = await build(client, ["Observation"], [HGB])
        assert bundle.completeness.complete
        codes = [c.kwargs.get("loinc_code") for c in client.get_observations.call_args_list]
        assert "718-7" in codes

    async def test_per_code_search_rescues_failed_category(self):
        client = fake_client(labs=[vital("hgb", "718-7", 7.9, unit="g/dL")], fail=("laboratory",))
        bundle = await build(client, ["Observation"], [HGB])
        assert bundle.completeness.complete
        assert bundle.sections["Observation"].status == SectionStatus.PARTIAL

    async def test_failed_search_is_retrieval_failed_not_not_found(self):
        client = fake_client(fail=("laboratory", "code:718-7"))
        bundle = await build(client, ["Observation"], [HGB])
        assert missing(bundle) == {"hemoglobin": "retrieval_failed"}

    async def test_withheld_and_not_requested(self):
        bundle = await build(fake_client(), ["Condition"], [HR], withheld=["Observation"])
        assert missing(bundle) == {"heart_rate": "withheld_by_scope"}
        bundle = await build(fake_client(), ["Condition"], [HR])
        assert missing(bundle) == {"heart_rate": "not_requested"}

    async def test_section_input(self):
        ok = await build(fake_client(), ["Condition"], [CONDITIONS])
        assert ok.completeness.complete  # none_returned is an answer
        failed = await build(
            fake_client(conditions_error=RuntimeError()), ["Condition"], [CONDITIONS]
        )
        assert missing(failed) == {"problem_list": "retrieval_failed"}

    async def test_summary_tells_the_agent_to_abstain(self):
        packager = ClinicalContextPackager(fake_client())
        bundle = await build(fake_client(), ["Observation"], [HGB])
        summary = packager.summarize(bundle)
        assert summary.startswith("INCOMPLETE DATA")
        assert "hemoglobin (not_found)" in summary

    def test_assess_never_raises_on_bad_times(self):
        bundle = ClinicalContextBundle(patient_id="p")
        bundle.observations = [ObservationResource.from_fhir(vital("o", "8867-4", 80))]
        bundle.observations[0].effective_date_time = "not a date"
        bundle.sections = {"Observation": SectionInfo(status="retrieved", count=1)}
        result = assess_completeness(bundle, [HR], NOW)
        assert {m.reason for m in result.missing_inputs} == {"no_effective_time"}

    @pytest.mark.parametrize(
        "bad",
        [
            {"id": "x", "resource": "Observation"},
            {"id": "Has Space", "resource": "Condition"},
            {"id": "x", "resource": "Condition", "loinc": "718-7"},
            {"id": "x", "resource": "Observation", "loinc": "718-7", "note": "extra"},
        ],
    )
    def test_malformed_input_rejected(self, bad):
        with pytest.raises(ValueError):
            RequiredInput.model_validate(bad)


# ---------------------------------------------------------------------------
# Vendors: the same contract everywhere
# ---------------------------------------------------------------------------
VENDORS = ["Epic", "Oracle Health (Cerner)", "eClinicalWorks", "athenahealth"]


@pytest.mark.parametrize("vendor", VENDORS)
async def test_contract_is_vendor_neutral(vendor):
    """US Core shapes each vendor returns: BP panel, period times, medicationReference."""
    period_hgb = vital("hgb", "718-7", 8.0, unit="g/dL")
    del period_hgb["effectiveDateTime"]
    period_hgb["effectivePeriod"] = {"start": ago(3), "end": ago(2)}
    client = fake_client(
        vitals=[bp_panel("bp", 92, 55), vital("hr", "8867-4", 118)],
        labs=[period_hgb],
        medications=[
            {
                "resourceType": "MedicationRequest",
                "status": "active",
                "intent": "order",
                "medicationReference": {"reference": "Medication/m1", "display": "oxytocin"},
            }
        ],
        vendor=vendor,
    )
    bundle = await build(client, ["Observation", "MedicationRequest"], [SBP, HR, HGB])
    assert bundle.vendor == vendor
    assert bundle.completeness.complete
    assert bundle.sections["MedicationRequest"].incomplete_records == 0


# ---------------------------------------------------------------------------
# Server wiring
# ---------------------------------------------------------------------------
class Authorizer:
    def __init__(self, allowed, required=(), audit_id="audit-77"):
        self.allowed = set(allowed)
        self.required = list(required)
        self.recorded: list = []
        self.audit_id = audit_id

    def permits(self, agent_id, action):
        return action in self.allowed

    def authorize(self, agent_id, action):
        return MagicMock(allowed=action in self.allowed, reason="r", audit_event_id="a")

    def required_inputs(self, agent_id):
        return self.required

    def record_incomplete_inputs(self, agent_id, missing_ids):
        self.recorded.append((agent_id, missing_ids))
        return self.audit_id


def server_with(client, gate=None):
    with patch("ehr_mcp.server.FHIRClient", return_value=client) as fhir_cls:
        server = create_server(gate=gate)
    return server, fhir_cls


async def call(server, args):
    result = await server.request_handlers[types.CallToolRequest](
        types.CallToolRequest(
            method="tools/call",
            params=types.CallToolRequestParams(name="get_patient_context", arguments=args),
        )
    )
    return result.root.content[0].text


class TestServer:
    async def test_call_inputs_widen_request_and_report_gaps(self):
        client = fake_client()
        server, _ = server_with(client)
        text = await call(
            server,
            {
                "patient_id": "pt-001",
                "required_inputs": [
                    {"id": "hemoglobin", "resource": "Observation", "loinc": "718-7"}
                ],
            },
        )
        client.get_observations.assert_called()  # Observation added for the input
        completeness = json.loads(text)["completeness"]
        assert completeness["agent_must_abstain"] is True
        assert completeness["missing_inputs"][0]["reason"] == "not_found"

    async def test_invalid_inputs_never_reach_fhir(self):
        client = fake_client()
        server, _ = server_with(client)
        text = await call(
            server,
            {"patient_id": "pt-001", "required_inputs": [{"id": "x", "resource": "Observation"}]},
        )
        client.get_patient.assert_not_called()
        assert json.loads(text)["success"] is False

    async def test_registry_inputs_recorded_in_aksp(self):
        auth = Authorizer(
            {"fhir.read:Patient", "fhir.read:Observation"},
            required=[{"id": "heart_rate", "resource": "Observation", "loinc": "8867-4"}],
        )
        server, _ = server_with(fake_client(), ks.KillSwitchGate("agt-1", auth))
        text = await call(server, {"patient_id": "pt-001"})
        assert auth.recorded == [("agt-1", ["heart_rate"])]
        assert json.loads(text)["completeness"]["audit_event_id"] == "audit-77"
        assert "pt-001" not in str(auth.recorded)

    async def test_call_cannot_override_registry_input(self):
        auth = Authorizer(
            {"fhir.read:Patient", "fhir.read:Observation"},
            required=[
                {
                    "id": "heart_rate",
                    "resource": "Observation",
                    "loinc": "8867-4",
                    "max_age_hours": 1,
                }
            ],
        )
        client = fake_client(vitals=[vital("hr", "8867-4", 100, hours_ago=3)])
        server, _ = server_with(client, ks.KillSwitchGate("agt-1", auth))
        # Same id, laxer window: the registry's 1 hour still applies.
        await call(
            server,
            {
                "patient_id": "pt-001",
                "required_inputs": [
                    {"id": "heart_rate", "resource": "Observation", "loinc": "8867-4"}
                ],
            },
        )
        assert auth.recorded == [("agt-1", ["heart_rate"])]

    async def test_complete_call_records_nothing(self):
        auth = Authorizer(
            {"fhir.read:Patient", "fhir.read:Observation"},
            required=[{"id": "heart_rate", "resource": "Observation", "loinc": "8867-4"}],
        )
        server, _ = server_with(
            fake_client(vitals=[vital("hr", "8867-4", 100)]), ks.KillSwitchGate("agt-1", auth)
        )
        text = await call(server, {"patient_id": "pt-001"})
        assert auth.recorded == [] and json.loads(text)["completeness"]["complete"] is True

    async def test_scope_passed_to_fhir_client(self):
        auth = Authorizer({"fhir.read:Patient", "fhir.read:Observation"})
        _, fhir_cls = server_with(fake_client(), ks.KillSwitchGate("agt-1", auth))
        assert fhir_cls.call_args.kwargs["scope"] == ("system/Patient.read system/Observation.read")

    def test_no_gate_no_derived_scope(self):
        _, fhir_cls = server_with(fake_client())
        assert fhir_cls.call_args.kwargs["scope"] is None


# ---------------------------------------------------------------------------
# Per-agent SMART scopes
# ---------------------------------------------------------------------------
def permits(*types_):
    return lambda action: action in {f"fhir.read:{t}" for t in types_}


class TestSmartScopes:
    def test_derived_v1_and_v2(self):
        p = permits("Patient", "Observation")
        assert smart_scopes.resolve_scope(p, env_scope="", style="v1") == (
            "system/Patient.read system/Observation.read"
        )
        assert smart_scopes.resolve_scope(p, env_scope="", style="v2") == (
            "system/Patient.rs system/Observation.rs"
        )

    def test_narrower_env_scope_kept(self):
        p = permits("Patient", "Observation")
        assert smart_scopes.resolve_scope(p, env_scope="system/Patient.read") == (
            "system/Patient.read"
        )

    @pytest.mark.parametrize(
        "env",
        [
            "system/Patient.read system/MedicationRequest.read",  # not permitted
            "system/*.read",  # wildcard
            "system/Patient.write",  # write
            "system/Patient.cruds",  # v2 write
            "patient/Patient.read",  # not a backend scope
        ],
    )
    def test_wider_env_scope_refused(self, env):
        with pytest.raises(smart_scopes.ScopeConfigError):
            smart_scopes.resolve_scope(permits("Patient", "Observation"), env_scope=env)

    def test_agent_with_no_reads_refused(self):
        with pytest.raises(smart_scopes.ScopeConfigError):
            smart_scopes.resolve_scope(permits(), env_scope="")

    def test_gate_turns_scope_errors_into_startup_failure(self, monkeypatch):
        monkeypatch.setenv("SMART_SCOPE", "system/*.read")
        gate = ks.KillSwitchGate("agt-1", Authorizer({"fhir.read:Patient"}))
        with pytest.raises(ks.KillSwitchConfigError):
            gate.smart_scope()

    def test_no_enforcement_leaves_scope_to_config(self):
        assert smart_scopes.resolve_scope(None) is None


# ---------------------------------------------------------------------------
# End to end with real AKSP (skipped if AKSP isn't installed)
# ---------------------------------------------------------------------------
REGISTRY = """
registered_agents:
  - agent_id: agt-pph
    status: ACTIVE
    permissions:
      allowed_actions: ["fhir.read:Patient", "fhir.read:Observation"]
    required_inputs:
      - {id: systolic_bp, resource: Observation, loinc: "8480-6", max_age_hours: 4}
      - {id: hemoglobin, resource: Observation, loinc: "718-7", max_age_hours: 24}
"""


async def test_end_to_end_with_aksp(tmp_path):
    scope_guard = pytest.importorskip("integrations.scope_guard")
    from integrations import audit_log, halt

    halts: list = []

    class Recorder:
        name = "recording"

        def execute(self, request):
            halts.append(request)

    audit_path = tmp_path / "audit.jsonl"
    audit_log.set_audit_log(audit_log.AuditLog(audit_path))
    halt.set_halt_engine(
        halt.HaltEngine(Recorder(), dispatcher=lambda **kw: {}, sleep=lambda s: None)
    )
    try:
        registry = tmp_path / "registry.yaml"
        registry.write_text(REGISTRY)
        gate = ks.KillSwitchGate("agt-pph", scope_guard.ScopeGuard.from_file(registry))
        client = fake_client(vitals=[bp_panel("bp", 86, 50)])  # no hemoglobin on file
        server, fhir_cls = server_with(client, gate)
        text = await call(server, {"patient_id": "pt-001"})

        assert fhir_cls.call_args.kwargs["scope"] == "system/Patient.read system/Observation.read"
        assert json.loads(text)["completeness"]["agent_must_abstain"] is True
        records = audit_path.read_text()
        assert "INPUT_INCOMPLETE" in records and "hemoglobin" in records
        assert "systolic_bp" not in records  # met inputs are not reported as missing
        assert "pt-001" not in records
        assert halts == []  # missing data is not a halt
    finally:
        halt.set_halt_engine(None)
        audit_log.set_audit_log(None)
