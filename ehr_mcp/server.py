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

import json
import logging
import os
from typing import Any

import httpx
from pydantic import ValidationError

from mcp.server import Server
from mcp import types

from ehr_mcp import __version__
from ehr_mcp.auth import ConfigurationError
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
from ehr_mcp.search_policy import ALLOWED_CONTROL_PARAMS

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


def _text(payload: Any) -> list[types.TextContent]:
    """Tool output as JSON text, never a Python repr: agents parse it."""
    if isinstance(payload, MCPToolResult):
        text = payload.model_dump_json()
    else:
        text = json.dumps(payload, ensure_ascii=False, default=str)
    return [types.TextContent(type="text", text=text)]


def _error(message: str) -> list[types.TextContent]:
    return _text(MCPToolResult(success=False, error=message))


def _validation_problems(e: ValidationError) -> str:
    """Field and reason for each problem; pydantic's str(e) would echo the input values."""
    return "; ".join(
        f"{'.'.join(str(p) for p in err['loc']) or 'arguments'}: {err['msg']}"
        for err in e.errors(include_url=False, include_input=False, include_context=False)
    )


def _error_message(e: Exception) -> str:
    """
    A failure described without PHI. FHIR client errors carry the request URL
    (with the patient ID in its query) and validation errors carry input values,
    so neither str(e) is used: only status codes, exception types, argument
    names and messages written in this package.
    """
    if isinstance(e, httpx.HTTPStatusError):
        status = e.response
        return f"FHIR server returned HTTP {status.status_code} {status.reason_phrase}".rstrip()
    if isinstance(e, httpx.TimeoutException):
        return "FHIR request timed out"
    if isinstance(e, httpx.RequestError):
        return f"FHIR request failed ({type(e).__name__})"
    if isinstance(e, ValidationError):
        return f"Invalid arguments: {_validation_problems(e)}"
    if isinstance(e, ConfigurationError):
        return f"EHR-MCP is not configured: {e}"
    if isinstance(e, KeyError) and e.args and isinstance(e.args[0], str):
        return f"Missing required argument: {e.args[0]}"
    return f"Internal error ({type(e).__name__})"


def create_server(gate: "KillSwitchGate | None | object" = _GATE_FROM_ENV) -> Server:
    """
    Build the MCP server. gate: AKSP AT-006 scope gate; by default built from
    the environment (see ehr_mcp/killswitch.py). Pass None to disable explicitly.
    """
    if gate is _GATE_FROM_ENV:
        gate = gate_from_env()
    if gate is not None and not isinstance(gate, KillSwitchGate):
        raise TypeError("gate must be a KillSwitchGate or None")
    server_name = os.getenv("MCP_SERVER_NAME", "ehr-mcp")
    server_version = os.getenv("MCP_SERVER_VERSION", __version__)

    server = Server(server_name, version=server_version)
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
                    "FHIR R4 search for one resource type and one patient, for search "
                    "parameters the standard tools do not cover. patient_id is required. "
                    "additional_params may not set patient, subject, encounter or _count, "
                    "use chained parameters, or use _include, _revinclude, _has or other "
                    "cross-resource parameters. Returns the first page of raw FHIR resources "
                    "as a JSON array."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "resource_type": {
                            "type": "string",
                            "enum": [t.value for t in FHIRResourceType],
                            "description": "FHIR resource type to search",
                        },
                        "patient_id": {"type": "string", "description": "FHIR Patient resource ID"},
                        "count": {"type": "integer", "default": 10, "minimum": 1, "maximum": 100},
                        "additional_params": {
                            "type": "object",
                            "description": (
                                "Extra FHIR search parameters for this resource type, e.g. "
                                "{\"category\": \"laboratory\", \"date\": [\"ge2026-01-01\", "
                                "\"le2026-06-30\"]}. Values: string, number, boolean or a list of "
                                "them. Control parameters allowed: "
                                + ", ".join(sorted(ALLOWED_CONTROL_PARAMS))
                                + "."
                            ),
                        },
                    },
                    "required": ["resource_type", "patient_id"],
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
                detail = _validation_problems(e) if isinstance(e, ValidationError) else str(e)
                return _error(f"Invalid required_inputs: {detail}")

        # AKSP AT-006: scope check before any EHR access. A denied call never reaches FHIR.
        scope = None
        if gate is not None:
            scope = await gate.check(name, arguments)
            if scope.denial is not None:
                return _error(scope.denial)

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

                payload = bundle.model_dump(mode="json")
                if include_summary:
                    payload["_summary"] = packager.summarize(bundle)

                return _text(payload)

            elif name == "get_patient":
                data: dict | list = await fhir_client.get_patient(arguments["patient_id"])
                return _text(data)

            elif name == "get_conditions":
                data = await fhir_client.get_conditions(
                    arguments["patient_id"], arguments.get("count", 20)
                )
                return _text(data)

            elif name == "get_medications":
                data = await fhir_client.get_medications(
                    arguments["patient_id"], arguments.get("count", 20)
                )
                return _text(data)

            elif name == "get_observations":
                data = await fhir_client.get_observations(
                    arguments["patient_id"],
                    arguments.get("count", 20),
                    category=arguments.get("category"),
                )
                return _text(data)

            elif name == "get_allergies":
                data = await fhir_client.get_allergies(
                    arguments["patient_id"], arguments.get("count", 20)
                )
                return _text(data)

            elif name == "get_encounters":
                data = await fhir_client.get_encounters(
                    arguments["patient_id"], arguments.get("count", 10)
                )
                return _text(data)

            elif name == "get_diagnostic_reports":
                data = await fhir_client.get_diagnostic_reports(
                    arguments["patient_id"], arguments.get("count", 10)
                )
                return _text(data)

            elif name == "search_fhir":
                # Validation applies the search policy (ehr_mcp/search_policy.py).
                params = ResourceSearchParams(
                    resource_type=arguments.get("resource_type"),
                    patient_id=arguments.get("patient_id"),
                    count=arguments.get("count", 10),
                    additional_params=arguments.get("additional_params"),
                )
                data = await fhir_client.search_resources(params)
                return _text(data)

            else:
                return _error(f"Unknown tool: {name}")

        except Exception as e:
            message = _error_message(e)
            # Never log str(e): FHIR errors carry the request URL, and with it the patient ID.
            logger.error(
                "Tool %s failed: %s",
                name,
                message if isinstance(e, (httpx.HTTPError, ConfigurationError)) else type(e).__name__,
            )
            return _error(message)

    return server
