from __future__ import annotations

import pytest

from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter

from test_markdown_folder import write


@pytest.mark.parametrize(
    ("body", "title"),
    [
        ("# `<!--` syntax\n\nBody.\n", "<!-- syntax"),
        ("# `-->` syntax\n\nBody.\n", "--> syntax"),
        ("# `<!-- note -->` syntax\n\nBody.\n", "<!-- note --> syntax"),
        ("# ``<!-- note -->`` syntax\n\nBody.\n", "<!-- note --> syntax"),
        ("# ``<!-- ` -->`` syntax\n\nBody.\n", "<!-- ` --> syntax"),
        ("# `<!--` and `-->` syntax\n\nBody.\n", "<!-- and --> syntax"),
        ("`<!--` syntax\n------------\n\nBody.\n", "<!-- syntax"),
        ("`<!-- note -->` syntax\n================\n\nBody.\n", "<!-- note --> syntax"),
        ("`<!--\nnote -->` syntax\n================\n\nBody.\n", "<!-- note --> syntax"),
    ],
)
def test_literal_comment_markers_keep_document_and_search_titles(tmp_path, body, title):
    write(tmp_path, "notes/example.md", body)
    ad = MarkdownFolderAdapter(tmp_path, read_only=True, glossary_dir=str(tmp_path / "gloss"))

    doc = ad.get_document("notes/example.md")
    assert doc["title"] == title
    assert doc["content"] == body
    assert doc["source"] == "document"
    hits = ad.search("Body", limit=5)["hits"]
    assert [(hit["id"], hit["title"]) for hit in hits] == [("notes/example.md", title)]


@pytest.mark.parametrize(
    "heading",
    [
        "# `<!-- note -->` <!-- hidden --> syntax",
        "# <!-- hidden `tick` --> `<!-- note -->` syntax",
        "`<!-- note -->` <!-- hidden --> syntax\n================",
    ],
)
def test_real_comments_are_hidden_beside_literal_comment_markers(tmp_path, heading):
    write(tmp_path, "notes/example.md", f"<!-- ` hidden -->\n{heading}\n\nBody.\n")
    ad = MarkdownFolderAdapter(tmp_path, read_only=True, glossary_dir=str(tmp_path / "gloss"))

    assert ad.get_document("notes/example.md")["title"] == "<!-- note --> syntax"
    hits = ad.search("Body", limit=5)["hits"]
    assert [(hit["id"], hit["title"]) for hit in hits] == [
        ("notes/example.md", "<!-- note --> syntax"),
    ]


@pytest.mark.parametrize(
    "fragment",
    [
        "# <!-- unfinished",
        "<!-- unfinished\n----------------",
        "# -->",
    ],
)
def test_unquoted_comment_fragments_do_not_become_titles(tmp_path, fragment):
    write(tmp_path, "notes/example.md", f"{fragment}\n\n# Visible title\n\nBody.\n")
    ad = MarkdownFolderAdapter(tmp_path, read_only=True, glossary_dir=str(tmp_path / "gloss"))

    assert ad.get_document("notes/example.md")["title"] == "Visible title"
    assert ad.search("Body", limit=5)["hits"][0]["title"] == "Visible title"
