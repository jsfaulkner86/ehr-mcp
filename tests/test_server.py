"""
Tests for ehr_mcp/server.py — MCP tool routing and error handling.

Verifies:
- All 9 tools are registered in list_tools()
- Tool routing dispatches to correct FHIRClient / Packager methods
- Error path returns MCPToolResult(success=False) — never raises to agent
- Unknown tool name returns graceful error string
"""

import json

import httpx
import pytest
from mcp import types
from unittest.mock import AsyncMock, MagicMock, patch

from ehr_mcp.server import create_server
from ehr_mcp.schemas import ClinicalContextBundle


EXPECTED_TOOLS = {
    "get_patient_context",
    "get_patient",
    "get_conditions",
    "get_medications",
    "get_observations",
    "get_allergies",
    "get_encounters",
    "get_diagnostic_reports",
    "search_fhir",
}


@pytest.fixture
def mock_fhir_client():
    client = AsyncMock()
    client.get_patient = AsyncMock(return_value={"resourceType": "Patient", "id": "pt-001"})
    client.get_conditions = AsyncMock(return_value=[])
    client.get_medications = AsyncMock(return_value=[])
    client.get_observations = AsyncMock(return_value=[])
    client.get_allergies = AsyncMock(return_value=[])
    client.get_encounters = AsyncMock(return_value=[])
    client.get_diagnostic_reports = AsyncMock(return_value=[])
    client.search_resources = AsyncMock(return_value={"resourceType": "Bundle", "entry": []})
    return client


@pytest.fixture
def mock_packager(mock_fhir_client):
    packager = AsyncMock()
    packager.build_context = AsyncMock(
        return_value=ClinicalContextBundle(patient_id="pt-001")
    )
    packager.summarize = MagicMock(return_value="Patient pt-001: no active conditions.")
    return packager


async def list_tools(server):
    """Ask the server for its tools the way an MCP client does (tools/list)."""
    result = await server.request_handlers[types.ListToolsRequest](
        types.ListToolsRequest(method="tools/list")
    )
    return result.root.tools


async def call_tool(server, name, arguments):
    """Call a tool the way an MCP client does (tools/call); returns the content list."""
    result = await server.request_handlers[types.CallToolRequest](
        types.CallToolRequest(
            method="tools/call",
            params=types.CallToolRequestParams(name=name, arguments=arguments),
        )
    )
    return result.root.content


class TestCreateServer:

    @pytest.mark.asyncio
    async def test_all_tools_registered(self, mock_fhir_client, mock_packager):
        with patch("ehr_mcp.server.FHIRClient", return_value=mock_fhir_client), \
             patch("ehr_mcp.server.ClinicalContextPackager", return_value=mock_packager):
            server = create_server()
            tools = await list_tools(server)
            tool_names = {t.name for t in tools}
            assert tool_names == EXPECTED_TOOLS

    @pytest.mark.asyncio
    async def test_get_patient_context_dispatches(self, mock_fhir_client, mock_packager):
        with patch("ehr_mcp.server.FHIRClient", return_value=mock_fhir_client), \
             patch("ehr_mcp.server.ClinicalContextPackager", return_value=mock_packager):
            server = create_server()
            result = await call_tool(server, "get_patient_context", {"patient_id": "pt-001"})
            assert result
            assert len(result) == 1
            mock_packager.build_context.assert_called_once()

    @pytest.mark.asyncio
    async def test_get_patient_dispatches(self, mock_fhir_client, mock_packager):
        with patch("ehr_mcp.server.FHIRClient", return_value=mock_fhir_client), \
             patch("ehr_mcp.server.ClinicalContextPackager", return_value=mock_packager):
            server = create_server()
            result = await call_tool(server, "get_patient", {"patient_id": "pt-001"})
            mock_fhir_client.get_patient.assert_called_once_with("pt-001")
            assert result

    @pytest.mark.asyncio
    async def test_get_conditions_dispatches(self, mock_fhir_client, mock_packager):
        with patch("ehr_mcp.server.FHIRClient", return_value=mock_fhir_client), \
             patch("ehr_mcp.server.ClinicalContextPackager", return_value=mock_packager):
            server = create_server()
            await call_tool(server, "get_conditions", {"patient_id": "pt-001"})
            mock_fhir_client.get_conditions.assert_called_once_with("pt-001", 20)

    @pytest.mark.asyncio
    async def test_unknown_tool_returns_error_string(self, mock_fhir_client, mock_packager):
        with patch("ehr_mcp.server.FHIRClient", return_value=mock_fhir_client), \
             patch("ehr_mcp.server.ClinicalContextPackager", return_value=mock_packager):
            server = create_server()
            result = await call_tool(server, "nonexistent_tool", {})
            assert "Unknown tool" in result[0].text

    @pytest.mark.asyncio
    async def test_tool_exception_returns_mcp_error_result(self, mock_fhir_client, mock_packager):
        """Exceptions must never propagate to the agent — always return MCPToolResult error."""
        mock_fhir_client.get_patient = AsyncMock(side_effect=Exception("FHIR 503 timeout"))
        with patch("ehr_mcp.server.FHIRClient", return_value=mock_fhir_client), \
             patch("ehr_mcp.server.ClinicalContextPackager", return_value=mock_packager):
            server = create_server()
            result = await call_tool(server, "get_patient", {"patient_id": "pt-001"})
            body = json.loads(result[0].text)
            assert body["success"] is False
            assert body["error"] == "Internal error (Exception)"


def http_error(status: int, patient_id: str) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", f"https://fhir.example.org/Condition?patient={patient_id}")
    response = httpx.Response(status, request=request)
    return httpx.HTTPStatusError(f"error for url {request.url}", request=request, response=response)


async def run(mock_fhir_client, mock_packager, name, arguments):
    with patch("ehr_mcp.server.FHIRClient", return_value=mock_fhir_client), \
         patch("ehr_mcp.server.ClinicalContextPackager", return_value=mock_packager):
        server = create_server()
        return (await call_tool(server, name, arguments))[0].text


class TestNoPHIInErrors:

    @pytest.mark.asyncio
    async def test_http_error_names_status_not_url(self, mock_fhir_client, mock_packager, caplog):
        mock_fhir_client.get_conditions = AsyncMock(side_effect=http_error(403, "pt-SECRET"))
        text = await run(mock_fhir_client, mock_packager, "get_conditions", {"patient_id": "pt-SECRET"})
        assert json.loads(text)["error"] == "FHIR server returned HTTP 403 Forbidden"
        assert "pt-SECRET" not in text
        assert "pt-SECRET" not in caplog.text
        assert "HTTP 403" in caplog.text  # status still logged for operators

    @pytest.mark.asyncio
    async def test_timeout_names_no_url(self, mock_fhir_client, mock_packager, caplog):
        request = httpx.Request("GET", "https://fhir.example.org/Condition?patient=pt-SECRET")
        mock_fhir_client.get_conditions = AsyncMock(
            side_effect=httpx.ReadTimeout(f"timed out: {request.url}", request=request)
        )
        text = await run(mock_fhir_client, mock_packager, "get_conditions", {"patient_id": "pt-SECRET"})
        assert json.loads(text)["error"] == "FHIR request timed out"
        assert "pt-SECRET" not in text + caplog.text

    @pytest.mark.asyncio
    async def test_unexpected_error_logs_type_only(self, mock_fhir_client, mock_packager, caplog):
        mock_fhir_client.get_patient = AsyncMock(side_effect=RuntimeError("Jane Doe pt-SECRET"))
        text = await run(mock_fhir_client, mock_packager, "get_patient", {"patient_id": "pt-SECRET"})
        assert json.loads(text)["error"] == "Internal error (RuntimeError)"
        assert "Jane Doe" not in caplog.text and "pt-SECRET" not in caplog.text

    @pytest.mark.asyncio
    async def test_validation_error_does_not_echo_input(self, mock_fhir_client, mock_packager):
        text = await run(
            mock_fhir_client, mock_packager, "search_fhir",
            {
                "resource_type": "Condition",
                "patient_id": "pt-001",
                "additional_params": {"code": {"nested": "pt-SECRET"}},
            },
        )
        body = json.loads(text)
        assert body["success"] is False
        assert body["error"].startswith("Invalid arguments: additional_params")
        assert "pt-SECRET" not in text


async def raw_call(mock_fhir_client, mock_packager, name, arguments):
    """The whole tools/call result, including isError set by the MCP SDK."""
    with patch("ehr_mcp.server.FHIRClient", return_value=mock_fhir_client), \
         patch("ehr_mcp.server.ClinicalContextPackager", return_value=mock_packager):
        server = create_server()
        result = await server.request_handlers[types.CallToolRequest](
            types.CallToolRequest(
                method="tools/call",
                params=types.CallToolRequestParams(name=name, arguments=arguments),
            )
        )
        return result.root


class TestInputSchemaEnforced:
    """The MCP SDK checks arguments against each tool's inputSchema before the handler runs."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("name,arguments", [
        ("get_conditions", {}),
        ("search_fhir", {"resource_type": "Condition"}),  # population search: no patient
        ("search_fhir", {"resource_type": "Practitioner", "patient_id": "pt-001"}),
        ("search_fhir", {"resource_type": "Condition", "patient_id": "pt-001", "count": 5000}),
    ])
    async def test_rejected_before_fhir(self, mock_fhir_client, mock_packager, name, arguments):
        result = await raw_call(mock_fhir_client, mock_packager, name, arguments)
        assert result.isError is True
        mock_fhir_client.get_conditions.assert_not_called()
        mock_fhir_client.search_resources.assert_not_called()


class TestJSONOutput:

    @pytest.mark.asyncio
    async def test_resource_is_json(self, mock_fhir_client, mock_packager):
        text = await run(mock_fhir_client, mock_packager, "get_patient", {"patient_id": "pt-001"})
        assert json.loads(text) == {"resourceType": "Patient", "id": "pt-001"}

    @pytest.mark.asyncio
    async def test_search_results_are_json_array(self, mock_fhir_client, mock_packager):
        mock_fhir_client.get_conditions = AsyncMock(
            return_value=[{"resourceType": "Condition", "id": "c1", "active": True, "note": None}]
        )
        text = await run(mock_fhir_client, mock_packager, "get_conditions", {"patient_id": "pt-001"})
        assert json.loads(text) == [
            {"resourceType": "Condition", "id": "c1", "active": True, "note": None}
        ]

    @pytest.mark.asyncio
    async def test_context_bundle_is_json(self, mock_fhir_client, mock_packager):
        text = await run(mock_fhir_client, mock_packager, "get_patient_context", {"patient_id": "pt-001"})
        body = json.loads(text)
        assert body["schema_version"] == "2.0"
        assert body["_summary"] == "Patient pt-001: no active conditions."
        assert body["completeness"]["agent_must_abstain"] is False

    @pytest.mark.asyncio
    async def test_errors_are_json(self, mock_fhir_client, mock_packager):
        text = await run(mock_fhir_client, mock_packager, "nonexistent_tool", {})
        assert json.loads(text) == {
            "success": False, "data": None, "error": "Unknown tool: nonexistent_tool",
            "vendor": None, "fhir_base_url": None,
        }


class TestSearchFhirTool:

    @pytest.mark.asyncio
    async def test_schema_requires_patient_and_lists_types(self, mock_fhir_client, mock_packager):
        with patch("ehr_mcp.server.FHIRClient", return_value=mock_fhir_client), \
             patch("ehr_mcp.server.ClinicalContextPackager", return_value=mock_packager):
            tools = {t.name: t for t in await list_tools(create_server())}
        schema = tools["search_fhir"].inputSchema
        assert schema["required"] == ["resource_type", "patient_id"]
        assert "Condition" in schema["properties"]["resource_type"]["enum"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("extra", [
        {"_include": "Condition:patient"},
        {"_revinclude": "Provenance:target"},
        {"_has:Observation:patient:code": "718-7"},
        {"patient": "pt-OTHER"},
        {"subject": "Patient/pt-OTHER"},
        {"patient:Patient": "pt-OTHER"},
        {"_count": "1000"},
        {"subject.name": "Doe"},
    ])
    async def test_refused_params_never_reach_fhir(self, mock_fhir_client, mock_packager, extra):
        text = await run(
            mock_fhir_client, mock_packager, "search_fhir",
            {"resource_type": "Condition", "patient_id": "pt-001", "additional_params": extra},
        )
        assert json.loads(text)["success"] is False
        mock_fhir_client.search_resources.assert_not_called()

    @pytest.mark.asyncio
    async def test_allowed_search_dispatches(self, mock_fhir_client, mock_packager):
        mock_fhir_client.search_resources = AsyncMock(return_value=[{"id": "o1"}])
        text = await run(
            mock_fhir_client, mock_packager, "search_fhir",
            {
                "resource_type": "Observation",
                "patient_id": "pt-001",
                "additional_params": {"category": "laboratory", "date": ["ge2026-01-01", "le2026-06-30"]},
            },
        )
        assert json.loads(text) == [{"id": "o1"}]
        params = mock_fhir_client.search_resources.call_args.args[0]
        assert params.patient_id == "pt-001"
        assert params.additional_params == {
            "category": "laboratory", "date": ["ge2026-01-01", "le2026-06-30"]
        }


class TestServerVersion:

    def test_reports_package_version(self, mock_fhir_client, mock_packager, monkeypatch):
        from ehr_mcp import __version__

        monkeypatch.delenv("MCP_SERVER_VERSION", raising=False)
        with patch("ehr_mcp.server.FHIRClient", return_value=mock_fhir_client), \
             patch("ehr_mcp.server.ClinicalContextPackager", return_value=mock_packager):
            options = create_server().create_initialization_options()
        assert options.server_version == __version__

    def test_env_override(self, mock_fhir_client, mock_packager, monkeypatch):
        monkeypatch.setenv("MCP_SERVER_VERSION", "9.9.9-test")
        with patch("ehr_mcp.server.FHIRClient", return_value=mock_fhir_client), \
             patch("ehr_mcp.server.ClinicalContextPackager", return_value=mock_packager):
            options = create_server().create_initialization_options()
        assert options.server_version == "9.9.9-test"


class TestConfigurationErrorReported:

    @pytest.mark.asyncio
    async def test_names_setting(self, mock_fhir_client, mock_packager, caplog):
        from ehr_mcp.auth import ConfigurationError

        mock_fhir_client.get_patient = AsyncMock(
            side_effect=ConfigurationError("SMART_TOKEN_URL is not set")
        )
        text = await run(mock_fhir_client, mock_packager, "get_patient", {"patient_id": "pt-1"})
        assert json.loads(text)["error"] == "EHR-MCP is not configured: SMART_TOKEN_URL is not set"
        assert "SMART_TOKEN_URL" in caplog.text
