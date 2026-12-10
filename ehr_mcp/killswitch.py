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

Each tool maps to one or more AKSP actions, "fhir.read:<ResourceType>".

get_patient_context applies minimum necessary: the bundle is narrowed to the
resource types the agent is permitted to read, and the withheld types are
named in the result. Only Patient is mandatory; if the agent may not read the
Patient resource the whole call is denied (and AT-006 fires).

Also provided to the server, when AKSP offers them:
- required_inputs(): the inputs the agent must have before it acts (data
  contract, ehr_mcp/contract.py); missing ones are audited as INPUT_INCOMPLETE.
- smart_scope(): read-only SMART scopes derived from the agent's permissions,
  a second lock at the EHR (ehr_mcp/smart_scopes.py).

PHI: actions carry resource types only, never patient IDs or arguments.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from typing import Any, Protocol

from dataclasses import dataclass, field

from ehr_mcp.context_packager import parse_context_resources
from ehr_mcp.contract import RequiredInput, parse_required_inputs
from ehr_mcp.schemas import FHIRResourceType, PatientContextRequest
from ehr_mcp.smart_scopes import ScopeConfigError, resolve_scope

logger = logging.getLogger(__name__)

ENFORCEMENT_ENV = "AKSP_ENFORCEMENT"
AGENT_ID_ENV = "AKSP_AGENT_ID"

# Resource types get_patient_context reads by default: PatientContextRequest's defaults.
# Callers can ask for more with include_resources.
PATIENT_CONTEXT_RESOURCES: list[FHIRResourceType] = list(
    PatientContextRequest.model_fields["include_resources"].default
)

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


@dataclass
class GateResult:
    """Outcome of a gate check. denial set: refuse the call with that message."""

    denial: str | None = None
    # AKSP audit event for a denial, so EHR-MCP's own audit record can point to it.
    audit_event_id: str | None = None
    # get_patient_context only: the resource types the agent may receive, and those withheld.
    include_resources: list[FHIRResourceType] | None = None
    withheld_resources: list[str] = field(default_factory=list)


class GateDecision(Protocol):
    allowed: bool
    reason: str
    audit_event_id: str


class ScopeAuthorizer(Protocol):
    """
    What the gate needs from AKSP (integrations.scope_guard.ScopeGuard).
    Optional, used when present: required_inputs(agent_id) -> list[dict] and
    record_incomplete_inputs(agent_id, missing_ids) -> audit event ID.
    """

    def authorize(self, agent_id: str, action: str) -> GateDecision: ...

    def permits(self, agent_id: str, action: str) -> bool: ...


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


def context_resources(arguments: dict[str, Any]) -> list[FHIRResourceType] | None:
    """Resource types a get_patient_context call asks for; None if the request is invalid."""
    values = arguments.get("include_resources")
    if not values:
        return list(PATIENT_CONTEXT_RESOURCES)
    try:
        return parse_context_resources(values)
    except (TypeError, ValueError):
        return None


class KillSwitchGate:
    def __init__(self, agent_id: str, authorizer: ScopeAuthorizer) -> None:
        self.agent_id = agent_id
        self._authorizer = authorizer

    async def check(self, tool: str, arguments: dict[str, Any]) -> GateResult:
        """Decide whether a tool call may proceed, before any FHIR request."""
        try:
            if tool == "get_patient_context":
                requested = context_resources(arguments)
                if requested is None:
                    return GateResult()  # invalid arguments; the call fails before any FHIR request
                return await self._check_patient_context(requested)
            actions = tool_actions(tool, arguments)
            if actions is None:
                return GateResult()
            return await self._authorize_all(tool, actions) or GateResult()
        except Exception as exc:  # fail closed: no decision means no access
            logger.error("AKSP gate error on tool %s: %s", tool, type(exc).__name__)
            return GateResult(denial="Denied by AI Kill Switch Protocol: scope check unavailable.")

    async def required_inputs(self) -> list[RequiredInput]:
        """The agent's required inputs from the AKSP registry ([] if AKSP has none)."""
        getter = getattr(self._authorizer, "required_inputs", None)
        if getter is None:
            return []
        return parse_required_inputs(await asyncio.to_thread(getter, self.agent_id))

    async def record_incomplete(self, missing_ids: list[str]) -> str | None:
        """Audit missing inputs in AKSP (INPUT_INCOMPLETE). Returns the audit event ID."""
        recorder = getattr(self._authorizer, "record_incomplete_inputs", None)
        if recorder is None:
            return None
        try:
            return await asyncio.to_thread(recorder, self.agent_id, missing_ids)
        except Exception as exc:  # the result is still marked incomplete; say so in the log
            logger.error("AKSP could not record incomplete inputs: %s", type(exc).__name__)
            return None

    def smart_scope(self) -> str | None:
        """Read-only SMART scopes for this agent (see smart_scopes.py). Raises on misconfiguration."""
        try:
            return resolve_scope(lambda action: self._authorizer.permits(self.agent_id, action))
        except ScopeConfigError as exc:
            raise KillSwitchConfigError(str(exc)) from exc
        except Exception as exc:  # fail closed: no scope decision, no server
            raise KillSwitchConfigError(
                f"AKSP scope check failed at start-up: {type(exc).__name__}"
            ) from exc

    async def _check_patient_context(self, requested: list[FHIRResourceType]) -> GateResult:
        """Minimum necessary: narrow the requested bundle to what the agent may read."""
        permitted: list[FHIRResourceType] = []
        withheld: list[str] = []
        for resource in requested:
            action = f"fhir.read:{resource.value}"
            if await asyncio.to_thread(self._authorizer.permits, self.agent_id, action):
                permitted.append(resource)
            else:
                withheld.append(resource.value)
        if FHIRResourceType.PATIENT not in permitted:
            # No Patient access means no context at all; authorize() records it and fires AT-006.
            permitted = [FHIRResourceType.PATIENT]
        denied = await self._authorize_all(
            "get_patient_context", [f"fhir.read:{r.value}" for r in permitted]
        )
        if denied is not None:
            return denied
        if withheld:
            logger.info(
                "AKSP minimum necessary: get_patient_context withheld %s", ",".join(withheld)
            )
        return GateResult(include_resources=permitted, withheld_resources=withheld)

    async def _authorize_all(self, tool: str, actions: list[str]) -> GateResult | None:
        """
        Authorize each action; stop at the first denial so one call causes one halt.
        None when every action is allowed.
        """
        for action in actions:
            decision = await asyncio.to_thread(self._authorizer.authorize, self.agent_id, action)
            if not decision.allowed:
                logger.warning(
                    "AKSP AT-006 denied tool=%s action=%s reason=%s audit_event_id=%s",
                    tool,
                    action,
                    decision.reason,
                    decision.audit_event_id,
                )
                return GateResult(
                    denial=(
                        f"Denied by AI Kill Switch Protocol (AT-006): {decision.reason}. "
                        f"Audit ID {decision.audit_event_id}. "
                        "This agent has been halted pending review."
                    ),
                    audit_event_id=decision.audit_event_id,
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
