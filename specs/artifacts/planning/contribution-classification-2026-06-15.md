# Contribution Classification — Jun-15 Sync State

*Generated 2026-06-15. Based on `harness-integration` divergence after the Jun-15 rebase.*

---

## Summary Counts

| Lane | Java commits | ESM commits |
|---|---|---|
| Upstream PR candidates (Lane C) | 14 | 21 |
| Harness-only integration (Lane B) | *(cross-cutting infra, no dedicated commits)* | *(same)* |
| Med Agent Hub project (Lane D) | 0 (no commits, wired via config) | 0 |

---

## Lane B: Harness-Only Integration (keep in harness, never upstream)

These involve harness infrastructure that has no place in the upstream OpenMRS module repo.

**Parent repo (`clinical-ai-validation-harness`):**
- `compose/openmrs-2.8-refapp.yml` — Docker Compose wiring for Med Agent Hub and llama-router services
- `Makefile` targets: `llama-router-up`, `med-agent-hub-up`, `chartsearch-configure`, `chartsearch-build`, `chartsearch-esm-build`, cloud deployment helpers
- `.env.chartsearch.example` — harness default config pointing at Med Agent Hub
- `specs/artifacts/planning/upstream-sync-2026-06-*.md` — sync evidence records
- `specs/artifacts/planning/adr-001-llm-engine-ownership.md` — this ADR
- `scripts/` — validation runner, scenario matrices, smoke-test helpers

**Java submodule — harness-integration-only commits:**
- `fix(gateway): give chat/stream its own nginx location` — harness nginx/proxy config
- `fix(activator): provision privileges + role bindings on every startup` — harness deploy convenience

---

## Lane C: Upstream PR Candidates (chartsearchai OpenMRS community PRs)

Ordered from least controversial to most architectural. All PRs target `upstream/main` and must
be rebased onto it at PR time. Do not open PRs until the sync branch is merged.

### PR C1 — Response Schema: `blocks[]` Table Output

**Java commits:**
- `feat(chat): structured blocks[] channel for tabular AI output` (`4750775`)
- `chore(chat): downgrade per-turn diagnostic log.warn → log.debug` (`cd2d3c1`)

**ESM commits:**
- `feat(chat): render structured table blocks below prose answer` (`0c72a5a`)
- `test(response-panel): cover blocks integration` (`7824eb1`)

**Why upstreamable:** Generic structured output — no Med Agent Hub dependency. Upstream already
has blocks in their JSON schema; we just add the UI rendering.

**Upstream check:** Confirm upstream's drug-reference response does not use blocks; if they've
started a blocks UI, coordinate.

---

### PR C2 — Citation & Grounding Improvements

**ESM commits:**
- `feat(chat): render answer markdown with citation chips preserved` (`ab708c1`)
- `feat(citation): port drug_reference non-navigating chip from upstream` (`a54a2a4`) ← this is a
  sync/fix, ensures upstream's `drug_reference` chip behavior is present in our citation-chip

**Why upstreamable:** The grounding-aware citation chip and `drug_reference` non-navigating
behavior are generic improvements that upstream's response panel would benefit from.

**Note:** Coordinate with upstream — they own `ai-response-panel.component.tsx`. Our
`citation-chip.component.tsx` is new. PR as an extraction refactor.

---

### PR C3 — Model Picker: Generic Endpoint Sections

**Java commits:**
- `feat(model-switch): endpoint registry + sectioned listing for the picker` (`41ff62a`)
- `feat(rest): GET /endpoints + POST /endpoint for the sectioned picker` (`53659b9`)
- `feat(rest): include current {endpointUrl,modelName} in /endpoints` (`6310772`)
- `feat(model-switch): probe LM Studio /api/v1/models with OpenAI fallback` (`dd454c2`)

**ESM commits:**
- `feat(picker): endpoint-section picker (LM Studio + Med Agent Hub)` (`e4a436a`)
- `feat(picker): LM Studio sub-category + per-entry load state + pre-load on select` (`afd1612`)
- `feat(picker): surface LM Studio resource errors with an actionable message` (`e4a436a`)
- `feat(picker): add right-edge padding so trigger doesn't hug the panel border` (`22399e3`)
- `feat(picker): inline model picker in chat panel footer` (`b27c3af`)
- `fix(picker): keep current as optional (| undefined), not | null` (`5096a13`)
- `fix(picker): visible section headers (Carbon group labels are aria-only)` (`5754d1c`)
- `feat(picker): Carbon MenuButton model picker + full-screen maximize` (`c92046a`) *(shares commit with chat fix)*
- `feat(picker): endpoint sections on the Carbon MenuButton picker` (`893b801`)
- `feat(picker): curate the model dropdown to the validation arms` (`1c1beff`)
- `feat(picker): expand Single models — e2b, 2× qwen, 2× medgemma` (`8ffd146`)

**Framing for upstream:** Present as "multiple OpenAI-compatible endpoints" feature, not
"Med Agent Hub sections." The curated endpoint lists are harness-only config, not part of the PR.

**Upstream check:** Coordinate with upstream's `feat/model-picker` branch.

---

### PR C4 — Multi-Turn Chat History

**Java commits:**
- `feat(chat): multi-turn chat history continuity` (`bad1fdf`)
- `fix(chat): structural redesign — frozen session chart in stable prefix` (`bad1fdf`/`0476981`)
- `feat(chat): refresh chart snapshot mid-session without clearing the transcript` (`dd454c2`)
- `fix(chat-stream): persist an aborted assistant turn on stream abort` (`b368952`)
- `fix(chat-stream): clear per-request LLM override on stream-open failure` (`8a46914`)
- `fix(chat): clean error when chart build fails before the SSE stream` (`3059b0f`)
- `fix(purge): audit-log purge no longer aborts on the chat_message FK` (`8a46914`)
- `test(omod): replace source-grep streaming tests with real behavioral tests` (`3059b0f`)
- `fix(test): replace Stream.toList() with Collectors.toList() for Java 11` (`388eb56`)

**ESM commits:**
- `feat(chat): multi-turn chat history continuity` (`651bc43`)
- `feat(chat): wire Refresh clinical context + always-visible New chat` (`c92046a`)
- `fix(chat): Carbon MenuButton model picker + full-screen maximize` (`c92046a`)
- `test(store): strengthen chat-session logout-cleanup assertions` (`ab708c1`)

**Framing for upstream:** Server-side session continuity + SSE streaming improvements. Coordinate
with upstream `feat/chat-history-ui` — offer this as a complementary or alternative implementation.

---

### PR C5 — Per-Request Model Override + Resolved-Model in Response

**Java commits:**
- `feat(chat): return the answered model + accept per-request override on /chat/stream` (`2748518`)
- `feat(chat): per-request LLM backend override (config global stays the default)` (`cbea622`)
- `fix(chat): resolve the answered model + override engine-aware (local vs remote)` (`57711e3`)

**ESM commits:**
- `feat(chat): per-request model picker, in-thread refresh notice, per-response model tag` (`847390f`)

**Framing for upstream:** Generic optional metadata — `resolvedModel` and `requestedOverride` in
the response envelope. Med Agent Hub labels stay in harness docs.

---

### PR C6 — Validator Confidence Chips (optional, lowest priority)

**Java commits:**
- `feat(chat): surface validator per-section confidence in the /chat envelope` (`cd16b74`)

**ESM commits:**
- `feat(chat): render validator confidence chips in the response panel` (`96ae7a9`)
- `fix(chat): match the validate dashboard's per-section confidence inversion` (`c54a2a4`)

**Framing for upstream:** Generic optional `confidence` field on the response. Only upstream if
framed as "multiple quality tiers" — not as "Med Agent Hub validator output."

**Note:** This is the highest-risk PR for scope creep; defer until C1–C4 are accepted upstream.

---

## Lane D: Med Agent Hub Project (pmanko's own service, no upstream)

These concerns belong entirely in the `targets/med-agent-hub` project:

- `levels.yaml` team/role model configuration
- Validation loop architecture and reasoning quality logic
- Tool/KB/MCP orchestration
- Cloud-provider credential management (API keys)
- llama-router GGUF backend configuration
- Per-provider model registry beyond simple endpoint listing

The `chartsearchai` module only needs to know Med Agent Hub's OpenAI-compatible endpoint URL.

---

## Exclusions from All Upstream PRs

| Item | Reason |
|---|---|
| Docker Compose / Makefile wiring | Harness infra, not module |
| `.env.chartsearch.example` | Harness config |
| `scripts/` validation runners | Harness tooling |
| Endpoint URL defaults pointing at Med Agent Hub | Harness-specific |
| `adr-001-llm-engine-ownership.md` | Propose as upstream doc PR separately |
| Curated `CURATED_GROUPS` model lists | Harness-specific model config |
