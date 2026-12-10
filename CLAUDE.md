# CLAUDE.md — EHR-MCP

This file gives Claude, Cursor, Windsurf, and other AI coding assistants full context about this codebase. Read this before making any changes.

---

## What This Project Is

**EHR-MCP** is a Model Context Protocol (MCP) server that provides a vendor-agnostic FHIR R4 integration layer for healthcare AI agents. It eliminates the 2–4 week EHR integration tax every clinical AI team pays by providing a reusable, typed, auth-handling protocol layer.

Built and maintained by [The Faulkner Group](https://thefaulknergroupadvisors.com) — Epic-to-Agentic Healthcare AI Architects.

**Core value proposition:**
- An agent calls `get_patient_context(patient_id)`
- EHR-MCP handles SMART-on-FHIR auth (RS384 JWT), FHIR R4 resource fetching, vendor normalization
- The agent receives a typed `ClinicalContextBundle` — not raw FHIR JSON

---

## Architecture

```
Agent (LangGraph / CrewAI / LangChain / AutoGen)
        │
        │  MCP Tool Call
        ▼
   ehr_mcp/server.py          ← MCP server entry point, tool router
        │
        ├── ehr_mcp/auth.py              ← SMART-on-FHIR RS384 JWT auth
        ├── ehr_mcp/fhir_client.py       ← FHIR R4 resource fetcher
        ├── ehr_mcp/context_packager.py  ← ClinicalContextBundle assembly
        └── ehr_mcp/schemas.py           ← Pydantic v2 data contracts
```

**Entry points:**
- `main.py` — runs the MCP server via stdio
- `python -m ehr_mcp.server` — module-level entry (used by Claude Desktop / Cursor configs)

---

## Module Reference

### `ehr_mcp/server.py`
Defines all 9 MCP tools exposed to agent frameworks. Uses `mcp.server.Server` with `@server.list_tools()` and `@server.call_tool()` decorators. Tool routing is a straight `if/elif` block — keep it that way unless tools exceed ~15. Error handling wraps every tool call with a structured `MCPToolResult(success=False, error=...)` fallback.

**Tools registered:**
| Tool | Purpose |
|---|---|
| `get_patient_context` | Primary tool — full `ClinicalContextBundle` |
| `get_patient` | Single Patient FHIR resource |
| `get_conditions` | Active diagnoses (ICD-10) |
| `get_medications` | Active MedicationRequests |
| `get_observations` | Labs + vitals (LOINC) |
| `get_allergies` | AllergyIntolerance resources |
| `get_encounters` | Encounter history |
| `get_diagnostic_reports` | Imaging, pathology reports |
| `search_fhir` | Raw FHIR search: one type, one patient (search policy) |

### `ehr_mcp/auth.py`
Implements [SMART on FHIR Backend Services](https://hl7.org/fhir/smart-app-launch/backend-services.html). Generates RS384-signed JWT assertions and exchanges them for Bearer tokens. Handles token caching and refreshes the token 60 seconds before it expires (the JWT assertion itself is valid for 5 minutes). No user login — system-to-system only.

**Key class:** `SMARTAuthClient`
- `get_access_token()` → cached Bearer token string
- Token refresh is automatic; callers do not manage token lifecycle

### `ehr_mcp/fhir_client.py`
Async FHIR R4 resource fetcher. One shared `httpx.AsyncClient` connection pool per `FHIRClient` (closed by the server's lifespan via `aclose()`). All methods are `async`. Injects the Bearer token on every request. Every GET goes through `_get()`: retries 429/502/503/504, timeouts and dropped connections with backoff (honours `Retry-After`), renews the token once on 401, and holds a slot of the concurrency cap (`EHR_MCP_MAX_CONCURRENCY`) while in flight. Never bypass `_get()` for a FHIR request.

**Key class:** `FHIRClient`
- `get_patient(patient_id)` → raw FHIR Patient dict
- `get_conditions(patient_id, count)` → list of Condition dicts
- `get_medications / get_observations / get_allergies / get_encounters / get_diagnostic_reports` — same pattern
- `search_resources(params, max_pages=1)` → `SearchResults` (a list of resources across the pages fetched; `.truncated` set when the server still has more). Follows Bundle `next` links only on the configured host, never another, and stops on a repeated link. Context assembly passes `EHR_MCP_CONTEXT_MAX_PAGES` (default 10); single-resource tools stay first-page
- `get_observations(patient_id, count, category=None, loinc_code=None)` → US Core patient+category or patient+code search

### `ehr_mcp/context_packager.py`
Assembles individual FHIR resources into a typed `ClinicalContextBundle`. Fetches the requested resource types in parallel (`asyncio.gather`; the FHIR client caps requests in flight); a resource that fails is marked `retrieval_failed` in `bundle.sections`, never silently skipped. Also provides `summarize(bundle)`, which builds a plain-language summary string locally from the bundle (no external LLM call); it starts with `INCOMPLETE DATA` when the agent must abstain.

**Key class:** `ClinicalContextPackager`
- `build_context(request, withheld_by_scope=(), required_inputs=None)` → `ClinicalContextBundle`
- `summarize(bundle: ClinicalContextBundle)` → `str`

### `ehr_mcp/contract.py`
The data contract (schema 2.0): no silent missing values. `REQUIRED_FIELDS` per resource (US Core based), `check_record()` / `annotate_record()` set `missing_required`, `RequiredInput` (same format as the AKSP registry's `required_inputs`), and `assess_completeness()` builds `bundle.completeness`. Rules are vendor-neutral. Spec: `docs/fhir-data-contract.md`.

### `ehr_mcp/audit.py`
One JSON audit record per tool call, written by the `call_tool` wrapper in `server.py` whatever the outcome. Never the raw patient ID: `patient_ref` is an HMAC with `EHR_MCP_AUDIT_HMAC_KEY`. A new tool gets audited automatically; set `ctx.outcome` through `ok()`/`fail()` in the handler.

### `ehr_mcp/search_policy.py`
Rules for agent-supplied search parameters (`search_fhir`). Keeps a search to one resource type for one patient: refuses `_include`, `_revinclude`, `_has` and other cross-resource parameters, chained parameters, and overrides of tool-owned parameters. Messages name the parameter, never its value.

### `ehr_mcp/smart_scopes.py`
Per-agent SMART scopes under AKSP enforcement: read-only `system/<Type>.read` (or v2 `.rs`) for exactly the types the agent may read. `SMART_SCOPE` may narrow, never widen; the server refuses to start otherwise.

### `ehr_mcp/schemas.py`
All Pydantic v2 models. This is the data contract layer — do not change field names without versioning.

**Key models:**
- `ClinicalContextBundle` — the primary output contract (`schema_version` "2.0", `sections`, `completeness`)
- `SectionStatus`, `SectionInfo`, `MissingInput`, `Completeness` — the no-silent-missing contract
- `PatientContextRequest` — input validation for `get_patient_context`
- `ResourceSearchParams` — input for `search_fhir`; `patient_id` required, `additional_params` checked by `ehr_mcp/search_policy.py`
- `FHIRResourceType` — enum of valid FHIR resource type strings
- `MCPToolResult` — standardized error/success wrapper

---

## Environment Variables

```env
# Required
FHIR_BASE_URL=https://fhir.epic.com/interconnect-fhir-oauth/api/FHIR/R4
SMART_TOKEN_URL=https://fhir.epic.com/interconnect-fhir-oauth/oauth2/token
SMART_CLIENT_ID=your_client_id
SMART_PRIVATE_KEY_PATH=./keys/private_key.pem

# Optional
MCP_SERVER_NAME=ehr-mcp
SMART_SCOPE=...                # without enforcement; under enforcement it may only narrow the derived scopes
SMART_SCOPE_STYLE=v1           # v1 (system/X.read) or v2 (system/X.rs) for derived scopes
OPENAI_API_KEY=your_key_here   # Only for examples/langchain_example.py; the server never calls OpenAI
AKSP_ENFORCEMENT=disabled      # required in any PHI deployment (AT-006 scope gate)
AKSP_AGENT_ID=agt-001          # set by the deployment, never by the agent
AKSP_AGENT_REGISTRY_PATH=...   # AKSP agents/agent-registry.yaml
EHR_MCP_AUDIT_HMAC_KEY=...     # secret, 32+ bytes: patient references in audit records
EHR_MCP_AUDIT_LOG_PATH=...     # JSON-lines audit file (owner-only)
EHR_MCP_AUDIT_REQUIRED=false   # true: withhold results if the audit record cannot be written
EHR_MCP_MAX_RETRIES=3          # retries for 429/502/503/504, timeouts, dropped connections
EHR_MCP_MAX_CONCURRENCY=4      # FHIR requests in flight at once, across all calls
EHR_MCP_LOG_LEVEL=INFO         # logs go to stderr; stdout carries the MCP protocol
```

Copy `.env.example` to `.env`. Never commit `.env` or private key files.

---

## Development Setup

```bash
git clone https://github.com/jsfaulkner86/ehr-mcp
cd ehr-mcp
python -m venv venv && source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Add your SMART-on-FHIR credentials to .env
make run
```

For development with test dependencies:
```bash
pip install -r requirements-dev.txt
make test
```

---

## Key Patterns & Conventions

- **Async-first:** All I/O operations are `async`. Do not introduce synchronous HTTP calls.
- **Pydantic v2:** All data contracts use `BaseModel`. Use `model_dump()` not `.dict()`.
- **Config via env:** No hardcoded URLs, credentials, or client IDs anywhere in source.
- **Error handling:** Every MCP tool call is wrapped in try/except. Failures return `MCPToolResult(success=False, error=_error_message(e))` — never raise unhandled exceptions to the agent. Never use `str(e)` in a result or a log: httpx errors carry the request URL (with the patient ID) and pydantic errors carry input values.
- **Output:** Tool results are JSON text (`_text()` in `server.py`), never a Python repr.
- **Checks:** `make check` runs ruff, mypy and the tests, as CI does. Keep all three clean.
- **Token management:** Never call FHIR endpoints directly without going through `FHIRClient`. Auth is managed internally — don't bypass it.
- **Vendor normalization:** FHIR quirks are handled inside `fhir_client.py`. Don't add vendor-specific logic in `server.py`.

---

## PHI & Security Constraints

⚠️ **This server handles Protected Health Information (PHI).** Before making changes:

- Do **not** log `patient_id`, resource content, or any clinical data at INFO level or above
- Do **not** add any caching layer that persists PHI to disk
- Audit records never hold the raw patient ID, resource content or `str(e)`: only the HMAC `patient_ref` and messages from `_error_message()`
- Never write to stdout from the server: it carries the MCP protocol. Logs go to stderr
- Every tool call passes the AI Kill Switch Protocol AT-006 gate (`ehr_mcp/killswitch.py`) at the top of `call_tool`, before any FHIR request. Keep it first. A new tool needs an entry in `TOOL_RESOURCES` or it is denied as out of scope. Never put patient IDs or arguments into a gate action.
- The `search_fhir` tool returns raw FHIR — route through `healthcare-compliance-guardrail` in production pipelines
- `search_fhir` is one resource type for one patient. Do not loosen `ehr_mcp/search_policy.py` (no `_include`/`_revinclude`/`_has`, no chaining, no override of `patient`/`subject`/`encounter`/`_count`): the AT-006 gate approves a search by its type only
- Private key files (`*.pem`) must never be committed — `.gitignore` enforces this
- All Bearer tokens are in-memory only and expire; do not persist them
- HIPAA-aligned handling is assumed — add a BAA before connecting to any live EHR endpoint

---

## EHR Compatibility

Design and test for all four: **Epic, Oracle Health (Cerner), eClinicalWorks and athenahealth**. Never assume Epic-only behaviour.

| Platform | Status |
|---|---|
| Epic | ✅ Manually tested in sandbox; vendor detected |
| Oracle Health (Cerner) | 🔲 Vendor detected; untested. Some system accounts use client secrets, which EHR-MCP does not support yet |
| eClinicalWorks | 🔲 Vendor detected; untested. Per-practice activation |
| athenahealth | 🔲 Vendor detected; untested |
| Meditech Expanse | 🔲 Vendor detected; planned |
| Any FHIR R4 server | ✅ Via `FHIR_BASE_URL` |

Vendor detection lives in `identify_vendor()` in `fhir_client.py`. Observation searches must send a US Core `category` (`vital-signs`, `laboratory`); some vendors reject searches without one.

Epic sandbox: [fhir.epic.com](https://fhir.epic.com) — free dev registration.

---

## Related Repos (Healthcare Agent Portfolio)

EHR-MCP is the shared data layer. These agents consume it:

- [`clinical-triage-agent`](https://github.com/jsfaulkner86/clinical-triage-agent)
- [`pph-risk-scoring-agent`](https://github.com/jsfaulkner86/pph-risk-scoring-agent)
- [`prior-auth-research-agent`](https://github.com/jsfaulkner86/prior-auth-research-agent)
- [`healthcare-compliance-guardrail`](https://github.com/jsfaulkner86/healthcare-compliance-guardrail)

---

## What NOT to Do

- Do not refactor the tool router in `server.py` to a registry/dispatch pattern unless tool count exceeds 15 — the current `if/elif` is intentionally readable
- Do not add user-facing OAuth flows — this is backend services auth only
- Do not change `ClinicalContextBundle` field names without a schema version bump (`BUNDLE_SCHEMA_VERSION` in `schemas.py`)
- Do not fill a missing value with a default (`"unknown"`, `0`, `False`): leave it `None` and let `missing_required` name it
- Do not swallow a fetch failure: every section must end with a status in `bundle.sections`
- Do not add vendor-specific rules to `contract.py`; vendor differences belong in `fhir_client.py`
- Do not let a call's `required_inputs` remove or relax the agent's registry inputs
- Do not add synchronous `requests` calls — everything is `httpx` async
- Do not add framework-specific imports to `server.py` — it must stay framework-agnostic

---

*EHR-MCP — The Faulkner Group · [thefaulknergroupadvisors.com](https://thefaulknergroupadvisors.com)*
