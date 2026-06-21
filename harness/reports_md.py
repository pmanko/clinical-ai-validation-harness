"""Render curated reports-index.json prose (markdown) to sanitized HTML.

The reports homepage (reports.openclinai.org) is built from reports-index.json by
scripts/build-reports-index.py. The owner edits that prose IN MARKDOWN (via the
tools/reports-editor admin), so the index builder must turn `intro`, `scoring_note`
and each run's `summary`/`takeaway` into HTML — not HTML-escaped plain text.

Two-stage, injection-safe by construction:
  1. markdown-it-py with html=False — raw HTML in the source markdown is escaped,
     never passed through. Only the markdown *syntax* (bold, italic, lists, links,
     code) becomes markup.
  2. nh3 (ammonia) sanitize — a defense-in-depth allowlist of tags/attributes, so
     even if a future markdown feature emitted something unexpected, only known-safe
     elements survive and link hrefs are scheme-checked.

Both libs are real dependencies (see pyproject.toml). markdown-it-py is already in
the lockfile via sqlmesh/rich; nh3 is a small wheel with no system deps.

Titles are NOT routed through here — they stay html.escape()'d plain text in the
builder (a heading is not a place for markdown).
"""

from __future__ import annotations

from markdown_it import MarkdownIt
from nh3 import clean

# Inline-only prose (intro lead-in, takeaway one-liner) renders without wrapping
# <p> tags; block prose (summary) gets full block rendering (paragraphs, lists).
# html=False is the core injection guard: raw HTML in the markdown source is
# escaped, never emitted. Curators write explicit [text](url) links, so bare-URL
# autolinking (linkify, which needs an extra dep) is intentionally off.
_MD = MarkdownIt("commonmark", {"html": False, "linkify": False, "typographer": False})

# Allowlist: the formatting a curator actually needs for short report copy. No
# images, no tables, no raw block-level HTML. Links are allowed but sanitized.
_ALLOWED_TAGS = {
    "p", "br", "strong", "em", "b", "i", "code", "pre",
    "ul", "ol", "li", "a", "blockquote", "h3", "h4",
}
_ALLOWED_ATTRS = {"a": {"href", "title"}}
# Only safe link schemes survive; javascript:/data: hrefs are dropped by nh3.
_ALLOWED_SCHEMES = {"http", "https", "mailto"}


def _sanitize(html_str: str) -> str:
    return clean(
        html_str,
        tags=_ALLOWED_TAGS,
        attributes=_ALLOWED_ATTRS,
        url_schemes=_ALLOWED_SCHEMES,
        link_rel="noopener noreferrer",
    )


def render_block(text: str | None) -> str:
    """Markdown -> sanitized block HTML (paragraphs, lists). Use for `summary`."""
    if not text:
        return ""
    return _sanitize(_MD.render(str(text)))


def render_inline(text: str | None) -> str:
    """Markdown -> sanitized inline HTML (no wrapping <p>). Use for `intro`,
    `scoring_note`, and `takeaway`, which slot inside an existing element."""
    if not text:
        return ""
    return _sanitize(_MD.renderInline(str(text)))
