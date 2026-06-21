"""In-browser, Google-OAuth-gated editor for the reports homepage prose.

Run: REPORTS_EDITOR_* env set, then
  uv run --extra reports-editor uvicorn tools.reports_editor.app:create_app --factory
See tools/reports_editor/README.md for setup.
"""
