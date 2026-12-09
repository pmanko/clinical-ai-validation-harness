"""Pure JSON builder and live status/detail provider for diagnostic dashboards (`openclinai.dashboard.v2`)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from clinical_eval_core.common.dashboard_shards import write_sharded_dashboard_packet
from clinical_eval_core.dashboard_data import (
    _captured_backends,
    _make_feed_item,
    _read_scenario_expectations,
    _read_scenario_turn_count,
    _row_conformed as _core_row_conformed,
    _row_judged,
    arm_models,
    build_dashboard_data as _core_build_dashboard_data,
    build_detail_from_rows as _core_build_detail_from_rows,
    build_status_from_loaded as _core_build_status_from_loaded,
    deduplicate_dashboard_details,
    profile_titles,
    read_judge_actors,
    run_family as _core_run_family,
)

try:
    from harness.catalyst.attribution import blame as _blame
    from harness.catalyst.notebook_validation import assertion_class

    CLASSIFIER_SOURCE: str | None = "harness.catalyst.notebook_validation"
    _CLASSIFIER_ERROR = ""
except Exception as _classifier_error:  # pragma: no cover - deployment guard
    CLASSIFIER_SOURCE = None
    _CLASSIFIER_ERROR = str(_classifier_error)

    def assertion_class(name: str) -> str:
        return "conformance"

    def _blame(assertions: Any, ledger_path: Any = None) -> dict[str, Any]:
        return {"kind": "invalid", "root": None, "consequences": 0, "rationale": None}


blame_failure = _blame

_SQL_CLAUSE = re.compile(
    r"\s+(FROM|WHERE|GROUP BY|ORDER BY|HAVING|LIMIT|OFFSET|UNION ALL|UNION"
    r"|LEFT JOIN|RIGHT JOIN|FULL JOIN|INNER JOIN|CROSS JOIN|JOIN|ON|AND|OR)\s+",
    re.IGNORECASE,
)


def _row_conformed(r: dict[str, Any], assertion_classifier: Any | None = None) -> bool:
    return _core_row_conformed(r, assertion_classifier=assertion_classifier or assertion_class)


def format_sql(sql: Any) -> Any:
    """Break a single-line SQL query at clause boundaries for display."""
    if not sql or not isinstance(sql, str) or "\n" in sql or not re.match(r"\s*(SELECT|WITH)\b", sql, re.IGNORECASE):
        return sql

    def _break(chunk: str) -> str:
        return _SQL_CLAUSE.sub(
            lambda m: "\n"
            + ("  " if m.group(1).upper() in ("ON", "AND", "OR") else "")
            + m.group(1).upper()
            + " ",
            chunk,
        )

    parts = re.split(r"('(?:[^']|'')*')", sql)
    return "".join(part if i % 2 else _break(part) for i, part in enumerate(parts))


def run_family(run: Path | str) -> str:
    run_path = Path(run)
    if (run_path / "suite.json").exists():
        return "catalyst"
    try:
        manifest = json.loads((run_path / "run_manifest.json").read_text(encoding="utf-8"))
        explicit = str(manifest.get("family") or manifest.get("report_family") or "").strip().lower()
        if explicit in ("chartsearchai", "wahs", "catalyst", "clinical_qa") or explicit:
            return explicit
        comp = str(manifest.get("component") or "").lower()
        if "wahs" in comp:
            return "wahs"
        if "catalyst" in comp:
            return "catalyst"
    except Exception:
        pass
    return _core_run_family(run_path)


def catalyst_expectation(run: Path | str, scenario_id: str) -> dict[str, Any] | None:
    try:
        suite = json.loads((Path(run) / "suite.json").read_text(encoding="utf-8"))
    except Exception:
        return None
    scenario = next(
        (s for s in suite.get("scenarios") or [] if s.get("id") == scenario_id), None
    )
    if not scenario:
        return None
    gold = scenario.get("baseGoldCheck") or scenario.get("successorGoldCheck")
    return {
        "criterion": scenario.get("comment") or "",
        "question": scenario.get("initialQuestion") or "",
        "baseOutcome": scenario.get("expectedBaseOutcome", "ready"),
        "turns": [
            {
                "instruction": t.get("instruction"),
                "expectedOutcome": t.get("expectedOutcome", "ready"),
            }
            for t in scenario.get("turns") or []
        ],
        "goldCheck": (
            {"mode": gold.get("mode"), "referenceSql": gold.get("referenceSql")}
            if gold
            else None
        ),
    }


def _warning_for_family(family: str) -> str | None:
    del family
    if CLASSIFIER_SOURCE:
        return None
    return (
        "This page cannot classify assertions ("
        + _CLASSIFIER_ERROR
        + "), so every failure is shown as unexpected behaviour. "
        "Serve the dashboard from a checkout whose harness package "
        "matches this script."
    )


def _catalyst_passed_turn(r: dict[str, Any]) -> dict[str, Any]:
    m = r.get("metrics") or {}
    resp = r.get("response") or {}
    request = r.get("request") or {}
    return {
        "turn": r.get("turn"),
        "question": request.get("question", ""),
        "answer": format_sql(resp.get("answer")) or "",
        "status": m.get("http_status"),
        "latency_ms": m.get("latency_ms"),
        "chars": m.get("answer_chars"),
        "error": r.get("error"),
        "catalyst": {
            "passed": m.get("passed"),
            "question": resp.get("question"),
            "baseOutcome": resp.get("baseOutcome"),
            "baseAnswerText": resp.get("baseAnswerText"),
            "baseSql": format_sql(resp.get("baseSql")),
            "expectedBaseOutcome": resp.get("expectedBaseOutcome"),
            "turns": [
                {**turn, "sql": format_sql(turn.get("sql"))}
                for turn in resp.get("turns") or []
            ],
            "failedAssertions": resp.get("failedAssertions") or [],
            "resultPreview": resp.get("resultPreview"),
            "conformed": not any(
                (item.get("class") or assertion_class(item.get("name") or ""))
                == "conformance"
                for item in resp.get("failedAssertions") or []
            ),
        },
    }


def _catalyst_extra_detail(run_path: Path, scenario: str, family: str) -> dict[str, Any]:
    return {
        "catalystExpected": catalyst_expectation(run_path, scenario)
        if family == "catalyst"
        else None
    }


def build_status_from_loaded(
    run_path: Path,
    *,
    events: list[dict[str, Any]],
    results: list[dict[str, Any]],
    judge_actors: dict[str, list[dict[str, Any]]] | None = None,
    canonical_rows: list[dict[str, Any]] | None = None,
    check_precision: dict[str, Any] | None = None,
    judging: dict[str, Any] | None = None,
) -> dict[str, Any]:
    fam = run_family(run_path)
    return _core_build_status_from_loaded(
        run_path,
        events=events,
        results=results,
        judge_actors=judge_actors,
        canonical_rows=canonical_rows,
        check_precision=check_precision,
        judging=judging,
        assertion_classifier=assertion_class,
        family_override=fam,
        warning=_warning_for_family(fam),
    )


def build_status(
    run: Path | str | None, *, since_seq: int | None = None
) -> dict[str, Any]:
    if not run:
        return {"run": None}
    from harness.validate.run_index import GLOBAL_RUN_INDEX

    return GLOBAL_RUN_INDEX.get(Path(run)).get_status(since_seq=since_seq)


def build_detail_from_rows(
    run_path: Path,
    scenario: str,
    backend: str,
    rows: list[dict[str, Any]],
    *,
    traces: list[dict[str, Any]] | None = None,
    judge_by_actor: dict[str, dict[str, Any]] | None = None,
    chart_fixture: dict[str, Any] | None = None,
    chart_loaded: bool = False,
    expectations: dict[str, Any] | None = None,
    catalyst_expected: dict[str, Any] | None = None,
    family: str | None = None,
) -> dict[str, Any]:
    fam = family or run_family(run_path)
    cat_exp = (
        catalyst_expected
        if catalyst_expected is not None or fam != "catalyst"
        else catalyst_expectation(run_path, scenario)
    )
    return _core_build_detail_from_rows(
        run_path,
        scenario,
        backend,
        rows,
        traces=traces,
        judge_by_actor=judge_by_actor,
        chart_fixture=chart_fixture,
        chart_loaded=chart_loaded,
        expectations=expectations,
        passed_turn_builder=_catalyst_passed_turn,
        extra_detail_fields={"catalystExpected": cat_exp},
    )


def build_detail(run: Path | str | None, scenario: str, backend: str) -> dict[str, Any]:
    if not run or not scenario or not backend:
        return {"turns": []}
    from harness.validate.run_index import GLOBAL_RUN_INDEX

    return GLOBAL_RUN_INDEX.get(Path(run)).get_detail(scenario, backend)


def build_dashboard_data(run_dir: Path | str) -> dict[str, Any]:
    return _core_build_dashboard_data(
        run_dir,
        family_resolver=run_family,
        assertion_classifier=assertion_class,
        warning_builder=_warning_for_family,
        passed_turn_builder=_catalyst_passed_turn,
        extra_detail_builder=_catalyst_extra_detail,
    )


def write_dashboard_data(
    run_dir: Path | str,
    payload: dict[str, Any] | None = None,
) -> Path:
    run_path = Path(run_dir)
    data = payload if payload is not None else build_dashboard_data(run_path)
    return write_sharded_dashboard_packet(run_path, data)


__all__ = [
    "CLASSIFIER_SOURCE",
    "_captured_backends",
    "_make_feed_item",
    "_read_scenario_expectations",
    "_read_scenario_turn_count",
    "_row_conformed",
    "_row_judged",
    "arm_models",
    "assertion_class",
    "blame_failure",
    "build_dashboard_data",
    "build_detail",
    "build_detail_from_rows",
    "build_status",
    "build_status_from_loaded",
    "catalyst_expectation",
    "deduplicate_dashboard_details",
    "format_sql",
    "profile_titles",
    "read_judge_actors",
    "run_family",
    "write_dashboard_data",
]
