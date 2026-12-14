"""Read + correlate the hub's per-turn reasoning-trace artifact to a results.jsonl cell.

The med-agent-hub appends one structured package per turn to ``artifacts/hub-trace/trace.jsonl``
(``team._write_trace``): the shipped answer + in-depth claims + per-section confidence {level, note}
+ the ordered call steps. New traces carry the request session as an exact correlation key. Older
traces are matched by level, exact question, and the timestamp nearest the cell completion time.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .common.jsonl import read_jsonl


def trace_model_for_result(result: dict[str, Any], fallback_model: str | None = None) -> str | None:
    """Return the model/profile identity recorded with a result, if available.

    Historical reports must not depend on today's backend registry: aliases may be
    renamed or deleted after a run while its trace still uses the original profile.
    JSON-string responses are decoded; malformed JSON or non-object envelopes raise.
    """
    response = result.get("response")
    if isinstance(response, str):
        response = json.loads(response)
    if response is None:
        response = {}
    if not isinstance(response, dict):
        raise ValueError("result response must be a JSON object or null")
    response_model = str(response.get("model") or "").strip()
    return response_model or (result.get("request") or {}).get("profile") or fallback_model


def trace_transport_for_result(
    result: dict[str, Any], fallback_transport: str | None = None
) -> str | None:
    """Return the captured request transport for a result cell, if recorded."""
    request = (result or {}).get("request") or {}
    transport = str(
        request.get("transport")
        or (result or {}).get("transport")
        or fallback_transport
        or ""
    ).strip()
    if transport:
        return transport
    provider = str(request.get("provider") or "").strip().lower()
    if provider == "chartsearchai":
        return "chartsearchai"
    return None


def trace_medlog_run_id_for_result(result: dict[str, Any]) -> str | None:
    """Return the MedLog per-turn run UUID recorded with a result cell, if available."""
    medlog = (result or {}).get("medlog")
    if isinstance(medlog, dict):
        run_id = str(medlog.get("run_id") or "").strip()
        if run_id:
            return run_id
    response = (result or {}).get("response")
    if isinstance(response, str):
        try:
            response = json.loads(response)
        except ValueError:
            response = None
    if isinstance(response, dict):
        x_medlog = response.get("x_medlog")
        if isinstance(x_medlog, dict):
            run_id = str(x_medlog.get("run_id") or "").strip()
            if run_id:
                return run_id
    return None


def load_traces(trace_file: Path) -> list[dict[str, Any]]:
    """Parse the trace JSONL; tolerant of partial/malformed lines; [] if absent."""
    return read_jsonl(trace_file, strict=False)


def match_trace(
    traces,
    backend,
    started_at,
    ended_at,
    *,
    question=None,
    session=None,
    request_id=None,
    transport=None,
    medlog_run_id=None,
):
    """Return the trace for one result cell without borrowing an adjacent turn.

    Prefer exact MedLog per-turn ``run_id`` correlation first, then a turn-unique
    request id, then the stable request session, then the exact question (needed for
    historical traces), and finally the timestamp nearest the response completion.
    When the transport is ``chartsearchai`` (which mints its own request id on each Hub
    relay), a request id no trace carries falls back to session and question; for
    direct Hub calls, an explicit mismatching medlog_run_id or request id is rejected.
    """
    import datetime as _dt

    def _p(v):
        try:
            return _dt.datetime.fromisoformat(v)
        except (ValueError, TypeError):
            return None

    def _medlog_key(tr):
        return str(
            ((tr.get("medlog") or {}).get("run_id"))
            or tr.get("medlog_run_id")
            or ""
        ).strip()

    def _request_key(tr):
        return str(
            ((tr.get("correlation") or {}).get("request_id"))
            or tr.get("request_id")
            or ""
        ).strip()

    def _session_key(tr):
        return str(
            ((tr.get("correlation") or {}).get("session"))
            or tr.get("session")
            or ""
        ).strip()

    def _question_key(tr):
        return str(tr.get("question") or "").strip()

    def _apply_explicit_key(candidates, wanted, key):
        if not wanted:
            return candidates
        keyed = [item for item in candidates if key(item[0])]
        matches = [item for item in keyed if key(item[0]) == wanted]
        if matches:
            return matches
        if keyed:
            return []
        return candidates

    wanted_medlog_id = str(medlog_run_id or "").strip()
    wanted_request_id = str(request_id or "").strip()
    wanted_session = str(session or "").strip()
    wanted_question = str(question or "").strip()
    is_chartsearchai = str(transport or "").strip().lower() == "chartsearchai"

    if wanted_medlog_id:
        medlog_matches = [
            (tr, _p(tr.get("ts")))
            for tr in traces
            if _medlog_key(tr) == wanted_medlog_id
        ]
        if medlog_matches:
            medlog_matches = _apply_explicit_key(
                medlog_matches, wanted_session, _session_key
            )
            medlog_matches = _apply_explicit_key(
                medlog_matches, wanted_question, _question_key
            )
            if not medlog_matches:
                return None
            en = _p(ended_at)
            if en:
                dated = [item for item in medlog_matches if item[1] is not None]
                if dated:
                    return min(dated, key=lambda item: abs(item[1] - en))[0]
            return medlog_matches[-1][0]

    backend_traces = [tr for tr in traces if tr.get("level_id") == backend]
    if wanted_medlog_id and not is_chartsearchai:
        st_m, en_m = _p(started_at), _p(ended_at)
        window_medlog_keyed = []
        if wanted_request_id:
            window_medlog_keyed.extend(
                tr
                for tr in backend_traces
                if _request_key(tr) == wanted_request_id and _medlog_key(tr)
            )
        if st_m and en_m:
            lo_m, hi_m = st_m - _dt.timedelta(seconds=5), en_m + _dt.timedelta(seconds=5)
            window_medlog_keyed.extend(
                tr
                for tr in backend_traces
                if (ts := _p(tr.get("ts"))) is not None
                and lo_m <= ts <= hi_m
                and _medlog_key(tr)
            )
        if window_medlog_keyed:
            return None

    if wanted_request_id:
        request_matches = [
            (tr, _p(tr.get("ts")))
            for tr in backend_traces
            if _request_key(tr) == wanted_request_id
        ]
        if request_matches:
            if wanted_medlog_id and not is_chartsearchai:
                request_matches = _apply_explicit_key(
                    request_matches, wanted_medlog_id, _medlog_key
                )
            request_matches = _apply_explicit_key(
                request_matches, wanted_session, _session_key
            )
            request_matches = _apply_explicit_key(
                request_matches, wanted_question, _question_key
            )
            if not request_matches:
                return None
            en = _p(ended_at)
            if en:
                dated = [
                    item for item in request_matches if item[1] is not None
                ]
                if dated:
                    return min(dated, key=lambda item: abs(item[1] - en))[0]
            return request_matches[-1][0]

    st, en = _p(started_at), _p(ended_at)
    if not st or not en:
        return None
    lo, hi = st - _dt.timedelta(seconds=5), en + _dt.timedelta(seconds=5)
    candidates = []
    for tr in backend_traces:
        ts = _p(tr.get("ts"))
        if ts and lo <= ts <= hi:
            candidates.append((tr, ts))
    if not candidates:
        return None

    if wanted_request_id and not is_chartsearchai:
        request_candidates = [item for item in candidates if _request_key(item[0])]
        if request_candidates:
            return None

    # No trace carries this request id: ChartSearchAI mints its own id for each Hub call, so
    # the runner's id never reaches the Hub. Session, question and time still pin the turn.
    candidates = _apply_explicit_key(candidates, wanted_session, _session_key)
    candidates = _apply_explicit_key(candidates, wanted_question, _question_key)
    if not candidates:
        return None

    return min(candidates, key=lambda item: abs(item[1] - en))[0]
