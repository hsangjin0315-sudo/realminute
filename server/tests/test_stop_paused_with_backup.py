from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from realminute import live
from realminute.recording import RecordingServer


class StopPausedWithBackupTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        with mock.patch.object(RecordingServer, "_sweep_loop", lambda self: None):
            cls.backend = RecordingServer("127.0.0.1", 0, Path(cls.tmp.name) / "rec", bind=False)

    @classmethod
    def tearDownClass(cls):
        cls.backend._closing = True
        cls.tmp.cleanup()

    def _paused(self, title, backups):
        sess = self.backend.session_manager.create_session(title=title, recording_source="portal_recording")
        sess.set_paused(True)
        sess.backup_sources = backups
        return sess

    def test_paused_with_a_completed_backup_can_be_stopped_by_someone_else(self):
        sess = self._paused("paused with backup", [{"session_id": "b1", "status": "completed"}])
        self.assertTrue(sess.paused_end_allowed())
        self.assertTrue(live.summary_of(sess)["paused_end_allowed"])
        self.assertTrue(sess.stop_stalled({"id": "mate@example.com", "name": "Mate"}))
        self.assertEqual(sess.status, "completed")
        self.assertEqual(sess.stopped_by["id"], "mate@example.com")

    def test_no_completed_backup_keeps_the_pause(self):
        for backups in ([], [{"session_id": "b1", "status": "recording"}]):
            sess = self._paused("paused without backup", backups)
            self.assertFalse(sess.paused_end_allowed())
            self.assertFalse(sess.stop_stalled({"id": "mate@example.com"}))
            self.assertEqual(sess.status, "recording")

    def test_a_running_recording_is_never_stopped(self):
        sess = self.backend.session_manager.create_session(title="running", recording_source="portal_recording")
        sess.backup_sources = [{"session_id": "b1", "status": "completed"}]
        self.assertFalse(sess.paused_end_allowed())
        self.assertFalse(sess.stop_stalled({"id": "mate@example.com"}))
        self.assertEqual(sess.status, "recording")

    def test_cloud_recording_with_parts_not_yet_moved_is_not_stopped(self):
        sess = self._paused("cloud behind", [{"session_id": "b1", "status": "completed"}])
        sess.recording_relay = "cloud"
        sess.relay_progress = {"behind_parts": 12, "sealed": False, "seen_at": "2026-01-01T00:00:00"}
        self.assertFalse(sess.paused_end_allowed())
        sess.relay_progress = {"behind_parts": 0, "sealed": False, "seen_at": "2026-01-01T00:00:00"}
        self.assertTrue(sess.paused_end_allowed())
        sess.relay_progress = None
        self.assertFalse(sess.paused_end_allowed())


if __name__ == "__main__":
    unittest.main()
