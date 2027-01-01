from __future__ import annotations

from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter


def write(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_filtered_hit_labelled_with_requested_project(tmp_path):
    write(tmp_path, "projects/aaa/Home.md", "# AAA\n\nhome\n")
    write(tmp_path, "projects/zzz/Home.md", "# ZZZ\n\nhome\n")
    write(tmp_path, "projects/zzz/shared.md",
          "---\ntitle: SharedDocUNIQUE\nproject: aaa\n---\n"
          "# SharedDocUNIQUE\n\nSharedDocUNIQUE body text\n")
    ad = MarkdownFolderAdapter(tmp_path)
    assert sorted(ad._docs["projects/zzz/shared.md"].projects) == ["aaa", "zzz"]
    hits = ad.search("SharedDocUNIQUE", limit=10, project_id="zzz")["hits"]
    assert hits and hits[0]["id"] == "projects/zzz/shared.md"
    assert hits[0].get("project_id") == "zzz"


def test_heading_only_hit_falls_back_to_title(tmp_path):
    write(tmp_path, "head.md", "# 회의록 핵심\n")
    write(tmp_path, "body.md", "# 다른문서\n\n본문에 회의록 핵심 내용이 있다.\n")
    ad = MarkdownFolderAdapter(tmp_path)
    hits = ad.search("회의록", limit=5)["hits"]
    head = [h for h in hits if h["id"] == "head.md"]
    assert head, hits
    assert head[0]["snippet"] != ""
    assert head[0]["snippet"] == "회의록 핵심"
