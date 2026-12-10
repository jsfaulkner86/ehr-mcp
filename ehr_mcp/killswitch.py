"""
AI Kill Switch Protocol (AKSP) gate for EHR-MCP — trigger AT-006.

Every MCP tool call is checked against the calling agent's permissions in the
AKSP agent registry *before* any FHIR request is made. A denied call returns an
error to the agent, never reaches the EHR, and (inside AKSP) halts the agent and
raises a security alert.

Configuration (environment):
  AKSP_ENFORCEMENT          required | disabled   (default: disabled, with a warning)
  AKSP_AGENT_ID             the registered agent this server instance serves,
                            e.g. agt-001. Set by the deployment, never by the
                            agent, so an agent cannot claim another's identity.
  AKSP_AGENT_REGISTRY_PATH  path to AKSP agents/agent-registry.yaml

With AKSP_ENFORCEMENT=required the server refuses to start if AKSP is not
installed or AKSP_AGENT_ID is missing (fail closed).

Each tool maps to one or more AKSP actions, "fhir.read:<ResourceType>". A
composite tool (get_patient_context) needs every action it implies; checking
stops at the first denial so one call produces one halt.

PHI: actions carry resource types only, never patient IDs or arguments.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from typing import Any, Protocol

from ehr_mcp.schemas import FHIRResourceType

logger = logging.getLogger(__name__)

ENFORCEMENT_ENV = "AKSP_ENFORCEMENT"
AGENT_ID_ENV = "AKSP_AGENT_ID"

# Resource types get_patient_context reads (ClinicalContextPackager.build_context).
PATIENT_CONTEXT_RESOURCES = [
    FHIRResourceType.PATIENT,
    FHIRResourceType.CONDITION,
    FHIRResourceType.MEDICATION_REQUEST,
    FHIRResourceType.ALLERGY_INTOLERANCE,
    FHIRResourceType.OBSERVATION,
    FHIRResourceType.ENCOUNTER,
    FHIRResourceType.DIAGNOSTIC_REPORT,
]

TOOL_RESOURCES: dict[str, list[FHIRResourceType]] = {
    "get_patient_context": PATIENT_CONTEXT_RESOURCES,
    "get_patient": [FHIRResourceType.PATIENT],
    "get_conditions": [FHIRResourceType.CONDITION],
    "get_medications": [FHIRResourceType.MEDICATION_REQUEST],
    "get_observations": [FHIRResourceType.OBSERVATION],
    "get_allergies": [FHIRResourceType.ALLERGY_INTOLERANCE],
    "get_encounters": [FHIRResourceType.ENCOUNTER],
    "get_diagnostic_reports": [FHIRResourceType.DIAGNOSTIC_REPORT],
}

_TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")


class KillSwitchConfigError(RuntimeError):
    """AKSP enforcement is required but cannot be set up."""


class GateDecision(Protocol):
    allowed: bool
    reason: str
    audit_event_id: str


class ScopeAuthorizer(Protocol):
    """What the gate needs from AKSP (integrations.scope_guard.ScopeGuard)."""

    def authorize(self, agent_id: str, action: str) -> GateDecision: ...


def tool_actions(tool: str, arguments: dict[str, Any]) -> list[str] | None:
    """
    AKSP actions a tool call needs. None means the arguments are invalid and the
    call will fail before reaching the EHR (no scope decision needed).
    """
    if tool == "search_fhir":
        try:
            resource = FHIRResourceType(arguments.get("resource_type"))
        except ValueError:
            return None
        return [f"fhir.read:{resource.value}"]
    if tool in TOOL_RESOURCES:
        return [f"fhir.read:{r.value}" for r in TOOL_RESOURCES[tool]]
    # Unknown tool: out of any agent's scope. Never echo an odd name into an action.
    return [f"mcp.tool:{tool if _TOOL_NAME_RE.match(tool) else 'invalid'}"]


class KillSwitchGate:
    def __init__(self, agent_id: str, authorizer: ScopeAuthorizer) -> None:
        self.agent_id = agent_id
        self._authorizer = authorizer

    async def check(self, tool: str, arguments: dict[str, Any]) -> str | None:
        """Return None if the call may proceed, else a denial message for the agent."""
        actions = tool_actions(tool, arguments)
        if actions is None:
            return None
        for action in actions:
            try:
                decision = await asyncio.to_thread(
                    self._authorizer.authorize, self.agent_id, action
                )
            except Exception as exc:  # fail closed: no decision means no access
                logger.error("AKSP gate error on tool %s: %s", tool, type(exc).__name__)
                return "Denied by AI Kill Switch Protocol: scope check unavailable."
            if not decision.allowed:
                logger.warning(
                    "AKSP AT-006 denied tool=%s action=%s reason=%s audit_event_id=%s",
                    tool,
                    action,
                    decision.reason,
                    decision.audit_event_id,
                )
                return (
                    f"Denied by AI Kill Switch Protocol (AT-006): {decision.reason}. "
                    f"Audit ID {decision.audit_event_id}. "
                    "This agent has been halted pending review."
                )
        return None


def gate_from_env() -> KillSwitchGate | None:
    """Build the gate from environment, or None when enforcement is disabled."""
    mode = os.getenv(ENFORCEMENT_ENV, "disabled").strip().lower()
    if mode == "disabled":
        logger.warning(
            "AKSP enforcement is DISABLED: agent tool calls are not scope-checked. "
            "Set %s=required for any deployment that touches PHI.",
            ENFORCEMENT_ENV,
        )
        return None
    if mode != "required":
        raise KillSwitchConfigError(f"{ENFORCEMENT_ENV} must be 'required' or 'disabled'")

    agent_id = os.getenv(AGENT_ID_ENV, "").strip()
    if not agent_id:
        raise KillSwitchConfigError(f"{ENFORCEMENT_ENV}=required but {AGENT_ID_ENV} is not set")
    try:
        from integrations.scope_guard import get_scope_guard  # AKSP package
    except ImportError as exc:
        raise KillSwitchConfigError(
            f"{ENFORCEMENT_ENV}=required but the ai-killswitch-protocol package is not "
            "installed (pip install 'ehr-mcp[killswitch]')"
        ) from exc
    logger.info("AKSP enforcement enabled for agent %s", agent_id)
    return KillSwitchGate(agent_id, get_scope_guard())
