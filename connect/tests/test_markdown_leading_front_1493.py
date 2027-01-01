from __future__ import annotations

from realminute_connect.adapters.markdown_folder import _split_front, MarkdownFolderAdapter

from test_markdown_folder import write


def _beta_vault(root, rel, text):
    write(root, "projects/beta/Home.md", "# 베타 사업\n\n홈이다.\n")
    write(root, rel, text)


def test_leading_comment_front_matter_is_parsed(tmp_path):
    _beta_vault(
        tmp_path,
        "meetings/2026-11-21-briefing.md",
        "<!-- 아래 양식을 지우지 마세요 -->\n"
        "---\ntitle: 11월 21일 브리핑\ntype: minutes\ndate: 2026-11-21\nproject: beta\n---\n"
        "\n# 11월 21일 브리핑\n\n내용이다.\n",
    )
    write(
        tmp_path,
        "meetings/2026-11-20-briefing.md",
        "---\ntitle: 11월 20일 브리핑\ntype: minutes\ndate: 2026-11-20\nproject: beta\n---\n"
        "\n# 11월 20일 브리핑\n\n내용이다.\n",
    )
    ad = MarkdownFolderAdapter(tmp_path, glossary_dir=str(tmp_path / "gloss"))
    doc = ad.get_document("meetings/2026-11-21-briefing.md")
    assert doc["title"] == "11월 21일 브리핑"
    assert doc["source"] == "minutes"
    assert doc["metadata"]["type"] == "minutes"
    assert ad._docs["meetings/2026-11-21-briefing.md"].projects == {"beta"}
    assert ad.get_project("beta")["past_minutes"] == [
        "meetings/2026-11-21-briefing.md",
        "meetings/2026-11-20-briefing.md",
    ]
    week = ad.find_context_by_date("2026-11-21")["documents"]
    typed = {d["id"]: d for d in week}
    assert typed["meetings/2026-11-21-briefing.md"]["kind"] == "minutes"
    hits = ad.search("브리핑", limit=10)["hits"]
    by_id = {h["id"]: h for h in hits}
    assert by_id["meetings/2026-11-21-briefing.md"]["title"] == "11월 21일 브리핑"
    assert "<!--" not in by_id["meetings/2026-11-21-briefing.md"]["title"]


def test_leading_blanks_and_spaces_front_matter_is_parsed(tmp_path):
    _beta_vault(
        tmp_path,
        "meetings/2026-11-20-briefing.md",
        "\n\n  ---\ntitle: 앞공백 문서\ntype: minutes\ndate: 2026-11-20\n"
        "tags: [주간계획]\nproject: beta\n---\n\n# 앞공백 문서\n\n내용이다.\n",
    )
    ad = MarkdownFolderAdapter(tmp_path, glossary_dir=str(tmp_path / "gloss"))
    doc = ad.get_document("meetings/2026-11-20-briefing.md")
    assert doc["title"] == "앞공백 문서"
    assert doc["source"] == "minutes"
    hits = ad.search("앞공백", limit=5)["hits"]
    assert hits and hits[0]["title"] == "앞공백 문서"
    assert "title:" not in hits[0]["title"]


def test_leading_comment_never_becomes_setext_title():
    meta, body = _split_front("<!-- note -->\n# Real title\n\nBody.\n")
    assert meta == {}
    from realminute_connect.adapters.markdown_folder import _extract_title

    assert _extract_title(body, "fallback") == "Real title"
    assert _extract_title("<!-- only a comment -->\n\nBody without heading.\n", "fallback") == "fallback"
