"""Regression test for issue #608: unreadable Markdown files must not crash the adapter."""
from __future__ import annotations

import pytest

import realminute_connect.adapters.markdown_folder as mf
from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter


def test_unreadable_file_is_skipped_with_warning(tmp_path, monkeypatch):
    (tmp_path / "projects" / "alpha").mkdir(parents=True)
    (tmp_path / "projects" / "alpha" / "Home.md").write_text("# Alpha\n", encoding="utf-8")
    (tmp_path / "locked.md").write_text("# locked\n", encoding="utf-8")
    (tmp_path / "good.md").write_text("# Good\n\nfindable marker Q8W.\n", encoding="utf-8")
    real_read = mf._read_markdown

    def flaky(path):
        if path.name == "locked.md":
            raise PermissionError(13, "Permission denied", str(path))
        return real_read(path)

    monkeypatch.setattr(mf, "_read_markdown", flaky)
    with pytest.warns(UserWarning, match="locked.md"):
        ad = MarkdownFolderAdapter(tmp_path)
    assert ad.search("Q8W", limit=10)["hits"][0]["id"] == "good.md"
    assert ad.list_projects() and ad.get_project("alpha")["name"] == "Alpha"
    assert "Q8W" in ad.get_document("good.md")["content"]
    assert any(e["canonical"] == "Alpha" for e in ad.vocabulary()["entries"])
    with pytest.raises(Exception):
        ad.get_document("locked.md")
