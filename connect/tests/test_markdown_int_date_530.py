"""Regression test for issue #530: unquoted compact front-matter dates."""
from __future__ import annotations

from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter, _parse_date

from test_markdown_folder import write


def test_unquoted_compact_date_matches_quoted(tmp_path):
    write(tmp_path, "meetings/quoted.md",
          "---\ntitle: Quoted\ndate: \"20260309\"\n---\n# Quoted\n\n내용.\n")
    write(tmp_path, "meetings/bare.md",
          "---\ntitle: Bare\ndate: 20260309\n---\n# Bare\n\n내용.\n")
    ad = MarkdownFolderAdapter(tmp_path)
    assert ad._docs["meetings/quoted.md"].date == "2026-03-09"
    assert ad._docs["meetings/bare.md"].date == "2026-03-09"
    week = ad.find_context_by_date("2026-03-11")["documents"]
    assert "meetings/bare.md" in {d["id"] for d in week}


def test_parse_date_int_edge_cases():
    assert _parse_date(20260309) == "2026-03-09"
    assert _parse_date(260309) == "2026-03-09"
    assert _parse_date(0) == ""
    assert _parse_date(-20260309) == ""
    assert _parse_date(99999999999999999999) == ""
    assert _parse_date(True) == ""
