"""Editor configuration, read from the environment. NEVER hard-code a secret here.

The service REFUSES TO START unless the Google OAuth credentials and the email
allowlist are all present — there is no unauthenticated mode. Importing this module
and calling load_config() is the single gate; the app calls it at startup so a
misconfigured deploy fails loudly with a clear message instead of serving an open
editor.
"""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path


class ConfigError(RuntimeError):
    """A required credential / setting is missing — the service must not start."""


@dataclass(frozen=True)
class Config:
    google_client_id: str
    google_client_secret: str
    allowed_emails: frozenset[str]
    session_secret: str
    repo_root: Path
    review_branch: str
    autopublish: bool
    extra: dict = field(default_factory=dict)


_REQUIRED = {
    "REPORTS_EDITOR_GOOGLE_CLIENT_ID": "Google OAuth client ID",
    "REPORTS_EDITOR_GOOGLE_CLIENT_SECRET": "Google OAuth client secret",
    "REPORTS_EDITOR_ALLOWED_EMAILS": "comma-separated allowlist of owner emails",
}


def load_config(env: dict[str, str] | None = None) -> Config:
    """Build Config from the environment, or raise ConfigError naming what's missing.
    `env` is injectable for tests; defaults to os.environ."""
    env = os.environ if env is None else env

    missing = [f"{k} ({desc})" for k, desc in _REQUIRED.items() if not (env.get(k) or "").strip()]
    if missing:
        raise ConfigError(
            "reports-editor refuses to start — these env vars are unset:\n  - "
            + "\n  - ".join(missing)
            + "\n\nNever run the editor unauthenticated. See tools/reports-editor/README.md."
        )

    emails = frozenset(
        e.strip().lower() for e in env["REPORTS_EDITOR_ALLOWED_EMAILS"].split(",") if e.strip()
    )
    if not emails:
        raise ConfigError("REPORTS_EDITOR_ALLOWED_EMAILS is set but contains no emails.")

    # A stable session secret keeps logins alive across restarts; if the owner
    # doesn't pin one we generate an ephemeral one (sessions drop on restart).
    session_secret = (env.get("REPORTS_EDITOR_SESSION_SECRET") or "").strip() or secrets.token_urlsafe(32)

    repo_root = Path(env.get("REPORTS_EDITOR_REPO_ROOT") or Path(__file__).resolve().parents[2])
    review_branch = (env.get("REPORTS_EDITOR_REVIEW_BRANCH") or "reports-edits").strip()
    autopublish = (env.get("REPORTS_EDITOR_AUTOPUBLISH") or "").strip().lower() in ("1", "true", "yes", "on")

    return Config(
        google_client_id=env["REPORTS_EDITOR_GOOGLE_CLIENT_ID"].strip(),
        google_client_secret=env["REPORTS_EDITOR_GOOGLE_CLIENT_SECRET"].strip(),
        allowed_emails=emails,
        session_secret=session_secret,
        repo_root=repo_root,
        review_branch=review_branch,
        autopublish=autopublish,
    )
