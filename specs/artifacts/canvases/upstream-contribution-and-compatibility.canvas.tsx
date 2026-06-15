import {
  Callout,
  Code,
  Divider,
  Grid,
  H1,
  H2,
  H3,
  Pill,
  Row,
  Stack,
  Stat,
  Table,
  Text,
} from 'cursor/canvas';

// Source of truth: the pmanko `harness-integration` tips vs each repo's
// `upstream/main`, updated 2026-06-15 after the upstream sync (drug-reference,
// KV-cache, safety-warning, querystore-fallback removal absorbed). Commit
// groupings + the compatibility matrix are derived from actual commits and LIVE
// validation runs — not from inference.
// Re-measure with: git -C targets/<repo> log upstream/main..harness-integration.

const heroStats = [
  { value: '21', label: 'esm commits ahead of upstream (0 behind — synced Jun-15)', tone: 'success' as const },
  { value: '27', label: 'module commits ahead (0 behind — synced Jun-15)', tone: 'success' as const },
  { value: '2', label: 'openmrs repos targeted (esm + module)', tone: 'info' as const },
  { value: 'both', label: 'engines verified (Java 716/716 + ESM 189/189)', tone: 'success' as const },
  { value: 'n/a', label: 'med-agent-hub — pmanko-only, no openmrs upstream', tone: 'neutral' as const },
];

// ── Section A: contribution map, organized for the two openmrs repos ──────────

// ESM (openmrs/openmrs-esm-chartsearchai). Synced to upstream/main as of Jun-15.
// Drug-reference citation chip ported; safety warnings integrated.
const esmPrRows = [
  ['C2: Citation & grounding improvements', 'ab708c1, a5982cd', 'Grounding-aware citation chips; drug_reference non-navigating chip (extracted from response-panel into citation-chip)', 'Ready'],
  ['C1: Structured table blocks', '0c72a5a, 7824eb1', 'Render the blocks[] tabular channel below the prose answer (+ tests)', 'Ready'],
  ['C3: Sectioned model picker', 'e4a436a, afd1612, 22399e3, b27c3af, 5096a13, 5754d1c, 893b801', 'Carbon MenuButton picker with one radio group per endpoint; self-hides when N/A', 'Ready'],
  ['C4: Multi-turn chat history', '651bc43, c92046a, ab708c1', 'Session-threaded chat; Refresh clinical context, always-visible New chat, full-screen maximize', 'Ready'],
  ['C5: Per-request model tag', '847390f', 'Picker writes a per-session override; in-thread refresh notice; per-response model tag', 'Ready'],
  ['C6: Validator confidence chips', '96ae7a9, c54a2a4', 'Render per-section confidence chips in the response panel (optional, lowest priority)', 'Defer'],
];
const esmLocalRows = [
  ['yarn.lock chore + merge commits', '(various)', 'Integration bookkeeping — not upstream content'],
  ['Curated CURATED_GROUPS model list', '1c1beff, 8ffd146', 'Harness-specific model config — strip before upstreaming picker'],
];

// Module (openmrs/openmrs-module-chartsearchai). Synced to upstream/main as of Jun-15.
// Drug-reference, KV-cache, safety-warning, querystore-fallback removal absorbed.
// All harness features preserved. PRs are now ready to cut from current upstream/main.
const modulePrRows = [
  ['C1: Structured blocks[] channel', '4750775, cd2d3c1', 'Server emits a typed tabular blocks[] channel alongside prose', 'Ready'],
  ['C4: Multi-turn chat redesign', 'bad1fdf, dd454c2, b368952, 8a46914, 3059b0f, 388eb56', 'Frozen-session chart in stable prefix; per-turn log downgrade; stream abort persistence', 'Ready'],
  ['C3: ModelSwitchService + REST', '41ff62a, 53659b9, 6310772, dd454c2', 'Endpoint registry + SSRF-guarded model listing; GET /endpoints, POST /endpoint; LM Studio probe', 'Ready'],
  ['C5: Per-request backend override', '2748518, cbea622, 57711e3', 'Thread-local {endpointUrl,modelName} override per request; engine-aware answered-model field', 'Ready'],
  ['C6: Validator confidence surface', 'cd16b74', 'Surface validator per-section confidence in the /chat envelope', 'Defer'],
  ['RemoteLlmEngine HTTP/1.1 pin', '344dc87', 'Pin the Java HttpClient to HTTP/1.1 (general remote-engine bug fix)', 'Ready'],
];
const moduleLocalRows = [
  ['Activator privilege provisioning', '4d51982', 'Harness deploy convenience — may be upstreamed as a separate minor fix'],
  ['nginx gateway config', 'cd16b74', 'Harness infra, not module content'],
  ['QueryStoreChartBuilder reflective-access revert', '6e43b2b', 'Already aligned to upstream typed API after Jun-15 sync — no separate PR needed'],
];

// ── Section B: compatibility vs the out-of-the-box / bundled-LLM shape ─────────
// OOTB default = chartsearchai.llm.engine=local → the module's OWN bundled
// llama-server (in-process child process). The contributions are remote-oriented,
// so each row states how it behaves under local + the evidence level.
const compatRows = [
  ['Per-request override (/chat, /chat/stream)', 'Rejected with a clear 4xx: "requires the remote engine; active engine is local"', 'Engine-aware (fixed)', 'live-verified + omod tests'],
  ['`model` response field', 'Reports the bundled model (basename of chartsearchai.llm.modelFilePath), not the remote GP', 'Accurate (fixed)', 'live-verified'],
  ['/endpoints model listing', '503 under engine≠remote → the esm picker self-hides', 'Backend-enforced', 'live-verified + code (controller:333)'],
  ['Model picker (esm)', 'Hidden when /endpoints fails or <2 models', 'Compatible', 'unit-tested + live'],
  ['Chat features (multi-turn, blocks, refresh)', 'Engine-agnostic — LlmProvider routes to the local or remote engine', 'Compatible', 'code-grounded + live'],
  ['Bundled llama-server path', 'Runnable in the harness via `make chartsearch-engine ENGINE=local`', 'Now exercised', 'live-verified'],
];

// The 2026-05-31 live validation matrix — the curl results both engines returned.
const liveRows = [
  ['local', '/chat (no override)', 'answers via bundled llama-server; model = gemma-4-E4B-it-Q4_K_M.gguf', '✓'],
  ['local', '/endpoints', 'HTTP 503 (picker self-hides)', '✓'],
  ['local', '/chat + override', 'HTTP 400 "requires the remote engine"', '✓'],
  ['remote', '/endpoints', 'HTTP 200', '✓'],
  ['remote', '/chat (no override)', 'model = google/gemma-4-e4b', '✓'],
  ['remote', '/chat + override → team', 'model = med-agent-team (KB-grounded answer)', '✓'],
];

export default function UpstreamContributionAndCompatibility() {
  return (
    <Stack gap={20}>
      <Stack gap={8}>
        <Row gap={8} wrap>
          <Pill tone="info" active>harness-integration → openmrs</Pill>
          <Pill tone="success" active>esm: synced Jun-15, ready to PR</Pill>
          <Pill tone="success" active>module: synced Jun-15, ready to PR</Pill>
          <Pill tone="success" active>both engines verified</Pill>
          <Pill tone="neutral" active>measured 2026-06-15</Pill>
        </Row>
        <H1>Upstream Contribution Map &amp; Compatibility Validation</H1>
        <Text tone="secondary">
          What the chartsearchai integration burst contributes, organized into reviewable PRs for the two
          openmrs upstream repos, plus a compatibility check that these remote-oriented improvements do not
          break the out-of-the-box (bundled-LLM) shape. Integration lives on the pmanko{' '}
          <Code>harness-integration</Code> branches; this canvas maps it toward{' '}
          <Code>openmrs/openmrs-esm-chartsearchai</Code> and <Code>openmrs/openmrs-module-chartsearchai</Code>.
        </Text>
      </Stack>

      <Grid columns={5} gap={12}>
        {heroStats.map((s) => (
          <Stat key={s.label} value={s.value} label={s.label} tone={s.tone} />
        ))}
      </Grid>

      <Callout tone="info" title="Topology — which fork is what">
        <Code>harness-integration</Code> is an INTEGRATION branch (chartsearchai: synced to{' '}
        <Code>upstream/main</Code> as of 2026-06-15 — drug-reference, KV-cache, and safety-warning
        commits absorbed), not a single upstream PR. Real contributions go to{' '}
        <Code>openmrs/*</Code> as focused feature branches cut from current <Code>upstream/main</Code>, one
        coherent PR each. The reconcile (lane L4) is now unblocked. med-agent-hub is pmanko&apos;s own service — no openmrs upstream,
        and since 2026-06-11 it pins <Code>main</Code> (its harness-integration buffer was retired), gated by
        its own CI.
      </Callout>

      <Divider />
      <H2>A. Contribution map → proposed upstream PRs</H2>

      <H3>ESM — openmrs/openmrs-esm-chartsearchai (synced Jun-15, ready to PR)</H3>
      <Table headers={['Proposed PR', 'Commits', 'Scope', 'Upstream']} rows={esmPrRows} striped />
      <Text tone="secondary" size="small">Harness-local (not upstream content):</Text>
      <Table headers={['Item', 'Commits', 'Why harness-local']} rows={esmLocalRows} />

      <H3>Module — openmrs/openmrs-module-chartsearchai (synced Jun-15, ready to PR)</H3>
      <Table headers={['Proposed PR', 'Commits', 'Scope', 'Upstream']} rows={modulePrRows} striped />
      <Text tone="secondary" size="small">Harness-local (not upstream content):</Text>
      <Table headers={['Item', 'Commits', 'Why harness-local']} rows={moduleLocalRows} />

      <Divider />
      <H2>B. Compatibility with the out-of-the-box (bundled-LLM) shape</H2>
      <Callout tone="success" title="The remote-oriented features degrade correctly under engine=local">
        OOTB, chartsearchai runs its OWN bundled <Code>llama-server</Code> in-process
        (<Code>chartsearchai.llm.engine=local</Code>). The picker/override/model-tag work is remote-oriented;
        the compatibility analysis surfaced two engine-correctness gaps (the override + the <Code>model</Code>{' '}
        field were remote-centric), both now fixed and live-verified on both engines.
      </Callout>
      <Table headers={['Improvement', 'Under engine=local', 'Result', 'Evidence']} rows={compatRows} striped />

      <H3>Live validation (2026-05-31 + Jun-15 recheck, against the harness backend)</H3>
      <Table headers={['Engine', 'Request', 'Observed', 'OK']} rows={liveRows} striped />

      <Divider />
      <H2>C. PR Sequencing &amp; Upstream Contribution Plan</H2>
      <Stack gap={8}>
        <Text>
          <strong>Step 0 — Discussion/ADR PR first:</strong> open a documentation PR to{' '}
          <Code>openmrs/openmrs-module-chartsearchai</Code> proposing ADR-001 (local = offline fallback,
          remote = OpenAI-compatible client contract). Get community alignment before sending code PRs.
          Keep it documentation-only with no Med Agent Hub dependency.
        </Text>
        <Text>
          <strong>PR C1 (module + esm):</strong> <Code>blocks[]</Code> table output — generic structured
          response channel. Least controversial. Open after ADR discussion gets initial traction.
        </Text>
        <Text>
          <strong>PR C2 (esm):</strong> citation and grounding improvements — grounding-aware chip +{' '}
          drug_reference chip extraction. Coordinate with upstream's existing{' '}
          <Code>ai-response-panel.component.tsx</Code>.
        </Text>
        <Text>
          <strong>PR C3 (module + esm):</strong> generic endpoint sections / model picker. Frame as
          "multiple OpenAI-compatible endpoints," not Med Agent Hub-specific. Coordinate with upstream{' '}
          <Code>feat/model-picker</Code> branch.
        </Text>
        <Text>
          <strong>PR C4 (module + esm):</strong> multi-turn chat. Coordinate with upstream{' '}
          <Code>feat/chat-history-ui</Code> — offer as complementary or alternative implementation.
        </Text>
        <Text>
          <strong>PR C5 (module + esm):</strong> per-request model override + resolved-model in response.
          Generic optional metadata only; Med Agent Hub labels stay in harness docs.
        </Text>
        <Text>
          <strong>PR C6 (module + esm — defer):</strong> validator confidence chips. Only upstream
          once C1–C4 are accepted; highest risk of scope creep.
        </Text>
        <Text>
          <strong>Never upstream:</strong> Docker/Makefile harness wiring, <Code>.env.chartsearch.example</Code>,
          curated model lists, validation runners, Med Agent Hub credential config, llama-router setup.
        </Text>
        <Text>
          See <Code>specs/artifacts/planning/contribution-classification-2026-06-15.md</Code> for
          full commit-level mapping and <Code>specs/artifacts/planning/adr-001-llm-engine-ownership.md</Code>{' '}
          for the ownership boundary record.
        </Text>
      </Stack>
    </Stack>
  );
}
