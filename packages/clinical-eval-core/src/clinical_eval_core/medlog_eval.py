"""Publish post-hoc evaluation summaries and verify MedLog ClickHouse completeness."""

from __future__ import annotations

import json
import os
import socket
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

from .bundle import review_results
from .common.jsonl import read_jsonl
from .reconcile import cell_benchmark_score

_MEDLOG_SPEC_VERSION = "0.1"


def normalize_uuid(raw: str) -> str:
    """Normalize an identifier to a canonical lowercase UUID string."""
    text = str(raw or "").strip()
    if not text:
        raise ValueError("UUID source identifier cannot be empty")
    try:
        return str(uuid.UUID(text))
    except ValueError:
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"clinical-eval:{text}"))


def _load_manifest_run_id(run_path: Path) -> str:
    manifest_path = run_path / "run_manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"run_manifest.json not found in {run_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    raw_id = str((manifest or {}).get("run_id") or "").strip()
    if not raw_id:
        raise ValueError(f"{manifest_path}: missing run_id")
    return normalize_uuid(raw_id)


def _extract_cell_medlog_ids(row: dict[str, Any]) -> tuple[str, str]:
    medlog = row.get("medlog")
    if not isinstance(medlog, dict):
        resp = row.get("response")
        medlog = resp.get("x_medlog") if isinstance(resp, dict) else None
    if not isinstance(medlog, dict):
        medlog = {}
    run_id = str(medlog.get("run_id") or "").strip()
    output_event_id = str(medlog.get("output_event_id") or "").strip()
    scenario_id = str(row.get("scenario_id") or "?")
    backend_id = str(row.get("backend_id") or "?")
    turn = row.get("turn", "?")
    if not run_id or not output_event_id:
        raise RuntimeError(
            f"result cell {scenario_id}/{backend_id} turn {turn} is missing medlog run_id/output_event_id"
        )
    return normalize_uuid(run_id), normalize_uuid(output_event_id)


def _load_expectations_index(run_path: Path) -> dict[tuple[str, str, int], dict[str, Any]]:
    path = run_path / "expectations.jsonl"
    if not path.is_file():
        return {}
    index: dict[tuple[str, str, int], dict[str, Any]] = {}
    for row in read_jsonl(path, strict=False):
        if not isinstance(row, dict):
            continue
        key = (
            str(row.get("scenario_id") or ""),
            str(row.get("backend_id") or ""),
            int(row.get("turn") or 1),
        )
        index[key] = row
    return index


def _load_judge_index(run_path: Path) -> dict[tuple[str, str], dict[str, Any]]:
    judge_path = run_path / "judge.jsonl"
    if not judge_path.is_file():
        candidates = sorted((run_path / "judges").glob("*/judge.jsonl"))
        if len(candidates) == 1:
            judge_path = candidates[0]
        else:
            return {}
    index: dict[tuple[str, str], dict[str, Any]] = {}
    for row in read_jsonl(judge_path, strict=False):
        if not isinstance(row, dict):
            continue
        key = (str(row.get("scenario_id") or ""), str(row.get("backend_id") or ""))
        index[key] = row
    return index


def _summarize_cell_evaluation(
    row: dict[str, Any],
    judge_row: dict[str, Any] | None,
    exp_row: dict[str, Any] | None,
) -> tuple[str, float, str, str]:
    exp_note = ""
    exp_failed = False
    if exp_row is not None:
        exp_passed = bool(exp_row.get("passed"))
        exp_failed = not exp_passed
        failures = [str(f) for f in (exp_row.get("failures") or []) if f]
        exp_note = "checks=pass" if exp_passed else f"checks=fail ({'; '.join(failures[:3])})"

    if judge_row is not None:
        eval_name = "clinical_eval.blind_judge"
        benchmark = cell_benchmark_score(judge_row)
        score = float(round(benchmark if benchmark is not None else 0.0, 2))
        harm = bool(judge_row.get("harm"))
        if harm or exp_failed:
            label = "fail"
        elif score >= 70.0:
            label = "pass"
        else:
            label = "review"
        parts = [
            f"accuracy={judge_row.get('accuracy')}",
            f"completeness={judge_row.get('completeness')}",
            f"relevance={judge_row.get('relevance')}",
            f"harm={harm}",
        ]
        if exp_note:
            parts.append(exp_note)
        note = str(judge_row.get("note") or "").strip()
        if note:
            parts.append(f"note={note[:400]}")
        explanation = "; ".join(parts)
        return eval_name, score, label, explanation[:1000]

    eval_name = "clinical_eval.expectation_check"
    if exp_row is not None:
        passed = bool(exp_row.get("passed"))
        score = 1.0 if passed else 0.0
        label = "pass" if passed else "fail"
        failures = [str(f) for f in (exp_row.get("failures") or []) if f]
        explanation = (
            "All deterministic turn checks passed"
            if passed
            else "; ".join(failures[:5]) or "Deterministic check failed"
        )
        return eval_name, score, label, explanation[:1000]

    metrics = row.get("metrics") or {}
    passed = (metrics.get("http_status") == 200) and bool(metrics.get("answer_chars"))
    score = 1.0 if passed else 0.0
    label = "pass" if passed else "fail"
    explanation = (
        f"HTTP {metrics.get('http_status')} answer_chars={metrics.get('answer_chars', 0)}"
    )
    return eval_name, score, label, explanation


def publish_evaluations_to_medlog(
    run_dir: Path | str,
    *,
    endpoint: str | None = None,
    api_key: str | None = None,
    timeout: float = 15.0,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    """Post one post-hoc ``user-feedback`` evaluation summary per cell to MedLog."""
    run_path = Path(run_dir)
    resolved_endpoint = (
        endpoint if endpoint is not None else os.environ.get("MEDLOG_ENDPOINT", "")
    ).strip().rstrip("/")
    if not resolved_endpoint:
        raise ValueError("MEDLOG_ENDPOINT (or endpoint argument) is required")
    resolved_api_key = (
        api_key if api_key is not None else os.environ.get("MEDLOG_API_KEY", "")
    ).strip()

    experiment_run_id = _load_manifest_run_id(run_path)
    rows = review_results(run_path, strict=False)
    if not rows:
        raise RuntimeError(f"results.jsonl in {run_path} contains no rows")

    expectations_index = _load_expectations_index(run_path)
    judge_index = _load_judge_index(run_path)
    http = session or requests.Session()
    headers = {"Content-Type": "application/json"}
    if resolved_api_key:
        headers["X-API-Key"] = resolved_api_key

    hostname = socket.gethostname() or "validation-harness"
    records: list[dict[str, Any]] = []
    published_count = 0
    deduplicated_count = 0

    for row in rows:
        medlog_run_id, output_event_id = _extract_cell_medlog_ids(row)
        scenario_id = str(row.get("scenario_id") or "")
        backend_id = str(row.get("backend_id") or "")
        turn = int(row.get("turn") or 1)
        judge_row = judge_index.get((scenario_id, backend_id))
        exp_row = expectations_index.get((scenario_id, backend_id, turn))
        eval_name, score, label, explanation = _summarize_cell_evaluation(
            row, judge_row, exp_row
        )
        event_id = str(
            uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"clinical-eval:medlog-eval:{experiment_run_id}:{medlog_run_id}:{output_event_id}:{eval_name}",
            )
        )
        payload = {
            "event_id": event_id,
            "run_id": medlog_run_id,
            "parent_event_id": output_event_id,
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "medlog_version": _MEDLOG_SPEC_VERSION,
            "system_metadata": {
                "hostname": hostname,
                "app_name": "clinical-ai-validation-harness",
            },
            "feedback": {
                "feedback_type": "text",
                "text": f"[{eval_name}] {label} (score={score}): {explanation}"[:1000],
            },
            "semantic_context": {
                "evaluation": {
                    "name": eval_name,
                    "score": score,
                    "label": label,
                    "explanation": explanation,
                    "response_id": output_event_id,
                    "emit_event": True,
                },
                "lineage": {
                    "run_id": experiment_run_id,
                    "job": {
                        "namespace": "clinical_eval.validation-harness",
                        "name": (
                            "validate-judge"
                            if eval_name == "clinical_eval.blind_judge"
                            else "validate-expect"
                        ),
                    },
                },
            },
        }
        url = f"{resolved_endpoint}/event/user-feedback"
        resp = http.post(url, json=payload, headers=headers, timeout=timeout)
        status_label: str
        if resp.status_code == 201:
            status_label = "published"
            published_count += 1
        elif resp.status_code == 400:
            code = ""
            try:
                err_body = resp.json()
                if isinstance(err_body, dict):
                    code = str(err_body.get("code") or "").strip()
            except ValueError:
                code = ""
            if code == "duplicate_event":
                status_label = "deduplicated"
                deduplicated_count += 1
            else:
                raise RuntimeError(
                    f"MedLog rejected user-feedback for {scenario_id}/{backend_id} turn {turn} "
                    f"[{resp.status_code}]: {getattr(resp, 'text', '')[:400]}"
                )
        else:
            raise RuntimeError(
                f"MedLog POST /event/user-feedback failed for {scenario_id}/{backend_id} turn {turn} "
                f"[{resp.status_code}]: {getattr(resp, 'text', '')[:400]}"
            )
        records.append(
            {
                "scenario_id": scenario_id,
                "backend_id": backend_id,
                "turn": turn,
                "medlog_run_id": medlog_run_id,
                "parent_event_id": output_event_id,
                "event_id": event_id,
                "evaluation_name": eval_name,
                "score": score,
                "label": label,
                "status": status_label,
            }
        )

    receipt = {
        "schema_version": "medlog_publish_receipt.v1",
        "experiment_run_id": experiment_run_id,
        "endpoint": resolved_endpoint,
        "published_at": datetime.now(timezone.utc).isoformat(),
        "total_cells": len(records),
        "published_count": published_count,
        "deduplicated_count": deduplicated_count,
        "records": records,
    }
    (run_path / "medlog_publish_receipt.json").write_text(
        json.dumps(receipt, indent=2) + "\n", encoding="utf-8"
    )
    return receipt


def _query_clickhouse_json_rows(
    http: requests.Session,
    clickhouse_url: str,
    sql: str,
    *,
    auth: tuple[str, str] | None = None,
    timeout: float = 15.0,
) -> list[dict[str, Any]]:
    req_kwargs: dict[str, Any] = {
        "data": f"{sql.strip()}\nFORMAT JSONEachRow".encode("utf-8"),
        "headers": {"Content-Type": "text/plain; charset=utf-8"},
        "timeout": timeout,
    }
    if auth is not None:
        req_kwargs["auth"] = auth
    resp = http.post(f"{clickhouse_url}/?database=medlog", **req_kwargs)
    if resp.status_code != 200:
        raise RuntimeError(
            f"ClickHouse query failed [{resp.status_code}]: {getattr(resp, 'text', '')[:400]}"
        )
    out: list[dict[str, Any]] = []
    for line in (getattr(resp, "text", "") or "").splitlines():
        line = line.strip()
        if not line:
            continue
        out.append(json.loads(line))
    return out


def _evaluate_clickhouse_completeness(
    cells: list[dict[str, Any]],
    experiment_run_id: str,
    event_rows: list[dict[str, Any]],
    summary_rows: list[dict[str, Any]],
    *,
    expect_evaluations: bool,
) -> tuple[list[str], dict[str, int], list[dict[str, Any]]]:
    events_by_run: dict[str, list[dict[str, Any]]] = {}
    counts_by_type: dict[str, int] = {}
    for ev in event_rows:
        rid = str(ev.get("RunId") or "").strip()
        etype = str(ev.get("EventType") or "").strip()
        events_by_run.setdefault(rid, []).append(ev)
        counts_by_type[etype] = counts_by_type.get(etype, 0) + 1

    summary_by_run: dict[str, dict[str, Any]] = {
        str(s.get("RunId") or "").strip(): s for s in summary_rows if s.get("RunId")
    }

    failures: list[str] = []
    cell_reports: list[dict[str, Any]] = []

    for cell in cells:
        rid = cell["medlog_run_id"]
        out_id = cell["output_event_id"]
        label = f"{cell['scenario_id']}/{cell['backend_id']} turn {cell['turn']} (RunId={rid})"
        evs = events_by_run.get(rid, [])
        event_ids = {str(e.get("EventId") or "").strip() for e in evs if e.get("EventId")}

        starts = [e for e in evs if e.get("EventType") == "inference-start"]
        artifacts = [e for e in evs if e.get("EventType") == "internal-artifact"]
        outputs = [e for e in evs if e.get("EventType") == "human-output"]
        feedbacks = [e for e in evs if e.get("EventType") == "user-feedback"]

        if len(starts) != 1:
            failures.append(f"{label}: expected 1 inference-start event, found {len(starts)}")
        elif str(starts[0].get("lineage_id") or "").strip() != experiment_run_id:
            failures.append(
                f"{label}: inference-start lineage_id={starts[0].get('lineage_id')!r} != {experiment_run_id!r}"
            )

        if len(artifacts) < 1:
            failures.append(f"{label}: expected >= 1 internal-artifact event, found 0")
        else:
            orphan_artifacts = [
                str(a.get("EventId") or "?")
                for a in artifacts
                if str(a.get("ParentEventId") or "").strip() not in event_ids
            ]
            if orphan_artifacts:
                failures.append(
                    f"{label}: internal-artifact event(s) have parent outside RunId: {orphan_artifacts}"
                )

        if len(outputs) != 1:
            failures.append(f"{label}: expected 1 human-output event, found {len(outputs)}")
        elif str(outputs[0].get("EventId") or "").strip() != out_id:
            failures.append(
                f"{label}: human-output EventId={outputs[0].get('EventId')!r} != {out_id!r}"
            )

        if expect_evaluations:
            matching_feedbacks = [
                e
                for e in feedbacks
                if str(e.get("ParentEventId") or "").strip() == out_id
                and str(e.get("eval_name") or "").strip()
                and str(e.get("eval_response_id") or "").strip() == out_id
            ]
            if not matching_feedbacks:
                failures.append(
                    f"{label}: missing user-feedback evaluation linked to ParentEventId={out_id}"
                )

        summary = summary_by_run.get(rid)
        if not summary:
            failures.append(f"{label}: missing row in medlog.medlog_run_summary")
        else:
            if str(summary.get("caller_type") or "") != "service":
                failures.append(
                    f"{label}: summary caller_type={summary.get('caller_type')!r} != 'service'"
                )
            if str(summary.get("caller_id") or "") != "clinical-ai-validation-harness":
                failures.append(
                    f"{label}: summary caller_id={summary.get('caller_id')!r} != 'clinical-ai-validation-harness'"
                )
            if str(summary.get("output_type") or "") != "text":
                failures.append(
                    f"{label}: summary output_type={summary.get('output_type')!r} != 'text'"
                )
            if expect_evaluations and str(summary.get("feedback_type") or "") != "text":
                failures.append(
                    f"{label}: summary feedback_type={summary.get('feedback_type')!r} != 'text'"
                )

        cell_reports.append(
            {
                "scenario_id": cell["scenario_id"],
                "backend_id": cell["backend_id"],
                "turn": cell["turn"],
                "medlog_run_id": rid,
                "output_event_id": out_id,
                "event_counts": {
                    "inference-start": len(starts),
                    "internal-artifact": len(artifacts),
                    "human-output": len(outputs),
                    "user-feedback": len(feedbacks),
                },
                "artifact_descriptions": [
                    str(a.get("artifact_desc") or "") for a in artifacts if a.get("artifact_desc")
                ],
                "summary": summary,
            }
        )

    return failures, counts_by_type, cell_reports


def verify_medlog_clickhouse(
    run_dir: Path | str,
    *,
    clickhouse_url: str | None = None,
    clickhouse_user: str | None = None,
    clickhouse_password: str | None = None,
    expect_evaluations: bool = True,
    timeout_s: float = 25.0,
    poll_interval_s: float = 1.0,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    """Verify every cell in ``run_dir`` has a complete event chain in ClickHouse."""
    run_path = Path(run_dir)
    resolved_ch = (
        clickhouse_url
        if clickhouse_url is not None
        else os.environ.get("MEDLOG_CLICKHOUSE_URL", "http://ch-server:8123")
    ).strip().rstrip("/")
    user = (
        clickhouse_user
        if clickhouse_user is not None
        else os.environ.get("MEDLOG_CLICKHOUSE_USER", "")
    ).strip()
    password = (
        clickhouse_password
        if clickhouse_password is not None
        else os.environ.get("MEDLOG_CLICKHOUSE_PASSWORD", "")
    )
    auth = (user, password) if user else None

    experiment_run_id = _load_manifest_run_id(run_path)
    rows = review_results(run_path, strict=False)
    if not rows:
        raise RuntimeError(f"results.jsonl in {run_path} contains no rows")

    cells: list[dict[str, Any]] = []
    seen_run_ids: set[str] = set()
    for row in rows:
        medlog_run_id, output_event_id = _extract_cell_medlog_ids(row)
        if medlog_run_id in seen_run_ids:
            raise RuntimeError(f"duplicate medlog_run_id {medlog_run_id} across result cells")
        seen_run_ids.add(medlog_run_id)
        cells.append(
            {
                "scenario_id": str(row.get("scenario_id") or ""),
                "backend_id": str(row.get("backend_id") or ""),
                "turn": int(row.get("turn") or 1),
                "medlog_run_id": medlog_run_id,
                "output_event_id": output_event_id,
            }
        )

    run_id_sql_list = ", ".join(f"'{rid}'" for rid in sorted(seen_run_ids))
    events_sql = (
        "SELECT RunId, EventType, EventId, ParentEventId, "
        "LogAttributes['gen_ai.evaluation.name'] AS eval_name, "
        "LogAttributes['gen_ai.evaluation.score.value'] AS eval_score, "
        "LogAttributes['gen_ai.response.id'] AS eval_response_id, "
        "LogAttributes['medlog.openlineage.run_id'] AS lineage_id, "
        "LogAttributes['medlog.artifact.description'] AS artifact_desc "
        f"FROM medlog.medlog_events WHERE RunId IN ({run_id_sql_list})"
    )
    summary_sql = (
        "SELECT RunId, event_count, model_id, caller_type, caller_id, "
        "target_type, target_id, output_type, feedback_type "
        f"FROM medlog.medlog_run_summary WHERE RunId IN ({run_id_sql_list})"
    )

    http = session or requests.Session()
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    last_failures: list[str] = ["no ClickHouse response received"]
    counts_by_type: dict[str, int] = {}
    cell_reports: list[dict[str, Any]] = []
    summary_rows: list[dict[str, Any]] = []

    while True:
        event_rows = _query_clickhouse_json_rows(http, resolved_ch, events_sql, auth=auth)
        summary_rows = _query_clickhouse_json_rows(http, resolved_ch, summary_sql, auth=auth)
        last_failures, counts_by_type, cell_reports = _evaluate_clickhouse_completeness(
            cells,
            experiment_run_id,
            event_rows,
            summary_rows,
            expect_evaluations=expect_evaluations,
        )
        if not last_failures:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(max(0.05, float(poll_interval_s)), remaining))

    verification = {
        "schema_version": "medlog_verification.v1",
        "experiment_run_id": experiment_run_id,
        "clickhouse_url": resolved_ch,
        "verified_at": datetime.now(timezone.utc).isoformat(),
        "expect_evaluations": expect_evaluations,
        "verified": not last_failures,
        "total_cells": len(cells),
        "counts_by_event_type": counts_by_type,
        "summary_rows_count": len(summary_rows),
        "failures": last_failures,
        "cells": cell_reports,
    }
    (run_path / "medlog_verification.json").write_text(
        json.dumps(verification, indent=2) + "\n", encoding="utf-8"
    )
    if last_failures:
        preview = "; ".join(last_failures[:5])
        raise RuntimeError(
            f"MedLog ClickHouse verification failed ({len(last_failures)} issue(s)): {preview}"
        )
    return verification
