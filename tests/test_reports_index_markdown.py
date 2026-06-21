"""The reports homepage prose is authored in markdown, so the index builder must
render `intro`, `scoring_note`, `summary`, and `takeaway` as markdown -> sanitized
HTML (NOT html.escape()'d plain text). `title` stays escaped plain text.

These pin both halves of the contract:
  - markdown actually renders (a `**bold**` becomes <strong>, a `- ` list becomes <ul>),
  - injected HTML is neutralized (a <script> / a javascript: link never survive),
  - a run's title is still escaped, not markdown-rendered.

The renderer lives in harness.reports_md; the builder wires it in. We test through
both: the unit (harness.reports_md) and the integration (the builder's _card / the
full index HTML) so a regression at either layer is caught.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILDER = ROOT / "scripts" / "build-reports-index.py"


def _load_builder():
    spec = importlib.util.spec_from_file_location("build_reports_index", BUILDER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --------------------------------------------------------------------------- #
# unit: harness.reports_md
# --------------------------------------------------------------------------- #
def test_render_block_renders_markdown():
    from harness.reports_md import render_block

    out = render_block("A point with **bold** and *italic*.\n\n- one\n- two")
    assert "<strong>bold</strong>" in out
    assert "<em>italic</em>" in out
    assert "<ul>" in out and "<li>one</li>" in out


def test_render_inline_has_no_wrapping_paragraph():
    from harness.reports_md import render_inline

    out = render_inline("just **bold** here")
    assert "<strong>bold</strong>" in out
    # inline render must not wrap in a block <p> (it slots inside an existing element)
    assert "<p>" not in out


def test_render_block_sanitizes_script_and_raw_html():
    from harness.reports_md import render_block

    out = render_block("ok <script>alert(1)</script> and <img src=x onerror=alert(1)>")
    low = out.lower()
    # raw HTML in the markdown source is neutralized to inert escaped text, never a
    # live element: no <script> tag and no real <img> (so its onerror= can't fire).
    assert "<script>" not in low
    assert "<img" not in low
    # proof it was escaped (not silently dropped), so we know the guard actually fired
    assert "&lt;script&gt;" in low and "&lt;img" in low


def test_render_block_drops_javascript_links():
    from harness.reports_md import render_block

    out = render_block("[click](javascript:alert(1)) and [safe](https://openclinai.org)")
    # no live link ever points at a javascript: scheme
    assert 'href="javascript:' not in out.lower()
    # the safe https link survives as a real anchor
    assert 'href="https://openclinai.org"' in out


# --------------------------------------------------------------------------- #
# integration: the builder renders prose as markdown but escapes titles
# --------------------------------------------------------------------------- #
def test_builder_renders_summary_and_takeaway_as_markdown(monkeypatch):
    mod = _load_builder()
    # neutralize the data-gathering so _card needs no run artifacts on disk
    monkeypatch.setattr(mod, "gather", lambda slug: {"cells": None, "patients": "", "date": None, "scout": []})
    monkeypatch.setattr(mod.Path, "exists", lambda self: False, raising=False)

    card = mod._card({
        "slug": "demo-run",
        "title": "A **plain** title",
        "summary": "Summary with **emphasis** and a [link](https://openclinai.org).",
        "takeaway": "Takeaway with *stress*.",
    })
    # summary markdown rendered
    assert "<strong>emphasis</strong>" in card
    assert 'href="https://openclinai.org"' in card
    # takeaway markdown rendered
    assert "<em>stress</em>" in card
    # title is NOT markdown — the asterisks stay literal (escaped plain text)
    assert "A **plain** title" in card
    assert "<strong>plain</strong>" not in card


def test_builder_sanitizes_injected_html_in_summary(monkeypatch):
    mod = _load_builder()
    monkeypatch.setattr(mod, "gather", lambda slug: {"cells": None, "patients": "", "date": None, "scout": []})
    monkeypatch.setattr(mod.Path, "exists", lambda self: False, raising=False)

    card = mod._card({
        "slug": "demo-run",
        "title": "t",
        "summary": "danger <script>alert(document.cookie)</script>",
        "takeaway": "",
    })
    assert "<script>" not in card.lower()
