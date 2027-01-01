"""Regression test for issue #537: publish retry must reuse minutes filed into a meetings subfolder."""
from __future__ import annotations


from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter


def test_publish_retry_reuses_filed_subfolder_copy(tmp_path):
    meta = {"session_id": "sess-7", "version": 1, "source_sha256": "beef01"}
    body = "Marker body P4D."
    ad = MarkdownFolderAdapter(tmp_path)
    first = ad.publish_minutes("Weekly Sync", body, "2026-10-12", metadata=dict(meta))

    src = tmp_path / first["id"]
    dst = tmp_path / "meetings" / "2026" / src.name
    dst.parent.mkdir(parents=True, exist_ok=True)
    src.rename(dst)
    want = dst.relative_to(tmp_path).as_posix()

    fresh = MarkdownFolderAdapter(tmp_path)
    assert want in fresh._docs
    retry = fresh.publish_minutes("Weekly Sync", body, "2026-10-12", metadata=dict(meta))
    assert retry["id"] == want
    assert sorted(p.relative_to(tmp_path).as_posix() for p in (tmp_path / "meetings").rglob("*.md")) == [want]
