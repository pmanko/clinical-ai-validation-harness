# Reports homepage editor

A small, Google-OAuth-gated FastAPI admin that lets the OpenClinAI owner rewrite the
**reports.openclinai.org homepage prose** in markdown, in the browser — no SSH, no
hand-editing JSON.

It edits exactly the curated copy the homepage renders:

| Field | Where it shows | Format |
|-------|----------------|--------|
| `intro` | the opening paragraph | markdown (inline) |
| `scoring_note` | the "How to read the scores" explainer | markdown (inline) |
| each run's `title` | the card heading | **plain text** (escaped) |
| each run's `summary` | the card body | markdown (block: paragraphs, lists) |
| each run's `takeaway` | the highlighted takeaway line | markdown (inline) |

It does **not** add, remove, or reorder runs and never touches a run's `slug` — that
remains `scripts/validate-publish.sh`'s job. The editor edits copy only.

## How it fits the existing pipeline

The homepage is built fully static: `scripts/build-reports-index.py` renders
`reports-index.json` → `artifacts/reports/index.html`, which Caddy `file_server`s on the
VM (rsync'd up by `scripts/validate-publish.sh`). The editor plugs in at the source:

```
browser  ──►  /admin (Caddy reverse_proxy)  ──►  reports-editor (FastAPI)
                                                    │  validate + write reports-index.json
                                                    │  rerun build-reports-index.py
                                                    └─ git commit on a review branch   ← default
                                                       (a human then publishes)
```

The four prose fields are now rendered as **sanitized markdown** by
`build-reports-index.py` (via `harness/reports_md.py`: `markdown-it-py` with raw-HTML
disabled + an `nh3` allowlist sanitizer). `title` stays escaped plain text.

## Save policy: stage-for-review (default) vs auto-publish

**Default — stage for review (safer, and what ships):** on save the editor writes
`reports-index.json`, reruns the index build, and `git commit`s the change to a review
branch (`REPORTS_EDITOR_REVIEW_BRANCH`, default `reports-edits`). It does **not** push and
does **not** rsync to the VM. A human reviews the commit and runs the normal publish step
(`scripts/validate-publish.sh`, or just rsync `artifacts/reports/`) to go live.

**Opt-in — auto-publish:** set `REPORTS_EDITOR_AUTOPUBLISH=true` to instead run the
write → rebuild → publish path on each save with no review gate. This is wired as a seam
(`save(..., autopublish=True, publish=<callable>)`) and intentionally **off by default**;
wiring the actual rsync-to-VM callable is left for when you want one-click publish. Leave
it off unless you trust every save to go straight to production.

## One-time Google OAuth setup (the owner must do this — I cannot)

You provision the OAuth client; the editor only reads its id/secret from the environment.

1. Go to the [Google Cloud Console](https://console.cloud.google.com/) → pick or create a
   project.
2. **APIs & Services → OAuth consent screen**: choose **External**, set an app name and
   support email. Under **Test users** (or publish the app) add every email that should be
   allowed to edit. The only scopes needed are `openid`, `email`, `profile` (the default
   non-sensitive set — no verification needed).
3. **APIs & Services → Credentials → Create credentials → OAuth client ID**:
   - Application type: **Web application**.
   - **Authorized redirect URIs** — add the callback for each place you run it:
     - local: `http://localhost:8081/admin/auth`
     - via the proxy locally: `http://localhost:8088/admin/auth` (your proxy port)
     - production: `https://reports.openclinai.org/admin/auth`
   - (Authorized JavaScript origins are not required — this is a server-side flow.)
4. Copy the generated **Client ID** and **Client secret** into the env vars below. Keep the
   secret out of git — env var only.

The redirect URI must match EXACTLY (scheme, host, port, path) or Google returns
`redirect_uri_mismatch`.

## Environment variables

| Var | Required | Purpose |
|-----|:--------:|---------|
| `REPORTS_EDITOR_GOOGLE_CLIENT_ID` | ✅ | OAuth client ID from step 4 |
| `REPORTS_EDITOR_GOOGLE_CLIENT_SECRET` | ✅ | OAuth client secret from step 4 |
| `REPORTS_EDITOR_ALLOWED_EMAILS` | ✅ | comma-separated allowlist, e.g. `owner@example.com,editor@example.com` |
| `REPORTS_EDITOR_SESSION_SECRET` | — | pins the session-cookie signing key (so logins survive a restart); a random one is generated if unset |
| `REPORTS_EDITOR_REVIEW_BRANCH` | — | branch the save commits land on (default `reports-edits`) |
| `REPORTS_EDITOR_AUTOPUBLISH` | — | `true` to auto-publish instead of stage-for-review (default off) |
| `REPORTS_EDITOR_REPO_ROOT` | — | repo path the editor writes into (default: the repo it's installed in; `/app` in the container) |

**The service refuses to start if any of the three required vars is missing** — there is no
unauthenticated mode. Never commit these values; pass them via the shell, a `.env` file
git-ignored, or your secret store.

## Run it locally

```bash
# from the repo root, with the three required vars set in your shell:
export REPORTS_EDITOR_GOOGLE_CLIENT_ID=...           # from Google Cloud
export REPORTS_EDITOR_GOOGLE_CLIENT_SECRET=...
export REPORTS_EDITOR_ALLOWED_EMAILS=you@example.com

uv run --extra reports-editor \
  uvicorn tools.reports_editor.app:create_app --factory --host 127.0.0.1 --port 8081
```

Open <http://localhost:8081/admin> → you'll be bounced to Google → after sign-in (with an
allowlisted email) the editor loads. Edit, **Save** stages a reviewable commit on
`reports-edits`. Inspect it with `git show reports-edits`, then publish when happy.

## Run it on the VM (behind the proxy)

The reports subdomain already serves the static homepage. The Caddyfile reverse-proxies
`/admin*` to the editor **only when `REPORTS_EDITOR_UPSTREAM` is set**, and the compose
service is behind the `reports-editor` profile (off by default).

1. Put the `REPORTS_EDITOR_*` vars (and `REPORTS_EDITOR_UPSTREAM=reports-editor:8081`) in
   `.env.chartsearch.cloud` — **git-ignored, never committed**.
2. Add `reports.openclinai.org/admin/auth` as an authorized redirect URI (step 3 above).
3. Bring up the editor alongside the stack:
   ```bash
   docker compose -f compose/openmrs-2.8-refapp.yml --profile reports-editor up -d --build reports-editor
   # recreate the proxy so it picks up REPORTS_EDITOR_UPSTREAM:
   docker compose -f compose/openmrs-2.8-refapp.yml up -d proxy
   ```
4. Visit `https://reports.openclinai.org/admin`.

The editor container bind-mounts the repo read-write, so saves land on the host checkout
and its git commits are visible there for review before you run the publish step. Because
auto-publish is off by default, going live is still the deliberate
`scripts/validate-publish.sh` rsync.

## Security notes

- Google OIDC + an **email allowlist**; an authenticated-but-not-allowlisted Google account
  is rejected (403) and never gets a session.
- All prose is rendered through `markdown-it-py` (raw HTML disabled) **and** an `nh3`
  sanitizer allowlist, so neither the editor nor a hand-edited `reports-index.json` can
  inject script/markup into the homepage.
- The editor writes only the prose fields; run data, slugs, and ordering are preserved
  byte-for-byte.
- EasyMDE is loaded from a CDN for convenience; vendor `easymde.min.{js,css}` and serve
  them locally if you want a zero-CDN deploy.

## Tests

```bash
uv run --extra reports-editor pytest tools/reports_editor/tests/ tests/test_reports_index_markdown.py
```

Covers: refuse-to-start without creds; auth required on protected routes (401 / login
redirect); allowlist 403; save writes + rebuilds + commits with git/rsync seamed; bad
payload → 400; and the markdown-renders / HTML-sanitized contract in the index builder.
