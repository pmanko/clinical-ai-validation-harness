from __future__ import annotations

import json
from pathlib import Path

import pytest

from harness.cli import main as cli_main
from harness.validate.client import MedAgentHubClient
from harness.validate.medlog_eval import (
    normalize_uuid,
    publish_evaluations_to_medlog,
    verify_medlog_clickhouse,
)
from harness.validate.runner import run_comparison


class _Resp:
    def __init__(self, status_code: int, payload=None, text: str = "", headers=None):
        self.status_code = status_code
        self._payload = payload
        self.text = text or (json.dumps(payload) if payload is not None else "")
        self.headers = dict(headers or {})

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def _write_run_fixture(run_dir: Path) -> tuple[str, str, str]:
    exp_id = "99999999-9999-4999-8999-999999999999"
    medlog_run_id = "11111111-1111-4111-8111-111111111111"
    output_event_id = "33333333-3333-4333-8333-333333333333"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run_manifest.json").write_text(
        json.dumps({"run_id": exp_id, "project": "test", "component": "validate"}),
        encoding="utf-8",
    )
    (run_dir / "run_meta.json").write_text(
        json.dumps({"run_id": exp_id, "backends": {}}),
        encoding="utf-8",
    )
    row = {
        "run_id": exp_id,
        "scenario_id": "am-cd4-history",
        "backend_id": "hub-12b-verified",
        "turn": 1,
        "request": {"patient": "p1", "session": "s1", "question": "CD4?"},
        "response": {"answer": "CD4 72 [obs#1]", "references": [{"index": 1}]},
        "metrics": {"http_status": 200, "answer_chars": 14, "citation_count": 1},
        "medlog": {
            "run_id": medlog_run_id,
            "start_event_id": "22222222-2222-4222-8222-222222222222",
            "output_event_id": output_event_id,
        },
    }
    (run_dir / "results.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
    (run_dir / "expectations.jsonl").write_text(
        json.dumps(
            {
                "scenario_id": "am-cd4-history",
                "backend_id": "hub-12b-verified",
                "turn": 1,
                "passed": True,
                "failures": [],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (run_dir / "judge.jsonl").write_text(
        json.dumps(
            {
                "scenario_id": "am-cd4-history",
                "backend_id": "hub-12b-verified",
                "accuracy": 10,
                "completeness": 10,
                "relevance": 10,
                "harm": False,
                "note": "Accurate CD4 citation.",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return exp_id, medlog_run_id, output_event_id


def test_runner_forwards_lineage_and_stores_medlog_on_results_row(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CI", "1")
    data = tmp_path / "data"
    (data / "scenarios").mkdir(parents=True)
    (data / "charts").mkdir(parents=True)
    (data / "comparison_sets").mkdir(parents=True)
    (data / "backends.json").write_text(
        json.dumps(
            {
                "hub-12b-verified": {
                    "label": "Verified 12B",
                    "endpointUrl": "http://hub:8080/v1/chat/completions",
                    "modelName": "gemma-4-12b",
                    "execution": {"mode": "verified"},
                }
            }
        ),
        encoding="utf-8",
    )
    (data / "comparison_sets" / "smoke.json").write_text(
        json.dumps(
            {
                "id": "smoke",
                "transport": "med-agent-hub",
                "scenario_ids": ["sc1"],
                "backend_ids": ["hub-12b-verified"],
            }
        ),
        encoding="utf-8",
    )
    (data / "scenarios" / "sc1.json").write_text(
        json.dumps(
            {
                "id": "sc1",
                "patient_ref": "pat-1",
                "turns": [{"n": 1, "question": "CD4?"}],
            }
        ),
        encoding="utf-8",
    )

    seen = []
    client = MedAgentHubClient(
        base_url="http://hub:8080/v1/chat/completions",
        min_interval_s=0,
        max_retries=1,
        retry_wait_s=0,
    )

    def fake_post(url, json=None, headers=None, timeout=None):
        seen.append({"url": url, "body": json, "headers": headers})
        return _Resp(
            200,
            payload={
                "model": "gemma-4-12b:verified",
                "choices": [
                    {"message": {"content": '{"answer":"CD4 72 [obs#1].","references":[{"index":1}]}'}}
                ],
                "x_medlog": {
                    "run_id": "11111111-1111-4111-8111-111111111111",
                    "start_event_id": "22222222-2222-4222-8222-222222222222",
                    "output_event_id": "33333333-3333-4333-8333-333333333333",
                },
            },
            headers={"traceparent": "00-abcdef1234567890abcdef1234567890-1234567890abcdef-01"},
        )

    client._session.post = fake_post
    out = run_comparison(
        comparison_set_id="smoke",
        client=client,
        data_root=data,
        output_dir=tmp_path / "out",
    )
    assert out.result_count == 1
    assert seen[0]["body"]["context"]["lineage_run_id"] == out.run_id
    row = json.loads(out.results_path.read_text(encoding="utf-8").splitlines()[0])
    assert row["medlog"]["run_id"] == "11111111-1111-4111-8111-111111111111"
    assert row["medlog"]["output_event_id"] == "33333333-3333-4333-8333-333333333333"


def test_publish_evaluations_to_medlog_posts_valid_user_feedback_and_handles_dedupe(tmp_path: Path):
    run_dir = tmp_path / "run1"
    exp_id, medlog_run_id, output_event_id = _write_run_fixture(run_dir)

    posted = []

    class FakeSession:
        def __init__(self, statuses):
            self._statuses = list(statuses)

        def post(self, url, json=None, headers=None, timeout=None):
            posted.append({"url": url, "json": json, "headers": headers})
            status, body = self._statuses.pop(0)
            return _Resp(status, payload=body)

    sess = FakeSession(
        [
            (201, {"event_id": "ok"}),
            (400, {"code": "duplicate_event", "message": "already seen"}),
        ]
    )
    r1 = publish_evaluations_to_medlog(
        run_dir,
        endpoint="http://event-receiver:5000",
        api_key="secret-key",
        session=sess,
    )
    assert r1["published_count"] == 1
    assert r1["deduplicated_count"] == 0
    assert (run_dir / "medlog_publish_receipt.json").is_file()

    payload = posted[0]["json"]
    assert posted[0]["url"] == "http://event-receiver:5000/event/user-feedback"
    assert posted[0]["headers"]["X-API-Key"] == "secret-key"
    assert payload["run_id"] == medlog_run_id
    assert payload["parent_event_id"] == output_event_id
    assert payload["feedback"]["feedback_type"] == "text"
    eval_ctx = payload["semantic_context"]["evaluation"]
    assert eval_ctx["name"] == "clinical_eval.blind_judge"
    assert eval_ctx["score"] == 100.0
    assert eval_ctx["label"] == "pass"
    assert eval_ctx["response_id"] == output_event_id
    assert eval_ctx["emit_event"] is True
    assert payload["semantic_context"]["lineage"]["run_id"] == exp_id

    # Re-publish is idempotent when receiver returns duplicate_event.
    r2 = publish_evaluations_to_medlog(
        run_dir,
        endpoint="http://event-receiver:5000",
        api_key="secret-key",
        session=sess,
    )
    assert r2["published_count"] == 0
    assert r2["deduplicated_count"] == 1
    assert posted[1]["json"]["event_id"] == posted[0]["json"]["event_id"]


def test_publish_evaluations_raises_on_validation_error(tmp_path: Path):
    run_dir = tmp_path / "run_err"
    _write_run_fixture(run_dir)

    class ErrSession:
        def post(self, url, json=None, headers=None, timeout=None):
            return _Resp(400, payload={"code": "validation_error", "message": "bad payload"})

    with pytest.raises(RuntimeError, match="MedLog rejected user-feedback"):
        publish_evaluations_to_medlog(
            run_dir,
            endpoint="http://event-receiver:5000",
            api_key="secret-key",
            session=ErrSession(),
        )


def test_verify_medlog_clickhouse_passes_and_detects_missing_evals(tmp_path: Path):
    run_dir = tmp_path / "run_ch"
    exp_id, medlog_run_id, output_event_id = _write_run_fixture(run_dir)
    start_id = "22222222-2222-4222-8222-222222222222"
    art_id = "44444444-4444-4444-8444-444444444444"
    eval_id = "55555555-5555-4555-8555-555555555555"

    events_jsonl = "\n".join(
        json.dumps(r)
        for r in [
            {
                "RunId": medlog_run_id,
                "EventType": "inference-start",
                "EventId": start_id,
                "ParentEventId": "",
                "eval_name": "",
                "eval_score": "",
                "eval_response_id": "",
                "lineage_id": exp_id,
                "artifact_desc": "",
            },
            {
                "RunId": medlog_run_id,
                "EventType": "internal-artifact",
                "EventId": art_id,
                "ParentEventId": start_id,
                "eval_name": "",
                "eval_score": "",
                "eval_response_id": "",
                "lineage_id": exp_id,
                "artifact_desc": "pre_gate_draft",
            },
            {
                "RunId": medlog_run_id,
                "EventType": "human-output",
                "EventId": output_event_id,
                "ParentEventId": start_id,
                "eval_name": "",
                "eval_score": "",
                "eval_response_id": "",
                "lineage_id": exp_id,
                "artifact_desc": "",
            },
            {
                "RunId": medlog_run_id,
                "EventType": "user-feedback",
                "EventId": eval_id,
                "ParentEventId": output_event_id,
                "eval_name": "clinical_eval.blind_judge",
                "eval_score": "100",
                "eval_response_id": output_event_id,
                "lineage_id": exp_id,
                "artifact_desc": "",
            },
        ]
    )
    summary_jsonl = json.dumps(
        {
            "RunId": medlog_run_id,
            "event_count": 4,
            "model_id": "gemma-4-12b",
            "caller_type": "service",
            "caller_id": "clinical-ai-validation-harness",
            "target_type": "patient",
            "target_id": "p1",
            "output_type": "text",
            "feedback_type": "text",
        }
    )

    class ChSession:
        def __init__(self, include_feedback: bool = True):
            self.include_feedback = include_feedback

        def post(self, url, data=None, headers=None, timeout=None, auth=None):
            sql = data.decode("utf-8")
            if "medlog_events" in sql:
                lines = events_jsonl.splitlines()
                if not self.include_feedback:
                    lines = [ln for ln in lines if '"user-feedback"' not in ln]
                return _Resp(200, text="\n".join(lines) + "\n")
            return _Resp(200, text=summary_jsonl + "\n")

    out = verify_medlog_clickhouse(
        run_dir,
        clickhouse_url="http://ch-server:8123",
        timeout_s=0.1,
        session=ChSession(include_feedback=True),
    )
    assert out["verified"] is True
    assert out["counts_by_event_type"]["user-feedback"] == 1
    assert (run_dir / "medlog_verification.json").is_file()

    with pytest.raises(RuntimeError, match="missing user-feedback evaluation"):
        verify_medlog_clickhouse(
            run_dir,
            clickhouse_url="http://ch-server:8123",
            timeout_s=0.05,
            poll_interval_s=0.01,
            session=ChSession(include_feedback=False),
        )


def test_cli_verify_medlog_subcommand_parses_and_validates(tmp_path: Path, monkeypatch):
    run_dir = tmp_path / "run_cli"
    _write_run_fixture(run_dir)
    monkeypatch.setattr(
        "clinical_eval_core.medlog_eval.publish_evaluations_to_medlog",
        lambda rd, **kw: {
            "total_cells": 1,
            "published_count": 1,
            "deduplicated_count": 0,
        },
    )
    monkeypatch.setattr(
        "clinical_eval_core.medlog_eval.verify_medlog_clickhouse",
        lambda rd, **kw: {
            "total_cells": 1,
            "counts_by_event_type": {"inference-start": 1, "human-output": 1},
        },
    )
    rc = cli_main(
        [
            "validate",
            "verify-medlog",
            "--run-dir",
            str(run_dir),
            "--publish-evals",
            "--medlog-endpoint",
            "http://event-receiver:5000",
            "--clickhouse-url",
            "http://ch-server:8123",
        ]
    )
    assert rc == 0
    assert normalize_uuid("non-uuid-run-id").count("-") == 4
