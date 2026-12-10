# Changelog

All notable changes to EHR-MCP are documented here.

Format: [Keep a Changelog](https://keepachangelog.com/en/1.0.0/)  
Versioning: [Semantic Versioning](https://semver.org/spec/v2.0.0.html)

---

## [Unreleased]

### Fixed — the server did not start
- **Neither entry point ran the server.** `python main.py` called a method the MCP SDK does not have and crashed; `python -m ehr_mcp.server` (what `.mcp.json`, Claude Desktop and Cursor configs use) defined the server but never started it, and exited at once. Both now run the server over stdio. A test launches each as a real process and calls a tool through an MCP client.
- Logging honours `EHR_MCP_LOG_LEVEL` (or the existing `MCP_LOG_LEVEL`, which nothing read before) and goes to stderr.

### Added — resilience
- **Retry with backoff.** FHIR requests that fail with HTTP 429, 502, 503 or 504, a timeout or a dropped connection are retried up to `EHR_MCP_MAX_RETRIES` times (default 3), with exponential backoff and jitter, honouring `Retry-After` (capped at `EHR_MCP_RETRY_MAX_DELAY`, default 30 s). Only reads are retried; EHR-MCP makes no writes. On HTTP 401 the token is renewed once and the request retried.
- **Shared connection pool.** One HTTP connection pool per server instead of a new connection per request; closed when the server shuts down.
- **Parallel context assembly.** `get_patient_context` fetches its sections, and the Observation category and per-code searches, in parallel. At most `EHR_MCP_MAX_CONCURRENCY` FHIR requests (default 4) are in flight at once, across all calls. Results do not depend on which request finished first.
- Token refresh is serialized: parallel requests that find the token expired wait for one refresh.

### Added — audit log
- **One JSON audit record per tool call**, whatever the outcome (`success`, `incomplete`, `denied`, `invalid`, `error`): agent, tool, resource types, record count, duration, error, and the AKSP audit event ID. Never the patient ID: `patient_ref` is an HMAC-SHA256 under `EHR_MCP_AUDIT_HMAC_KEY`; `python -m ehr_mcp.audit ref <patient_id>` computes it for a search. Records go to the `ehr_mcp.audit` logger and, with `EHR_MCP_AUDIT_LOG_PATH`, an owner-only JSON-lines file. `EHR_MCP_AUDIT_REQUIRED=true` withholds a result whose record cannot be written.

### Added
- **Paging.** Context assembly follows the EHR's Bundle next-page links, up to `EHR_MCP_CONTEXT_MAX_PAGES` pages per search (default 10). A section still cut short is flagged `truncated`. Next links to another host, scheme or port are never followed, so the bearer token is only sent to the configured FHIR server; a repeated link stops paging. Single-resource tools still return the first page.

### Fixed — PHI
- **Patient IDs no longer reach the logs or error messages.** A failed tool call logged and returned `str(e)`; for a FHIR error that is the request URL, including `?patient=<id>`. Errors now give the HTTP status ("FHIR server returned HTTP 403 Forbidden"), "FHIR request timed out", the argument at fault, or the error type. Validation errors no longer echo input values.

### Fixed — security
- **`search_fhir` stays inside what the AT-006 gate approved.** The gate approves a search by resource type, but `additional_params` could drop or change the patient, raise `_count` past 100, chain through references, or add `_include`/`_revinclude`/`_has` to return other resource types. Now every search is for one patient (`patient_id` is required) and those parameters are refused before any FHIR request (`ehr_mcp/search_policy.py`). **Breaking:** `search_fhir` calls without `patient_id`, or with refused parameters, now fail.
- `search_fhir` on `Patient` searches by `_id` (Patient has no `patient` search parameter).

### Changed — tool output
- **Tool results are JSON.** They were Python reprs (single quotes, `None`, `True`) that agents could not parse reliably. Same content and shape; bundles use ISO 8601 strings for dates. **Breaking** for any client that parsed the repr.

### Fixed
- The server reported the MCP SDK's version as its own; it now reports the EHR-MCP package version (or `MCP_SERVER_VERSION`). `.mcp.json` no longer pins `MCP_SERVER_VERSION` to 0.1.0.
- Missing `SMART_TOKEN_URL`, `SMART_CLIENT_ID` or private key now fail with an error naming the setting, instead of a type error inside the JWT library.
- Vendor detection returned `None` when the server's metadata endpoint answered with an error status; it now returns "Unknown".

### Changed — CI
- CI runs ruff (over the package, tests and examples) and mypy (with the pydantic plugin) as a separate job; `make check` runs the same locally. The existing code was brought to zero findings, mostly mechanical type-annotation modernization.
- CI installs the AI Kill Switch Protocol from `main`, so the end-to-end enforcement and data-contract tests run on every change instead of being skipped.

## [0.3.0] — 2026-12-10

### Changed — bundle schema 2.0 (contract change)
- **No silent missing values.** `ClinicalContextBundle` now carries `schema_version` ("2.0"), `sections` (a status for every context resource type: `retrieved`, `none_returned`, `partial`, `retrieval_failed`, `withheld_by_scope`, `not_requested`, with counts, truncation and failed parts) and `completeness`. A failed fetch is no longer silently skipped. Agents must read `sections` and `completeness` before trusting an empty list.
- Every typed record carries `missing_required`: the required fields it lacks, based on US Core. Missing values are never defaulted.
- Observations carry `data_absent_reason` and `component` (blood pressure panels).

### Added
- **Per-agent required inputs.** Agents declare the data they must have in the AKSP registry (`required_inputs`), or per call. Each is checked on every `get_patient_context` call (LOINC code, value, final status, maximum age), including inside panels, with a targeted per-code search so paging or a failed category search does not hide a value. Missing inputs are named with a reason, `agent_must_abstain` is set, and AKSP records `INPUT_INCOMPLETE`. Not a halt.
- **Per-agent SMART scopes.** Under AKSP enforcement the token is requested only for the resource types the agent may read (v1 `.read` or v2 `.rs` via `SMART_SCOPE_STYLE`). `SMART_SCOPE` may narrow, never widen; the server refuses to start otherwise.
- Searches report truncation (a Bundle `next` link).
- `docs/fhir-data-contract.md`: the full contract. Use cases 7a and 7b.

### Fixed
- The default `SMART_SCOPE` lacked `AllergyIntolerance`, so the default context bundle's allergy search could be refused by the EHR.
- Package version was still 0.1.0; the server now reports the package version unless `MCP_SERVER_VERSION` is set.

### Added
- **AI Kill Switch Protocol enforcement (AT-006).** With `AKSP_ENFORCEMENT=required`, every tool call is checked against the agent's permissions in the AKSP agent registry before any FHIR request. Out-of-scope calls are refused, never reach the EHR, and halt the agent with a security alert. Fails closed: a gate error denies, and the server will not start if enforcement is required but not configured. Off by default for local development. Optional install: `ehr-mcp[killswitch]`.
- **Minimum necessary for `get_patient_context`.** Under enforcement, the bundle contains only the resource types the agent is permitted to read; withheld types have section status `withheld_by_scope` and do not halt the agent.

### Added
- **Typed vitals and labs in patient context.** `get_patient_context` takes `include_resources`; with `Observation` it returns typed vital signs and lab results, newest first. Closes the gap for risk-scoring agents such as PPH.
- `get_observations` takes an optional US Core `category` (`vital-signs`, `laboratory`); context assembly always searches by category, which some EHRs require.
- Vendor detection for **eClinicalWorks** and **athenahealth**, alongside Epic, Oracle Health and Meditech, with a fallback to the server address.

### Fixed — PHI
- Context assembly no longer writes `patient_id` or exception text to the logs.

### Added — documentation
- `docs/use-cases.md`: 11 use cases for reviewers, each with an implemented / partial / roadmap status. Linked from the README.

### Fixed
- README and CLAUDE.md overstated three behaviours. Corrected: there is no automatic retry or backoff yet (now on the roadmap); the token is refreshed 60 seconds before expiry, not 5 minutes; context resources are fetched one after another; and the server never calls OpenAI (the key is only for the LangChain example).
- `pyproject.toml` build backend (`setuptools.backends.legacy:build` does not exist), so the package can be installed.

## [0.2.0] — 2026-12-09

### Added
- CI now really installs dependencies and runs the test suite (the previous steps were placeholders that ran nothing)
- MIT LICENSE file (the README already stated MIT; the link was broken)
- Code of conduct, issue forms, pull-request template and weekly grouped Dependabot updates (minor and patch only)
- CI badge and a contributing-and-security section in the README

### Fixed
- Pinned `mcp` below 2.0: MCP 2.x removed the decorator API `server.py` uses, so a fresh install produced a server that failed at start-up
- Server tests call tools through the MCP request handlers, as a real client does; all 50 tests pass

### Changed
- One-click GitHub Codespaces setup: open the repo in the browser and run the tests with no install

## [0.1.0] — 2026-03-20

### Added
- **MCP Server** (`ehr_mcp/server.py`) — 9 MCP tools exposed via Model Context Protocol stdio transport
  - `get_patient_context` — Full `ClinicalContextBundle` assembly (primary tool)
  - `get_patient` — Single Patient FHIR resource
  - `get_conditions` — Active diagnoses with ICD-10 codes
  - `get_medications` — Active MedicationRequests with dosage
  - `get_observations` — Labs and vitals with LOINC codes
  - `get_allergies` — AllergyIntolerance resources with severity
  - `get_encounters` — Encounter history with type and dates
  - `get_diagnostic_reports` — Imaging and pathology reports
  - `search_fhir` — Raw FHIR R4 search for advanced agent use cases
- **SMART-on-FHIR Auth** (`ehr_mcp/auth.py`) — RS384 JWT Backend Services flow; token caching with pre-expiry refresh
- **FHIR R4 Client** (`ehr_mcp/fhir_client.py`) — Async `httpx`-based resource fetcher; vendor normalization layer
- **Clinical Context Packager** (`ehr_mcp/context_packager.py`) — Concurrent resource assembly via `asyncio.gather`; optional OpenAI plain-language summary
- **Pydantic v2 Schemas** (`ehr_mcp/schemas.py`) — Typed data contracts: `ClinicalContextBundle`, `PatientContextRequest`, `ResourceSearchParams`, `FHIRResourceType`, `MCPToolResult`
- **Docker support** — `Dockerfile` + `docker-compose.yml` for containerized deployment
- **Claude Desktop integration** — `claude_desktop_config.json` example in README
- **Cursor / Windsurf integration** — `.cursor/mcp.json` config example in README
- **Framework compatibility** — LangGraph, LangChain, CrewAI, AutoGen via `langchain-mcp-adapters`
- **Epic Sandbox tested** — Validated against `fhir.epic.com` R4 endpoint
- **Academic citation** — Aligned with arXiv:2509.15957 (EHR-MCP real-world evaluation)
- **CLAUDE.md** — AI assistant context file for Claude, Cursor, and Windsurf
- **Makefile** — `install`, `install-dev`, `run`, `test`, `lint`, `format`, `clean`, `docker-build`, `docker-run`, `keys`
- **`.mcp.json`** — MCP server configuration for tool-aware AI assistants

### Architecture
- Vendor-agnostic FHIR abstraction via `FHIR_BASE_URL` env var
- PHI never logged at INFO level or above
- Backend Services auth only — no user-facing OAuth flows
- Framework-agnostic server — no LangChain/LangGraph imports in `server.py`

### Known Limitations
- Cerner (Oracle Health) and Meditech Expanse not yet validated (planned)
- Bidirectional FHIR write support not yet implemented
- `Coverage` + `Claim` tools for prior auth workflows pending
- No OpenAPI/REST transport — stdio only in this release

---

## Roadmap

- [x] `v0.2.0` — `requirements-dev.txt` + `pyproject.toml` + `pytest` test suite + CI badge
- [ ] `v0.3.0` — Epic sandbox end-to-end integration test suite
- [ ] `v0.3.0` — Cerner (Oracle Health) validation
- [ ] `v0.3.0` — Bidirectional write support (`Task`, `Communication`, `ServiceRequest`)
- [ ] `v0.4.0` — `Coverage` + `Claim` tools for prior auth workflows
- [ ] `v0.5.0` — OpenAPI spec + REST transport option

---

*Part of The Faulkner Group's healthcare agentic AI portfolio → [github.com/jsfaulkner86](https://github.com/jsfaulkner86)*
