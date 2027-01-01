from __future__ import annotations

import pytest

from realminute_connect.adapter import InvalidInput, NotFound
from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter


def write(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture()
def kb(tmp_path):
    write(tmp_path, "projects/p1/Home.md", "# P1\n")
    write(tmp_path, "meetings/2026-03-09_minutes.md",
          "---\ntitle: M\ndate: 2026-03-09\ntype: minutes\n---\nbody hello\n")
    write(tmp_path, "a.md", "# hi\n\nhello\n")
    return tmp_path


def test_malformed_arguments_raise_clean_errors(kb):
    ad = MarkdownFolderAdapter(kb)
    with pytest.raises(InvalidInput):
        ad.publish_minutes("t", "content", "2026-01-05", metadata=["x"])
    with pytest.raises(InvalidInput):
        ad.publish_minutes("t", "content", "2026-01-05", metadata="x")
    with pytest.raises(InvalidInput):
        ad.search(123, limit=5)
    with pytest.raises(InvalidInput):
        ad.search(None, limit=5)
    with pytest.raises(NotFound):
        ad.get_document(["a.md"])
    with pytest.raises(NotFound):
        ad.get_document(None)
    with pytest.raises(NotFound):
        ad.get_document(123)


def test_negative_and_float_limits_raise(kb):
    ad = MarkdownFolderAdapter(kb)
    with pytest.raises(InvalidInput):
        ad.search("hello", limit=-1)
    with pytest.raises(InvalidInput):
        ad.search("hello", limit=2.5)
    with pytest.raises(InvalidInput):
        ad.vocabulary(limit=-5)
    with pytest.raises(InvalidInput):
        ad.vocabulary(limit=2.5)
    with pytest.raises(InvalidInput):
        ad.search("hello", limit=True)
    assert ad.search("hello", limit=0) == {"hits": []}
    assert ad.vocabulary(limit=0) == {"entries": []}
    assert len(ad.search("hello", limit=10 ** 9)["hits"]) >= 1


def test_empty_project_filter_behaves_like_no_filter(kb):
    ad = MarkdownFolderAdapter(kb)
    expected = ad.search("hello", limit=5, project_id=None)["hits"]
    assert ad.search("hello", limit=5, project_id="")["hits"] == expected
    assert len(ad.vocabulary(project_id="")["entries"]) == len(ad.vocabulary()["entries"])
    assert len(ad.vocabulary(project_id="", limit=5)["entries"]) >= 1


def test_kind_case_insensitive_and_unknown_rejected(kb):
    ad = MarkdownFolderAdapter(kb)
    lower = ad.find_context_by_date("2026-03-11", kind="minutes")["documents"]
    assert len(lower) == 1
    assert ad.find_context_by_date("2026-03-11", kind="Minutes")["documents"] == lower
    assert ad.find_context_by_date("2026-03-11", kind="MINUTES")["documents"] == lower
    with pytest.raises(InvalidInput):
        ad.find_context_by_date("2026-03-11", kind="minutez")
    with pytest.raises(InvalidInput):
        ad.find_context_by_date("2026-03-11", kind="")
