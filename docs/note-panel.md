# Comparing two judges on the same synthetic notes

Use this protocol to measure how often judges repeat their own decisions and how often they agree with each other. It replaces independent claim counting for this experiment. The original note evaluator remains available for reproducing older reports, blind reverse extraction and writer comparisons.

## Run the panel

Supply one or more exported `clinical_note_generation` packets with `run_meta.json`, `judge-cells.jsonl` and relative `charts/*.snapshot.txt` files. Each row represents a complete chart from one writer. The note sequence uses numbered `### Visit N — YYYY-MM-DD` headings and `n_turns` gives the visit count. Use one writer per cohort for chart-level interpretation. Keep the output outside the source packets.

`prepare` and `report` run offline. The other two commands send synthetic data to the configured providers. Use only material approved for both endpoints. The first requires OpenRouter credentials and the second also requires a signed-in Codex CLI. A run of 21 charts schedules 21 extraction requests and 126 fresh judging sessions before retries.

```sh
uv run python -m clinical_eval_core.note_panel prepare artifacts/panel path/to/cohort-a path/to/cohort-b
uv run python -m clinical_eval_core.note_panel extract artifacts/panel --workers 4
uv run python -m clinical_eval_core.note_panel judge artifacts/panel --workers 4
uv run python -m clinical_eval_core.note_panel report artifacts/panel
```

Optionally supply `--revision` during preparation. An unknown revision stays null. `prepare` requires a new directory. Run one command at a time per directory. The extraction and judging stages accept `--attempts` (default 3). Repeating either command reuses valid completed slots and retries missing ones. Use `judge --only openrouter` or `judge --only codex` to limit a retry to one service. A report requires all six verdicts for every chart. An incomplete run, changed inputs or modified verdict must be investigated before reuse. Start a fresh directory for protocol changes.

## What the judges see

1. Claude Sonnet 5.5 extracts short claims once from the original note lines without the structured chart. For example, dispensing and counseling are separate events. Every nonempty line must map to one or more claims. Case, line and claim numbers identify each item.
2. Both judges receive the same original lines, frozen claim list, reference snapshot and rubric. Writer identity, earlier verdicts and reviewer labels are excluded. The configured transports are OpenRouter for `anthropic/claude-sonnet-5.5` at temperature zero and Codex for `gpt-6.3-astra` with provider sampling defaults. Both request high reasoning effort. Model identities and settings reflect the requested configuration. The provider controls execution.
3. Each session must score exactly the supplied claims and all eight checklist items. Unsupported claims, extraction errors and failed criteria require explanations. A judge can flag an omission by source line without changing the claim list.

## Examples from the scoring rules

| Wording or evidence | Decision |
| --- | --- |
| A first recorded visit is called a follow-up | Require a separate temporal contradiction to fail chronology. |
| The chart records no new complaints | A specific denial such as “no cough” needs its own evidence. |
| Two visits open the same way | Look for stale substantive text that hides a change. Repeating an opening alone is acceptable. |
| “Admits missing doses” | Prefer “reports” and check the stated adherence period. The verb alone does not fail the language criterion. |
| A medication was continued | Check dispensing and counseling separately. Neither follows from continuation alone. |

## Read the results

Open `report.md` for counts by cohort, criterion and review outcome. `report.json` contains all six labels per item, first Claude then GPT. The labels for claims are S (supported), B (benign framing), U (unsupported) and X (distorted extraction). For checklist items they are P (pass) and F (fail). Look up each reason under `judgments/` by case, provider and pass. `claims.json` links IDs to the original lines in `run_manifest.json`. `protocol.json` captures the rubric and prompt hashes. `events.jsonl` records execution progress. Protect the full directory as it contains original records.

Each judge gets one majority label from three passes. Both judges must select the same passing label or both select the failure label for an agreed outcome. All other cases stay disputed, including extraction-error majorities, split opinions on benign versus supported wording and three different labels from one judge. Within-judge agreement uses the three pairings of that judge’s passes. Between-judge agreement uses all nine pairings. Checklist AC1 uses the two majority votes per item. These are descriptive results. Multiple passes do not create additional independent charts.

## Validation and limits

The offline tests in `tests/test_note_panel.py` exercise malformed IDs, missing evidence, transport failure, retries, tamper detection, split votes and copied-run reconstruction. Check every source line, missing number and omission flag before interpreting the results. Numeric coverage cannot verify meaning or units. Missing facts can escape both judges. A common extraction may induce common errors, particularly because Claude is also one of the judges. Compare results on identical charts as development diagnostics. Judge agreement does not establish clinical correctness. This protocol does not calibrate human reviews or alter historical scores.
