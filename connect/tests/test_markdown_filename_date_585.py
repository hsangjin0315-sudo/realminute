"""Regression test for issue #585: filename dates glued after Korean text."""
from __future__ import annotations

from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter


def write(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_korean_prefix_glued_date_counts_like_separator(tmp_path):
    write(tmp_path, "meetings/회의록2026-07-06.md", "# M\n\n내용.\n")
    write(tmp_path, "meetings/회의록_2026-07-06.md", "# M\n\n내용.\n")
    write(tmp_path, "meetings/회의록20260706.md", "# M\n\n내용.\n")
    write(tmp_path, "meetings/회의록260706.md", "# M\n\n내용.\n")
    write(tmp_path, "meetings/minutes2026-07-06.md", "# M\n\n내용.\n")
    write(tmp_path, "meetings/회의록2026-13-01.md", "# M\n\n내용.\n")
    write(tmp_path, "meetings/회의록20260230.md", "# M\n\n내용.\n")
    write(tmp_path, "meetings/120260706.md", "# M\n\n내용.\n")
    write(tmp_path, "meetings/202607060.md", "# M\n\n내용.\n")
    ad = MarkdownFolderAdapter(tmp_path)
    assert ad._docs["meetings/회의록2026-07-06.md"].date == "2026-07-06"
    assert ad._docs["meetings/회의록20260706.md"].date == "2026-07-06"
    assert ad._docs["meetings/회의록260706.md"].date == "2026-07-06"
    assert ad._docs["meetings/minutes2026-07-06.md"].date == "2026-07-06"
    assert ad._docs["meetings/회의록2026-13-01.md"].date == ""
    assert ad._docs["meetings/회의록20260230.md"].date == ""
    assert ad._docs["meetings/120260706.md"].date == ""
    assert ad._docs["meetings/202607060.md"].date == ""
    ids = {d["id"] for d in ad.find_context_by_date("2026-07-08")["documents"]}
    assert "meetings/회의록2026-07-06.md" in ids
    assert "meetings/회의록_2026-07-06.md" in ids
    assert "meetings/회의록20260706.md" in ids
    assert "meetings/회의록260706.md" in ids
    assert "meetings/회의록2026-13-01.md" not in ids
    assert "meetings/120260706.md" not in ids
