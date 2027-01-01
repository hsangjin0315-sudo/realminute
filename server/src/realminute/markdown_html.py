"""Minutes Markdown to HTML for the bundled servers: headings, bold and paragraphs."""

from __future__ import annotations

import html
import re
from types import SimpleNamespace


def render(text):
    lines = []
    for line in text.splitlines():
        prefix, _, rest = line.partition(" ")
        tag = {"#": "h1", "##": "h2", "###": "h3"}.get(prefix, "p")
        body = html.escape(line if tag == "p" else rest)
        body = re.sub(r"\*\*(?=[^\s*])(.+?)(?<=[^\s*])\*\*", r"<strong>\1</strong>", body)
        lines.append(f"<{tag}>{body}</{tag}>")
    return SimpleNamespace(html="".join(lines), toc=[])


def sanitize_html(value):
    return value
