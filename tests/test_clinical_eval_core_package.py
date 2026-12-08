"""Verify `packages/clinical-eval-core` packaging, hygiene, and standalone execution."""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys
import tomllib

ROOT = Path(__file__).resolve().parents[1]
PKG_ROOT = ROOT / "packages" / "clinical-eval-core"
PKG_SRC = PKG_ROOT / "src"

_FORBIDDEN_HEX = (
    "6f70656e636c696e6169",
    "77616873",
    "636174616c797374",
    "6c617961",
    "646973736572746174696f6e",
    "706864",
)


def test_clinical_eval_core_pyproject_is_slim_and_mpl() -> None:
    pyproject = tomllib.loads((PKG_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = pyproject["project"]
    assert project["name"] == "clinical-eval-core"
    assert project["license"] == {"text": "MPL-2.0"}
    deps = [d.lower() for d in project["dependencies"]]
    assert len(deps) == 1 and deps[0].startswith("requests"), deps


def test_clinical_eval_core_hygiene_zero_umbrella_tokens() -> None:
    words = [bytes.fromhex(h).decode("ascii") for h in _FORBIDDEN_HEX]
    pat = re.compile(r"\b(" + "|".join(re.escape(w) for w in words) + r")\b", re.IGNORECASE)
    hits: list[str] = []
    for path in sorted(PKG_ROOT.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(PKG_ROOT).as_posix()
        if "__pycache__" in rel or ".egg-info" in rel or rel.endswith((".pyc", ".whl")):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for match in pat.finditer(text):
            hits.append(f"{rel}: {match.group(0)}")
    assert not hits, "Forbidden tokens in clinical-eval-core:\n" + "\n".join(hits)


def test_clinical_eval_core_runs_headless_without_harness_or_heavy_deps(tmp_path: Path) -> None:
    data_root = tmp_path / "data"
    (data_root / "comparison_sets").mkdir(parents=True)
    (data_root / "scenarios").mkdir(parents=True)
    (data_root / "charts").mkdir(parents=True)
    (data_root / "comparison_sets" / "smoke.json").write_text(
        json.dumps(
            {
                "id": "smoke",
                "transport": "openai-compatible",
                "scenario_ids": ["s1"],
                "backend_ids": ["b1"],
            }
        ),
        encoding="utf-8",
    )
    (data_root / "scenarios" / "s1.json").write_text(
        json.dumps(
            {
                "id": "s1",
                "patient_ref": "p1",
                "turns": [
                    {
                        "n": 1,
                        "question": "Latest creatinine?",
                        "checks": {"answer_includes": ["0\\.9"], "cite_types": ["Observation"]},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (data_root / "charts" / "p1.json").write_text(
        json.dumps(
            {
                "patient": {"uuid": "p1", "name": "Demo Patient"},
                "valid_uuids": ["obs-1"],
                "mappings": [
                    {
                        "index": 1,
                        "resourceType": "Observation",
                        "resourceUuid": "obs-1",
                        "display": "Creatinine 0.9 mg/dL",
                    }
                ],
                "chart_snapshot": "[1] (2026-11-01) Creatinine 0.9 mg/dL",
            }
        ),
        encoding="utf-8",
    )
    (data_root / "backends.json").write_text(
        json.dumps(
            {
                "b1": {
                    "label": "Local Model",
                    "kind": "model",
                    "endpointUrl": "http://127.0.0.1:8080/v1/chat/completions",
                    "modelName": "gemma-4-12b",
                }
            }
        ),
        encoding="utf-8",
    )
    out_dir = tmp_path / "out"

    script = f"""
import importlib.abc
import json
import pathlib
import sys

sys.path.insert(0, {str(PKG_SRC)!r})
BLOCKED = {{"harness", "yaml", "sqlmesh", "duckdb", "pymysql", "psycopg", "fhir", "rfc8785", "jsonschema"}}

class Blocker(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        top = fullname.split(".", 1)[0].lower()
        if top in BLOCKED:
            raise ModuleNotFoundError(f"blocked: {{fullname}}", name=top)
        return None

sys.meta_path.insert(0, Blocker())

import clinical_eval_core
from clinical_eval_core.execution import validate_execution_contract
from clinical_eval_core.models import load_comparison_set
from clinical_eval_core.resolver import resolve_backends
from clinical_eval_core.transports import ChatResult
from clinical_eval_core.runner import run_comparison
from clinical_eval_core.expectations import check_run

data_root = pathlib.Path({str(data_root)!r})
out_dir = pathlib.Path({str(out_dir)!r})
cset = load_comparison_set(data_root / "comparison_sets" / "smoke.json")
backends = resolve_backends(cset.backend_ids, data_root / "backends.json")
validate_execution_contract(cset, backends)

class FakeTransport:
    def new_session(self, patient: str) -> str:
        return f"sess-{{patient}}"

    def chat(self, patient: str, session: str | None, question: str, *, profile=None, endpoint_url=None, request_id=None):
        return ChatResult(
            status=200,
            envelope={{
                "session": session,
                "answer": "Latest creatinine is 0.9 mg/dL [1].",
                "references": [{{"index": 1, "resourceType": "Observation", "resourceUuid": "obs-1"}}],
                "blocks": [],
            }},
            latency_ms=42,
        )

res = run_comparison(
    comparison_set_id="smoke",
    client=FakeTransport(),
    data_root=data_root,
    output_dir=out_dir,
    reference_date="2026-11-26",
)
outcomes = check_run(res.run_dir)
assert len(outcomes) == 1 and outcomes[0]["passed"] is True, outcomes
report = json.loads((res.run_dir / "report-data.json").read_text(encoding="utf-8"))
summary = json.loads((res.run_dir / "run-summary.json").read_text(encoding="utf-8"))
assert report["schema"] == "clinical_eval.report.v2", report["schema"]
assert summary["schema"] == "clinical_eval.summary.v2", summary["schema"]
assert not (res.run_dir / "dashboard-data.json").exists()
assert "chart_url" not in report["runs"][0]["patients"][0]
print("CLINICAL_EVAL_CORE_STANDALONE_OK")
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "CLINICAL_EVAL_CORE_STANDALONE_OK" in proc.stdout
