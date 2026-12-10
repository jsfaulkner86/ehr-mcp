"""
Search policy for FHIR searches built from agent input (the search_fhir tool).

The AKSP AT-006 gate approves a search by its resource type. These rules keep
the query itself inside that approval (minimum necessary):

  - Always one patient. The patient (and encounter, page size) come from the
    tool's own arguments; additional_params cannot set or override them.
  - One resource type. _include, _revinclude, _has, _contained and other
    result-shaping or cross-resource parameters are refused, so a search for an
    approved type cannot pull in types the agent may not read.
  - No chained parameters (a "." in the name), which search through references
    to other resources.
  - Values are strings, numbers or booleans, or short lists of them (repeated
    parameters such as a date range).

Error messages name the parameter, never its value: values can hold PHI.
"""

from __future__ import annotations

from typing import Any

# Parameters the tool sets from its own arguments.
RESERVED_PARAMS = frozenset({"patient", "subject", "encounter", "_count"})

# The only "_" parameters an agent may send. Each narrows or shapes the
# results of the one resource type searched; none reaches other resources.
ALLOWED_CONTROL_PARAMS = frozenset({"_id", "_lastUpdated", "_sort", "_elements", "_summary"})

MAX_PARAMS = 20
MAX_VALUES_PER_PARAM = 10
MAX_VALUE_LENGTH = 512

_Scalar = (str, int, float, bool)


class SearchPolicyError(ValueError):
    """A search parameter the policy refuses. The message names no values."""


def _as_text(value: Any, name: str) -> str:
    if not isinstance(value, _Scalar):
        raise SearchPolicyError(f"Search parameter '{name}': values must be strings or numbers")
    text = ("true" if value else "false") if isinstance(value, bool) else str(value)
    if not text or len(text) > MAX_VALUE_LENGTH:
        raise SearchPolicyError(
            f"Search parameter '{name}': values must be 1-{MAX_VALUE_LENGTH} characters"
        )
    return text


def check_additional_params(params: Any) -> dict[str, str | list[str]]:
    """
    The agent's additional search parameters, as query values, if the policy
    allows all of them. Raises SearchPolicyError naming the first one it refuses.
    """
    if params is None:
        return {}
    if not isinstance(params, dict):
        raise SearchPolicyError("additional_params must be an object of name: value pairs")
    if len(params) > MAX_PARAMS:
        raise SearchPolicyError(f"additional_params: at most {MAX_PARAMS} parameters")

    checked: dict[str, str | list[str]] = {}
    for name, value in params.items():
        if not isinstance(name, str) or not name or len(name) > 64:
            raise SearchPolicyError("additional_params: parameter names must be 1-64 characters")
        base = name.split(":", 1)[0]
        if base in RESERVED_PARAMS:
            raise SearchPolicyError(
                f"Search parameter '{base}' is set by the tool's own arguments "
                "(patient_id, count); it cannot be passed in additional_params"
            )
        if base.startswith("_") and base not in ALLOWED_CONTROL_PARAMS:
            raise SearchPolicyError(
                f"Search parameter '{base}' is not allowed: searches return one resource "
                f"type for one patient. Allowed control parameters: "
                f"{', '.join(sorted(ALLOWED_CONTROL_PARAMS))}"
            )
        if "." in name:
            raise SearchPolicyError(
                f"Chained search parameter '{name}' is not allowed: it searches other resources"
            )
        if isinstance(value, list):
            if not value or len(value) > MAX_VALUES_PER_PARAM:
                raise SearchPolicyError(
                    f"Search parameter '{name}': lists must have 1-{MAX_VALUES_PER_PARAM} values"
                )
            checked[name] = [_as_text(v, name) for v in value]
        else:
            checked[name] = _as_text(value, name)
    return checked
