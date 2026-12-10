# Changelog

All notable changes to EHR-MCP are documented here.

Format: [Keep a Changelog](https://keepachangelog.com/en/1.0.0/)  
Versioning: [Semantic Versioning](https://semver.org/spec/v2.0.0.html)

---

## [Unreleased]

### Added
- **AI Kill Switch Protocol enforcement (AT-006).** With `AKSP_ENFORCEMENT=required`, every tool call is checked against the agent's permissions in the AKSP agent registry before any FHIR request. Out-of-scope calls are refused, never reach the EHR, and halt the agent with a security alert. Fails closed: a gate error denies, and the server will not start if enforcement is required but not configured. Off by default for local development. Optional install: `ehr-mcp[killswitch]`.
- **Minimum necessary for `get_patient_context`.** Under enforcement, the bundle contains only the resource types the agent is permitted to read; withheld types are listed in `_withheld_by_scope` and do not halt the agent.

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
