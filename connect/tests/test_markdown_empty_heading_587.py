"""Regression test for issue #587: empty ATX headings must not consume the next line."""
from __future__ import annotations

from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter

from test_markdown_folder import write


def test_empty_hash_does_not_swallow_paragraph(tmp_path):
    write(tmp_path, "knowledge/empty.md", "#\nOrdinary body text\n\n## Actual heading\n")
    ad = MarkdownFolderAdapter(tmp_path)
    assert ad.get_document("knowledge/empty.md")["title"] == "Actual heading"


def test_hash_with_trailing_spaces_does_not_swallow_paragraph(tmp_path):
    write(tmp_path, "knowledge/blank.md", "#   \nOrdinary body text\n\n## Actual heading\n")
    ad = MarkdownFolderAdapter(tmp_path)
    assert ad.get_document("knowledge/blank.md")["title"] == "Actual heading"


def test_only_empty_headings_falls_back_to_filename(tmp_path):
    write(tmp_path, "knowledge/none.md", "#\n\n##   \n\nPlain body without headings.\n")
    ad = MarkdownFolderAdapter(tmp_path)
    assert ad.get_document("knowledge/none.md")["title"] == "none"
