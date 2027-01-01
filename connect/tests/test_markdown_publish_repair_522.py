"""Regression test for issue #522: publish retry must not acknowledge a torn file."""
from __future__ import annotations

from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter


def test_publish_retry_repairs_truncated_file(tmp_path):
    meta = {"session_id": "sess1", "version": 3, "source_sha256": "abc123"}
    body = "## Opening\n\nDecisions were made.\n\n## Details\n\n" + "Long discussion text.\n" * 50
    first = MarkdownFolderAdapter(tmp_path).publish_minutes(
        "River Plan", body, "2026-10-19", metadata=dict(meta))
    victim = tmp_path / first["id"]
    text = victim.read_text(encoding="utf-8")
    assert "## Details" in text
    victim.write_text(text[:text.index("## Details")], encoding="utf-8")

    retry = MarkdownFolderAdapter(tmp_path).publish_minutes(
        "River Plan", body, "2026-10-19", metadata=dict(meta))
    assert retry["id"] == first["id"]
    served = MarkdownFolderAdapter(tmp_path).get_document(retry["id"])["content"]
    assert "Long discussion text." in served
    assert served.rstrip().endswith("Long discussion text.")
    on_disk = victim.read_text(encoding="utf-8")
    assert "Long discussion text." in on_disk
