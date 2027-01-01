from __future__ import annotations

from realminute_connect.adapters.markdown_folder import _split_front, MarkdownFolderAdapter

from test_markdown_folder import write


def test_indented_dashes_inside_block_scalar_keep_metadata(tmp_path):
    write(tmp_path, "projects/beta/Home.md", "# 베타 사업\n\n홈이다.\n")
    write(
        tmp_path,
        "meetings/2026-11-22-briefing.md",
        "---\ntitle: Briefing\ndescription: |\n  ---\n  Details\n"
        "type: minutes\ndate: 2026-11-22\nproject: beta\n---\n\n# Briefing\n\n내용이다.\n",
    )
    meta, body = _split_front(
        "---\ntitle: Briefing\ndescription: |\n  ---\n  Details\n"
        "type: minutes\nproject: beta\n---\n# Briefing\n"
    )
    assert meta.get("type") == "minutes"
    assert meta.get("project") == "beta"
    assert meta.get("description") == "---\nDetails\n"
    assert body == "# Briefing\n"
    ad = MarkdownFolderAdapter(tmp_path, glossary_dir=str(tmp_path / "gloss"))
    doc = ad.get_document("meetings/2026-11-22-briefing.md")
    assert doc["source"] == "minutes"
    assert doc["title"] == "Briefing"
    assert ad._docs["meetings/2026-11-22-briefing.md"].projects == {"beta"}
    assert "meetings/2026-11-22-briefing.md" in ad.get_project("beta")["past_minutes"]
