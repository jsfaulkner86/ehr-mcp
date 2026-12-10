"""
Tests for typed vitals and labs in the context bundle, and multi-vendor detection.

Verifies:
- get_patient_context can include Observation (typed, vital signs + labs, newest first)
- Observation searches use the US Core patient+category search
- One failing category does not lose the other
- No patient_id reaches the logs during context assembly
- Vendor detection covers Epic, Oracle Health, eClinicalWorks, athenahealth, Meditech
- The AKSP gate applies minimum necessary to requested observations
"""

import logging
from dataclasses import dataclass, field
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from mcp import types

from ehr_mcp import killswitch as ks
from ehr_mcp.context_packager import ClinicalContextPackager, parse_context_resources
from ehr_mcp.fhir_client import FHIRClient, identify_vendor
from ehr_mcp.schemas import ClinicalContextBundle, FHIRResourceType, PatientContextRequest
from ehr_mcp.server import create_server


def obs(oid: str, when: str, loinc: str, value: float, unit: str, category: str) -> dict:
    return {
        "resourceType": "Observation",
        "id": oid,
        "status": "final",
        "category": [
            {
                "coding": [
                    {
                        "system": "http://terminology.hl7.org/CodeSystem/observation-category",
                        "code": category,
                    }
                ]
            }
        ],
        "code": {"coding": [{"system": "http://loinc.org", "code": loinc}]},
        "valueQuantity": {"value": value, "unit": unit},
        "effectiveDateTime": when,
    }


VITALS = [
    obs("hr-1", "2026-12-10T08:00:00Z", "8867-4", 118, "/min", "vital-signs"),
    obs("sbp-1", "2026-12-10T09:00:00Z", "8480-6", 88, "mm[Hg]", "vital-signs"),
]
LABS = [obs("hgb-1", "2026-12-10T08:30:00Z", "718-7", 8.1, "g/dL", "laboratory")]


def fake_client(vitals=VITALS, labs=LABS, fail=None):
    client = AsyncMock()
    client.detect_vendor = AsyncMock(return_value="Epic")
    client.get_patient = AsyncMock(return_value={"resourceType": "Patient", "id": "pt-001"})

    async def get_observations(patient_id, count=20, category=None, loinc_code=None, **_):
        part = category or f"code:{loinc_code}"
        if part == fail or fail == "all":
            raise RuntimeError("HTTP 400")
        if loinc_code:
            return [o for o in vitals + labs if o["code"]["coding"][0]["code"] == loinc_code]
        return {"vital-signs": vitals, "laboratory": labs}.get(category, [])

    client.get_observations = AsyncMock(side_effect=get_observations)
    return client


OBS_REQUEST = PatientContextRequest(
    patient_id="pt-001", include_resources=parse_context_resources(["Observation"])
)


class TestTypedObservationsInContext:
    async def test_vitals_and_labs_typed_and_newest_first(self):
        packager = ClinicalContextPackager(fake_client())
        bundle = await packager.build_context(
            PatientContextRequest(
                patient_id="pt-001",
                include_resources=parse_context_resources(["Observation"]),
            )
        )
        assert [o.id for o in bundle.observations] == ["sbp-1", "hgb-1", "hr-1"]
        assert {o.loinc_code for o in bundle.observations} == {"8867-4", "8480-6", "718-7"}
        assert bundle.patient is not None  # Patient always included

    async def test_uses_us_core_category_searches(self):
        client = fake_client()
        await ClinicalContextPackager(client).build_context(OBS_REQUEST)
        categories = [c.kwargs["category"] for c in client.get_observations.call_args_list]
        assert categories == ["vital-signs", "laboratory"]

    async def test_one_failing_category_keeps_the_other(self):
        packager = ClinicalContextPackager(fake_client(fail="laboratory"))
        bundle = await packager.build_context(OBS_REQUEST)
        assert {o.id for o in bundle.observations} == {"hr-1", "sbp-1"}
        section = bundle.sections["Observation"]
        assert section.status == "partial" and section.failed_parts == ["laboratory"]

    async def test_no_patient_id_in_logs(self, caplog):
        packager = ClinicalContextPackager(fake_client(fail="laboratory"))
        with caplog.at_level(logging.DEBUG):
            await packager.build_context(
                PatientContextRequest(
                    patient_id="pt-SECRET-123",
                    include_resources=parse_context_resources(["Observation"]),
                )
            )
        assert "pt-SECRET-123" not in caplog.text

    def test_unsupported_resource_rejected(self):
        with pytest.raises(ValueError, match="Procedure"):
            parse_context_resources(["Observation", "Procedure"])

    async def test_get_observations_sends_category(self):
        client = FHIRClient.__new__(FHIRClient)
        client.search_resources = AsyncMock(return_value=[])
        await FHIRClient.get_observations(client, "pt-001", 10, category="laboratory")
        params = client.search_resources.call_args.args[0]
        assert params.additional_params == {"category": "laboratory"}
        assert params.resource_type == FHIRResourceType.OBSERVATION


# ---------------------------------------------------------------------------
# Server tool surface
# ---------------------------------------------------------------------------
def server_with(packager=None, client=None, gate=None):
    client = client or fake_client()
    packager = packager or MagicMock()
    if not isinstance(packager, ClinicalContextPackager):
        packager.build_context = AsyncMock(return_value=ClinicalContextBundle(patient_id="pt-001"))
        packager.summarize = MagicMock(return_value="summary")
    with (
        patch("ehr_mcp.server.FHIRClient", return_value=client),
        patch("ehr_mcp.server.ClinicalContextPackager", return_value=packager),
    ):
        return create_server(gate=gate), client, packager


async def call(server, name, args):
    result = await server.request_handlers[types.CallToolRequest](
        types.CallToolRequest(
            method="tools/call", params=types.CallToolRequestParams(name=name, arguments=args)
        )
    )
    return result.root.content[0].text


class TestServerTools:
    async def test_patient_context_accepts_include_resources(self):
        server, _, packager = server_with()
        await call(
            server,
            "get_patient_context",
            {"patient_id": "pt-001", "include_resources": ["Observation", "Condition"]},
        )
        request = packager.build_context.call_args.args[0]
        assert [r.value for r in request.include_resources] == [
            "Patient",
            "Observation",
            "Condition",
        ]

    async def test_invalid_include_resources_never_reaches_fhir(self):
        server, _, packager = server_with()
        text = await call(
            server, "get_patient_context", {"patient_id": "pt-001", "include_resources": ["Claim"]}
        )
        packager.build_context.assert_not_called()
        # Rejected by the MCP schema enum, before the server or the EHR sees it.
        assert "Claim" in text and ("not one of" in text or "Unsupported" in text)

    async def test_default_context_unchanged(self):
        server, _, packager = server_with()
        await call(server, "get_patient_context", {"patient_id": "pt-001"})
        request = packager.build_context.call_args.args[0]
        assert request.include_resources == PatientContextRequest(patient_id="x").include_resources

    async def test_get_observations_passes_category(self):
        server, client, _ = server_with()
        await call(server, "get_observations", {"patient_id": "pt-001", "category": "vital-signs"})
        assert client.get_observations.call_args.kwargs["category"] == "vital-signs"


@dataclass
class Decision:
    allowed: bool
    reason: str = "allowed"
    audit_event_id: str = "a-1"


@dataclass
class Authorizer:
    allowed: set[str] = field(default_factory=set)

    def permits(self, agent_id, action):
        return action in self.allowed

    def authorize(self, agent_id, action):
        return Decision(action in self.allowed, "allowed" if action in self.allowed else "denied")


class TestGateWithObservations:
    async def test_pph_agent_gets_vitals_and_labs_when_permitted(self):
        auth = Authorizer({"fhir.read:Patient", "fhir.read:Observation"})
        server, _, packager = server_with(gate=ks.KillSwitchGate("agt-pph", auth))
        text = await call(
            server,
            "get_patient_context",
            {"patient_id": "pt-001", "include_resources": ["Observation"]},
        )
        request = packager.build_context.call_args.args[0]
        assert [r.value for r in request.include_resources] == ["Patient", "Observation"]
        assert packager.build_context.call_args.kwargs["withheld_by_scope"] == []
        assert "'success': False" not in text

    async def test_observations_withheld_without_permission(self):
        auth = Authorizer({"fhir.read:Patient"})
        server, _, packager = server_with(gate=ks.KillSwitchGate("agt-x", auth))
        text = await call(
            server,
            "get_patient_context",
            {"patient_id": "pt-001", "include_resources": ["Observation"]},
        )
        request = packager.build_context.call_args.args[0]
        assert [r.value for r in request.include_resources] == ["Patient"]
        assert packager.build_context.call_args.kwargs["withheld_by_scope"] == ["Observation"]
        assert "'success': False" not in text


class TestVendorDetection:
    @pytest.mark.parametrize(
        "publisher,software,url,expected",
        [
            ("Epic Systems Corporation", "", "", "Epic"),
            ("Cerner", "", "", "Oracle Health (Cerner)"),
            ("Oracle Health", "", "", "Oracle Health (Cerner)"),
            ("eClinicalWorks LLC", "", "", "eClinicalWorks"),
            ("athenahealth, Inc.", "", "", "athenahealth"),
            ("", "athenaNet", "", "athenahealth"),
            ("MEDITECH", "", "", "Meditech"),
            ("", "HAPI FHIR Server", "", "HAPI FHIR"),
            ("", "", "https://fhir4.eclinicalworks.com/fhir/r4/ABC", "eClinicalWorks"),
            ("", "", "https://api.platform.athenahealth.com/fhir/r4", "athenahealth"),
            ("", "", "https://fhir-ehr.cerner.com/r4/tenant", "Oracle Health (Cerner)"),
            ("Some Vendor", "", "https://fhir.example.org/r4", "Unknown FHIR R4 Server"),
        ],
    )
    def test_identify_vendor(self, publisher, software, url, expected):
        assert identify_vendor(publisher, software, url) == expected


async def test_detect_vendor_non_200_is_unknown_not_none():
    from ehr_mcp.fhir_client import FHIRClient

    client = FHIRClient.__new__(FHIRClient)
    client.fhir_base_url, client._vendor = "https://fhir.example.org", None
    http = AsyncMock()
    http.__aenter__.return_value.get = AsyncMock(return_value=MagicMock(status_code=503))
    with patch("ehr_mcp.fhir_client.httpx.AsyncClient", return_value=http):
        assert await client.detect_vendor() == "Unknown"
