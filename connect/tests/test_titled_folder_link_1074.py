from __future__ import annotations

from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter


def write(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_titled_bare_folder_link_attributes_project(tmp_path):
    write(tmp_path, "projects/alpha/Home.md", "# Alpha\n")
    write(tmp_path, "notes/titled.md", '# T\n\n[우리 사업](projects/alpha "알파 사업")\n\n예산 결정 blueberry7\n')
    write(tmp_path, "notes/plain.md", '# P\n\n[우리 사업](projects/alpha)\n\n예산 결정 blueberry7\n')
    ad = MarkdownFolderAdapter(tmp_path)
    assert ad._docs["notes/titled.md"].projects == {"alpha"}
    assert ad._docs["notes/plain.md"].projects == {"alpha"}
    hits = {h["id"] for h in ad.search("blueberry7", project_id="alpha")["hits"]}
    assert {"notes/titled.md", "notes/plain.md"} <= hits


def test_titled_link_forms_attribute_project(tmp_path):
    write(tmp_path, "projects/alpha/Home.md", "# Alpha\n")
    write(tmp_path, "n-double.md", '# D\n\n[see](projects/alpha "Alpha project")\n\nbudget decision blueberry7\n')
    write(tmp_path, "n-single.md", "# S\n\n[see](projects/alpha 'Alpha project')\n\nbudget decision blueberry7\n")
    write(tmp_path, "n-paren.md", "# R\n\n[see](projects/alpha (Alpha project))\n\nbudget decision blueberry7\n")
    write(tmp_path, "n-angled.md", "# A\n\n[see](<projects/alpha> \"Alpha project\")\n\nbudget decision blueberry7\n")
    write(tmp_path, "n-file.md", '# F\n\n[see](projects/alpha/Home.md "Alpha home")\n\nbudget decision blueberry7\n')
    ad = MarkdownFolderAdapter(tmp_path)
    for doc_id in ("n-double.md", "n-single.md", "n-paren.md", "n-angled.md", "n-file.md"):
        assert ad._docs[doc_id].projects == {"alpha"}, doc_id


def test_titled_link_does_not_overmatch(tmp_path):
    write(tmp_path, "projects/alpha/Home.md", "# Alpha\n")
    write(tmp_path, "notes/other.md", '# O\n\n[see](projects/alpha2 "Alpha two")\n\nunrelated\n')
    write(tmp_path, "notes/archive.md", '# A\n\n[see](archive-projects/alpha/notes "Archive")\n\nunrelated\n')
    ad = MarkdownFolderAdapter(tmp_path)
    assert ad._docs["notes/other.md"].projects == set()
    assert ad._docs["notes/archive.md"].projects == set()
