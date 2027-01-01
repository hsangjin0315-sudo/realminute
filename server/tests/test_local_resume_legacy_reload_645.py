from __future__ import annotations

import datetime
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from realminute.recording import SessionManager
from realminute.recording.config import RECORDING_STALL_SEC


def _at(seconds: int) -> datetime.datetime:
    return datetime.datetime(2026, 1, 1, 10) + datetime.timedelta(seconds=seconds)


class LocalResumeLegacyReloadTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.manager = SessionManager(Path(self.tmp.name) / "rec")

    def tearDown(self):
        self.tmp.cleanup()

    def test_legacy_reload_preserves_audio_boundary_across_resume(self):
        sess = self.manager.create_session(
            title="legacy local resume", project="demo",
            recording_source="portal_recording",
            recording_started_at=_at(0).isoformat())
        with mock.patch("realminute.recording.session.datetime", wraps=datetime) as clock:
            clock.datetime.now.return_value = _at(600)
            sess.append_chunk_checked(b"Z" * 512, seq=0)
        sess.set_paused(True, now=_at(1800))
        meta_path = sess.session_dir / "metadata.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta.pop("last_chunk_at", None)
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        loaded = self.manager._load_session_dir(sess.session_dir)
        self.assertIsNotNone(loaded)
        self.assertIsNone(loaded.last_chunk_at)
        loaded.set_paused(False, now=_at(2400))
        with mock.patch("realminute.recording.session.datetime", wraps=datetime) as clock:
            clock.datetime.now.return_value = _at(2400 + 10)
            self.assertFalse(loaded.recording_stalled())
        self.assertEqual(loaded.last_audio_moment(), _at(600))
        with mock.patch("realminute.recording.session.datetime", wraps=datetime) as clock:
            clock.datetime.now.return_value = _at(2400 + RECORDING_STALL_SEC + 80)
            self.assertTrue(loaded.recording_stalled())
            self.assertTrue(loaded.stop_stalled())
        self.assertAlmostEqual(loaded.duration_seconds, 600.0, delta=5.0)


if __name__ == "__main__":
    unittest.main()
