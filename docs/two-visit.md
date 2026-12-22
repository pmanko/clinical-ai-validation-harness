# Two visits, one fictional patient

This offline development exercise checks a scorer with known responses. It does not measure a model or validate a deployed system. It uses one synthetic history, two encounters, 12 dated views and 19 questions. The question, evidence and answer expectations are hand-authored in [the key](../packages/clinical-eval-core/src/clinical_eval_core/two_visit_key.py) independently of the dataset's selection logic.

## Run and replay

Run from the harness root after installation. Choose a fresh output directory. There are no network calls, product checkouts or model dependencies in this exercise.

```sh
uv run python -m clinical_eval_core.two_visit run tests/fixtures/two_visit tests/fixtures/two_visit/responses.json artifacts/two-visit
uv run python -m clinical_eval_core.two_visit report artifacts/two-visit
uv run pytest tests/test_two_visit.py
```

The supplied [fixed responses](../tests/fixtures/two_visit/responses.json) should pass all 19 checks. Replace that argument with your own JSON file to test errors. Each question ID needs exactly one response with a typed `value` and a list of citation IDs. Use JSON booleans for yes/no, integers for numeric answers, `"transport"` for the stated barrier, `"unknown"` for insufficient evidence and `"conflict"` for an unresolved disagreement. Citations must match the required set exactly, without duplicates. A failed check returns a nonzero exit status and preserves the result. Incomplete packets fail before scoring.

## What to inspect

- Compare q05–q07 for structured fields, a restatement and an enriched note. Only the last supplies the transport barrier.
- Compare q08 and q09. The patient reports two missed doses. Four doses were actually missed. Setting q09 to the hidden four matches reality but fails the evidence check.
- Compare q12 and q13. The altered note claims a pill count occurred. That claim can be extracted. The record cannot establish whether the action occurred.
- Compare q14–q16 for lab release and clinic receipt. Compare q17–q19 for accurate transcription of an incorrect entry, an unresolved discrepancy and a correction.

Only the individual `inputs/qNN.json` file is intended as a model input. The run directory contains private answers, sibling views and the fictional history. Keep it separate from any runtime. `report.md` links each input and explains the expected behavior. `report.json` includes the actual responses, reasons and separate comparisons against known events. A hidden value never changes whether an answer is justified.

`run_manifest.json` records file digests, version, run type and optional caller-supplied harness revision (`--git-sha`, otherwise null). `events.jsonl` records each captured question and answer digest. To replay, copy the run directory and execute `report` there with the same scorer version. Changed or missing evidence must be investigated. Hash checks detect accidental edits and do not authenticate a publisher.

## Fixture provenance and limits

The [dataset example](https://github.com/pmanko/clinical-fhir-datasets/blob/2add0c2795d315e6052df7b956cbba2045c42ff5/docs/two-visit.md) supplies `private.json` and `views.json`. Their exact digests are pinned in [the scorer](../packages/clinical-eval-core/src/clinical_eval_core/two_visit.py). To verify a fresh export, substitute its directory for the first argument after `run` and keep the response path unchanged. The harness checks source, patient, cutoff, allowed records, encounter IDs and exact text before accepting the digest. Review semantic changes independently before refreshing the example.

This narrow test assumes no precedence between conflicting sources until a correction arrives. It uses fixed values and exact citations. Free-text assessment, other patients, blinded human review and live retrieval remain outside its scope.

## Paired charts from two development cohorts

Use the two restricted directories from the [dataset exercise](https://github.com/pmanko/clinical-fhir-datasets/blob/ac39e6773d16555bc05b83fae4b4d1040e178c19/docs/two-visit.md#follow-the-same-distinction-across-two-existing-charts). Place them under `fixtures/paired` in a private workspace and adjust the source paths below. The harness needs no source bundles or product checkout. Use a fresh destination per run.

```sh
uv run python -m clinical_eval_core.paired openmrs fixtures/paired/openmrs tests/fixtures/paired/openmrs.json artifacts/paired/openmrs
uv run python -m clinical_eval_core.paired synthea fixtures/paired/synthea tests/fixtures/paired/synthea.json artifacts/paired/synthea
uv run python -m clinical_eval_core.two_visit report artifacts/paired/openmrs
uv run python -m clinical_eval_core.two_visit report artifacts/paired/synthea
uv run pytest tests/test_paired.py tests/test_two_visit.py
```

The [visit tables and answer key](../packages/clinical-eval-core/src/clinical_eval_core/paired.py) come from the two synthetic development timelines and their scenario descriptions. Each row lists the visit date, type, adherence entry, result available by the final cutoff and the visit number of any result quoted in that note. The harness compares every visible record, checks the private history digest and reuses the original scorer and replay command. Review source changes before changing expectations.

Each chart has eight fixed responses. Inspect the three versions of the last note in q01–q03. Only the enriched and altered notes identify a barrier (`food` or `transport`). The extra detail survives the transcription error. In q04, the exact missed dose count remains `unknown`. An adherence category and a report of occasional missed doses can describe different time periods.

For q05–q08, distinguish the structured result, the number quoted by the note and whether they agree. The OpenMRS chart has a later sample whose result was unavailable at cutoff. Only the previous result of 34 is visible. The altered note quotes 35. Synthea has a same-day result of 41 and an altered quote of 42. In both cases the disagreement requires `conflict` and both citations.

All files except the individual question inputs remain private. Tests use small stand-ins for private histories. The full exercise requires the frozen exports. Passing checks demonstrate deterministic evidence handling on these examples. They say nothing about model performance or clinical realism.
