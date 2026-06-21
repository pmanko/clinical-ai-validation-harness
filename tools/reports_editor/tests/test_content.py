"""The save core: validate + write prose -> rebuild index -> stage-for-review,
with git and the builder SEAMED so the test asserts the orchestration (and the
in-place, slug-preserving write) without a real git repo or subprocess."""

from __future__ import annotations

import json

import pytest

from tools.reports_editor.content import (
    ContentError, Paths, apply_content, load_content, save,
)

_SEED = {
    "intro": "old intro",
    "scoring_note": "old note",
    "extra_top_key": "must survive",
    "runs": [
        {"slug": "run-a", "title": "A", "summary": "sa", "takeaway": "ta", "private": 1},
        {"slug": "run-b", "title": "B", "summary": "sb", "takeaway": "tb"},
    ],
}


@pytest.fixture
def paths(tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "build-reports-index.py").write_text("# stub\n")
    (tmp_path / "reports-index.json").write_text(json.dumps(_SEED, indent=2) + "\n")
    return Paths(repo_root=tmp_path)


def _record(calls):
    def run(cmd, **kw):
        calls.append((tuple(cmd), kw))
        class R:  # noqa: D401
            returncode = 0
        return R()
    return run


def test_load_content_exposes_only_prose(paths):
    c = load_content(paths)
    assert c["intro"] == "old intro" and c["scoring_note"] == "old note"
    assert [r["slug"] for r in c["runs"]] == ["run-a", "run-b"]
    # non-prose run keys are not surfaced to the editor
    assert "private" not in c["runs"][0]


def test_apply_content_edits_prose_and_preserves_everything_else(paths):
    apply_content(paths, {
        "intro": "NEW intro **md**",
        "runs": [{"slug": "run-a", "summary": "NEW sa"}],
    })
    on_disk = json.loads(paths.index_json.read_text())
    assert on_disk["intro"] == "NEW intro **md**"
    assert on_disk["scoring_note"] == "old note"          # untouched
    assert on_disk["extra_top_key"] == "must survive"     # non-prose key survives
    assert on_disk["runs"][0]["summary"] == "NEW sa"
    assert on_disk["runs"][0]["title"] == "A"             # unspecified field untouched
    assert on_disk["runs"][0]["private"] == 1             # non-prose run key survives
    assert [r["slug"] for r in on_disk["runs"]] == ["run-a", "run-b"]  # order preserved


def test_apply_rejects_unknown_slug(paths):
    with pytest.raises(ContentError):
        apply_content(paths, {"runs": [{"slug": "ghost", "summary": "x"}]})


def test_apply_rejects_non_string_prose(paths):
    with pytest.raises(ContentError):
        apply_content(paths, {"intro": {"not": "a string"}})


def test_save_stage_for_review_writes_rebuilds_and_commits(paths):
    calls = []
    save(paths, {"intro": "edited"}, branch="reports-edits",
         message="msg", autopublish=False, run=_record(calls))

    # prose was written
    assert json.loads(paths.index_json.read_text())["intro"] == "edited"
    cmds = [c[0] for c in calls]
    # the index was rebuilt (builder invoked)
    assert any(c[0] == "uv" and "build-reports-index.py" in c[-1] for c in cmds)
    # staged for review: a git commit on the branch, NO rsync/push
    assert ("git", "switch", "-C", "reports-edits") in cmds
    assert any(c[:2] == ("git", "add") for c in cmds)
    assert any(c[:2] == ("git", "commit") for c in cmds)
    assert not any("rsync" in part for c in cmds for part in c)
    assert not any(c[:2] == ("git", "push") for c in cmds)


def test_save_autopublish_calls_publish_not_git_commit(paths):
    calls = []
    published = []
    save(paths, {"intro": "edited"}, branch="reports-edits", message="msg",
         autopublish=True, run=_record(calls), publish=lambda p: published.append(p))

    cmds = [c[0] for c in calls]
    assert any("build-reports-index.py" in c[-1] for c in cmds)  # still rebuilt
    assert published == [paths]                                   # publish hook fired
    assert not any(c[:2] == ("git", "commit") for c in cmds)      # no review commit


def test_save_autopublish_without_publish_callable_errors(paths):
    with pytest.raises(ContentError):
        save(paths, {"intro": "x"}, branch="b", message="m",
             autopublish=True, run=_record([]))
