"""Verify slim-core `validate` packaging works without heavy ETL or sibling-stream extras."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tomllib

import pytest

from harness.cli import main

ROOT = Path(__file__).resolve().parents[1]
BLOCKED_OPTIONAL_ROOTS = (
    "sqlmesh",
    "duckdb",
    "pymysql",
    "psycopg",
    "fhir",
    "rfc8785",
    "jsonschema",
)


def test_pyproject_core_dependencies_stay_slim() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    core_deps = [dep.lower() for dep in pyproject["project"]["dependencies"]]
    for heavy in ("sqlmesh", "duckdb", "pymysql", "psycopg", "fhir.resources", "rfc8785", "jsonschema"):
        assert all(not dep.startswith(heavy) for dep in core_deps), (
            f"{heavy} must live under [project.optional-dependencies], not core dependencies"
        )

    optional = pyproject["project"]["optional-dependencies"]
    for group in ("catalyst", "etl", "wahs", "all", "dev"):
        assert group in optional, f"missing optional-dependencies.{group}"
    assert any("clinical-ai-validation-harness[all]" in dep for dep in optional["dev"])


def test_validate_cli_and_core_modules_work_when_optional_deps_absent(tmp_path: Path) -> None:
    data_root = tmp_path / "data"
    (data_root / "comparison_sets").mkdir(parents=True)
    (data_root / "scenarios").mkdir()
    (data_root / "comparison_sets" / "smoke.json").write_text(
        json.dumps({"id": "smoke", "transport": "chartsearchai", "scenario_ids": ["s1"], "backend_ids": ["arm1"]}),
        encoding="utf-8",
    )
    (data_root / "scenarios" / "s1.json").write_text(
        json.dumps({"id": "s1", "patient_ref": "p-1", "turns": [{"n": 1, "question": "Latest visit?"}]}),
        encoding="utf-8",
    )
    (data_root / "backends.json").write_text(
        json.dumps(
            {
                "arm1": {
                    "label": "OpenMRS AI Engine (Gemma 4 12B)",
                    "kind": "provider_arm",
                    "provider": "hub",
                    "endpointUrl": "http://openmrs-ai-engine:8080/v1/chat/completions",
                    "modelName": "gemma-4-12b",
                }
            }
        ),
        encoding="utf-8",
    )

    script = f"""
import importlib.abc
import sys

BLOCKED = {set(BLOCKED_OPTIONAL_ROOTS)!r}

class OptionalBlocker(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        top = fullname.split(".", 1)[0].lower()
        if top in BLOCKED:
            raise ModuleNotFoundError(f"blocked optional module: {{fullname}}", name=top)
        return None

sys.meta_path.insert(0, OptionalBlocker())

import harness
import harness.cli
import harness.validate.runner
import harness.validate.report
import harness.validate.judge_runner
import harness.validate.concurrency

try:
    harness.cli.main(["validate", "--help"])
except SystemExit as exc:
    assert exc.code == 0, exc.code

rc = harness.cli.main(["validate", "check", "smoke", "--data-root", {str(data_root)!r}])
assert rc == 0, rc

loaded_blocked = sorted(m for m in sys.modules if m.split(".", 1)[0].lower() in BLOCKED)
assert not loaded_blocked, loaded_blocked
print("SLIM_CORE_OK")
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "SLIM_CORE_OK" in proc.stdout


def test_missing_extra_commands_surface_actionable_install_hint(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import builtins

    real_import = builtins.__import__

    def fake_import(name: str, globals=None, locals=None, fromlist=(), level: int = 0):
        if name.endswith("transform.run") or (level > 0 and name == "transform.run"):
            raise ModuleNotFoundError("No module named 'pymysql'", name="pymysql")
        if name.endswith("notebook_validation") or (level > 0 and name == "notebook_validation"):
            raise ModuleNotFoundError("No module named 'rfc8785'", name="rfc8785")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    monkeypatch.setattr("harness.validate.live_dashboard.ensure_live_dashboard", lambda **_: None)

    rc_etl = main(["transform", "run"])
    err_etl = capsys.readouterr().err
    assert rc_etl == 2
    assert "clinical-ai-validation-harness[etl]" in err_etl

    rc_cat = main(["catalyst", "run"])
    err_cat = capsys.readouterr().err
    assert rc_cat == 2
    assert "clinical-ai-validation-harness[catalyst]" in err_cat
