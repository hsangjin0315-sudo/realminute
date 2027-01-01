#!/usr/bin/env python3
"""#579 review: a legacy cache truncated at a paragraph boundary must not be served.

extract_office_text joins paragraphs with newlines, so a legacy cache cut
right after an internal newline still starts with the header and ends with a
newline. The closing sentinel added to the cache format is the only proof the
write ran to the end; caches without it are re-extracted once from the intact
original, then healed.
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

NS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
FIRST = "Synthetic first paragraph"
SECOND = "Synthetic second paragraph"


def _make_docx(*paras: str) -> bytes:
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paras)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml",
                    f'<?xml version="1.0"?><w:document {NS}><w:body>{body}</w:body></w:document>')
    return buf.getvalue()


class NewlineTruncatedCacheTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.mgr = SessionManager(base_dir=Path(self.temp_dir.name))
        self.session = self.mgr.create_session(title="Synthetic newline truncation")
        self.target = self.session.save_attachment_stream(
            "report.docx", io.BytesIO(_make_docx(FIRST, SECOND)).read)
        self.cache = (Path(self.temp_dir.name) / self.session.session_id
                      / "inputs" / "attachment_text" / "report.docx.txt")
        old = time.time() - 100
        os.utime(self.target, (old, old))

    def tearDown(self):
        self.temp_dir.cleanup()

    def _write_legacy_cache(self, body: str) -> None:
        """Pre-fix format: header line, blank line, body — no closing sentinel."""
        head = recording._attachment_cache_head("report.docx")
        self.cache.parent.mkdir(parents=True, exist_ok=True)
        self.cache.write_text(f"{head} \u2014 \uc11c\uc2dd\u00b7\uadf8\ub9bc \uc81c\uc678]\n\n{body}",
                              encoding="utf-8")

    def test_legacy_cache_truncated_after_newline_is_reextracted(self):
        # Torn exactly at the paragraph boundary: header intact, trailing newline kept.
        self._write_legacy_cache(f"{FIRST}\n")
        served = recording._attachment_for_model(self.session, self.target)
        body = served.read_text(encoding="utf-8")
        self.assertIn(FIRST, body)
        self.assertIn(SECOND, body)
        # Healed: the rewritten cache carries the closing sentinel.
        tail = recording._attachment_cache_tail("report.docx")
        self.assertTrue(body.endswith(f"\n{tail}\n"))

    def test_legacy_complete_cache_rewritten_once(self):
        # Even a fully intact legacy cache lacks the sentinel, so it is
        # re-extracted exactly once and then trusted again.
        self._write_legacy_cache(f"{FIRST}\n{SECOND}\n")
        first = recording._attachment_for_model(self.session, self.target)
        body = first.read_text(encoding="utf-8")
        self.assertIn(SECOND, body)
        tail = recording._attachment_cache_tail("report.docx")
        self.assertTrue(body.endswith(f"\n{tail}\n"))
        mtime_before = first.stat().st_mtime_ns
        second = recording._attachment_for_model(self.session, self.target)
        self.assertEqual(first.resolve(), second.resolve())
        self.assertEqual(second.stat().st_mtime_ns, mtime_before)

    def test_valid_cache_is_still_reused(self):
        first = recording._attachment_for_model(self.session, self.target)
        mtime_before = first.stat().st_mtime_ns
        second = recording._attachment_for_model(self.session, self.target)
        self.assertEqual(first.resolve(), second.resolve())
        self.assertEqual(second.stat().st_mtime_ns, mtime_before)
        body = second.read_text(encoding="utf-8")
        self.assertIn(FIRST, body)
        self.assertIn(SECOND, body)


if __name__ == "__main__":
    unittest.main()
