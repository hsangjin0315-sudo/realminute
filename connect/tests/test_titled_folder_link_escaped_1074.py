from __future__ import annotations

from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter


def write(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_escaped_double_quote_title_keeps_file_attribution(tmp_path):
    write(tmp_path, "projects/alpha/Home.md", "# Alpha\n")
    write(tmp_path, "notes/n.md", '# N\n\n[see](projects/alpha/Home.md "Alpha \\"home\\"")\n\nbudget decision blueberry7\n')
    ad = MarkdownFolderAdapter(tmp_path)
    assert ad._docs["notes/n.md"].projects == {"alpha"}
    hits = {h["id"] for h in ad.search("blueberry7", project_id="alpha")["hits"]}
    assert "notes/n.md" in hits


def test_escaped_title_forms_keep_bare_folder_attribution(tmp_path):
    write(tmp_path, "projects/alpha/Home.md", "# Alpha\n")
    write(tmp_path, "n-double.md", '# D\n\n[see](projects/alpha "Alpha \\"home\\"")\n\nbudget decision blueberry7\n')
    write(tmp_path, "n-single.md", "# S\n\n[see](projects/alpha 'It\\'s here')\n\nbudget decision blueberry7\n")
    write(tmp_path, "n-paren.md", "# R\n\n[see](projects/alpha (a\\)b))\n\nbudget decision blueberry7\n")
    ad = MarkdownFolderAdapter(tmp_path)
    for doc_id in ("n-double.md", "n-single.md", "n-paren.md"):
        assert ad._docs[doc_id].projects == {"alpha"}, doc_id
    hits = {h["id"] for h in ad.search("blueberry7", project_id="alpha")["hits"]}
    assert {"n-double.md", "n-single.md", "n-paren.md"} <= hits
