from __future__ import annotations

from realminute_connect.adapters.markdown_folder import _split_front, MarkdownFolderAdapter

from test_markdown_folder import write


def test_plain_text_dashes_block_is_not_stripped(tmp_path):
    write(tmp_path, "projects/alpha/Home.md", "# 알파 사업\n\n알파 사업 홈\n")
    write(tmp_path, "knowledge/note.md",
          "---\n오늘 회의 정리 특이단어뭉치\n---\n# 본문\n내용이다.\n")
    ad = MarkdownFolderAdapter(tmp_path)
    doc = ad.get_document("knowledge/note.md")
    assert "특이단어뭉치" in doc["content"]
    assert "# 본문" in doc["content"]
    hits = ad.search("특이단어뭉치", limit=5)["hits"]
    assert [h["id"] for h in hits] == ["knowledge/note.md"]


def test_non_mapping_blocks_keep_full_text():
    for block in ("---\njust words here\n---\n# 본문\n",
                  "---\n- alpha\n- beta\n---\n# 본문\n",
                  "---\n: broken: [unclosed\n---\n# 본문\n"):
        meta, body = _split_front(block)
        assert meta == {}
        assert body == block


def test_mapping_front_matter_still_stripped(tmp_path):
    write(tmp_path, "knowledge/fm.md",
          "---\ntitle: 앞서 정한 제목 marker FM9\n---\n## 본문 제목\n\n본문 marker FM9.\n")
    ad = MarkdownFolderAdapter(tmp_path)
    doc = ad.get_document("knowledge/fm.md")
    assert doc["title"] == "앞서 정한 제목 marker FM9"
    assert "앞서 정한 제목 marker FM9\n---" not in doc["content"]
    assert doc["content"].startswith("## 본문 제목")
