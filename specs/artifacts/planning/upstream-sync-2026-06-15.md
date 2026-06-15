# Upstream Submodule Sync — 2026-06-15

Addendum to the Jun-13 sync. Covers the second drug-reference upstream wave absorbed by
rebasing both forks onto their refreshed `upstream/main`. Pre-sync tips tagged
`backup/pre-drug-ref-2026-06-15` in each fork.

All work done on branch `sync/chartsearchai-upstream-2026-06-15` in the main worktree.

## Summary of pin changes

| Submodule | Old pin (Jun-13) | New pin | Action |
|-----------|-----------------|---------|--------|
| `targets/chartsearchai` | `45a49f2` | `8d93ee8` | Rebased `harness-integration` onto `upstream/main`; 15 upstream commits absorbed |
| `targets/chartsearchai-esm` | `34c1949` | `500a419` | Rebased `harness-integration` onto `upstream/main`; 1 upstream commit absorbed |
| `targets/querystore` | `4ba55f7` | unchanged | Decision: 2 incoming commits are `.claude/skills` tooling only — not on the chartsearchai build/runtime path |
| `targets/med-agent-hub` | `ebdbb43` | unchanged | No upstream changes requiring action |
| `targets/catalyst` | `3c1f1aa` | unchanged | No upstream changes requiring action |

Both forks sit **0 commits behind `upstream/main`** with harness commits replayed on top.

---

## chartsearchai (Java module)

- **Strategy:** rebase `harness-integration` directly onto `upstream/main`.
- **Merge base:** `8bda8f8` (Jun-13 upstream tip, which became the new base).
- **Upstream incoming (15 commits, merge base → new `upstream/main`):**
  - `d15719c` — drug-reference injection and post-answer drug-safety validation (#41)
  - `4d67b3d` — latency SSE decomposition harness (#40)
  - `2851cd7` — docs: citation grounding and reasoning-cap knob (#47)
  - `ab98ba0`, `f714e4d`, `491e26a`, `3a85d5e`, `db16b52` — local-engine KV-cache persistence,
    answer-cache invalidation, querystore fallback behaviour (#48/#49 series)
  - `12885d0` — drops querystore-to-full-chart fallback; documents Windows JDK requirement
  - `83f0e4b`, `46cedf7`, `67347b0`, `875778e`, `8617b2c` — standalone packaging / Windows
    native build / docs changes
- **Key Java conflicts resolved:**
  - `LocalLlmEngine`: kept upstream KV-cache persistence (single-turn path) + harness multi-turn
    ArrayNode path; `inferStreaming(ArrayNode…)` does not carry KV-cache logic (no cacheScope
    available).
  - `LlmInferenceService`: kept upstream `DrugReferenceInjector` (pre-LLM) and `DrugSafetyValidator`
    (post-answer) wiring + harness multi-turn streaming.
  - `RemoteLlmEngine`: fixed "keep-both" artifacts — removed single-turn `buildRequestBody` lines
    leaked into ArrayNode overload; added `responseFormat` pass-through to preserve reasoning cap.
  - `LlmProvider`, `ChartBuildingStrategy`, `ChartSearchService`, `LlmAnswerExtractor`,
    `ChartAnswerResponseFormat`: fixed duplicate field declarations, unreachable returns, and
    uninitialized variables introduced by the keep-both resolver.
- **Result:** `mvn -DskipTests -B package` green; `mvn -pl api test` green (716 tests, 0 failures,
  38 skipped). New pin `8d93ee8`.

---

## chartsearchai-esm (Frontend module)

- **Strategy:** rebase `harness-integration` directly onto `upstream/main`.
- **Merge base:** `e2b6cd0` (Jun-13 upstream tip).
- **Upstream incoming (1 commit):**
  - `c038e73` — drug-safety warnings and `drug_reference` citation rendering (#17).
- **Key ESM conflicts resolved:**
  - `model-picker.component.tsx`: restored from pre-rebase clean state (harness-only; no upstream
    overlap); upstream ESM commit did not touch this file.
  - `useChartSearchAi.ts`: restored clean state + added `AiSafetyWarning` import and `safetyWarnings`
    field to `ChatMessage`; added `reasoning` field back from harness multi-turn chat implementation.
  - `ai-chat-content.component.tsx`: restored clean state; added `safetyWarnings={msg.safetyWarnings}`
    prop pass-through and live `reasoning` text display in loading state.
  - `ai-response-panel.component.tsx`: removed duplicate `renderAnswerWithCitations` function (now
    subsumed by `CitationChip`'s grounding support); fixed duplicate `CONF` constant.
  - `citation-chip.component.tsx`: added `grounded=false` ⚠ glyph (matching upstream panel behavior)
    and `isDrugReference` handling (ported from upstream `ai-response-panel`).
- **Result:** `tsc --noEmit` clean; `eslint --max-warnings 0` clean; `vitest run` 189/189 passed.
  New pin `500a419`.

---

## Conflicts resolved — method summary

| File | Conflict type | Resolution |
|------|---------------|------------|
| `RemoteLlmEngine.java` | Duplicate `requestBody`/`messages` lines in ArrayNode overloads | Keep multi-turn lines; add `responseFormat` pass-through |
| `LocalLlmEngine.java` | Leaked KV-cache variables in `inferStreaming(ArrayNode…)` | Remove KV-cache block (no params available in multi-turn overload) |
| `LocalLlmEngine.java` | Duplicate `requestBody` in `inferStreaming(ArrayNode…)` | Keep multi-turn `buildRequestBody(messages, …)` call |
| `LlmProvider.java` | Duplicate `MAPPER` field | Remove second declaration |
| `ChartBuildingStrategy.java` | `chartCache` references (field removed in Decision-15) | Restore `buildChartUnfiltered → chartSerializer.serialize(patient)` |
| `ChartSearchService.java` | Uninitialized `safetyWarnings` in constructor | Default to `emptyList()` in no-safetyWarnings overload |
| `LlmAnswerExtractor.java` | Unreachable old `return new LlmResponse(answer, citations)` | Remove old return; keep `blocks` + `confidence` version |
| `model-picker.component.tsx` | Three versions concatenated (LM Studio / endpoint-sections / Carbon MenuButton + CURATED_GROUPS) | Restore from `backup/pre-drug-ref-2026-06-15` (harness-only) |
| `useChartSearchAi.ts` | `searchPatientChartStream` + `chatPatientChartStream` both present | Restore from backup; add `AiSafetyWarning` + `reasoning` |
| `ai-chat-content.component.tsx` | Duplicate render blocks + missing safety wiring | Restore from backup; add `safetyWarnings` prop + reasoning display |
| `ai-response-panel.component.tsx` | Duplicate `CONF`/`CONFIDENCE_LABEL`, dead `renderAnswerWithCitations`, duplicate `useMemo` return | Remove duplicates; simplify to `MarkdownAnswer` + `CitationChip` |

---

## Rollback evidence

| Submodule | Backup tag | Tag created |
|-----------|-----------|-------------|
| `targets/chartsearchai` | `backup/pre-drug-ref-2026-06-15` | ✅ |
| `targets/chartsearchai-esm` | `backup/pre-drug-ref-2026-06-15` | ✅ |

To revert either fork to its pre-sync state:
```
git -C targets/<fork> checkout backup/pre-drug-ref-2026-06-15
```

---

## Risk and residual notes

- **KV-cache multi-turn path**: the `inferStreaming(ArrayNode…)` path intentionally skips disk KV
  persistence. The session UUID is the continuity token in multi-turn chat, not a chart prefix seed.
  KV persistence is preserved in the single-turn path (warmup + direct `infer`/`inferStreaming` with
  `cacheScope`/`cacheSeed`).
- **querystore not bumped**: its 2 incoming commits (`6e7c147`, `8f5245d`) only add a `.claude/skills`
  file and have no chartsearchai build or runtime dependency. Pin left at `4ba55f7`.
- **F007/F008 blocked**: per plan, do not start F007 (prompt overrides) or F008 (model gateway)
  until the LLM ownership ADR is drafted (next todo: `write-ownership-adr`).
