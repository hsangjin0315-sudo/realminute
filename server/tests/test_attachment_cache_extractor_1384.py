from __future__ import annotations

import io
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from realminute import recording
from realminute.recording import SessionManager

NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
BODY = "Synthetic body line"
FOOTNOTE = "Synthetic footnote line"
SOURCE_MTIME_NS = 1_000_000_000_000_000_000
PREVIOUS_HEAD = "[첨부 report.docx에서 글자만 뽑은 사본 (v2)"


def _para(text: str) -> str:
    return f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"


def _make_docx_with_footnote() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "word/document.xml",
            f'<w:document xmlns:w="{NS}"><w:body>{_para(BODY)}</w:body></w:document>',
        )
        zf.writestr(
            "word/footnotes.xml",
            f'<w:footnotes xmlns:w="{NS}"><w:footnote w:id="1">{_para(FOOTNOTE)}</w:footnote></w:footnotes>',
        )
    return buf.getvalue()


class ExtractorVersionCacheTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)
        self.session = SessionManager(self.base_dir).create_session(
            title="Synthetic extractor version",
        )
        self.target = self.session.save_attachment_stream(
            "report.docx", io.BytesIO(_make_docx_with_footnote()),
        )
        os.utime(self.target, ns=(SOURCE_MTIME_NS, SOURCE_MTIME_NS))
        self.cache = self.session.inputs_dir / "attachment_text" / "report.docx.txt"

    def tearDown(self):
        self.temp_dir.cleanup()

    def _write_previous_version_cache(self) -> None:
        tail = recording._attachment_cache_tail("report.docx")
        self.cache.parent.mkdir(parents=True, exist_ok=True)
        self.cache.write_text(f"{PREVIOUS_HEAD} \u2014 \uc11c\uc2dd\u00b7\uadf8\ub9bc \uc81c\uc678]\n\n{BODY}\n{tail}\n", encoding="utf-8")
        fresh = SOURCE_MTIME_NS + 1_000_000_000
        os.utime(self.cache, ns=(fresh, fresh))

    def test_previous_version_cache_is_reextracted_once_then_reused(self):
        self._write_previous_version_cache()
        with mock.patch.object(
            recording.minutes_context, "extract_office_text",
            wraps=recording.minutes_context.extract_office_text,
        ) as extract:
            served = recording._attachment_for_model(self.session, self.target)
            self.assertEqual(served, self.cache.resolve())
            extract.assert_called_once_with(self.target)
            text = self.cache.read_text(encoding="utf-8")
            self.assertIn(BODY, text)
            self.assertIn(FOOTNOTE, text)
            self.assertTrue(
                text.startswith(recording._attachment_cache_head("report.docx"))
            )
            self.assertFalse(text.startswith(PREVIOUS_HEAD))
            reused = recording._attachment_for_model(self.session, self.target)
            self.assertEqual(reused, self.cache.resolve())
            extract.assert_called_once_with(self.target)

    def test_current_version_cache_is_reused_without_extraction(self):
        with mock.patch.object(
            recording.minutes_context, "extract_office_text",
            wraps=recording.minutes_context.extract_office_text,
        ) as extract:
            first = recording._attachment_for_model(self.session, self.target)
            self.assertEqual(extract.call_count, 1)
            self.assertIn(FOOTNOTE, first.read_text(encoding="utf-8"))
            second = recording._attachment_for_model(self.session, self.target)
            self.assertEqual(second, first.resolve())
            self.assertEqual(extract.call_count, 1)


if __name__ == "__main__":
    unittest.main()
