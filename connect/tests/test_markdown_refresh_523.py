"""Regression test for issue #523: adapter must not serve a stale folder snapshot."""
from __future__ import annotations

import pytest

from realminute_connect.adapter import NotFound
from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter


def write(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_search_and_get_document_see_folder_changes(tmp_path):
    write(tmp_path, "plan.md", "# River Project\n\nThe launch date is June.\n")
    write(tmp_path, "old.md", "# Old Note\n\nThis note is about turtles.\n")
    ad = MarkdownFolderAdapter(tmp_path)
    assert ad.search("June")["hits"]

    (tmp_path / "plan.md").write_text(
        "# River Project\n\nThe launch date is September.\n", encoding="utf-8"
    )
    write(tmp_path, "new.md", "# New Note\n\nZebra migration patterns.\n")
    (tmp_path / "old.md").unlink()

    assert [h["id"] for h in ad.search("September")["hits"]] == ["plan.md"]
    assert [h["id"] for h in ad.search("zebra")["hits"]] == ["new.md"]
    assert ad.search("turtles")["hits"] == []
    doc = ad.get_document("plan.md")
    assert "September" in doc["content"]
    with pytest.raises(NotFound):
        ad.get_document("old.md")


def test_project_listing_and_vocabulary_see_new_files(tmp_path):
    write(tmp_path, "projects/alpha/Home.md", "# Alpha\n\nAlpha body.\n")
    ad = MarkdownFolderAdapter(tmp_path)
    assert [p["id"] for p in ad.list_projects()["projects"]] == ["alpha"]

    write(tmp_path, "projects/beta/Home.md", "# Beta Project\n\nBeta body.\n")
    write(tmp_path, "knowledge/fresh_term.md", "# FreshTermXYZ\n\nFresh body.\n")

    ids = [p["id"] for p in ad.list_projects()["projects"]]
    assert "beta" in ids
    assert ad.get_project("beta")["name"] == "Beta Project"
    canonicals = {e["canonical"] for e in ad.vocabulary()["entries"]}
    assert "FreshTermXYZ" in canonicals
    assert "Beta Project" in canonicals
