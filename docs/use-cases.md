# EHR-MCP — Use Cases

**The Faulkner Group | Version 1.0 | 2026-12-10**

This document shows what EHR-MCP does for the teams that build and govern clinical AI: what problem each use case solves, which tools are involved, and what is actually built today. It is written for reviewers: health system architects, CMIOs, CISOs, privacy officers, and product and engineering leads at health tech companies.

Scenarios are **illustrative**. No real patient data or production endpoints are used anywhere in this repository.

---

## How to read this document

| Status | Meaning |
|---|---|
| ✅ **Implemented** | Runnable code in this repository with automated tests (FHIR and auth calls are mocked in tests) |
| 🟡 **Partial** | Some of the behaviour is implemented; the gap is stated |
| 🗺️ **Roadmap** | Planned, not built |

Testing note: the automated suite mocks the EHR. The README reports manual testing against the Epic sandbox; an automated end-to-end sandbox suite is on the roadmap.

---

## At a glance

| # | Use case | Who cares most | Status |
|---|---|---|---|
| 1 | [Give a new agent EHR access without a custom integration](#1-give-a-new-agent-ehr-access-without-a-custom-integration) | Product and engineering leads | ✅ |
| 2 | [Postpartum hemorrhage risk scoring from live vitals and labs](#2-postpartum-hemorrhage-risk-scoring-from-live-vitals-and-labs) | Obstetric quality, clinical AI teams | ✅ |
| 3 | [Clinical triage with full patient context](#3-clinical-triage-with-full-patient-context) | Clinical informatics | ✅ |
| 4 | [Prior authorization research](#4-prior-authorization-research) | Revenue cycle | 🟡 |
| 5 | [System-to-system access with no user login](#5-system-to-system-access-with-no-user-login) | Integration team, Epic analysts, CISO | ✅ |
| 6 | [Govern which agent can see what](#6-govern-which-agent-can-see-what) | CISO, CMIO | ✅ |
| 7 | [Minimum necessary context for each agent](#7-minimum-necessary-context-for-each-agent) | Privacy officer | ✅ |
| 7a | [Never score from incomplete data](#7a-never-score-from-incomplete-data) | CMIO, patient safety, clinical AI teams | ✅ |
| 7b | [A second lock at the EHR: per-agent token scopes](#7b-a-second-lock-at-the-ehr-per-agent-token-scopes) | CISO, integration team | ✅ |
| 8 | [Prompt-ready patient summary](#8-prompt-ready-patient-summary) | Agent developers | ✅ |
| 9 | [Ad hoc FHIR queries for advanced agents](#9-ad-hoc-fhir-queries-for-advanced-agents) | Agent developers, privacy officer | ✅ |
| 10 | [One agent, many EHRs](#10-one-agent-many-ehrs) | Health tech product leads | 🟡 |
| 11 | [Writing back to the EHR](#11-writing-back-to-the-ehr) | Clinical informatics | 🗺️ |

---

## Building agents faster

### 1. Give a new agent EHR access without a custom integration

**Situation.** A team has a clinical AI agent and a workflow, and now has to integrate it with the EHR. That means app registration, JWT key handling, token exchange, FHIR fetching, parsing and a data contract the agent can use. Teams commonly spend weeks on this before writing a single prompt.

**What EHR-MCP does.**
- Exposes nine MCP tools: full patient context, plus patient, conditions, medications, observations, allergies, encounters, diagnostic reports, and a raw FHIR search.
- Any MCP-compatible framework connects the same way (LangGraph, LangChain, CrewAI, AutoGen), with no framework-specific code.
- `get_patient_context` returns a typed `ClinicalContextBundle` instead of raw FHIR JSON, so every agent works from the same data contract. The single-resource tools return FHIR resources as the server sends them.

**Business value.** Integration becomes configuration plus a key pair, and the integration is built once for the portfolio instead of once per agent.

**Evidence.** `ehr_mcp/server.py` · `tests/test_server.py` · `examples/`

### 2. Postpartum hemorrhage risk scoring from live vitals and labs

**Situation.** A PPH risk-scoring agent needs current vitals and labs for patients on the labor and delivery unit.

**What EHR-MCP does.**
- The agent calls `get_patient_context` with `include_resources: ["Observation"]` and receives vital signs and lab results as typed records: LOINC code, value and unit, reference range, interpretation, and time taken, newest first.
- Vitals and labs are fetched with separate US Core category searches, a form every certified EHR must support. If one category fails, the other still comes back.
- Under AI Kill Switch Protocol enforcement, observations are included only if the agent is approved to read them; otherwise the section is marked `withheld_by_scope`.
- The agent's required inputs (for example systolic BP, heart rate and hemoglobin, each with a maximum age) are checked on every call. If any is missing the bundle says so and the agent must not score (use case 7a).

**Watch for.** The maximum ages are clinical decisions and need sign-off by the agent's clinical liaison.

**Pairs with.** The [AI Kill Switch Protocol](https://github.com/jsfaulkner86/ai-killswitch-protocol/blob/main/docs/use-cases.md), which watches the risk model for drift after deployment (AT-004) and blocks impossible device values (AT-005).

**Evidence.** `ehr_mcp/fhir_client.py` · `ehr_mcp/schemas.py` · `tests/test_schemas.py`

### 3. Clinical triage with full patient context

**Situation.** A triage agent needs a quick picture of the patient: who they are, their active problems, medications and allergies.

**What EHR-MCP does.** One call to `get_patient_context` returns the patient, conditions, medications and allergies by default. If one resource type fails to load, it is logged and skipped, and the rest of the bundle is still returned, so one slow endpoint does not block the whole answer.

**Watch for.** A partial bundle means the agent may be missing data. Agents should treat empty sections as "not retrieved", not "none on file".

**Evidence.** `ehr_mcp/context_packager.py` · `tests/test_server.py`

### 4. Prior authorization research

**Situation.** A prior authorization agent needs diagnoses, medications and coverage details to check payer criteria.

**What EHR-MCP does.** Diagnoses and medications come through their own tools. `Coverage` and `Claim` resources are reachable today through `search_fhir`.

**Gap.** Dedicated, typed Coverage and Claim tools are on the roadmap.

---

## Security and access

### 5. System-to-system access with no user login

**Situation.** Backend agents run without a clinician at the keyboard, so user-facing OAuth does not fit.

**What EHR-MCP does.**
- Implements SMART on FHIR Backend Services: an RS384-signed JWT assertion is exchanged for a Bearer token, which is sent on every FHIR request.
- The private key stays on the server.
- Tokens are held in memory only and refreshed automatically 60 seconds before they expire.

**Evidence.** `ehr_mcp/auth.py` · `tests/test_auth.py` · `docs/epic-setup.md`

### 6. Govern which agent can see what

**Situation.** Several agents share the same EHR gateway. A sepsis agent should not be able to pull a patient's full medication history just because the gateway can.

**What EHR-MCP does.**
- With `AKSP_ENFORCEMENT=required`, every tool call is checked against the calling agent's permissions in the AI Kill Switch Protocol agent registry **before** any FHIR request is made (trigger AT-006).
- An out-of-scope call is refused and never reaches the EHR. The agent is halted, and the CSO and SIEM receive a security alert.
- The deployment, not the agent, sets which agent an EHR-MCP instance serves (`AKSP_AGENT_ID`), so an agent cannot claim another agent's permissions.
- If the check itself fails, access is denied. With enforcement required, the server will not start if it is misconfigured.

**Evidence.** `ehr_mcp/killswitch.py` · `tests/test_killswitch.py`

### 7. Minimum necessary context for each agent

**Situation.** An agent asks for full patient context but is approved for only some of the data types in it.

**What EHR-MCP does.** Under enforcement, `get_patient_context` returns only the data types the agent may read and marks the rest `withheld_by_scope`. Withholding data does not halt the agent. Only an agent with no access to the Patient record is refused outright.

**Why it matters.** This applies HIPAA's minimum necessary standard (45 CFR 164.502(b)) at the point where all agent access to the EHR flows.

**Evidence.** `tests/test_killswitch.py` (minimum-necessary tests)

### 7a. Never score from incomplete data

**Situation.** A risk agent receives a bundle with no hemoglobin. Was it never drawn, drawn yesterday, still pending, or did the lab search fail? If the agent cannot tell, it may score as if the value were normal.

**What EHR-MCP does.**
- Every section of the bundle has a status: retrieved, none returned, partial, retrieval failed, withheld by scope, or not requested.
- Every record names the required fields it lacks (based on US Core), and nothing is filled with a default.
- Each agent declares its required inputs in its AI Kill Switch Protocol registry entry. On every call EHR-MCP checks them, including inside blood-pressure panels, and runs a targeted search for each required lab or vital so a value is not missed because of paging or a failed category search.
- If any input is missing, stale, preliminary or unavailable, the bundle names it with a reason and sets `agent_must_abstain`. The gap is written to the AKSP audit log. The agent is not halted: missing data is not misbehaviour.

**Business value.** Turns "garbage in, garbage out" into an explicit, auditable abstention, which is what a patient safety review will ask for.

**Evidence.** `ehr_mcp/contract.py` · `tests/test_contract.py` · [data contract](fhir-data-contract.md#no-silent-missing-values-schema-20)

### 7b. A second lock at the EHR: per-agent token scopes

**Situation.** The AT-006 gate stops out-of-scope calls inside EHR-MCP. A security review asks what happens if the gate is bypassed or misconfigured.

**What EHR-MCP does.** Under enforcement, the access token is requested only for the resource types the agent may read, derived from the same registry permissions. A manually configured scope may narrow that, never widen it; the server refuses to start otherwise.

**Watch for.** Some EHRs grant whatever the app registration allows regardless of the scope requested. The token is then only as narrow as the registration, so register **one client ID per agent** with only the APIs that agent needs. Confirm scope behaviour for Epic, Oracle Health, eClinicalWorks and athenahealth during each registration.

**Evidence.** `ehr_mcp/smart_scopes.py` · `tests/test_contract.py` (`TestSmartScopes`)

---

## Working with the data

### 8. Prompt-ready patient summary

**Situation.** An agent wants a compact, readable summary to put in its prompt instead of a large JSON bundle.

**What EHR-MCP does.** `get_patient_context` includes a plain-language summary by default: demographics, active conditions with ICD-10 codes, active medications with dosage and allergies with severity, plus observations and encounters when they were retrieved. The summary is built locally from the bundle. **No external AI service is called.**

**Watch for.** The summary contains identifiable patient information (name, date of birth), so it carries the same PHI obligations as the bundle wherever the agent sends it.

**Evidence.** `ClinicalContextPackager.summarize` in `ehr_mcp/context_packager.py`

### 9. Ad hoc FHIR queries for advanced agents

**Situation.** An agent needs a resource type or search parameter the standard tools do not cover.

**What EHR-MCP does.** `search_fhir` runs a FHIR R4 search for any supported resource type (`Patient`, `Observation`, `Condition`, `MedicationRequest`, `Encounter`, `DiagnosticReport`, `Procedure`, `AllergyIntolerance`, `Coverage`, `Claim`). Under enforcement, the agent must still be permitted to read that resource type. Every search is for one patient: `patient_id` is required, and `additional_params` cannot set or override `patient`, `subject`, `encounter` or `_count`, use chained parameters, or use `_include`, `_revinclude`, `_has` or other parameters that return other resource types. So a search the gate approved for one type cannot become a population query or pull in types the agent may not read. Rules: `ehr_mcp/search_policy.py`.

**Watch for.** Results are raw FHIR. In production, route them through [`healthcare-compliance-guardrail`](https://github.com/jsfaulkner86/healthcare-compliance-guardrail) before they reach a model.

### 10. One agent, many EHRs

**Situation.** A health tech company sells the same agent to health systems on different EHRs.

**What EHR-MCP does.** It points at any FHIR R4 server through `FHIR_BASE_URL`, and identifies the vendor (Epic, Oracle Health, eClinicalWorks, athenahealth, Meditech) from the server's capability statement or address. Searches use standard US Core forms, so they work across certified EHRs.

**Gap.** Only Epic has been tested. Oracle Health, eClinicalWorks and athenahealth are untested, and backend login differs by vendor: some Oracle Health system accounts use client secrets, which EHR-MCP does not yet support. eClinicalWorks and athenahealth serve mostly ambulatory practices, where each practice typically needs its own activation and endpoint. See the README's EHR compatibility table.

---

## Roadmap

### 11. Writing back to the EHR

Creating `Task`, `Communication` and `ServiceRequest` resources, for example to route a follow-up to a nurse queue, is planned. EHR-MCP is read-only today. When write tools arrive, the AT-006 gate applies to them automatically: each agent can write only the resource types explicitly allowed in its registry entry, and everything else is denied.

Also on the roadmap: an automated Epic sandbox test suite, retry with backoff for rate-limited and transient FHIR errors, Oracle Health validation, and an OpenAPI spec for REST-based integration.

---

## What EHR-MCP is not

- **Not a clinical decision tool.** It retrieves and shapes data; the agent and the clinicians who use it make the decisions.
- **Not a de-identification layer.** It returns identifiable PHI to authorized agents. De-identification and PHI filtering belong in `healthcare-compliance-guardrail`.
- **Not a write path, yet.** It is read-only today.
- **Not self-governing.** Without `AKSP_ENFORCEMENT=required`, any agent connected to an instance can call any tool. Enforcement must be on in any deployment that touches PHI.
- **Not certified.** It follows SMART Backend Services and FHIR R4. EHR app registration, BAAs and security reviews are the deploying organization's responsibility.

---

## Related documents

- [Architecture](architecture.md)
- [FHIR data contract](fhir-data-contract.md)
- [Epic setup](epic-setup.md)
- [AI Kill Switch Protocol use cases](https://github.com/jsfaulkner86/ai-killswitch-protocol/blob/main/docs/use-cases.md): agent and model safety scenarios
