# Architecture Decision Record — LLM Engine Ownership

**ADR-001** | 2026-06-15 | Status: **ACCEPTED**

---

## Context

The `chartsearchai` OpenMRS module can invoke a Large Language Model in two ways:

1. **Local (bundled)** — `LocalLlmEngine` starts a bundled `llama-server` process and calls it
   over localhost. Used for standalone/offline OpenMRS deployments.
2. **Remote (client)** — `RemoteLlmEngine` calls an OpenAI-compatible endpoint over HTTP. In the
   harness environment, that endpoint is the **Med Agent Hub** service, which routes to
   `llama-router` (GGUF backends), team models, or cloud providers.

The upstream OpenMRS community has so far treated the local engine as the primary path. The
harness has invested significantly in the remote path as the *default* runtime for team use.
Resolving the tension — where does agentic inference responsibility live? — is required before
F007 (per-user prompt overrides) and F008 (model gateway) work can begin cleanly.

---

## Decision

**OpenMRS module is the clinical client. Med Agent Hub is the agentic runtime.**

Specifically:

| Responsibility | Owner |
|---|---|
| OpenMRS auth + patient access | `chartsearchai` module |
| Rate limiting + audit logging | `chartsearchai` module |
| Chart serialisation + retrieval | `chartsearchai` module |
| Drug-reference injection (pre-LLM) | `chartsearchai` module |
| Drug-safety validation (post-answer) | `chartsearchai` module |
| Response schema (citations, blocks, safety) | `chartsearchai` module |
| OpenAI-compatible client abstraction | `RemoteLlmEngine` in `chartsearchai` |
| Local/offline llama-server fallback | `LocalLlmEngine` in `chartsearchai` |
| Team-level agentic prompts | Med Agent Hub (`levels.yaml`) |
| Role model selection (high/med/low/parity) | Med Agent Hub |
| Validation loop + reasoning quality | Med Agent Hub |
| Tool/KB/MCP orchestration | Med Agent Hub |
| Cloud-provider credential management | Med Agent Hub |
| Per-provider model registry | Med Agent Hub |
| llama-router GGUF runtime | Med Agent Hub (deployed alongside) |

---

## Architecture Diagram

```mermaid
flowchart LR
  EMR[OpenMRS EMR] --> Module[chartsearchai module]
  Module -->|chart context + question| MedHub[Med Agent Hub]
  Module -->|local fallback| LocalLlama[bundled llama-server]
  MedHub -->|GGUF routing| LlamaRouter[llama-router]
  MedHub -->|cloud tier| ExtProviders[Anthropic / OpenAI / ...]
```

The **OpenMRS module** has no knowledge of Med Agent Hub's internals — it sees only an
OpenAI-compatible `/v1/chat/completions` endpoint. This means:

- The module can point at any OpenAI-compatible service, not just Med Agent Hub.
- Med Agent Hub can evolve its team/role model structure without requiring an OpenMRS module
  release.
- The local fallback (`LocalLlmEngine`) remains useful for standalone deployments and is kept in
  the upstream module without Med Agent Hub dependency.

---

## Boundaries (explicit non-goals for the OpenMRS module)

The following must **not** be added to the `chartsearchai` OpenMRS module:

- Agent orchestration or multi-step tool calling
- Provider-specific credential management (API keys for external clouds)
- Team-prompt YAML (`levels.yaml`) or role-model configuration tables
- llama-router setup or GGUF backend selection
- Med Agent Hub as a compile-time or runtime dependency

These belong exclusively in Med Agent Hub (or similar external runtime) so that upstream
deployments remain simple — pointing `chartsearchai.llm.engine=remote` + `chartsearchai.llm.remoteEndpointUrl`
at any compatible endpoint is the full configuration surface.

---

## Implications for F007 and F008

### F007 — Per-User/Per-Request Prompt Overrides

- Prompt overrides must **augment** the chart context and drug-reference injection path.
- They must not replace the full prompt assembly in a way that strips injected chart or
  drug-reference context.
- The override mechanism belongs in `chartsearchai` (it controls the prompt assembly), not in
  Med Agent Hub (which is downstream of the assembled prompt).
- The harness `RequestLlmOverride` and `ModelSwitchService` are the correct extension points.

### F008 — Model Gateway

- If the goal is "select among multiple Med Agent Hub team tiers," the gateway is the model
  picker (already implemented) pointing at Med Agent Hub's endpoint, not a new module layer.
- If the goal is "multiple independent OpenAI-compatible backends beyond Med Agent Hub," the
  correct mechanism is the endpoint registry (`/endpoints` REST resource and `EndpointSection`
  structures) already present in the harness.
- A separate "gateway" module is deferred until there are ≥2 independently-operated OpenAI-
  compatible providers that cannot be served by Med Agent Hub's unified endpoint.

---

## PCCP Change Record

| Field | Value |
|---|---|
| Change id | ADR-001 |
| Date | 2026-06-15 |
| Owner | pmanko |
| Component | Architecture / `chartsearchai`, Med Agent Hub |
| Why change is needed | Prevents scope creep into the OpenMRS module and ensures a clean rebase/contribution path to upstream |
| What changed | Documentation of ownership boundary; no code changes |
| Preconditions | Jun-15 upstream sync complete (all gates green) |
| Validation plan | All new code proposals for F007/F008 are reviewed against this ADR before implementation |
| Rollback plan | N/A — documentation only |
| Residual risk | Risk that upstream community diverges from the local/remote split; mitigate by upstreaming this ADR as a discussion/doc PR |
| Decision | ACCEPTED — proceed with F007 design using harness `RequestLlmOverride` path |
