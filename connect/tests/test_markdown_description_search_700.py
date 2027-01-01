from __future__ import annotations

from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter

from test_markdown_folder import write


def test_description_only_term_is_searchable(tmp_path):
    write(tmp_path, "projects/alpha/Home.md",
          "---\ntitle: Alpha Home\ndescription: zqxwv-uniqueterm 단체 설명문\n---\n\n# Alpha Home\n\n일반 내용입니다.\n")
    ad = MarkdownFolderAdapter(tmp_path)
    hits = ad.search("zqxwv-uniqueterm", limit=5)["hits"]
    assert [h["id"] for h in hits] == ["projects/alpha/Home.md"]
    doc = ad.get_document("projects/alpha/Home.md")
    assert "zqxwv-uniqueterm" in str(doc["metadata"].get("description"))


def test_description_term_matches_only_described_document(tmp_path):
    write(tmp_path, "projects/alpha/Home.md",
          "---\ntitle: Alpha Home\ndescription: zqxwv-uniqueterm 단체 설명문\n---\n\n# Alpha Home\n\n일반 내용입니다.\n")
    write(tmp_path, "knowledge/other.md", "# Other\n\n일반 내용입니다.\n")
    ad = MarkdownFolderAdapter(tmp_path)
    hits = ad.search("zqxwv-uniqueterm", limit=5)["hits"]
    assert hits and hits[0]["id"] == "projects/alpha/Home.md"
