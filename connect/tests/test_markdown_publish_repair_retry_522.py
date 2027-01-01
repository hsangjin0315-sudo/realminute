"""Regression test for issue #522 review: a repair whose post-write indexing
fails must not let the next retry acknowledge the stale cached document."""
from __future__ import annotations

import pytest

from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter


def test_repair_failure_then_retry_serves_full_body_on_same_adapter(tmp_path):
    meta = {"session_id": "sess1", "version": 3, "source_sha256": "abc123"}
    body = "## Opening\n\nDecisions were made.\n\n## Details\n\n" + "Long discussion text.\n" * 50
    first = MarkdownFolderAdapter(tmp_path).publish_minutes(
        "River Plan", body, "2026-10-19", metadata=dict(meta))
    victim = tmp_path / first["id"]
    text = victim.read_text(encoding="utf-8")
    assert "## Details" in text
    victim.write_text(text[:text.index("## Details")], encoding="utf-8")

    # Same adapter started after truncation, so its cache holds the torn body.
    ad = MarkdownFolderAdapter(tmp_path)
    assert "Long discussion text." not in ad.get_document(first["id"])["content"]
    orig_add = ad._add
    calls = {"n": 0}

    def flaky(path):
        if calls["n"] == 0:
            calls["n"] += 1
            raise OSError("transient post-repair index failure")
        return orig_add(path)

    ad._add = flaky
    with pytest.raises(OSError, match="transient"):
        ad.publish_minutes("River Plan", body, "2026-10-19", metadata=dict(meta))
    # The atomic replacement landed before indexing failed.
    assert "Long discussion text." in victim.read_text(encoding="utf-8")

    retry = ad.publish_minutes("River Plan", body, "2026-10-19", metadata=dict(meta))
    assert retry["id"] == first["id"]
    served = ad.get_document(retry["id"])["content"]
    assert "Long discussion text." in served
    assert served.rstrip().endswith("Long discussion text.")
    assert [h["id"] for h in ad.search("Long discussion text.", limit=10)["hits"]] == [first["id"]]
