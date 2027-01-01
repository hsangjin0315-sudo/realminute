"""Regression test for issue #584: first heading of any level is the title."""
from __future__ import annotations

from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter

from test_markdown_folder import write


def test_any_level_heading_is_title(tmp_path):
    write(tmp_path, "projects/alpha/Home.md", "## 알파 사업 개요\n\n내용 marker AA1.\n")
    write(tmp_path, "projects/beta/Home.md", "## 베타 사업 개요\n\n내용 marker BB1.\n")
    write(tmp_path, "knowledge/note.md", "### 세부 제목\n\n본문 marker CC1.\n")
    ad = MarkdownFolderAdapter(tmp_path)
    assert ad.get_document("knowledge/note.md")["title"] == "세부 제목"
    assert ad.get_document("projects/alpha/Home.md")["title"] == "알파 사업 개요"
    assert {p["id"]: p["name"] for p in ad.list_projects()["projects"]} == {
        "alpha": "알파 사업 개요", "beta": "베타 사업 개요",
    }
    hits = ad.search("AA1", limit=5)["hits"]
    assert hits and hits[0]["title"] == "알파 사업 개요"
    entries = ad.vocabulary()["entries"]
    assert ("알파 사업 개요", "project") in {(e["canonical"], e["kind"]) for e in entries}
    assert ("세부 제목", "term") in {(e["canonical"], e["kind"]) for e in entries}
    assert ("Home", "project") not in {(e["canonical"], e["kind"]) for e in entries}
    assert ("note", "term") not in {(e["canonical"], e["kind"]) for e in entries}


def test_first_heading_wins_and_code_fence_ignored(tmp_path):
    write(tmp_path, "knowledge/mix.md",
          "```\n# not a heading\n```\n\n### 첫 번째 제목\n\n본문.\n\n## 두 번째 제목\n")
    ad = MarkdownFolderAdapter(tmp_path)
    assert ad.get_document("knowledge/mix.md")["title"] == "첫 번째 제목"


def test_front_matter_title_still_wins(tmp_path):
    write(tmp_path, "knowledge/fm.md", "---\ntitle: 앞서 정한 제목\n---\n## 본문 제목\n\n본문.\n")
    ad = MarkdownFolderAdapter(tmp_path)
    assert ad.get_document("knowledge/fm.md")["title"] == "앞서 정한 제목"
