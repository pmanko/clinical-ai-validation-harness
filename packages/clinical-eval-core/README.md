# `clinical-eval-core`

`clinical-eval-core` provides a lightweight, transport-agnostic clinical AI evaluation
kernel with a single runtime dependency (`requests`).

## Capabilities

- **Scenario & Comparison Execution:** Sequential scenario/turn replay (`runner.py`),
  multi-session concurrency load benchmarking (`concurrency.py`), and pluggable
  transport contracts (`transports.py`, `execution.py`).
- **Deterministic Quality Checks:** Regex/substring turn expectations (`expectations.py`),
  gold-standard citation precision/recall scoring (`citations.py`), and source-grounding
  diagnostics (`sources.py`, `check_precision.py`).
- **Blinded Multi-Judge Scoring:** Arm-blinded scenario bundle preparation (`blinding.py`,
  `judge_prep.py`), multi-judge execution & finalization (`judge_runner.py`,
  `judge_finalize.py`), consensus aggregation (`judge_aggregate.py`, `reconcile.py`),
  and human adjudication reconciliation (`adjudicate.py`, `agreement.py`).
- **Structured JSON Reports:** Pure JSON v2 report and run-summary compilation
  (`report.py`, `report_data.py`).

## Reading a synthetic note report

`note-eval-report.md` shows claim counts by judge when the saved consensus includes
them. Each judge splits the notes into claims independently. A median count cannot
tell you which individual claims both judges accepted. The eight-item checklist
records unresolved ties as failures.

The review queue mixes priority cases with a random sample of the remaining cases.
For each arm, `tier3_adjudication.ppi_checklist_pass_rate` in `note-eval-report.json`
reports a human mean only when every expected case has one valid machine score
and one resolved human score. Otherwise the estimate and interval are null.
Use `n_labeled` and `n_all` for matched coverage and `judge_only_mean` for the
separate automated score when available.

## Audit an exported synthetic cohort

Run `python -m clinical_eval_core.cohort_audit RUN --expected-cohort ORIGINAL.csv --out REPORT` offline.
Use the original requested CSV with a unique `template_id` per patient to catch a run
exported from a reduced roster. Without it the audit uses the run's checksummed
`private/inputs.json` rows and cannot detect patients already dropped from that list.

The audit requires a nonempty manifest covering the private truth and four bundles
per patient. Missing, extra, incomplete or unreadable cases and checksum failures
make the overall result fail. The report retains separate content findings for
readable cases, even when the inventory fails. Keep both reports private.
An inventory match does not establish clinical plausibility or session isolation.
