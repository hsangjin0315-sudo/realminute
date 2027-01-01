"""#579: document text cannot authenticate an unversioned office cache."""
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


FIRST = "Synthetic first paragraph"
SECOND = "Synthetic second paragraph"
MARKER = "[첨부 report.docx 사본 끝]"
# Keep the historical format literal: the current helper must not mint it.
LEGACY_HEADER = "[첨부 report.docx에서 글자만 뽑은 사본 — 서식·그림 제외]"
SOURCE_MTIME_NS = 1_000_000_000_000_000_000


def _make_docx(*paragraphs: str) -> bytes:
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f"<w:body>{body}</w:body></w:document>",
        )
    return buf.getvalue()


def _snapshot(path: Path) -> tuple[bytes, int, int]:
    stat = path.stat()
    return path.read_bytes(), stat.st_mtime_ns, stat.st_mode


class VersionedAttachmentCacheTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)
        self.session = SessionManager(self.base_dir).create_session(
            title="Synthetic marker collision",
        )
        self.target = self.session.save_attachment_stream(
            "report.docx", io.BytesIO(_make_docx(FIRST, MARKER, SECOND)),
        )
        os.utime(self.target, ns=(SOURCE_MTIME_NS, SOURCE_MTIME_NS))
        self.cache = self.session.inputs_dir / "attachment_text" / "report.docx.txt"
        self.original = _snapshot(self.target)
        self.metadata = _snapshot(self.session.meta_path)

    def tearDown(self):
        self.temp_dir.cleanup()

    def _write_legacy_cache(self, body: str) -> None:
        self.cache.parent.mkdir(parents=True, exist_ok=True)
        self.cache.write_text(f"{LEGACY_HEADER}\n\n{body}", encoding="utf-8")
        fresh = SOURCE_MTIME_NS + 1_000_000_000
        os.utime(self.cache, ns=(fresh, fresh))
        self.assertGreater(self.cache.stat().st_mtime_ns, self.target.stat().st_mtime_ns)

    def _reload_session(self):
        session = SessionManager(self.base_dir).get_session(self.session.session_id)
        self.assertIsNotNone(session)
        return session

    def _assert_originals_unchanged(self):
        self.assertEqual(_snapshot(self.target), self.original)
        self.assertEqual(_snapshot(self.session.meta_path), self.metadata)

    def test_legacy_marker_collision_is_repaired_for_model_and_reused_after_reload(self):
        # A crash after paragraph two leaves the exact suffix the old validator trusted.
        self._write_legacy_cache(f"{FIRST}\n{MARKER}\n")
        with mock.patch.object(
            recording.minutes_context, "extract_office_text",
            wraps=recording.minutes_context.extract_office_text,
        ) as extract:
            self.assertEqual(recording._session_extra_inputs(self.session), [self.cache.resolve()])
            extract.assert_called_once_with(self.target)
            text = self.cache.read_text(encoding="utf-8")
            self.assertIn(f"{FIRST}\n{MARKER}\n{SECOND}", text)
            self.assertEqual(text.count(MARKER), 2)
            self.assertTrue(text.endswith(f"\n{MARKER}\n"))
            self.assertFalse(text.startswith(LEGACY_HEADER))
            repaired = _snapshot(self.cache)

            reloaded = self._reload_session()
            self.assertEqual(recording._session_extra_inputs(reloaded), [self.cache.resolve()])
            extract.assert_called_once_with(self.target)
            self.assertEqual(_snapshot(self.cache), repaired)
        self._assert_originals_unchanged()

    def test_complete_unversioned_cache_with_marker_is_also_upgraded_once(self):
        # Even the previous atomic format must migrate; body text cannot identify it.
        self._write_legacy_cache(f"{FIRST}\n{MARKER}\n{SECOND}\n{MARKER}\n")
        with mock.patch.object(
            recording.minutes_context, "extract_office_text",
            wraps=recording.minutes_context.extract_office_text,
        ) as extract:
            self.assertEqual(
                recording._attachment_for_model(self.session, self.target), self.cache.resolve(),
            )
            extract.assert_called_once_with(self.target)
            self.assertFalse(self.cache.read_text(encoding="utf-8").startswith(LEGACY_HEADER))
            repaired = _snapshot(self.cache)
            self.assertEqual(
                recording._attachment_for_model(self._reload_session(), self.target),
                self.cache.resolve(),
            )
            extract.assert_called_once_with(self.target)
            self.assertEqual(_snapshot(self.cache), repaired)
        self._assert_originals_unchanged()

    def test_document_containing_only_closing_marker_is_cached_and_reused(self):
        self.target.write_bytes(_make_docx(MARKER))
        os.utime(self.target, ns=(SOURCE_MTIME_NS, SOURCE_MTIME_NS))
        self.original = _snapshot(self.target)
        with mock.patch.object(
            recording.minutes_context, "extract_office_text",
            wraps=recording.minutes_context.extract_office_text,
        ) as extract:
            self.assertEqual(
                recording._attachment_for_model(self.session, self.target), self.cache.resolve(),
            )
            text = self.cache.read_text(encoding="utf-8")
            self.assertIn(f"\n\n{MARKER}\n{MARKER}\n", text)
            cached = _snapshot(self.cache)
            self.assertEqual(
                recording._attachment_for_model(self._reload_session(), self.target),
                self.cache.resolve(),
            )
            extract.assert_called_once_with(self.target)
            self.assertEqual(_snapshot(self.cache), cached)
        self._assert_originals_unchanged()

    def test_failed_replacement_preserves_originals_and_retries_after_reload(self):
        self._write_legacy_cache(f"{FIRST}\n{MARKER}\n")
        legacy = _snapshot(self.cache)
        with mock.patch.object(
            recording.minutes_context, "extract_office_text",
            wraps=recording.minutes_context.extract_office_text,
        ) as extract:
            # Fail after the temporary file is written, before atomic publication.
            with mock.patch("realminute.fileio.os.replace", side_effect=OSError("synthetic failure")):
                self.assertEqual(
                    recording._session_extra_inputs(self.session), [self.target.resolve()],
                )
            extract.assert_called_once_with(self.target)
            self.assertEqual(_snapshot(self.cache), legacy)
            self.assertEqual(list(self.cache.parent.iterdir()), [self.cache])
            self._assert_originals_unchanged()

            reloaded = self._reload_session()
            self.assertEqual(recording._session_extra_inputs(reloaded), [self.cache.resolve()])
            self.assertEqual(extract.call_count, 2)
            self.assertIn(
                f"{FIRST}\n{MARKER}\n{SECOND}", self.cache.read_text(encoding="utf-8"),
            )
            repaired = _snapshot(self.cache)
            self.assertEqual(
                recording._session_extra_inputs(self._reload_session()), [self.cache.resolve()],
            )
            self.assertEqual(extract.call_count, 2)
            self.assertEqual(_snapshot(self.cache), repaired)
        self._assert_originals_unchanged()


if __name__ == "__main__":
    unittest.main()
