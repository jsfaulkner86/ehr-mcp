"""
EHR-MCP Server

Defines all MCP tools exposed to agent frameworks.
Each tool maps to a FHIR operation or clinical context function.

Framework-agnostic: any MCP-compatible agent can call these tools.
Vendor-agnostic: routes to whichever FHIR R4 server is configured.

Available Tools:
  - get_patient_context     : Full clinical context bundle for a patient
  - get_patient             : Single Patient resource
  - get_conditions          : Active conditions for a patient
  - get_medications         : Active medication requests
  - get_observations        : Lab results and vitals
  - get_allergies           : Allergy/intolerance list
  - get_encounters          : Encounter history
  - get_diagnostic_reports  : Diagnostic report history
  - search_fhir             : Raw FHIR search (advanced use)
"""

import os
import logging
from typing import Optional

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp import types

from ehr_mcp import __version__
from ehr_mcp.fhir_client import FHIRClient
from ehr_mcp.context_packager import (
    CONTEXT_RESOURCE_TYPES,
    ClinicalContextPackager,
    parse_context_resources,
)
from ehr_mcp.contract import RequiredInput, parse_required_inputs, required_resource_types
from ehr_mcp.killswitch import KillSwitchGate, gate_from_env
from ehr_mcp.schemas import (
    PatientContextRequest,
    ResourceSearchParams,
    FHIRResourceType,
    MCPToolResult,
)

logger = logging.getLogger(__name__)


_GATE_FROM_ENV = object()

REQUIRED_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "id": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,63}$"},
        "resource": {"type": "string"},
        "loinc": {"type": "string", "pattern": "^[0-9]{1,7}-[0-9]$"},
        "max_age_hours": {"type": "number", "exclusiveMinimum": 0},
        "description": {"type": "string"},
    },
    "required": ["id", "resource"],
    "additionalProperties": False,
}


def _widen_for_inputs(arguments: dict, required: list[RequiredInput]) -> dict:
    """
    get_patient_context arguments with include_resources widened to the sections
    the required inputs need. The gate then narrows them to what the agent may read.
    """
    needed = [t for t in required_resource_types(required) if t in CONTEXT_RESOURCE_TYPES]
    if not needed:
        return arguments
    requested = arguments.get("include_resources") or [
        r.value for r in PatientContextRequest(patient_id="-").include_resources
    ]
    return {**arguments, "include_resources": list(dict.fromkeys([*requested, *needed]))}


def create_server(gate: "KillSwitchGate | None | object" = _GATE_FROM_ENV) -> Server:
    """
    Build the MCP server. gate: AKSP AT-006 scope gate; by default built from
    the environment (see ehr_mcp/killswitch.py). Pass None to disable explicitly.
    """
    if gate is _GATE_FROM_ENV:
        gate = gate_from_env()
    server_name = os.getenv("MCP_SERVER_NAME", "ehr-mcp")
    server_version = os.getenv("MCP_SERVER_VERSION", __version__)

    server = Server(server_name)
    # Second lock: under AKSP the token itself is scoped to the agent's permissions.
    fhir_client = FHIRClient(scope=gate.smart_scope() if gate is not None else None)
    packager = ClinicalContextPackager(fhir_client)

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return [
            types.Tool(
                name="get_patient_context",
                description=(
                    "Retrieve a clinical context bundle for a patient (schema 2.0). "
                    "Every section carries a status (retrieved, none_returned, partial, "
                    "retrieval_failed, withheld_by_scope, not_requested); every record lists "
                    "the required fields it lacks; 'completeness' says whether the agent's "
                    "required inputs are present. If completeness.agent_must_abstain is true, "
                    "do not score or recommend: report the missing inputs instead."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "patient_id": {"type": "string", "description": "FHIR Patient resource ID"},
                        "include_summary": {
                            "type": "boolean",
                            "description": "Include a plain-language clinical summary string",
                            "default": True,
                        },
                        "include_resources": {
                            "type": "array",
                            "items": {"type": "string", "enum": CONTEXT_RESOURCE_TYPES},
                            "description": (
                                "Resource types to include. Default: Patient, Condition, "
                                "MedicationRequest, AllergyIntolerance. Add Observation for "
                                "vital signs and labs (typed, newest first), Encounter or "
                                "DiagnosticReport as the workflow needs."
                            ),
                        },
                        "required_inputs": {
                            "type": "array",
                            "items": REQUIRED_INPUT_SCHEMA,
                            "description": (
                                "Inputs this call must have, in addition to those in the "
                                "agent's AKSP registry entry, e.g. {id: systolic_bp, resource: "
                                "Observation, loinc: 8480-6, max_age_hours: 4}. Can add "
                                "inputs, never remove registry ones."
                            ),
                        },
                    },
                    "required": ["patient_id"],
                },
            ),
            types.Tool(
                name="get_patient",
                description="Retrieve a single Patient FHIR resource by ID.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "patient_id": {"type": "string", "description": "FHIR Patient resource ID"},
                    },
                    "required": ["patient_id"],
                },
            ),
            types.Tool(
                name="get_conditions",
                description="Retrieve active conditions (diagnoses) for a patient.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "patient_id": {"type": "string"},
                        "count": {"type": "integer", "default": 20, "description": "Max results"},
                    },
                    "required": ["patient_id"],
                },
            ),
            types.Tool(
                name="get_medications",
                description="Retrieve active medication requests for a patient.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "patient_id": {"type": "string"},
                        "count": {"type": "integer", "default": 20},
                    },
                    "required": ["patient_id"],
                },
            ),
            types.Tool(
                name="get_observations",
                description=(
                    "Retrieve observations (labs, vitals) for a patient. Set category to "
                    "'vital-signs' or 'laboratory'; some EHRs require it."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "patient_id": {"type": "string"},
                        "count": {"type": "integer", "default": 20},
                        "category": {
                            "type": "string",
                            "enum": ["vital-signs", "laboratory"],
                            "description": "US Core Observation category",
                        },
                    },
                    "required": ["patient_id"],
                },
            ),
            types.Tool(
                name="get_allergies",
                description="Retrieve allergy and intolerance records for a patient.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "patient_id": {"type": "string"},
                        "count": {"type": "integer", "default": 20},
                    },
                    "required": ["patient_id"],
                },
            ),
            types.Tool(
                name="get_encounters",
                description="Retrieve encounter history for a patient.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "patient_id": {"type": "string"},
                        "count": {"type": "integer", "default": 10},
                    },
                    "required": ["patient_id"],
                },
            ),
            types.Tool(
                name="get_diagnostic_reports",
                description="Retrieve diagnostic reports for a patient.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "patient_id": {"type": "string"},
                        "count": {"type": "integer", "default": 10},
                    },
                    "required": ["patient_id"],
                },
            ),
            types.Tool(
                name="search_fhir",
                description=(
                    "Raw FHIR R4 resource search. Use when specific resource types "
                    "or custom search parameters are needed beyond the standard tools."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "resource_type": {
                            "type": "string",
                            "description": "FHIR resource type (e.g. Patient, Observation, Condition)",
                        },
                        "patient_id": {"type": "string"},
                        "count": {"type": "integer", "default": 10},
                        "additional_params": {
                            "type": "object",
                            "description": "Additional FHIR search parameters as key-value pairs",
                        },
                    },
                    "required": ["resource_type"],
                },
            ),
        ]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict) -> list[types.TextContent]:
        arguments = arguments or {}
        required: list[RequiredInput] = []
        if name == "get_patient_context":
            try:
                required = parse_required_inputs(arguments.get("required_inputs") or [])
                if gate is not None:
                    # Registry inputs first: a call can add inputs, never replace them.
                    required = parse_required_inputs([*await gate.required_inputs(), *required])
                arguments = _widen_for_inputs(arguments, required)
            except ValueError as e:
                result = MCPToolResult(success=False, error=f"Invalid required_inputs: {e}")
                return [types.TextContent(type="text", text=str(result.model_dump()))]

        # AKSP AT-006: scope check before any EHR access. A denied call never reaches FHIR.
        scope = None
        if gate is not None:
            scope = await gate.check(name, arguments)
            if scope.denial is not None:
                result = MCPToolResult(success=False, error=scope.denial)
                return [types.TextContent(type="text", text=str(result.model_dump()))]

        try:
            if name == "get_patient_context":
                request = PatientContextRequest(patient_id=arguments["patient_id"])
                if arguments.get("include_resources"):
                    request.include_resources = parse_context_resources(
                        arguments["include_resources"]
                    )
                if scope is not None and scope.include_resources is not None:
                    # AKSP minimum necessary: only the resource types this agent may read.
                    request.include_resources = scope.include_resources
                bundle = await packager.build_context(
                    request,
                    withheld_by_scope=scope.withheld_resources if scope is not None else [],
                    required_inputs=required,
                )
                if not bundle.completeness.complete and gate is not None:
                    bundle.completeness.audit_event_id = await gate.record_incomplete(
                        [m.id for m in bundle.completeness.missing_inputs]
                    )
                include_summary = arguments.get("include_summary", True)

                result = bundle.model_dump()
                if include_summary:
                    result["_summary"] = packager.summarize(bundle)

                return [types.TextContent(type="text", text=str(result))]

            elif name == "get_patient":
                data = await fhir_client.get_patient(arguments["patient_id"])
                return [types.TextContent(type="text", text=str(data))]

            elif name == "get_conditions":
                data = await fhir_client.get_conditions(
                    arguments["patient_id"], arguments.get("count", 20)
                )
                return [types.TextContent(type="text", text=str(data))]

            elif name == "get_medications":
                data = await fhir_client.get_medications(
                    arguments["patient_id"], arguments.get("count", 20)
                )
                return [types.TextContent(type="text", text=str(data))]

            elif name == "get_observations":
                data = await fhir_client.get_observations(
                    arguments["patient_id"],
                    arguments.get("count", 20),
                    category=arguments.get("category"),
                )
                return [types.TextContent(type="text", text=str(data))]

            elif name == "get_allergies":
                data = await fhir_client.get_allergies(
                    arguments["patient_id"], arguments.get("count", 20)
                )
                return [types.TextContent(type="text", text=str(data))]

            elif name == "get_encounters":
                data = await fhir_client.get_encounters(
                    arguments["patient_id"], arguments.get("count", 10)
                )
                return [types.TextContent(type="text", text=str(data))]

            elif name == "get_diagnostic_reports":
                data = await fhir_client.get_diagnostic_reports(
                    arguments["patient_id"], arguments.get("count", 10)
                )
                return [types.TextContent(type="text", text=str(data))]

            elif name == "search_fhir":
                params = ResourceSearchParams(
                    resource_type=FHIRResourceType(arguments["resource_type"]),
                    patient_id=arguments.get("patient_id"),
                    count=arguments.get("count", 10),
                    additional_params=arguments.get("additional_params"),
                )
                data = await fhir_client.search_resources(params)
                return [types.TextContent(type="text", text=str(data))]

            else:
                return [types.TextContent(type="text", text=f"Unknown tool: {name}")]

        except Exception as e:
            logger.error(f"Tool {name} failed: {e}")
            result = MCPToolResult(success=False, error=str(e))
            return [types.TextContent(type="text", text=str(result.model_dump()))]

    return server
