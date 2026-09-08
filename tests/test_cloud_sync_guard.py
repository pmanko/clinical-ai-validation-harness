"""cloud-sync ships the checkout to the VM with rsync --delete. Two properties keep that from
erasing evidence that only lives on the VM (2026-09-07: a sync from a worktree with an empty
artifacts/reports/ deleted every published report):

1. the shared filter file never lets --delete touch VM-canonical paths, while still deleting a
   genuinely stale tracked file (so the rule is not vacuous);
2. the deletion gate refuses a dry-run that would delete more than the configured maximum unless
   the operator forces it.
"""
import os
import pathlib
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
FILTER = ROOT / "scripts" / "cloud-sync.filter"
LIB = ROOT / "scripts" / "cloud-sync-lib.sh"

VM_CANONICAL = [
    "artifacts/reports/run-1/index.html",
    "artifacts/reports/reports-index.json",
    "artifacts/validate/run-a/summary.json",
    "data/large-demo-data-2-7-0.sql",
    "logs/harness.log",
    "datasets/validation/comparison_sets/vm-only-set.json",
]
PROTECTED_PREFIXES = (
    "artifacts/reports/",
    "artifacts/validate/",
    "data/",
    "logs/",
    "datasets/validation/comparison_sets/",
)


def _deletions(tmp_path: pathlib.Path) -> list[str]:
    """What `rsync --delete` would remove from a VM-shaped dst when src lacks the VM-only files."""
    src, dst = tmp_path / "src", tmp_path / "dst"
    for d in (src, dst):
        (d / "scripts").mkdir(parents=True)
        (d / "scripts" / "keep.sh").write_text("x")
    (dst / "stale.py").write_text("removed from the checkout, must go")
    for rel in VM_CANONICAL:
        p = dst / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("only on the VM")
    out = subprocess.run(
        ["rsync", "-a", "--delete", "--dry-run", "-v", f"--filter=merge {FILTER}", f"{src}/", f"{dst}/"],
        capture_output=True, text=True, check=True,
    ).stdout
    return [line[len("deleting "):] for line in out.splitlines() if line.startswith("deleting ")]


def test_filter_file_is_the_one_cloud_sync_reads():
    assert FILTER.is_file()
    script = (ROOT / "scripts" / "cloud-sync.sh").read_text()
    assert "merge" in script and "cloud-sync.filter" in script, (
        "cloud-sync.sh must read scripts/cloud-sync.filter, or this test guards a file nothing uses")


def test_delete_never_reaches_vm_canonical_paths(tmp_path):
    deleted = _deletions(tmp_path)
    assert "stale.py" in deleted, "vacuous: a genuinely stale file must still be deleted"
    leaked = [d for d in deleted if d.startswith(PROTECTED_PREFIXES)]
    assert leaked == [], f"--delete would erase VM-canonical content: {leaked}"


def _gate(lines, env=None):
    return subprocess.run(
        ["bash", "-c", f". '{LIB}' && rsync_delete_gate"],
        input="".join(f"{line}\n" for line in lines),
        capture_output=True, text=True, env={**os.environ, **(env or {})},
    )


def test_gate_passes_a_small_deletion_set():
    r = _gate([f"deleting old-{i}.py" for i in range(5)] + ["scripts/keep.sh"])
    assert r.returncode == 0, r.stderr


def test_gate_refuses_a_mass_deletion_and_names_the_count():
    r = _gate([f"deleting targets/x/file-{i}" for i in range(60)])
    assert r.returncode != 0
    assert "60" in r.stdout + r.stderr


@pytest.mark.parametrize("env,expect_ok", [
    ({"CLOUD_SYNC_MAX_DELETES": "10"}, False),
    ({"CLOUD_SYNC_MAX_DELETES": "100"}, True),
    ({"CLOUD_SYNC_FORCE_DELETE": "1"}, True),
])
def test_gate_threshold_and_force_are_operator_controls(env, expect_ok):
    r = _gate([f"deleting targets/x/file-{i}" for i in range(20)], env)
    assert (r.returncode == 0) is expect_ok, r.stderr


def test_gate_refuses_any_deletion_under_a_sensitive_path_unless_forced():
    """Removing an OpenMRS module jar from the VM is a deliberate act, never a side effect of a
    checkout that happens to lack it (the 2026-09-07 sync deleted six distribution modules)."""
    lines = ["deleting artifacts/openmrs/modules/fhir2-4.0.0-SNAPSHOT.omod"]
    assert _gate(lines).returncode != 0
    assert _gate(lines, {"CLOUD_SYNC_FORCE_DELETE": "1"}).returncode == 0
