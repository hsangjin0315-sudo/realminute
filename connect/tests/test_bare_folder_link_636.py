"""Regression test for #636: bare project folder links attribute the note."""
from __future__ import annotations

from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter


def write(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_bare_folder_link_attributes_project(tmp_path):
    write(tmp_path, "projects/alpha/Home.md", "# Alpha\n")
    write(tmp_path, "notes/n1.md", "[see](projects/alpha)\n\nbudget decision delta7\n")
    write(tmp_path, "notes/n2.md", "[see](projects/alpha/)\n\nbudget decision delta7\n")
    ad = MarkdownFolderAdapter(tmp_path)
    refs = ad.get_project("alpha")["reference_documents"]
    assert "notes/n2.md" in refs
    assert "notes/n1.md" in refs


def test_bare_folder_link_does_not_overmatch(tmp_path):
    write(tmp_path, "projects/alpha/Home.md", "# Alpha\n")
    write(tmp_path, "notes/other.md", "[see](projects/alpha2)\n\nunrelated\n")
    write(tmp_path, "notes/file.md", "[see](projects/alpha.md)\n\nunrelated\n")
    ad = MarkdownFolderAdapter(tmp_path)
    refs = ad.get_project("alpha")["reference_documents"]
    assert "notes/other.md" not in refs
    assert "notes/file.md" not in refs
