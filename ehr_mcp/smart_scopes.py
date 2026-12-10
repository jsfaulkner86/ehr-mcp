"""
Per-agent SMART scopes: the second lock.

Under AKSP enforcement the gate (killswitch.py) refuses out-of-scope tool calls
before any FHIR request. This module adds an independent lock at the EHR: the
access token itself is requested only for the resource types the agent's AKSP
permissions allow. If the gate were bypassed or misconfigured, the EHR would
still refuse anything outside the token's scope.

Scopes are read-only system scopes (SMART Backend Services):
  v1 (default):         system/Observation.read
  v2 (SMART_SCOPE_STYLE=v2): system/Observation.rs

An explicit SMART_SCOPE may narrow the derived scopes (e.g. a vendor that
registers fewer APIs) but never widen them: under enforcement the server
refuses to start if SMART_SCOPE asks for more than the agent may read.

Limit: some EHRs grant what the app registration allows whatever is requested.
The token is then only as narrow as the registration, so register one client
ID per agent with only the APIs that agent needs (see docs/use-cases.md).
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable

from ehr_mcp.schemas import FHIRResourceType

SCOPE_STYLE_ENV = "SMART_SCOPE_STYLE"
SCOPE_ENV = "SMART_SCOPE"

_READ_PERMISSION = {"v1": "read", "v2": "rs"}
# system/<Type>.<permissions>; v1 read, or v2 letters from cruds (read-only: r and/or s).
_SCOPE_RE = re.compile(r"^system/(?P<type>[A-Za-z]+|\*)\.(?P<perm>read|write|\*|[cruds]+)$")


class ScopeConfigError(RuntimeError):
    """The SMART scope configuration would give the agent more than its permissions."""


def readable_types(permits: Callable[[str], bool]) -> list[str]:
    """Resource types ehr-mcp serves that this agent may read, per AKSP."""
    return [rt.value for rt in FHIRResourceType if permits(f"fhir.read:{rt.value}")]


def scope_string(resource_types: list[str], style: str = "v1") -> str:
    if style not in _READ_PERMISSION:
        raise ScopeConfigError(f"{SCOPE_STYLE_ENV} must be 'v1' or 'v2'")
    return " ".join(f"system/{rt}.{_READ_PERMISSION[style]}" for rt in resource_types)


def check_within(scope: str, allowed_types: list[str]) -> None:
    """Raise ScopeConfigError unless every token is a read-only scope on an allowed type."""
    allowed = set(allowed_types)
    for token in scope.split():
        m = _SCOPE_RE.match(token)
        if not m:
            raise ScopeConfigError(f"{SCOPE_ENV} token {token[:64]!r} is not a system read scope")
        perm = m.group("perm")
        read_only = perm == "read" or (perm != "*" and set(perm) <= {"r", "s"})
        if not read_only:
            raise ScopeConfigError(f"{SCOPE_ENV} token {token!r} is not read-only")
        if m.group("type") not in allowed:
            raise ScopeConfigError(
                f"{SCOPE_ENV} token {token!r} is outside the agent's AKSP permissions"
            )


def resolve_scope(
    permits: Callable[[str], bool] | None,
    env_scope: str | None = None,
    style: str | None = None,
) -> str | None:
    """
    The scope to request. permits=None (no enforcement): None, so auth uses
    SMART_SCOPE or its default. Under enforcement: SMART_SCOPE if it is within
    the agent's permissions, else the scopes derived from them.
    """
    if permits is None:
        return None
    env_scope = os.getenv(SCOPE_ENV) if env_scope is None else env_scope
    style = (style or os.getenv(SCOPE_STYLE_ENV) or "v1").strip().lower()
    types = readable_types(permits)
    if not types:
        raise ScopeConfigError(
            "AKSP permits this agent to read no FHIR resource type that ehr-mcp serves"
        )
    if env_scope and env_scope.strip():
        check_within(env_scope.strip(), types)
        return env_scope.strip()
    return scope_string(types, style)
