from __future__ import annotations

from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter

from test_markdown_folder import write


def test_inline_markup_stripped_from_title(tmp_path):
    write(tmp_path, "knowledge/t.md", "# **새벼리** 사업 정리\n\n본문 문장\n")
    write(tmp_path, "knowledge/c.md", "# `코드` 정리\n\n본문 문장\n")
    write(tmp_path, "knowledge/l.md", "# [링크 텍스트](https://example.com) 제목\n\n본문 문장\n")
    write(tmp_path, "knowledge/i.md", "# ![대체 텍스트](img.png) 제목\n\n본문 문장\n")
    ad = MarkdownFolderAdapter(tmp_path, glossary_dir=str(tmp_path / "gloss"))
    assert ad.get_document("knowledge/t.md")["title"] == "새벼리 사업 정리"
    assert ad.get_document("knowledge/c.md")["title"] == "코드 정리"
    assert ad.get_document("knowledge/l.md")["title"] == "링크 텍스트 제목"
    assert ad.get_document("knowledge/i.md")["title"] == "대체 텍스트 제목"
    canonicals = {e["canonical"] for e in ad.vocabulary()["entries"] if e["kind"] == "term"}
    assert "새벼리 사업 정리" in canonicals
    assert "**새벼리** 사업 정리" not in canonicals
    assert "[링크 텍스트](https://example.com) 제목" not in canonicals


def test_setext_headings_are_titles(tmp_path):
    write(tmp_path, "projects/alpha/Home.md", "# Alpha\n")
    write(tmp_path, "notes/a.md",
          "Quarterly Review\n================\n\nalpha budget decision gamma9\n")
    write(tmp_path, "notes/b.md", "Second Title\n------------\n\nbody delta7\n")
    ad = MarkdownFolderAdapter(tmp_path, glossary_dir=str(tmp_path / "gloss"))
    assert ad.get_document("notes/a.md")["title"] == "Quarterly Review"
    assert ad.get_document("notes/b.md")["title"] == "Second Title"
    hits = ad.search("gamma9", limit=5)["hits"]
    assert hits and hits[0]["title"] == "Quarterly Review"


def test_closing_hash_only_heading_skipped(tmp_path):
    write(tmp_path, "knowledge/c.md", "# ###\n\n## Actual heading\n\nbody\n")
    ad = MarkdownFolderAdapter(tmp_path, glossary_dir=str(tmp_path / "gloss"))
    assert ad.get_document("knowledge/c.md")["title"] == "Actual heading"


def test_closing_hash_only_falls_back_to_filename(tmp_path):
    write(tmp_path, "knowledge/only.md", "# ###\n\nPlain body.\n")
    ad = MarkdownFolderAdapter(tmp_path, glossary_dir=str(tmp_path / "gloss"))
    assert ad.get_document("knowledge/only.md")["title"] == "only"


def test_same_title_knowledge_pages_deduped(tmp_path):
    write(tmp_path, "knowledge/a.md", "# 수질 관리\n\n내용 가.\n")
    write(tmp_path, "knowledge/b.md", "# 수질 관리\n\n내용 나.\n")
    ad = MarkdownFolderAdapter(tmp_path, glossary_dir=str(tmp_path / "gloss"))
    dups = [e for e in ad.vocabulary(limit=50)["entries"] if e.get("canonical") == "수질 관리"]
    assert len(dups) == 1


def test_code_span_markup_stays_literal(tmp_path):
    write(tmp_path, "knowledge/a.md", "# `a*b*c`\n\n본문 문장\n")
    ad = MarkdownFolderAdapter(tmp_path, glossary_dir=str(tmp_path / "gloss"))
    assert ad.get_document("knowledge/a.md")["title"] == "a*b*c"


def test_balanced_parenthesis_link_and_image(tmp_path):
    write(tmp_path, "knowledge/a.md", "# [Guide](https://example.com/a_(b))\n\n본문 문장\n")
    write(tmp_path, "knowledge/b.md", "# ![Alt](https://example.com/i_(x).png) tail\n\n본문 문장\n")
    ad = MarkdownFolderAdapter(tmp_path, glossary_dir=str(tmp_path / "gloss"))
    assert ad.get_document("knowledge/a.md")["title"] == "Guide"
    assert ad.get_document("knowledge/b.md")["title"] == "Alt tail"


def test_fence_block_breaks_setext(tmp_path):
    write(tmp_path, "knowledge/a.md", "Intro\n```\ncode\n```\n---\n\n# Actual title\n\n본문 문장\n")
    ad = MarkdownFolderAdapter(tmp_path, glossary_dir=str(tmp_path / "gloss"))
    assert ad.get_document("knowledge/a.md")["title"] == "Actual title"
