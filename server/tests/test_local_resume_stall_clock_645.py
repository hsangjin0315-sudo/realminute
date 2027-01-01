from __future__ import annotations

import datetime
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from realminute.recording import SessionManager
from realminute.recording.config import RECORDING_STALL_SEC


def _at(seconds: int) -> datetime.datetime:
    return datetime.datetime(2026, 1, 1, 10) + datetime.timedelta(seconds=seconds)


class LocalResumeStallClockTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.manager = SessionManager(Path(self.tmp.name) / "rec")

    def tearDown(self):
        self.tmp.cleanup()

    def _scenario(self):
        sess = self.manager.create_session(
            title="local resume", project="demo",
            recording_source="portal_recording",
            recording_started_at=_at(0).isoformat())
        with mock.patch("realminute.recording.session.datetime", wraps=datetime) as clock:
            clock.datetime.now.return_value = _at(600)
            sess.append_chunk_checked(b"Z" * 512, seq=0)
        sess.set_paused(True, now=_at(1800))
        sess.set_paused(False, now=_at(2400))
        return sess

    def test_resume_keeps_stall_grace_but_stop_uses_audio_boundary(self):
        sess = self._scenario()
        with mock.patch("realminute.recording.session.datetime", wraps=datetime) as clock:
            clock.datetime.now.return_value = _at(2400 + 10)
            self.assertFalse(sess.recording_stalled())
        with mock.patch("realminute.recording.session.datetime", wraps=datetime) as clock:
            clock.datetime.now.return_value = _at(2400 + RECORDING_STALL_SEC + 80)
            self.assertTrue(sess.recording_stalled())
            self.assertTrue(sess.stop_stalled())
        self.assertAlmostEqual(sess.duration_seconds, 600.0, delta=5.0)

    def test_audio_moment_stays_at_last_chunk_after_resume(self):
        sess = self._scenario()
        self.assertEqual(sess.last_audio_moment(), _at(600))

    def test_audio_boundary_survives_reload(self):
        sess = self._scenario()
        original = sess.audio_path.read_bytes()
        loaded = self.manager._load_session_dir(sess.session_dir)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.last_audio_moment(), _at(600))
        with mock.patch("realminute.recording.session.datetime", wraps=datetime) as clock:
            clock.datetime.now.return_value = _at(2400 + RECORDING_STALL_SEC + 80)
            self.assertTrue(loaded.stop_stalled())
        self.assertAlmostEqual(loaded.duration_seconds, 600.0, delta=5.0)
        self.assertEqual(loaded.audio_path.read_bytes(), original)

    def test_new_audio_after_resume_moves_the_boundary(self):
        sess = self._scenario()
        with mock.patch("realminute.recording.session.datetime", wraps=datetime) as clock:
            clock.datetime.now.return_value = _at(2500)
            sess.append_chunk_checked(b"Y" * 512, seq=1)
        self.assertEqual(sess.last_audio_moment(), _at(2500))
        with mock.patch("realminute.recording.session.datetime", wraps=datetime) as clock:
            clock.datetime.now.return_value = _at(2500 + RECORDING_STALL_SEC + 80)
            self.assertTrue(sess.stop_stalled())
        self.assertAlmostEqual(sess.duration_seconds, 1900.0, delta=5.0)


if __name__ == "__main__":
    unittest.main()
