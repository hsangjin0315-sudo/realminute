"""Regression tests for issue #523 review: home removal and save-during-index race."""
from __future__ import annotations

from pathlib import Path

import realminute_connect.adapters.markdown_folder as mf_mod
from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter


def write(root, rel, text):
    path = Path(root) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_home_removal_falls_back_to_dir_name(tmp_path):
    write(tmp_path, "projects/alpha/Home.md", "# Alpha Project\n\nAlpha body.\n")
    write(tmp_path, "projects/alpha/notes.md", "# Notes\n\nMore alpha notes.\n")
    ad = MarkdownFolderAdapter(tmp_path)
    assert ad.get_project("alpha")["name"] == "Alpha Project"

    (tmp_path / "projects" / "alpha" / "Home.md").unlink()

    assert ad.list_projects()["projects"] == [{"id": "alpha", "name": "alpha"}]
    assert ad.get_project("alpha")["name"] == "alpha"
    canonicals = {e["canonical"] for e in ad.vocabulary()["entries"] if e["kind"] == "project"}
    assert canonicals == {"alpha"}
    fresh = MarkdownFolderAdapter(tmp_path)
    assert fresh.get_project("alpha")["name"] == "alpha"


def test_save_during_indexing_does_not_stick_stale(tmp_path, monkeypatch):
    old_text = "# Note\n\noldcontent alpha.\n"
    new_text = "# Note\n\nnewcontent beta with much longer text to change size definitely xyzzy.\n"
    write(tmp_path, "note.md", old_text)
    ad = MarkdownFolderAdapter(tmp_path)
    assert "oldcontent" in ad.get_document("note.md")["content"]

    orig_read = mf_mod._read_markdown
    raced = {"done": False}

    def racing_read(path):
        text = orig_read(path)
        if Path(path).name == "note.md" and not raced["done"]:
            raced["done"] = True
            Path(path).write_text(new_text, encoding="utf-8")
            return text
        return orig_read(path)

    monkeypatch.setattr(mf_mod, "_read_markdown", racing_read)
    with ad._lock:
        ad._track_add_locked(Path(tmp_path) / "note.md")

    assert raced["done"]
    assert "newcontent" in ad.get_document("note.md")["content"]
    assert [h["id"] for h in ad.search("beta")["hits"]] == ["note.md"]
