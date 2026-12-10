"""
Audit log: one record for every tool call, whatever its outcome.

Supports HIPAA audit controls (45 CFR 164.312(b)): who (agent) asked for what
(tool, resource types) about whom (patient reference), when, how long it took
and how it ended (success, denied, invalid, error, incomplete inputs).

No PHI in the record. The patient is identified by a keyed hash, never the raw
ID: HMAC-SHA256 of the patient ID with EHR_MCP_AUDIT_HMAC_KEY. To find every
access to one patient, compute their reference with the same key
(`python -m ehr_mcp.audit ref <patient_id>`) and search the log for it.
Without a key, records carry no patient reference.

Records are JSON lines, written to the "ehr_mcp.audit" logger and, with
EHR_MCP_AUDIT_LOG_PATH, appended to that file (created with owner-only
permissions). With EHR_MCP_AUDIT_REQUIRED=true, a call whose record cannot be
written returns an error instead of its result.

Settings:
  EHR_MCP_AUDIT_HMAC_KEY   secret for patient references (32+ random bytes)
  EHR_MCP_AUDIT_LOG_PATH   JSON-lines file to append records to
  EHR_MCP_AUDIT_REQUIRED   true: withhold results when the record cannot be written
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)
audit_logger = logging.getLogger("ehr_mcp.audit")

HMAC_KEY_ENV = "EHR_MCP_AUDIT_HMAC_KEY"
LOG_PATH_ENV = "EHR_MCP_AUDIT_LOG_PATH"
REQUIRED_ENV = "EHR_MCP_AUDIT_REQUIRED"

_TOOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


def patient_ref(patient_id: str, key: bytes) -> str:
    """Keyed, one-way reference to a patient: equal IDs give equal references."""
    digest = hmac.new(key, patient_id.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"hmac-sha256:{digest}"


@dataclass
class AuditContext:
    """What one tool call did, filled in by the server as the call runs."""

    outcome: str = "error"  # success | denied | invalid | error | incomplete
    resource_types: list[str] = field(default_factory=list)
    error: str | None = None
    aksp_audit_id: str | None = None
    sections: dict[str, str] | None = None
    record_count: int | None = None


class AuditLog:
    def __init__(
        self,
        hmac_key: bytes | None = None,
        path: str | None = None,
        required: bool = False,
        agent_id: str | None = None,
        server_version: str | None = None,
    ) -> None:
        self._key = hmac_key
        self._path = path
        self.required = required
        self.agent_id = agent_id
        self.server_version = server_version
        self._file_lock = threading.Lock()

    def record(
        self,
        tool: str,
        context: AuditContext,
        patient_id: Any,
        started: float,
    ) -> bool:
        """Write one record. Returns False if it could not be written (never raises)."""
        try:
            line = json.dumps(self._event(tool, context, patient_id, started), sort_keys=True)
        except Exception as e:  # a bug here must not break the tool call
            logger.error("Audit record could not be built: %s", type(e).__name__)
            return False
        audit_logger.info(line)
        if self._path is None:
            return True
        try:
            with self._file_lock:
                fd = os.open(self._path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            return True
        except OSError as e:
            logger.error("Audit record could not be written to file: %s", type(e).__name__)
            return False

    def _event(
        self, tool: str, context: AuditContext, patient_id: Any, started: float
    ) -> dict[str, Any]:
        ref = None
        if self._key is not None and isinstance(patient_id, str) and patient_id:
            ref = patient_ref(patient_id, self._key)
        event: dict[str, Any] = {
            "event": "ehr_mcp.tool_call",
            "event_id": str(uuid.uuid4()),
            "time": datetime.now(UTC).isoformat(),
            "agent_id": self.agent_id,
            "tool": tool if _TOOL_NAME_RE.match(tool) else "invalid",
            "resource_types": context.resource_types,
            "patient_ref": ref,
            "outcome": context.outcome,
            "duration_ms": round((time.monotonic() - started) * 1000, 1),
            "server_version": self.server_version,
        }
        if context.error is not None:
            event["error"] = context.error
        if context.aksp_audit_id is not None:
            event["aksp_audit_id"] = context.aksp_audit_id
        if context.sections is not None:
            event["sections"] = context.sections
        if context.record_count is not None:
            event["record_count"] = context.record_count
        return event


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "required"}


def audit_from_env(agent_id: str | None = None, server_version: str | None = None) -> AuditLog:
    key = os.getenv(HMAC_KEY_ENV)
    path = os.getenv(LOG_PATH_ENV) or None
    required = _truthy(os.getenv(REQUIRED_ENV))
    if key is None:
        logger.warning(
            "%s is not set: audit records will not identify the patient. "
            "Set it in any deployment that touches PHI.",
            HMAC_KEY_ENV,
        )
    elif len(key.encode("utf-8")) < 32:
        raise ValueError(f"{HMAC_KEY_ENV} must be at least 32 bytes")
    if required and path is None:
        raise ValueError(f"{REQUIRED_ENV} is set but {LOG_PATH_ENV} is not")
    return AuditLog(
        hmac_key=key.encode("utf-8") if key else None,
        path=path,
        required=required,
        agent_id=agent_id or os.getenv("AKSP_AGENT_ID") or None,
        server_version=server_version,
    )


def main(argv: list[str]) -> int:
    """`python -m ehr_mcp.audit ref <patient_id>`: the patient's reference, for searching the log."""
    if len(argv) != 3 or argv[1] != "ref":
        print("usage: python -m ehr_mcp.audit ref <patient_id>", file=sys.stderr)
        return 2
    key = os.getenv(HMAC_KEY_ENV)
    if not key:
        print(f"{HMAC_KEY_ENV} is not set", file=sys.stderr)
        return 1
    print(patient_ref(argv[2], key.encode("utf-8")))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
