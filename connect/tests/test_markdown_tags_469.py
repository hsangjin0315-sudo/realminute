"""Regression test for issue #469: front-matter tags must be searchable."""
from __future__ import annotations

from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter

from test_markdown_folder import write


def test_tag_only_weekly_plan_is_searchable(tmp_path):
    write(tmp_path, "meetings/plan.md",
          "---\ntitle: 3월 2주\ntags: [주간계획]\ndate: 2026-03-09\n---\n이번 주 할 일.\n")
    write(tmp_path, "meetings/other.md", "# 일반 문서\n\n일반 본문.\n")
    ad = MarkdownFolderAdapter(tmp_path)
    assert ad._docs["meetings/plan.md"].kind == "weekly-plan"
    hits = ad.search("주간계획", limit=10)["hits"]
    assert [h["id"] for h in hits] == ["meetings/plan.md"]
    docs = ad.find_context_by_date("2026-03-11", kind="weekly-plan")["documents"]
    assert [d["id"] for d in docs] == ["meetings/plan.md"]


def test_string_form_tag_is_searchable(tmp_path):
    write(tmp_path, "notes.md",
          "---\ntitle: 메모\ntags: 주간계획\n---\n본문.\n")
    ad = MarkdownFolderAdapter(tmp_path)
    assert ad._docs["notes.md"].kind == "weekly-plan"
    hits = ad.search("주간계획", limit=10)["hits"]
    assert "notes.md" in [h["id"] for h in hits]
