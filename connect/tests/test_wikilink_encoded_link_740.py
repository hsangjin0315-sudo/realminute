from __future__ import annotations

from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter


def write(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_wikilink_attributes_project(tmp_path):
    write(tmp_path, "projects/alpha/Home.md", "# Alpha\n")
    write(tmp_path, "n-wiki.md", "# W\n\n[[projects/alpha/Home]]\n\nbudget decision blueberry7\n")
    write(tmp_path, "n-alias.md", "# A\n\n[[projects/alpha/Home|home]]\n\nbudget decision blueberry7\n")
    write(tmp_path, "n-section.md", "# S\n\n[[projects/alpha/Home#Section]]\n\nbudget decision blueberry7\n")
    ad = MarkdownFolderAdapter(tmp_path)
    assert ad._docs["n-wiki.md"].projects == {"alpha"}
    assert ad._docs["n-alias.md"].projects == {"alpha"}
    assert ad._docs["n-section.md"].projects == {"alpha"}
    refs = ad.get_project("alpha")["reference_documents"]
    assert "n-wiki.md" in refs
    assert "n-alias.md" in refs
    assert "n-section.md" in refs
    hits = {h["id"] for h in ad.search("blueberry7", project_id="alpha")["hits"]}
    assert {"n-wiki.md", "n-alias.md", "n-section.md"} <= hits


def test_percent_encoded_target_attributes_project(tmp_path):
    write(tmp_path, "projects/alpha/Home.md", "# Alpha\n")
    write(tmp_path, "e.md", "# E\n\n[home](projects/alpha%2FHome.md)\n\nbudget decision blueberry7\n")
    write(tmp_path, "e-def.md", "# D\n\n[home][h]\n\n[h]: projects/alpha%2FHome.md\n\nbudget decision blueberry7\n")
    ad = MarkdownFolderAdapter(tmp_path)
    assert ad._docs["e.md"].projects == {"alpha"}
    assert ad._docs["e-def.md"].projects == {"alpha"}


def test_percent_encoded_non_ascii_project(tmp_path):
    write(tmp_path, "projects/내 프로젝트/Home.md", "# 내 프로젝트\n")
    write(tmp_path, "e.md", "# E\n\n[홈](projects/내%20프로젝트/Home.md)\n")
    write(tmp_path, "w.md", "# W\n\n[[projects/내%20프로젝트/Home]]\n")
    ad = MarkdownFolderAdapter(tmp_path)
    assert ad._docs["e.md"].projects == {"내 프로젝트"}
    assert ad._docs["w.md"].projects == {"내 프로젝트"}


def test_percent_encoded_hash_in_folder_name(tmp_path):
    write(tmp_path, "projects/issue #2/Home.md", "# Issue 2\n")
    write(tmp_path, "e.md", "# E\n\n[home](projects/issue%20%232/Home.md#Section)\n")
    ad = MarkdownFolderAdapter(tmp_path)
    assert ad._docs["e.md"].projects == {"issue #2"}


def test_wikilink_does_not_overmatch(tmp_path):
    write(tmp_path, "projects/alpha/Home.md", "# Alpha\n")
    write(tmp_path, "notes/other.md", "# O\n\n[[projects/alpha2/Home]]\n\nunrelated\n")
    write(tmp_path, "notes/archive.md", "# A\n\n[[archive-projects/alpha/notes]]\n\nunrelated\n")
    ad = MarkdownFolderAdapter(tmp_path)
    assert ad._docs["notes/other.md"].projects == set()
    assert ad._docs["notes/archive.md"].projects == set()
