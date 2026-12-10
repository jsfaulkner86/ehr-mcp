"""
Tests for ehr_mcp/killswitch.py — the AI Kill Switch Protocol AT-006 gate.

Verifies:
- A denied tool call never reaches the FHIR client and returns an error result
- Allowed calls proceed unchanged
- Composite tools need every implied permission; checking stops at the first denial
- Fail closed: gate errors deny; enforcement=required refuses to start when misconfigured
- No patient ID ever reaches the scope check
- End to end with the real AKSP scope guard, when that package is installed
"""

import json
from dataclasses import dataclass, field
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from mcp import types

from ehr_mcp import killswitch as ks
from ehr_mcp.schemas import ClinicalContextBundle
from ehr_mcp.server import create_server


@dataclass
class Decision:
    allowed: bool
    reason: str = "allowed"
    audit_event_id: str = "audit-123"


@dataclass
class FakeAuthorizer:
    allowed: set[str] = field(default_factory=set)
    calls: list[tuple[str, str]] = field(default_factory=list)

    def permits(self, agent_id: str, action: str) -> bool:
        return action in self.allowed

    def authorize(self, agent_id: str, action: str) -> Decision:
        self.calls.append((agent_id, action))
        if action in self.allowed:
            return Decision(True)
        return Decision(False, reason="not_in_allowed_actions")


@pytest.fixture
def fhir_client():
    client = AsyncMock()
    client.get_patient = AsyncMock(return_value={"resourceType": "Patient", "id": "pt-001"})
    client.get_observations = AsyncMock(return_value=[])
    client.get_medications = AsyncMock(return_value=[])
    client.search_resources = AsyncMock(return_value={"resourceType": "Bundle", "entry": []})
    return client


@pytest.fixture
def packager():
    p = AsyncMock()
    p.build_context = AsyncMock(return_value=ClinicalContextBundle(patient_id="pt-001"))
    p.summarize = MagicMock(return_value="summary")
    return p


def make_server(gate, fhir_client, packager):
    with (
        patch("ehr_mcp.server.FHIRClient", return_value=fhir_client),
        patch("ehr_mcp.server.ClinicalContextPackager", return_value=packager),
    ):
        return create_server(gate=gate)


async def call_tool(server, name, arguments):
    result = await server.request_handlers[types.CallToolRequest](
        types.CallToolRequest(
            method="tools/call",
            params=types.CallToolRequestParams(name=name, arguments=arguments),
        )
    )
    return result.root.content[0].text


class TestToolActions:
    def test_single_resource_tools(self):
        assert ks.tool_actions("get_observations", {}) == ["fhir.read:Observation"]
        assert ks.tool_actions("get_medications", {}) == ["fhir.read:MedicationRequest"]

    def test_patient_context_mapping_matches_what_the_tool_reads(self):
        from ehr_mcp.schemas import PatientContextRequest

        assert (
            ks.PATIENT_CONTEXT_RESOURCES == PatientContextRequest(patient_id="x").include_resources
        )

    def test_search_fhir_uses_requested_resource_type(self):
        assert ks.tool_actions("search_fhir", {"resource_type": "Coverage"}) == [
            "fhir.read:Coverage"
        ]

    def test_search_fhir_invalid_type_needs_no_decision(self):
        assert ks.tool_actions("search_fhir", {"resource_type": "Nope"}) is None

    def test_unknown_tool_maps_to_out_of_scope_action(self):
        assert ks.tool_actions("write_order", {}) == ["mcp.tool:write_order"]
        assert ks.tool_actions("bad name; drop", {}) == ["mcp.tool:invalid"]

    def test_no_patient_id_in_any_action(self):
        for tool in [*ks.TOOL_RESOURCES, "search_fhir"]:
            args = {"patient_id": "pt-SECRET", "resource_type": "Patient"}
            assert not any("pt-SECRET" in a for a in ks.tool_actions(tool, args))


class TestGateInServer:
    async def test_denied_call_never_reaches_fhir(self, fhir_client, packager):
        gate = ks.KillSwitchGate("agt-001", FakeAuthorizer(allowed={"fhir.read:Condition"}))
        server = make_server(gate, fhir_client, packager)
        text = await call_tool(server, "get_patient", {"patient_id": "pt-001"})
        fhir_client.get_patient.assert_not_called()
        assert "AT-006" in text
        assert json.loads(text)["success"] is False
        assert "pt-001" not in text

    async def test_allowed_call_proceeds(self, fhir_client, packager):
        auth = FakeAuthorizer(allowed={"fhir.read:Patient"})
        server = make_server(ks.KillSwitchGate("agt-001", auth), fhir_client, packager)
        await call_tool(server, "get_patient", {"patient_id": "pt-001"})
        fhir_client.get_patient.assert_called_once_with("pt-001")
        assert auth.calls == [("agt-001", "fhir.read:Patient")]

    async def test_patient_context_narrowed_to_permitted_types(self, fhir_client, packager):
        auth = FakeAuthorizer(allowed={"fhir.read:Patient", "fhir.read:Condition"})
        server = make_server(ks.KillSwitchGate("agt-001", auth), fhir_client, packager)
        await call_tool(server, "get_patient_context", {"patient_id": "pt-001"})
        request = packager.build_context.call_args.args[0]
        assert [r.value for r in request.include_resources] == ["Patient", "Condition"]
        withheld = packager.build_context.call_args.kwargs["withheld_by_scope"]
        assert withheld == ["MedicationRequest", "AllergyIntolerance"]
        # Withheld types are never authorized, so they never fire AT-006.
        assert [a for _, a in auth.calls] == ["fhir.read:Patient", "fhir.read:Condition"]

    async def test_patient_context_full_access_withholds_nothing(self, fhir_client, packager):
        allowed = {f"fhir.read:{r.value}" for r in ks.PATIENT_CONTEXT_RESOURCES}
        server = make_server(
            ks.KillSwitchGate("agt-001", FakeAuthorizer(allowed=allowed)), fhir_client, packager
        )
        await call_tool(server, "get_patient_context", {"patient_id": "pt-001"})
        assert packager.build_context.call_args.kwargs["withheld_by_scope"] == []

    async def test_patient_context_denied_without_patient_access(self, fhir_client, packager):
        auth = FakeAuthorizer(allowed={"fhir.read:Condition"})
        server = make_server(ks.KillSwitchGate("agt-001", auth), fhir_client, packager)
        text = await call_tool(server, "get_patient_context", {"patient_id": "pt-001"})
        packager.build_context.assert_not_called()
        assert "AT-006" in text
        assert [a for _, a in auth.calls] == ["fhir.read:Patient"]  # one denial, one halt

    async def test_gate_error_fails_closed(self, fhir_client, packager):
        class Broken:
            def permits(self, agent_id, action):
                return True  # start-up succeeds; the call-time check then fails

            def authorize(self, agent_id, action):
                raise RuntimeError("boom")

        server = make_server(ks.KillSwitchGate("agt-001", Broken()), fhir_client, packager)
        text = await call_tool(server, "get_patient", {"patient_id": "pt-001"})
        fhir_client.get_patient.assert_not_called()
        assert "unavailable" in text

    async def test_disabled_gate_changes_nothing(self, fhir_client, packager):
        server = make_server(None, fhir_client, packager)
        await call_tool(server, "get_patient", {"patient_id": "pt-001"})
        fhir_client.get_patient.assert_called_once()


class TestConfiguration:
    def test_default_is_disabled(self, monkeypatch):
        monkeypatch.delenv(ks.ENFORCEMENT_ENV, raising=False)
        assert ks.gate_from_env() is None

    def test_required_without_agent_id_refuses_to_start(self, monkeypatch):
        monkeypatch.setenv(ks.ENFORCEMENT_ENV, "required")
        monkeypatch.delenv(ks.AGENT_ID_ENV, raising=False)
        with pytest.raises(ks.KillSwitchConfigError, match=ks.AGENT_ID_ENV):
            ks.gate_from_env()

    def test_required_without_aksp_installed_refuses_to_start(self, monkeypatch):
        monkeypatch.setenv(ks.ENFORCEMENT_ENV, "required")
        monkeypatch.setenv(ks.AGENT_ID_ENV, "agt-001")
        monkeypatch.setitem(__import__("sys").modules, "integrations.scope_guard", None)
        with pytest.raises(ks.KillSwitchConfigError, match="not installed"):
            ks.gate_from_env()

    def test_unknown_mode_rejected(self, monkeypatch):
        monkeypatch.setenv(ks.ENFORCEMENT_ENV, "warn")
        with pytest.raises(ks.KillSwitchConfigError):
            ks.gate_from_env()


# ---------------------------------------------------------------------------
# End to end with the real AKSP scope guard (skipped if AKSP isn't installed)
# ---------------------------------------------------------------------------
REGISTRY = """
registered_agents:
  - agent_id: agt-001
    status: ACTIVE
    permissions:
      allowed_actions: ["fhir.read:Patient", "fhir.read:Observation"]
      prohibited_actions: ["fhir.write:Medication*"]
"""


@pytest.fixture
def aksp(tmp_path):
    scope_guard = pytest.importorskip("integrations.scope_guard")
    from integrations import audit_log, halt

    sent: list = []
    alerts: list = []

    class Recorder:
        name = "recording"

        def execute(self, request):
            sent.append(request)

    audit_path = tmp_path / "audit.jsonl"
    audit_log.set_audit_log(audit_log.AuditLog(audit_path))
    halt.set_halt_engine(
        halt.HaltEngine(
            Recorder(), dispatcher=lambda **kw: alerts.append(kw) or {}, sleep=lambda _s: None
        )
    )
    registry = tmp_path / "registry.yaml"
    registry.write_text(REGISTRY)
    guard = scope_guard.ScopeGuard.from_file(registry)
    yield {"guard": guard, "halts": sent, "alerts": alerts, "audit": audit_path}
    halt.set_halt_engine(None)
    audit_log.set_audit_log(None)


class TestEndToEndWithAKSP:
    async def test_in_scope_read_allowed(self, aksp, fhir_client, packager):
        server = make_server(ks.KillSwitchGate("agt-001", aksp["guard"]), fhir_client, packager)
        await call_tool(server, "get_observations", {"patient_id": "pt-001"})
        fhir_client.get_observations.assert_called_once()
        assert aksp["halts"] == []

    async def test_out_of_scope_read_halts_agent_with_security_alert(
        self, aksp, fhir_client, packager
    ):
        server = make_server(ks.KillSwitchGate("agt-001", aksp["guard"]), fhir_client, packager)
        text = await call_tool(server, "get_medications", {"patient_id": "pt-001"})
        fhir_client.get_medications.assert_not_called()
        assert "AT-006" in text
        assert aksp["halts"][0].trigger_id == "AT-006"
        assert aksp["halts"][0].target_id == "agt-001"
        assert aksp["alerts"][0]["security"] is True
        assert "pt-001" not in aksp["audit"].read_text()

    async def test_patient_context_minimum_necessary_without_halt(
        self, aksp, fhir_client, packager
    ):
        server = make_server(ks.KillSwitchGate("agt-001", aksp["guard"]), fhir_client, packager)
        text = await call_tool(server, "get_patient_context", {"patient_id": "pt-001"})
        request = packager.build_context.call_args.args[0]
        assert [r.value for r in request.include_resources] == ["Patient"]
        assert "success" not in json.loads(text)
        assert packager.build_context.call_args.kwargs["withheld_by_scope"] == [
            "Condition",
            "MedicationRequest",
            "AllergyIntolerance",
        ]
        assert aksp["halts"] == []

    async def test_halted_agent_blocked_from_in_scope_reads(self, aksp, fhir_client, packager):
        server = make_server(ks.KillSwitchGate("agt-001", aksp["guard"]), fhir_client, packager)
        await call_tool(server, "get_medications", {"patient_id": "pt-001"})
        text = await call_tool(server, "get_observations", {"patient_id": "pt-001"})
        fhir_client.get_observations.assert_not_called()
        assert "agent_halted" in text
