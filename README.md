<div align="center">

<br />

# ⚕️ EHR-MCP

**Every healthcare AI team builds the same EHR integration layer from scratch.**  
**SMART-on-FHIR auth. FHIR R4 client. Vendor normalization. Data contract.**  
**Every. Single. Team.**

EHR-MCP is that layer — **built once, reusable across every agent in your stack.**  
One protocol. Any EHR. Any agent framework.

<br />

[![GitHub Stars](https://img.shields.io/github/stars/jsfaulkner86/ehr-mcp?style=flat-square&logo=github&color=yellow)](https://github.com/jsfaulkner86/ehr-mcp/stargazers)
[![GitHub Forks](https://img.shields.io/github/forks/jsfaulkner86/ehr-mcp?style=flat-square&logo=github&color=blue)](https://github.com/jsfaulkner86/ehr-mcp/network/members)
[![GitHub Issues](https://img.shields.io/github/issues/jsfaulkner86/ehr-mcp?style=flat-square&logo=github&color=orange)](https://github.com/jsfaulkner86/ehr-mcp/issues)

<br />

[![Python](https://img.shields.io/badge/Python-3.11+-3776AB?style=flat-square&logo=python&logoColor=white)](https://python.org)
[![FHIR R4](https://img.shields.io/badge/FHIR-R4-FF6B35?style=flat-square)](https://hl7.org/fhir/R4/)
[![MCP](https://img.shields.io/badge/Model%20Context%20Protocol-Compatible-6B46C1?style=flat-square)](https://modelcontextprotocol.io)
[![SMART on FHIR](https://img.shields.io/badge/SMART--on--FHIR-Backend%20Services-0EA5E9?style=flat-square)](https://hl7.org/fhir/smart-app-launch/backend-services.html)
[![Epic](https://img.shields.io/badge/Epic-Sandbox%20Tested-C8102E?style=flat-square)](#ehr-compatibility)
[![Docker](https://img.shields.io/badge/Docker-Ready-2496ED?style=flat-square&logo=docker&logoColor=white)](#docker)
[![Claude Desktop](https://img.shields.io/badge/Claude%20Desktop-Compatible-D97706?style=flat-square)](#claude-desktop)
[![Cursor](https://img.shields.io/badge/Cursor-Compatible-000000?style=flat-square)](#cursor--windsurf)
[![arXiv](https://img.shields.io/badge/arXiv-2509.15957-b31b1b?style=flat-square)](https://doi.org/10.48550/arXiv.2509.15957)
[![License](https://img.shields.io/badge/License-MIT-gray?style=flat-square)](LICENSE)
[![CI](https://github.com/jsfaulkner86/ehr-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/jsfaulkner86/ehr-mcp/actions/workflows/ci.yml)

<br />

[MCP Tool Reference](#mcp-tool-reference) · [ClinicalContextBundle](#clinicalcontextbundle) · [Try it](#try-it-in-your-browser) · [Quick Start](#getting-started) · [Agent Integration](#connecting-an-agent) · [Roadmap](#roadmap)

<br />

</div>

---

## The Problem Every Healthcare AI Team Has

I’ve watched this happen across enterprise Epic health system deployments. A team decides to build a clinical AI agent. They have an LLM. They have a workflow. Then they hit the EHR integration wall:

> SMART-on-FHIR app registration. RS384 JWT key pair generation. Token exchange implementation. FHIR R4 resource fetching. Vendor-specific quirk normalization. A typed data contract that downstream agents can actually work with.

That’s 2–4 weeks of infrastructure work before a single agent prompt is written. And every team at every health system in every agentic AI product company is doing it **from scratch**.

EHR-MCP is the protocol layer that eliminates that work. Your agent calls `get_patient_context(patient_id)`. It gets back a typed `ClinicalContextBundle`. The auth, the FHIR parsing, the vendor normalization — handled.

---

## Use Cases

**[Use cases →](./docs/use-cases.md)**: 11 scenarios, from giving a new agent EHR access to minimum necessary context per agent. Each one states what is implemented, what is partial and what is on the roadmap, plus what EHR-MCP is *not*.

---

## How It Works

```
Agent (LangGraph / CrewAI / LangChain / AutoGen)
        │
        │  MCP Tool Call: get_patient_context(patient_id)
        ▼
   ┌─────────────────────────────────────────┐
   │            EHR-MCP Server               │
   │                                         │
   │  ┌─ SMART-on-FHIR Auth (RS384 JWT) ──┐  │
   │  ├─ FHIR R4 Resource Fetch ──────────┤  │
   │  └─ ClinicalContextBundle Assembly ──┘  │
   └─────────────────────────────────────────┘
        │
        ▼
   Structured ClinicalContextBundle → returned to agent
```

```mermaid
flowchart TD
    A["Agent\nLangGraph · CrewAI · LangChain · AutoGen"] -->|MCP Tool Call| B["EHR-MCP Server\nserver.py"]
    B --> C{Tool Router}
    C -->|get_patient_context| D["ClinicalContextPackager\ncontext_packager.py"]
    C -->|"get_patient / get_conditions\nget_medications / get_observations\nget_allergies / get_encounters\nget_diagnostic_reports"| E["FHIRClient\nfhir_client.py"]
    C -->|search_fhir| E
    D --> E
    E --> F["SMART-on-FHIR Auth\nauth.py\nRS384 JWT → Bearer Token"]
    F --> G[("FHIR R4 Server\nEpic · Cerner · Any")]
    G -->|FHIR Resources| E
    E -->|Assembled Bundle| D
    D -->|ClinicalContextBundle| B
    B -->|TextContent| A
```

---

## MCP Tool Reference

| Tool | FHIR Resource(s) | Description |
|---|---|---|
| `get_patient_context` | Bundle | Full clinical context bundle, the primary tool for any workflow agent. Default: Patient, Condition, MedicationRequest, AllergyIntolerance. Add `Observation` (typed vitals and labs, newest first), `Encounter` or `DiagnosticReport` with `include_resources` |
| `get_patient` | `Patient` | Demographics, identifiers, contact info |
| `get_conditions` | `Condition` | Active diagnoses with ICD-10 codes |
| `get_medications` | `MedicationRequest` | Active prescriptions with dosage and prescriber |
| `get_observations` | `Observation` | Labs and vitals with LOINC codes and values. Optional `category`: `vital-signs` or `laboratory` (some EHRs require it) |
| `get_allergies` | `AllergyIntolerance` | Allergy list with reaction severity |
| `get_encounters` | `Encounter` | Visit history with type, class, and dates |
| `get_diagnostic_reports` | `DiagnosticReport` | Imaging, pathology, and procedure reports |
| `search_fhir` | Any `FHIRResourceType` | Raw FHIR search for one resource type and one patient (`patient_id` required). `additional_params` cannot override the patient, chain, or pull other types (`_include`, `_revinclude`, `_has`) |

Every tool returns JSON text. Failures return `{"success": false, "error": "..."}`; error messages and logs give the HTTP status or error type, never the request URL or input values, so no patient ID reaches the logs.

---

## ClinicalContextBundle

Every `get_patient_context` call returns a typed `ClinicalContextBundle` — a Pydantic v2 model that gives downstream agents a **consistent, predictable data contract** regardless of which EHR vendor is on the other end.

```python
class ClinicalContextBundle(BaseModel):
    schema_version: str                       # "2.0"
    patient_id: str
    patient: Optional[PatientResource]
    conditions: List[ConditionResource]
    medications: List[MedicationResource]
    allergies: List[AllergyResource]
    observations: List[ObservationResource]   # vitals and labs, newest first
    encounters: List[EncounterResource]
    diagnostic_reports: List[DiagnosticReportResource]
    vendor: Optional[str]                     # EHR vendor detected from FHIR metadata
    fhir_version: str                         # "R4"
    sections: dict[str, SectionInfo]          # why each section holds what it holds
    completeness: Completeness                # are the agent's required inputs all present?
```

> Agents receive a **normalized bundle**, not raw FHIR JSON. Vendor normalization happens inside EHR-MCP — not inside every agent.

### No silent missing values

Like cardinality in a FHIR profile, enforced on what agents receive ([full contract](docs/fhir-data-contract.md#no-silent-missing-values-schema-20)):

- **Every section has a status:** `retrieved`, `none_returned`, `partial`, `retrieval_failed`, `withheld_by_scope` or `not_requested`. An empty list always says why.
- **Every record names the required fields it lacks** (`missing_required`), based on US Core. Nothing is defaulted.
- **Every agent's required inputs are checked.** An agent declares what it must have (for a PPH score: systolic BP, heart rate, hemoglobin, each with a maximum age) in its AI Kill Switch Protocol registry entry. If any is missing, stale, not final or unavailable, `completeness.agent_must_abstain` is true, the missing inputs are named, and the gap is audited.

---

## Authentication

EHR-MCP implements [SMART on FHIR Backend Services](https://hl7.org/fhir/smart-app-launch/backend-services.html) — the standard for system-to-system EHR access used by Epic, Cerner, and most FHIR R4-compliant platforms.

- **Auth flow:** RS384 JWT assertion → token exchange → Bearer token on all FHIR requests
- **No user login required** — designed for backend agent workflows
- **Epic-compatible** — aligns with Epic’s Non-Patient-Facing App registration requirements
- **Per-agent scopes** — under AI Kill Switch Protocol enforcement the token is requested only for the resource types that agent may read (`system/Observation.read`, or SMART v2 `system/Observation.rs` with `SMART_SCOPE_STYLE=v2`). A configured `SMART_SCOPE` may narrow this, never widen it: the server refuses to start otherwise. This is a second lock at the EHR, independent of the gate. Some EHRs grant what the app registration allows whatever is requested, so **register one client ID per agent** with only the APIs it needs

---

## EHR Compatibility

| EHR | Market | FHIR R4 API | Backend (system-to-system) login | EHR-MCP status |
|---|---|:---:|---|---|
| **Epic** | Hospitals and ambulatory | ✅ | SMART Backend Services, RS384 JWT: supported by EHR-MCP | Vendor detected. Manually tested against the Epic sandbox |
| **Oracle Health** (Cerner) | Hospitals | ✅ | System accounts in Oracle's Code Console. Oracle's docs describe client secrets for confidential apps; JWT assertions are reported by developers but not confirmed here | Vendor detected. Not yet tested. **Gap:** EHR-MCP supports JWT login only, not client secrets |
| **eClinicalWorks** | Ambulatory | ✅ | Backend apps register on the eCW developer portal and are activated per practice. JWT login per third-party guides, not confirmed here | Vendor detected. Not yet tested |
| **athenahealth** | Ambulatory | ✅ | JWT client assertion per third-party API listings, not confirmed against athenahealth's docs | Vendor detected. Not yet tested |
| Meditech Expanse | Hospitals | ✅ | Not yet researched | Vendor detected. Planned |
| Any FHIR R4 server | — | ✅ | SMART Backend Services | Via `FHIR_BASE_URL` |

All four major vendors offer certified FHIR R4 APIs. **How a backend app logs in, and whether it may read one patient's chart with system-level access, varies by vendor and must be confirmed during each registration.** Ambulatory vendors such as eClinicalWorks and athenahealth typically need per-practice activation and practice-specific endpoints, so plan one configuration per practice.

---

## Try it in your browser

[![Open in GitHub Codespaces](https://github.com/codespaces/badge.svg)](https://codespaces.new/jsfaulkner86/ehr-mcp?quickstart=1)

Click **Open in GitHub Codespaces** (a free GitHub account is needed; it runs on your own account's free monthly hours). Everything installs automatically. When the terminal appears, run the test suite, which needs no EHR credentials:

```bash
python -m pytest -q
```

To call a real FHIR server, copy `.env.example` to `.env` and add credentials for a public sandbox you registered yourself. Never use real patient data.

## Getting Started

Choose your install method:

<details open>
<summary><b>🐍 Python (pip)</b></summary>

```bash
git clone https://github.com/jsfaulkner86/ehr-mcp
cd ehr-mcp
python -m venv venv
source venv/bin/activate  # Windows: venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
python main.py
```

</details>

<details>
<summary><b>🐳 Docker</b></summary>

```bash
docker build -t ehr-mcp .
docker run --env-file .env ehr-mcp
```

Or with Docker Compose:

```yaml
# docker-compose.yml
services:
  ehr-mcp:
    build: .
    env_file: .env
    stdin_open: true
    tty: true
```

```bash
docker compose up
```

</details>

<details>
<summary><b>🤖 Claude Desktop</b></summary>

Add to your `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "ehr-mcp": {
      "command": "python",
      "args": ["-m", "ehr_mcp.server"],
      "cwd": "/path/to/ehr-mcp",
      "env": {
        "FHIR_BASE_URL": "https://fhir.epic.com/interconnect-fhir-oauth/api/FHIR/R4",
        "SMART_TOKEN_URL": "https://fhir.epic.com/interconnect-fhir-oauth/oauth2/token",
        "SMART_CLIENT_ID": "your_client_id",
        "SMART_PRIVATE_KEY_PATH": "/path/to/private_key.pem"
      }
    }
  }
}
```

Restart Claude Desktop. You’ll see EHR tools available in the tool picker.

</details>

<details>
<summary><b>🖥️ Cursor / Windsurf</b></summary>

Add to your MCP config (`.cursor/mcp.json` or `.codeium/windsurf/mcp_config.json`):

```json
{
  "mcpServers": {
    "ehr-mcp": {
      "command": "python",
      "args": ["-m", "ehr_mcp.server"],
      "cwd": "/path/to/ehr-mcp",
      "env": {
        "FHIR_BASE_URL": "your_fhir_base_url",
        "SMART_TOKEN_URL": "your_token_url",
        "SMART_CLIENT_ID": "your_client_id",
        "SMART_PRIVATE_KEY_PATH": "/path/to/private_key.pem"
      }
    }
  }
}
```

Reload your editor. EHR-MCP tools will be available to your AI coding assistant.

</details>

### Environment Variables

```env
FHIR_BASE_URL=https://fhir.epic.com/interconnect-fhir-oauth/api/FHIR/R4
SMART_TOKEN_URL=https://fhir.epic.com/interconnect-fhir-oauth/oauth2/token
SMART_CLIENT_ID=your_client_id
SMART_PRIVATE_KEY_PATH=./keys/private_key.pem
MCP_SERVER_NAME=ehr-mcp
OPENAI_API_KEY=your_key_here   # Only for examples/langchain_example.py; the server never calls OpenAI
AKSP_ENFORCEMENT=required      # AI Kill Switch Protocol scope gate (see below)
AKSP_AGENT_ID=agt-001          # the registered agent this server instance serves
```

### AI Kill Switch Protocol enforcement

With `AKSP_ENFORCEMENT=required`, every tool call is checked against the calling agent's permissions in the [AI Kill Switch Protocol](https://github.com/jsfaulkner86/ai-killswitch-protocol) agent registry **before** any FHIR request is made (trigger AT-006). An out-of-scope call is refused, never reaches the EHR, halts the agent and raises a security alert.

- Run one EHR-MCP instance per agent and set `AKSP_AGENT_ID` in its deployment config. The agent never supplies its own identity.
- **Minimum necessary:** `get_patient_context` returns only the resource types the agent is permitted to read; the rest have section status `withheld_by_scope`. Withholding is not a violation. An agent with no access to the Patient resource is denied outright.
- **Required inputs:** the agent's `required_inputs` from the registry are checked on every `get_patient_context` call; gaps are audited as `INPUT_INCOMPLETE`.
- **Scoped token:** the SMART scope is derived from the agent's permissions (see Authentication).
- With enforcement required, the server refuses to start if the AKSP package or `AKSP_AGENT_ID` is missing, if the agent may read no resource type, or if `SMART_SCOPE` asks for more than the agent's permissions. The default (`disabled`) is for local development only.

**Epic FHIR Sandbox:** [fhir.epic.com](https://fhir.epic.com) — free registration, full R4 resource access for development.

---

## Connecting an Agent

```python
# LangGraph + langchain-mcp-adapters
from langchain_mcp_adapters.client import MultiServerMCPClient

async with MultiServerMCPClient({
    "ehr": {
        "command": "python",
        "args": ["-m", "ehr_mcp.server"],
        "transport": "stdio",
    }
}) as client:
    tools = client.get_tools()
    # tools now includes get_patient_context, get_conditions, etc.
    # Works identically with CrewAI, LangChain, AutoGen
```

Any MCP-compatible agent framework connects the same way — no framework-specific integration code required.

---

## Use It With These Agents

EHR-MCP is the shared data layer for the healthcare agent portfolio. Any agent that needs patient context calls in through here:

| Agent | Integration Point |
|---|---|
| [`clinical-triage-agent`](https://github.com/jsfaulkner86/clinical-triage-agent) | Patient context for acuity classification |
| [`pph-risk-scoring-agent`](https://github.com/jsfaulkner86/pph-risk-scoring-agent) | Live vitals + labs for risk scoring |
| [`prior-auth-research-agent`](https://github.com/jsfaulkner86/prior-auth-research-agent) | Diagnosis + medication context for auth criteria |
| [`healthcare-compliance-guardrail`](https://github.com/jsfaulkner86/healthcare-compliance-guardrail) | PHI-safe patient context delivery |
| Your custom agent | Any MCP-compatible framework |

---

## Academic Validation

This implementation was inspired by peer-reviewed research validating LLM + EHR-MCP in a live hospital environment:

> **EHR-MCP: Real-world Evaluation of Clinical Information Retrieval by Large Language Models via Model Context Protocol**  
> Masayoshi et al. — *arXiv:2509.15957* — [https://doi.org/10.48550/arXiv.2509.15957](https://doi.org/10.48550/arXiv.2509.15957)

Their study demonstrated near-perfect MCP tool selection accuracy using GPT-4.1 + LangGraph ReAct in a live hospital EHR. This repository extends that concept with vendor-agnostic FHIR abstraction, SMART Backend Services auth, multi-framework compatibility, and a fully open-source implementation.

---

## Known Failure Modes

Production healthcare AI needs an honest failure mode table. Here’s mine.

| Failure Mode | Impact | Mitigation |
|---|---|---|
| Epic FHIR rate limiting or a slow resource | Bundle assembly delays or gaps under load | HTTP 429, 502, 503, 504, timeouts and dropped connections are retried with exponential backoff, honouring `Retry-After` (`EHR_MCP_MAX_RETRIES`, default 3). At most `EHR_MCP_MAX_CONCURRENCY` (default 4) FHIR requests are in flight at once, across all calls. Context sections are fetched in parallel within that cap. A section still failing is marked `retrieval_failed` and the rest of the bundle is returned; an agent's required input in that section is reported missing |
| Incomplete or stale data presented as complete | Agent scores from partial data | Section status, `missing_required` per record and per-agent required inputs; `agent_must_abstain` when anything is missing |
| More records than one page | Older records silently absent | Context assembly follows the server's next-page links, up to `EHR_MCP_CONTEXT_MAX_PAGES` (default 10) per search; a section still cut short is flagged `truncated`. Next links to another host are never followed, so the token stays with the configured server. Single-resource tools return the first page |
| RS384 token expiry during long agent session | Silent FHIR auth failure | Cached token refreshed automatically 60 seconds before it expires; one refresh at a time; a token the EHR rejects (HTTP 401) is replaced once and the request retried |
| No record of which agent read which patient | Cannot answer an access audit | One JSON audit record per tool call (agent, tool, resource types, outcome, timing, AKSP audit ID), with a keyed patient reference instead of the patient ID. See [Audit log](#audit-log) |
| Vendor FHIR quirks (non-standard resource shapes, required search parameters) | Normalization failures or rejected searches | Observation searches use the US Core patient+category form that certified EHRs must support. Vendor-specific adapters on the roadmap; only Epic has been tested so far |
| Vendor login differences (JWT vs client secret) | Cannot obtain a token | JWT login only today; client-secret support needed for some Oracle Health registrations (roadmap) |
| Agent requests data outside its approved scope | Unauthorized PHI access | `AKSP_ENFORCEMENT=required`: AT-006 gate denies the call before any FHIR request and halts the agent |
| PHI in raw `search_fhir` output | Unmasked PHI reaching agent | Route through [`healthcare-compliance-guardrail`](https://github.com/jsfaulkner86/healthcare-compliance-guardrail) for PHI-safe delivery |

---

## Audit log

Every tool call leaves one JSON record, whatever its outcome (`success`, `incomplete`, `denied`, `invalid`, `error`): agent, tool, resource types, record count, duration, the error if any and the AKSP audit event ID for denials and incomplete inputs. It supports HIPAA audit controls (45 CFR 164.312(b)).

The patient ID is never written. With `EHR_MCP_AUDIT_HMAC_KEY` set, each record carries `patient_ref`, an HMAC-SHA256 of the patient ID under that key. To find every access to one patient, compute their reference and search the log:

```bash
python -m ehr_mcp.audit ref <patient_id>
```

| Setting | Effect |
|---|---|
| `EHR_MCP_AUDIT_HMAC_KEY` | Secret, at least 32 bytes. Without it, records do not identify the patient. Keep it in your secrets manager; rotating it breaks lookups across the change |
| `EHR_MCP_AUDIT_LOG_PATH` | Append records to this JSON-lines file (created owner-read/write only). Records always also go to the `ehr_mcp.audit` logger |
| `EHR_MCP_AUDIT_REQUIRED=true` | If a record cannot be written to the file, the call returns an error instead of its result. Needs `EHR_MCP_AUDIT_LOG_PATH` |

Ship the file or logger output to your SIEM or log store with the retention your compliance program sets; EHR-MCP does not rotate or retain it.

---

## Roadmap

- [ ] Epic FHIR sandbox end-to-end integration test suite
- [ ] Bidirectional write support (`Task`, `Communication`, `ServiceRequest`)
- [ ] `Coverage` + `Claim` tools for prior auth workflows
- [ ] Oracle Health, eClinicalWorks and athenahealth sandbox validation
- [ ] Client-secret login (some Oracle Health system accounts)
- [ ] OpenAPI spec for REST-based agent integration
- [x] Retry with backoff for rate-limited (HTTP 429) and transient FHIR errors

---

## Contributing and security

Contributions are welcome: see [CONTRIBUTING.md](CONTRIBUTING.md) and the [Code of Conduct](CODE_OF_CONDUCT.md). Use synthetic data only. Report security problems privately as described in [SECURITY.md](SECURITY.md). Changes are recorded in the [CHANGELOG](CHANGELOG.md).

---

## If You’re Building Healthcare AI

If this protocol is useful to you, a ⭐ helps others find it.

If you’re a health system or women’s health tech company building multi-agent clinical AI and need the interoperability layer designed properly — this is the kind of infrastructure I architect at [The Faulkner Group](https://thefaulknergroupadvisors.com).

---

## Disclaimer

This repository is a **developer infrastructure library and integration protocol** — not a cleared medical device, not legal advice, and not a guarantee of regulatory compliance. It is not intended for use as a clinical decision support tool or patient safety system without independent validation, security review, and regulatory clearance appropriate to your jurisdiction and intended use. PHI handling, HIPAA alignment, and production deployment require independent assessment. See [DISCLAIMER.md](./DISCLAIMER.md) for full terms.

---

## License

MIT — See [LICENSE](./LICENSE).

---

<div align="center">

*The connective tissue for multi-agent healthcare AI.*

*Part of The Faulkner Group’s healthcare agentic AI portfolio → [github.com/jsfaulkner86](https://github.com/jsfaulkner86)*  
*Built from 14 years of Epic enterprise health system work.*

</div>
