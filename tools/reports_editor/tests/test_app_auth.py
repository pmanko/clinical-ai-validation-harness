"""Auth is enforced on every /admin route except the public login/health seams:
no session -> 401 (api) / redirect (page); a session whose email is NOT on the
allowlist -> 403; an allowlisted session -> 200 and PUT runs the save.

The OAuth round-trip is not exercised (it needs Google); instead we forge the
SAME signed session cookie SessionMiddleware would set, which is exactly what the
middleware reads. save() is patched so the test stays hermetic (no git/builder)."""

from __future__ import annotations

import base64
import json

import pytest
from fastapi.testclient import TestClient
from itsdangerous import TimestampSigner

from tools.reports_editor import app as app_mod
from tools.reports_editor.config import Config

# Not a credential — a fixed key so the test can forge the same signed session
# cookie the SessionMiddleware would emit.
TEST_SIGNING_KEY = "unit-test-fixed-key"


@pytest.fixture
def cfg(tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "build-reports-index.py").write_text("# stub\n")
    (tmp_path / "reports-index.json").write_text(json.dumps(
        {"intro": "i", "scoring_note": "n", "runs": [{"slug": "r", "title": "T", "summary": "s", "takeaway": "t"}]},
        indent=2) + "\n")
    return Config(
        google_client_id="cid", google_client_secret="secret",
        allowed_emails=frozenset({"owner@example.com"}),
        session_secret=TEST_SIGNING_KEY, repo_root=tmp_path,
        review_branch="reports-edits", autopublish=False,
    )


def session_cookie(email: str) -> dict[str, str]:
    """Forge the signed 'session' cookie the SessionMiddleware would emit."""
    data = base64.b64encode(json.dumps({"user": {"email": email, "name": email}}).encode())
    signed = TimestampSigner(TEST_SIGNING_KEY).sign(data).decode()
    return {"session": signed}


def client(cfg):
    return TestClient(app_mod.create_app(cfg))


# --------------------------------------------------------------------------- #
# no session -> blocked
# --------------------------------------------------------------------------- #
def test_api_requires_auth(cfg):
    r = client(cfg).get("/admin/api/content")
    assert r.status_code == 401


def test_page_redirects_to_login_when_unauthenticated(cfg):
    r = client(cfg).get("/admin", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "/admin/login"


def test_put_requires_auth(cfg):
    r = client(cfg).put("/admin/api/content", json={"intro": "x"})
    assert r.status_code == 401


def test_healthz_is_public(cfg):
    assert client(cfg).get("/admin/healthz").status_code == 200


# --------------------------------------------------------------------------- #
# session present but not allowlisted -> 403
# --------------------------------------------------------------------------- #
def test_non_allowlisted_session_is_forbidden(cfg):
    c = client(cfg)
    r = c.get("/admin/api/content", cookies=session_cookie("stranger@evil.com"))
    assert r.status_code == 403


# --------------------------------------------------------------------------- #
# allowlisted session -> through
# --------------------------------------------------------------------------- #
def test_allowlisted_session_can_read_content(cfg):
    c = client(cfg)
    r = c.get("/admin/api/content", cookies=session_cookie("owner@example.com"))
    assert r.status_code == 200
    body = r.json()
    assert body["intro"] == "i"
    assert body["runs"][0]["slug"] == "r"


def test_allowlisted_put_invokes_save(cfg, monkeypatch):
    seen = {}

    def fake_save(paths, payload, **kw):
        seen["payload"] = payload
        seen["kw"] = kw
        return {}

    monkeypatch.setattr(app_mod, "save", fake_save)
    c = client(cfg)
    r = c.put("/admin/api/content",
              cookies=session_cookie("owner@example.com"),
              json={"intro": "edited"})
    assert r.status_code == 200
    assert r.json()["mode"] == "staged for review"
    assert seen["payload"] == {"intro": "edited"}
    # the configured review branch + autopublish flag are threaded into save()
    assert seen["kw"]["branch"] == "reports-edits"
    assert seen["kw"]["autopublish"] is False


def test_put_rejects_bad_content_with_400(cfg, monkeypatch):
    from tools.reports_editor.content import ContentError

    def boom(*a, **k):
        raise ContentError("bad slug")

    monkeypatch.setattr(app_mod, "save", boom)
    r = client(cfg).put("/admin/api/content",
                        cookies=session_cookie("owner@example.com"),
                        json={"runs": [{"slug": "ghost"}]})
    assert r.status_code == 400
    assert "bad slug" in r.json()["detail"]
