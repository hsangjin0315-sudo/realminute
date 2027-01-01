from __future__ import annotations

from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter


def write(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_external_https_link_does_not_attribute(tmp_path):
    write(tmp_path, "projects/alpha/Home.md", "# Alpha\n")
    write(tmp_path, "other2.md", "# Other2\n\nSee [site](https://example.com/projects/alpha) for reference.\n")
    ad = MarkdownFolderAdapter(tmp_path, read_only=True)
    assert ad._docs["other2.md"].projects == set()
    assert "other2.md" not in ad.get_project("alpha")["reference_documents"]


def test_external_url_variants_do_not_attribute(tmp_path):
    write(tmp_path, "projects/alpha/Home.md", "# Alpha\n")
    write(tmp_path, "n-http.md", "# H\n\n[site](http://example.com/projects/alpha/Home.md)\n")
    write(tmp_path, "n-schemeless.md", "# S\n\n[site](//example.com/projects/alpha)\n")
    write(tmp_path, "n-query.md", "# Q\n\n[site](https://example.com/projects/alpha?x=1#frag)\n")
    write(tmp_path, "n-auto.md", "# A\n\n<https://example.com/projects/alpha>\n")
    write(tmp_path, "n-def.md", "# D\n\n[site][h]\n\n[h]: https://example.com/projects/alpha\n")
    ad = MarkdownFolderAdapter(tmp_path, read_only=True)
    for doc_id in ("n-http.md", "n-schemeless.md", "n-query.md", "n-auto.md", "n-def.md"):
        assert ad._docs[doc_id].projects == set(), doc_id
    refs = ad.get_project("alpha")["reference_documents"]
    for doc_id in ("n-http.md", "n-schemeless.md", "n-query.md", "n-auto.md", "n-def.md"):
        assert doc_id not in refs, doc_id


def test_relative_link_still_attributes(tmp_path):
    write(tmp_path, "projects/alpha/Home.md", "# Alpha\n")
    write(tmp_path, "notes/n1.md", "# N\n\n[see](projects/alpha/Home.md)\n")
    write(tmp_path, "notes/n2.md", "# N\n\n[see](../projects/alpha/Home.md)\n")
    ad = MarkdownFolderAdapter(tmp_path, read_only=True)
    assert ad._docs["notes/n1.md"].projects == {"alpha"}
    assert ad._docs["notes/n2.md"].projects == {"alpha"}
    refs = ad.get_project("alpha")["reference_documents"]
    assert "notes/n1.md" in refs
    assert "notes/n2.md" in refs
