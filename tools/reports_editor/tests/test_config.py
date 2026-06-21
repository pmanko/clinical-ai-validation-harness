"""The editor must REFUSE TO START without OAuth creds + an allowlist — there is no
unauthenticated mode. These pin that gate."""

from __future__ import annotations

import pytest

from tools.reports_editor.config import ConfigError, load_config

_FULL = {
    "REPORTS_EDITOR_GOOGLE_CLIENT_ID": "cid",
    "REPORTS_EDITOR_GOOGLE_CLIENT_SECRET": "secret",
    "REPORTS_EDITOR_ALLOWED_EMAILS": "owner@example.com, Second@Example.com",
}


def test_missing_each_required_var_raises():
    for drop in _FULL:
        env = {k: v for k, v in _FULL.items() if k != drop}
        with pytest.raises(ConfigError) as exc:
            load_config(env)
        assert drop in str(exc.value)


def test_blank_value_is_treated_as_missing():
    env = {**_FULL, "REPORTS_EDITOR_GOOGLE_CLIENT_SECRET": "   "}
    with pytest.raises(ConfigError):
        load_config(env)


def test_full_env_builds_config_with_lowercased_allowlist():
    cfg = load_config(_FULL)
    assert cfg.google_client_id == "cid"
    assert cfg.allowed_emails == frozenset({"owner@example.com", "second@example.com"})
    # defaults: stage-for-review (autopublish OFF) on the review branch
    assert cfg.autopublish is False
    assert cfg.review_branch == "reports-edits"


def test_autopublish_flag_parsed():
    cfg = load_config({**_FULL, "REPORTS_EDITOR_AUTOPUBLISH": "true"})
    assert cfg.autopublish is True
    cfg2 = load_config({**_FULL, "REPORTS_EDITOR_AUTOPUBLISH": "no"})
    assert cfg2.autopublish is False
