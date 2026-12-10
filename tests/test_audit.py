"""
Tests for ehr_mcp/audit.py and the audit record every tool call leaves:
one record per call whatever the outcome, no raw patient ID, a keyed patient
reference, owner-only file, and results withheld when a required record fails.
"""

import json
import os
import stat
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from mcp import types

from ehr_mcp import audit as audit_mod
from ehr_mcp import killswitch as ks
from ehr_mcp.audit import AuditLog, audit_from_env, patient_ref
from ehr_mcp.schemas import ClinicalContextBundle, MissingInput
from ehr_mcp.server import create_server

KEY = b"k" * 32


class Capture(AuditLog):
    """AuditLog that keeps its records for inspection."""

    def __init__(self, **kwargs):
        super().__init__(hmac_key=KEY, agent_id="agt-1", server_version="0.3.0", **kwargs)
        self.events: list[dict] = []

    def record(self, tool, context, patient_id, started):
        self.events.append(self._event(tool, context, patient_id, started))
        return super().record(tool, context, patient_id, started)


@pytest.fixture
def fhir():
    client = AsyncMock()
    client.get_patient = AsyncMock(return_value={"resourceType": "Patient", "id": "pt-SECRET"})
    client.get_conditions = AsyncMock(return_value=[{"id": "c1"}, {"id": "c2"}])
    return client


@pytest.fixture
def packager():
    p = AsyncMock()
    p.build_context = AsyncMock(return_value=ClinicalContextBundle(patient_id="pt-SECRET"))
    p.summarize = MagicMock(return_value="summary")
    return p


async def call(audit, fhir, packager, name, arguments, gate=None):
    with patch("ehr_mcp.server.FHIRClient", return_value=fhir), \
         patch("ehr_mcp.server.ClinicalContextPackager", return_value=packager):
        server = create_server(gate=gate, audit=audit)
        result = await server.request_handlers[types.CallToolRequest](
            types.CallToolRequest(
                method="tools/call",
                params=types.CallToolRequestParams(name=name, arguments=arguments),
            )
        )
    return result.root.content[0].text


class TestRecords:

    async def test_success(self, fhir, packager):
        audit = Capture()
        await call(audit, fhir, packager, "get_conditions", {"patient_id": "pt-SECRET"})
        (event,) = audit.events
        assert event["outcome"] == "success"
        assert event["tool"] == "get_conditions"
        assert event["resource_types"] == ["Condition"]
        assert event["record_count"] == 2
        assert event["agent_id"] == "agt-1"
        assert event["patient_ref"] == patient_ref("pt-SECRET", KEY)
        assert event["duration_ms"] >= 0 and event["event_id"] and event["time"]

    async def test_no_raw_patient_id_anywhere(self, fhir, packager, caplog):
        audit = Capture()
        fhir.get_conditions = AsyncMock(side_effect=RuntimeError("pt-SECRET Jane Doe"))
        await call(audit, fhir, packager, "get_conditions", {"patient_id": "pt-SECRET"})
        assert "pt-SECRET" not in json.dumps(audit.events)
        assert "pt-SECRET" not in caplog.text and "Jane Doe" not in caplog.text

    async def test_error(self, fhir, packager):
        audit = Capture()
        request = httpx.Request("GET", "https://fhir.example.org/Condition?patient=pt-SECRET")
        fhir.get_conditions = AsyncMock(side_effect=httpx.HTTPStatusError(
            "x", request=request, response=httpx.Response(503, request=request)
        ))
        await call(audit, fhir, packager, "get_conditions", {"patient_id": "pt-SECRET"})
        (event,) = audit.events
        assert event["outcome"] == "error"
        assert event["error"] == "FHIR server returned HTTP 503 Service Unavailable"

    async def test_invalid(self, fhir, packager):
        audit = Capture()
        await call(audit, fhir, packager, "search_fhir", {
            "resource_type": "Condition", "patient_id": "pt-SECRET",
            "additional_params": {"_include": "Condition:patient"},
        })
        (event,) = audit.events
        assert event["outcome"] == "invalid" and event["resource_types"] == ["Condition"]

    async def test_unknown_tool_name_sanitised(self, fhir, packager):
        audit = Capture()
        await call(audit, fhir, packager, "Drop Table; --", {})
        (event,) = audit.events
        assert event["tool"] == "invalid" and event["outcome"] == "invalid"

    async def test_denied_links_aksp_audit(self, fhir, packager):
        decision = MagicMock(allowed=False, reason="not_in_allowed_actions", audit_event_id="aksp-9")
        authorizer = MagicMock(authorize=MagicMock(return_value=decision))
        audit = Capture()
        await call(audit, fhir, packager, "get_patient", {"patient_id": "pt-SECRET"},
                   gate=ks.KillSwitchGate("agt-1", authorizer))
        (event,) = audit.events
        assert event["outcome"] == "denied" and event["aksp_audit_id"] == "aksp-9"
        fhir.get_patient.assert_not_called()

    async def test_context_sections_and_incomplete(self, fhir, packager):
        bundle = ClinicalContextBundle(patient_id="pt-SECRET")
        bundle.completeness.complete = False
        bundle.completeness.agent_must_abstain = True
        bundle.completeness.missing_inputs = [
            MissingInput(id="hemoglobin", resource="Observation", reason="not_found")
        ]
        packager.build_context = AsyncMock(return_value=bundle)
        audit = Capture()
        await call(audit, fhir, packager, "get_patient_context", {"patient_id": "pt-SECRET"})
        (event,) = audit.events
        assert event["outcome"] == "incomplete"
        assert event["resource_types"] == [
            "Patient", "Condition", "MedicationRequest", "AllergyIntolerance"
        ]
        assert "sections" in event

    async def test_no_key_no_reference(self, fhir, packager):
        audit = AuditLog()
        events = []
        audit.record = lambda *a: events.append(audit._event(*a)) or True  # type: ignore[method-assign]
        await call(audit, fhir, packager, "get_patient", {"patient_id": "pt-SECRET"})
        assert events[0]["patient_ref"] is None


class TestFileSink:

    async def test_appends_owner_only_json_lines(self, tmp_path, fhir, packager):
        path = tmp_path / "audit.jsonl"
        audit = AuditLog(hmac_key=KEY, path=str(path))
        await call(audit, fhir, packager, "get_patient", {"patient_id": "pt-SECRET"})
        await call(audit, fhir, packager, "get_conditions", {"patient_id": "pt-SECRET"})
        lines = path.read_text().splitlines()
        assert [json.loads(line)["tool"] for line in lines] == ["get_patient", "get_conditions"]
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        assert "pt-SECRET" not in path.read_text()

    async def test_required_withholds_result_when_unwritable(self, tmp_path, fhir, packager):
        audit = AuditLog(hmac_key=KEY, path=str(tmp_path / "missing-dir" / "a.jsonl"), required=True)
        text = await call(audit, fhir, packager, "get_patient", {"patient_id": "pt-SECRET"})
        body = json.loads(text)
        assert body["success"] is False and "result withheld" in body["error"]
        assert "pt-SECRET" not in text

    async def test_not_required_returns_result(self, tmp_path, fhir, packager):
        audit = AuditLog(hmac_key=KEY, path=str(tmp_path / "missing-dir" / "a.jsonl"))
        text = await call(audit, fhir, packager, "get_patient", {"patient_id": "pt-SECRET"})
        assert json.loads(text)["id"] == "pt-SECRET"


class TestConfiguration:

    def test_short_key_refused(self, monkeypatch):
        monkeypatch.setenv(audit_mod.HMAC_KEY_ENV, "short")
        with pytest.raises(ValueError, match="32 bytes"):
            audit_from_env()

    def test_required_needs_path(self, monkeypatch):
        monkeypatch.setenv(audit_mod.HMAC_KEY_ENV, "k" * 32)
        monkeypatch.setenv(audit_mod.REQUIRED_ENV, "true")
        monkeypatch.delenv(audit_mod.LOG_PATH_ENV, raising=False)
        with pytest.raises(ValueError, match=audit_mod.LOG_PATH_ENV):
            audit_from_env()

    def test_agent_id_from_env(self, monkeypatch):
        monkeypatch.delenv(audit_mod.HMAC_KEY_ENV, raising=False)
        monkeypatch.setenv("AKSP_AGENT_ID", "agt-7")
        assert audit_from_env().agent_id == "agt-7"


class TestPatientRef:

    def test_stable_and_keyed(self):
        assert patient_ref("pt-1", KEY) == patient_ref("pt-1", KEY)
        assert patient_ref("pt-1", KEY) != patient_ref("pt-2", KEY)
        assert patient_ref("pt-1", KEY) != patient_ref("pt-1", b"x" * 32)
        assert patient_ref("pt-1", KEY).startswith("hmac-sha256:")

    def test_cli(self, monkeypatch, capsys):
        monkeypatch.setenv(audit_mod.HMAC_KEY_ENV, KEY.decode())
        assert audit_mod.main(["audit", "ref", "pt-1"]) == 0
        assert capsys.readouterr().out.strip() == patient_ref("pt-1", KEY)


class TestServerStarts:
    """The real process, over stdio, as Claude Desktop and agent frameworks launch it."""

    @pytest.mark.parametrize("args", [["-m", "ehr_mcp.server"], ["main.py"]])
    async def test_initialize_and_list_tools(self, args, tmp_path):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        params = StdioServerParameters(
            command=sys.executable,
            args=args,
            cwd=root,
            env={
                "PATH": os.environ.get("PATH", ""),
                "FHIR_BASE_URL": "https://fhir.invalid/r4",
                "SMART_TOKEN_URL": "",
                "SMART_PRIVATE_KEY_PATH": str(tmp_path / "none.pem"),
                "EHR_MCP_LOG_LEVEL": "ERROR",
            },
        )
        with open(os.devnull, "w") as devnull:
            async with stdio_client(params, errlog=devnull) as (read, write):
                async with ClientSession(read, write) as session:
                    init = await session.initialize()
                    tools = await session.list_tools()
                    result = await session.call_tool("get_patient", {"patient_id": "pt-1"})
        assert init.serverInfo.name == "ehr-mcp"
        assert len(tools.tools) == 9
        assert json.loads(result.content[0].text)["error"] == (
            "EHR-MCP is not configured: SMART_TOKEN_URL is not set"
        )
