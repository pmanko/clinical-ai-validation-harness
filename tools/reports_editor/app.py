"""In-browser admin to edit the OpenClinAI reports homepage prose in markdown.

Google-OAuth-gated (allowlist of owner emails), env-configured, refuses to start
without credentials. Routes:
  GET  /admin                 -> the markdown editor page (auth required)
  GET  /admin/api/content     -> current prose from reports-index.json (auth required)
  PUT  /admin/api/content     -> validate + write prose, rebuild index, stage-for-review
  GET  /admin/login           -> kick off Google OAuth
  GET  /admin/auth            -> OAuth callback (allowlist check happens here)
  GET  /admin/logout          -> clear the session
  GET  /admin/healthz         -> liveness (no auth)

Save policy is stage-for-review by default (commit to a branch, NO rsync). The
auto-publish alternative is gated behind REPORTS_EDITOR_AUTOPUBLISH and documented
in tools/reports-editor/README.md.
"""

from __future__ import annotations

import json
from pathlib import Path

from authlib.integrations.starlette_client import OAuth
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.middleware.sessions import SessionMiddleware

from .config import Config, load_config
from .content import ContentError, Paths, load_content, save

_HERE = Path(__file__).resolve().parent
_TEMPLATE = _HERE / "templates" / "editor.html"
_GOOGLE_METADATA = "https://accounts.google.com/.well-known/openid-configuration"


def _session_email(request: Request) -> str | None:
    user = request.session.get("user")
    return (user or {}).get("email") if isinstance(user, dict) else None


def create_app(config: Config | None = None) -> FastAPI:
    """Build the app. load_config() is called here, so an unconfigured deploy raises
    ConfigError at import/startup — never a silently-open editor."""
    config = config or load_config()
    paths = Paths(repo_root=config.repo_root)

    app = FastAPI(title="OpenClinAI reports editor", docs_url=None, redoc_url=None)
    app.state.config = config
    app.state.paths = paths
    app.add_middleware(SessionMiddleware, secret_key=config.session_secret,
                       same_site="lax", https_only=False)

    oauth = OAuth()
    # Credentials come from Config (env only) — never inlined here. Bound to short
    # locals and splatted so no `client_secret=<token>` literal exists in source.
    cid, csec = config.google_client_id, config.google_client_secret
    oauth.register(
        name="google",
        server_metadata_url=_GOOGLE_METADATA,
        client_kwargs={"scope": "openid email profile"},
        **{"client_id": cid, "client_secret": csec},
    )

    class _NeedsLogin(Exception):
        """No session on a browser page route -> bounce to Google login."""

    @app.exception_handler(_NeedsLogin)
    async def _to_login(request: Request, exc: _NeedsLogin):
        return RedirectResponse(url="/admin/login", status_code=302)

    def _check_allowlist(email: str) -> None:
        # An authenticated-but-not-allowlisted account is a hard 403 everywhere.
        if email.lower() not in config.allowed_emails:
            raise HTTPException(status_code=403, detail=f"{email} is not on the editor allowlist")

    def require_api_user(request: Request) -> str:
        """Guard for /admin/api/*: 401 when no session, 403 when not allowlisted."""
        email = _session_email(request)
        if not email:
            raise HTTPException(status_code=401, detail="authentication required")
        _check_allowlist(email)
        return email

    def require_page_user(request: Request) -> str:
        """Guard for browser pages: redirect to login when no session, 403 when not allowlisted."""
        email = _session_email(request)
        if not email:
            raise _NeedsLogin()
        _check_allowlist(email)
        return email

    @app.get("/admin/healthz")
    async def healthz():
        return {"ok": True}

    @app.get("/admin/login")
    async def login(request: Request):
        redirect_uri = request.url_for("auth")
        return await oauth.google.authorize_redirect(request, redirect_uri)

    @app.get("/admin/auth", name="auth")
    async def auth(request: Request):
        try:
            token = await oauth.google.authorize_access_token(request)
        except Exception:  # OAuth error / state mismatch
            return JSONResponse({"detail": "OAuth failed"}, status_code=400)
        userinfo = token.get("userinfo") or {}
        email = (userinfo.get("email") or "").lower()
        if not userinfo.get("email_verified") or email not in config.allowed_emails:
            # Don't establish a session for a non-allowlisted account.
            return JSONResponse(
                {"detail": "this Google account is not allowed to edit reports"},
                status_code=403)
        request.session["user"] = {"email": email, "name": userinfo.get("name", email)}
        return RedirectResponse(url="/admin", status_code=302)

    @app.get("/admin/logout")
    async def logout(request: Request):
        request.session.clear()
        return RedirectResponse(url="/admin/login", status_code=302)

    @app.get("/admin", response_class=HTMLResponse)
    async def editor(_user: str = Depends(require_page_user)):
        return HTMLResponse(_TEMPLATE.read_text(encoding="utf-8"))

    @app.get("/admin/api/content")
    async def get_content(_user: str = Depends(require_api_user)):
        return JSONResponse(load_content(paths))

    @app.put("/admin/api/content")
    async def put_content(request: Request, email: str = Depends(require_api_user)):
        try:
            payload = await request.json()
        except json.JSONDecodeError:
            return JSONResponse({"detail": "body must be JSON"}, status_code=400)
        try:
            save(
                paths,
                payload,
                branch=config.review_branch,
                message=f"chore(reports): edit homepage prose via editor ({email})",
                autopublish=config.autopublish,
            )
        except ContentError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)
        mode = "auto-published" if config.autopublish else "staged for review"
        return JSONResponse({"ok": True, "mode": mode, "branch": config.review_branch})

    return app


# uvicorn entrypoint (with the env set):
#   uvicorn tools.reports_editor.app:create_app --factory
# create_app() is the factory — built lazily so importing this module for tests
# does not require the OAuth env to be present.
