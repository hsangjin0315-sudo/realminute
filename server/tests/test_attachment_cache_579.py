#!/usr/bin/env python3
"""#579: a crash-torn office attachment text cache must not be served forever.

_attachment_for_model caches extracted hwpx/docx/pptx text under
inputs/attachment_text/ and trusts it by mtime. A crash mid-write used to
leave a torn file with a newer mtime that every later call served instead of
re-extracting the intact original.
"""
from __future__ import annotations

import io
import os
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

from realminute import recording
from realminute.recording import SessionManager


def _make_docx(text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "word/document.xml",
            '<?xml version="1.0"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            '<w:body><w:p><w:r><w:t>' + text + "</w:t></w:r></w:p></w:body></w:document>")
    return buf.getvalue()


class TornAttachmentCacheTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.mgr = SessionManager(base_dir=Path(self.temp_dir.name))
        self.session = self.mgr.create_session(title="Synthetic office cache")
        self.target = self.session.save_attachment_stream(
            "report.docx", io.BytesIO(_make_docx("Synthetic quarterly result")).read)
        self.cache = (Path(self.temp_dir.name) / self.session.session_id
                      / "inputs" / "attachment_text" / "report.docx.txt")

    def tearDown(self):
        self.temp_dir.cleanup()

    def _age_original(self):
        old = time.time() - 100
        os.utime(self.target, (old, old))

    def test_torn_cache_is_reextracted(self):
        first = recording._attachment_for_model(self.session, self.target)
        self.assertIn("Synthetic quarterly result", first.read_text(encoding="utf-8"))
        self._age_original()
        # Crash mid-write: torn cache with a newer mtime than the original.
        self.cache.write_text("[torn half", encoding="utf-8")
        served = recording._attachment_for_model(self.session, self.target)
        body = served.read_text(encoding="utf-8")
        self.assertIn("Synthetic quarterly result", body)
        self.assertNotIn("[torn half", body)
        # The intact original is untouched by the recovery.
        self.assertEqual(self.target.read_bytes(), _make_docx("Synthetic quarterly result"))

    def test_truncated_cache_with_header_is_reextracted(self):
        recording._attachment_for_model(self.session, self.target)
        self._age_original()
        header = recording._attachment_for_model(self.session, self.target).read_text(encoding="utf-8")
        header = header.split("\n\n")[0]
        # Torn tail: header survived, body cut off mid-text without trailing newline.
        self.cache.write_text(header + "\n\nSynthetic quart", encoding="utf-8")
        served = recording._attachment_for_model(self.session, self.target)
        self.assertIn("Synthetic quarterly result", served.read_text(encoding="utf-8"))

    def test_garbage_cache_bytes_are_reextracted(self):
        recording._attachment_for_model(self.session, self.target)
        self._age_original()
        self.cache.write_bytes(b"\xff\xfe\x00torn")
        served = recording._attachment_for_model(self.session, self.target)
        self.assertIn("Synthetic quarterly result", served.read_text(encoding="utf-8"))

    def test_valid_cache_is_still_reused(self):
        first = recording._attachment_for_model(self.session, self.target)
        mtime_before = first.stat().st_mtime_ns
        second = recording._attachment_for_model(self.session, self.target)
        self.assertEqual(first.resolve(), second.resolve())
        self.assertEqual(second.stat().st_mtime_ns, mtime_before)
        self.assertIn("Synthetic quarterly result", second.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
