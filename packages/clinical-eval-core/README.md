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
