from __future__ import annotations

import pytest

from realminute_connect.adapter import NotFound
from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter

NOTE = "# 한글 회의록 정리\n\n오늘 회의에서 결정한 사항을 정리한다.\n"

UTF16_RAWS = {
    "utf-16-bom": NOTE.encode("utf-16"),
    "utf-16-le": NOTE.encode("utf-16-le"),
    "utf-16-be": NOTE.encode("utf-16-be"),
    "utf-16-be-bom": b"\xfe\xff" + NOTE.encode("utf-16-be"),
}


def _write_bytes(root, rel, data: bytes):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


@pytest.fixture()
def vault(tmp_path):
    _write_bytes(tmp_path, "projects/alpha/Home.md", "# 알파 사업\n\n알파 사업 홈\n".encode("utf-8"))
    return tmp_path


@pytest.mark.parametrize("raw", list(UTF16_RAWS.values()), ids=list(UTF16_RAWS))
def test_utf16_note_is_indexed_searchable_and_readable(vault, raw):
    _write_bytes(vault, "knowledge/utf16note.md", raw)
    ad = MarkdownFolderAdapter(vault)
    hits = ad.search("결정한 사항", limit=5)["hits"]
    assert hits and hits[0]["id"] == "knowledge/utf16note.md"
    doc = ad.get_document("knowledge/utf16note.md")
    assert doc["title"] == "한글 회의록 정리"
    assert "결정한 사항" in doc["content"]


def test_cp949_note_still_indexed(vault):
    _write_bytes(vault, "knowledge/cp949note.md", NOTE.encode("cp949"))
    ad = MarkdownFolderAdapter(vault)
    hits = ad.search("결정한 사항", limit=5)["hits"]
    assert hits and hits[0]["id"] == "knowledge/cp949note.md"
    assert "결정한 사항" in ad.get_document("knowledge/cp949note.md")["content"]


def test_undecodable_file_still_skipped(vault):
    _write_bytes(vault, "knowledge/junk.md", b"\xff\xff\xff\xff")
    ad = MarkdownFolderAdapter(vault)
    assert ad.search("junk", limit=5)["hits"] == []
    with pytest.raises(NotFound):
        ad.get_document("knowledge/junk.md")


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be"])
def test_bomless_utf16_keeps_hangul_heading(vault, encoding):
    raw = "# 가가가가\n".encode(encoding)
    _write_bytes(vault, "knowledge/order.md", raw)
    ad = MarkdownFolderAdapter(vault)
    doc = ad.get_document("knowledge/order.md")
    assert doc["title"] == "가가가가"
    assert "가가가" in doc["content"]
    hits = ad.search("가가가", limit=5)["hits"]
    assert hits and hits[0]["id"] == "knowledge/order.md"
