"""Read / validate / write the curated reports-index.json prose, then rebuild the
static index — the testable core of the editor, with git + rsync seamed out.

The editor only ever touches the four PROSE fields the homepage renders as markdown:
  - top-level `intro`, `scoring_note`
  - each run's `title`, `summary`, `takeaway`
Everything else in reports-index.json (the `runs` list, slugs, ordering) is left
byte-for-byte intact: the editor edits copy, it does not add/remove/reorder runs
(that's validate-publish.sh's job). `slug` is the join key and is never editable.

Save policy is STAGE-FOR-REVIEW by default (REPORTS_EDITOR_AUTOPUBLISH unset/false):
  write reports-index.json -> rebuild index.html -> git add + commit on a branch.
A human then reviews the commit and runs the normal publish (rsync) path. The
auto-publish alternative (write -> rebuild -> rsync straight to the VM) is gated
behind the flag and documented but intentionally NOT the default.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

# The four editable prose fields, split by where they live.
TOP_FIELDS = ("intro", "scoring_note")
RUN_FIELDS = ("title", "summary", "takeaway")


class ContentError(ValueError):
    """A malformed save payload — surfaced to the client as 400, never written."""


@dataclass
class Paths:
    """Resolved on-disk locations, injectable for tests."""
    repo_root: Path

    @property
    def index_json(self) -> Path:
        return self.repo_root / "reports-index.json"

    @property
    def builder(self) -> Path:
        return self.repo_root / "scripts" / "build-reports-index.py"


def load_content(paths: Paths) -> dict:
    """Return just the editable prose, shaped for the editor:
    {intro, scoring_note, runs: [{slug, title, summary, takeaway}, ...]}."""
    data = json.loads(paths.index_json.read_text(encoding="utf-8"))
    runs = []
    for r in data.get("runs", []):
        runs.append({
            "slug": r.get("slug", ""),
            **{k: r.get(k, "") for k in RUN_FIELDS},
        })
    return {
        **{k: data.get(k, "") for k in TOP_FIELDS},
        "runs": runs,
    }


def _validate(payload: dict, existing: dict) -> None:
    if not isinstance(payload, dict):
        raise ContentError("payload must be a JSON object")
    for k in TOP_FIELDS:
        if k in payload and not isinstance(payload[k], str):
            raise ContentError(f"{k} must be a string")
    runs = payload.get("runs")
    if runs is not None:
        if not isinstance(runs, list):
            raise ContentError("runs must be a list")
        known = {r.get("slug") for r in existing.get("runs", [])}
        for r in runs:
            slug = r.get("slug")
            if slug not in known:
                # The editor edits copy on EXISTING runs only — it can't invent a
                # run (no run data exists for it) or rename a slug (the join key).
                raise ContentError(f"unknown run slug: {slug!r}")
            for k in RUN_FIELDS:
                if k in r and not isinstance(r[k], str):
                    raise ContentError(f"runs[{slug}].{k} must be a string")


def apply_content(paths: Paths, payload: dict) -> dict:
    """Merge the edited prose into reports-index.json in place (prose fields only),
    preserving run order, slugs, and every non-prose key. Returns the written doc."""
    data = json.loads(paths.index_json.read_text(encoding="utf-8"))
    _validate(payload, {"runs": data.get("runs", [])})

    for k in TOP_FIELDS:
        if k in payload:
            data[k] = payload[k]

    by_slug = {r.get("slug"): r for r in payload.get("runs", [])}
    for run in data.get("runs", []):
        edited = by_slug.get(run.get("slug"))
        if edited:
            for k in RUN_FIELDS:
                if k in edited:
                    run[k] = edited[k]

    paths.index_json.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return data


def rebuild_index(paths: Paths, run: Callable[..., object] = subprocess.run) -> None:
    """Re-render artifacts/reports/index.html from the just-written manifest.
    `run` is injected so a test can assert the rebuild fires without shelling out."""
    run(["uv", "run", "python", str(paths.builder)],
        cwd=str(paths.repo_root), check=True)


def stage_for_review(
    paths: Paths,
    branch: str,
    message: str,
    run: Callable[..., object] = subprocess.run,
) -> None:
    """git add reports-index.json + commit on `branch` (created/switched if needed).
    Does NOT push and does NOT rsync — a human reviews, then publishes. `run` is
    injected so the save path is testable without a real git repo."""
    def git(*args: str) -> None:
        run(["git", *args], cwd=str(paths.repo_root), check=True)

    # Switch to (or create) the review branch, then stage + commit just the manifest.
    git("switch", "-C", branch)
    git("add", str(paths.index_json))
    git("commit", "-m", message)


def save(
    paths: Paths,
    payload: dict,
    *,
    branch: str,
    message: str,
    autopublish: bool = False,
    run: Callable[..., object] = subprocess.run,
    publish: Callable[[Paths], None] | None = None,
) -> dict:
    """The full save: validate+write prose -> rebuild index -> stage-for-review
    (default) OR autopublish (flag). Returns the written doc.

    autopublish=True is the documented later-mode alternative: after the rebuild it
    calls `publish` (the rsync-to-VM step) instead of a git commit. It is OFF by
    default; the safe path is to leave a reviewable commit and publish manually."""
    data = apply_content(paths, payload)
    rebuild_index(paths, run=run)
    if autopublish:
        if publish is None:
            raise ContentError("autopublish requested but no publish callable provided")
        publish(paths)
    else:
        stage_for_review(paths, branch=branch, message=message, run=run)
    return data
