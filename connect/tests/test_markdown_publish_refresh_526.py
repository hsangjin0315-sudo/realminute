"""Regression test for issue #526: a refresh failure when reusing an
unindexed publication must propagate instead of acknowledging success."""
from __future__ import annotations

import pytest

from realminute_connect.adapter import NotFound
from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter


def test_refresh_failure_propagates_for_unindexed_publication(tmp_path):
    meta = {"session_id": "sess9", "version": 1, "source_sha256": "deadbeef"}
    body = "Quarterly decisions were recorded here."
    ad = MarkdownFolderAdapter(tmp_path)
    orig_add = ad._add

    def failing(path):
        raise OSError("transient refresh failure")

    ad._add = failing
    with pytest.raises(OSError, match="transient"):
        ad.publish_minutes("Harbor Plan", body, "2026-10-19", metadata=dict(meta))

    # The file landed on disk but was never indexed.
    rel = "meetings/2026-10-19_Harbor-Plan.md"
    assert (tmp_path / rel).is_file()
    with pytest.raises(NotFound):
        ad.get_document(rel)

    # The identical retry hits the already-on-disk file whose refresh also
    # fails: it must raise, not acknowledge success for an unavailable document.
    with pytest.raises(OSError, match="transient"):
        ad.publish_minutes("Harbor Plan", body, "2026-10-19", metadata=dict(meta))
    with pytest.raises(NotFound):
        ad.get_document(rel)

    # Once indexing works again the same retry succeeds and serves the body.
    ad._add = orig_add
    retry = ad.publish_minutes("Harbor Plan", body, "2026-10-19", metadata=dict(meta))
    assert retry["id"] == rel
    assert "Quarterly decisions" in ad.get_document(rel)["content"]
    assert [h["id"] for h in ad.search("Quarterly decisions", limit=10)["hits"]] == [rel]
