"""Producer/viewer boundary ownership tests (`openclinai.report.v2`)."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HARNESS_DIR = ROOT / "harness"
CORE_SRC = ROOT / "packages" / "clinical-eval-core" / "src" / "clinical_eval_core"
LIVE_MONITOR_SERVER = HARNESS_DIR / "validate" / "dashboard_server.py"
CORE_REPORT = CORE_SRC / "report.py"
VALIDATE_INIT = HARNESS_DIR / "validate" / "__init__.py"
CATALYST_REPORT = HARNESS_DIR / "catalyst" / "report.py"
STATS = CORE_SRC / "common" / "stats.py"


def test_stats_helpers_live_in_common_module() -> None:
    stats_ast = ast.parse(STATS.read_text(encoding="utf-8"))
    stats_fns = {n.name for n in ast.walk(stats_ast) if isinstance(n, ast.FunctionDef)}
    assert {"avg", "percentile", "box_stats", "robust_axis_max", "ordered_unique"} <= stats_fns


def test_harness_producers_emit_pure_v2_json_without_embedded_html_shells() -> None:
    for base_dir in (HARNESS_DIR, CORE_SRC):
        for path in sorted(base_dir.rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            assert "report-shell.js" not in text, f"{path} references viewer asset report-shell.js"
            if path == LIVE_MONITOR_SERVER:
                # The local :8099 live monitor intentionally serves its thin shell over HTTP;
                # it must never revert to --freeze or emit static openclinai.report.v2 packets.
                assert "--freeze" not in text, f"{path} must not emit static --freeze snapshots"
                assert "openclinai.report.v2" not in text, f"{path} must not emit openclinai.report.v2"
                continue
            assert "<!doctype html>" not in text.lower(), f"{path} embeds an HTML document shell"
            assert "dashboard-shell.js" not in text, f"{path} references viewer asset dashboard-shell.js"

    core_rep_text = CORE_REPORT.read_text(encoding="utf-8")
    assert "def build_report" in core_rep_text
    assert ".report.v2" in core_rep_text
    assert 'schema_prefix="openclinai"' in VALIDATE_INIT.read_text(encoding="utf-8")

    cat_rep_text = CATALYST_REPORT.read_text(encoding="utf-8")
    assert "def build_report" in cat_rep_text
    assert "openclinai.report.v2" in cat_rep_text
